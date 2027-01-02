"""Lưu đủ thông tin sản phẩm lúc cào và chữ trên ảnh gốc lúc bản địa hóa, rồi gửi NanoAI để tư vấn khách.

Hai dấu riêng cho mỗi mã nguồn:
- specs_done_at: trang nguồn đã trả bảng thông số và đã lưu.
- ocr_done_at: mọi ảnh của sản phẩm đã đọc chữ (ảnh 404 và ảnh quá nhỏ không tính).
Có dấu thì NanoAI không mở lại trang nguồn cho phần đó.

Lưu theo mã nguồn vì hàng cào xong thường đi qua Excel rồi mới thành sản phẩm.
Cổng đồng bộ là công khai: giá tệ, tên xưởng và liên hệ của xưởng không được đi ra ngoài.
Lỗi ở đây chỉ ghi log, không làm hỏng việc cào hay bản địa hóa.
File này giống nhau ở 188.com.vn và vp8.vn.
"""
from __future__ import annotations

import html
import json
import logging
import re
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.retry import run_db_write
from app.db.session import SessionLocal
from app.models.product_source_info import ProductSourceInfo

logger = logging.getLogger(__name__)

SOURCE_INFO_FIELD = "source_info"
# Scraper gắn phản hồi API vào đây; lấy ra trước khi lưu nháp để nháp không phình.
RAW_DETAIL_KEY = "source_detail"
MAX_IMAGES = 80
MAX_BLOCKS_PER_IMAGE = 400
MAX_ATTRIBUTES = 120
MAX_SKUS = 200
# NanoAI nhận tối đa 40 MB cho một trang 500 sản phẩm.
MAX_FEED_BYTES = 60_000
MAX_FEED_PAGE_BYTES = 20_000_000

_PRODUCT_ID_KEY_RE = re.compile(r"^([AT])([1-9]\d{8,})(?:a188.*)?$", re.I)
_SOURCE_ID_RE = re.compile(r"^[1-9]\d{4,}$")


def _text(raw: Any, limit: int) -> str:
    return re.sub(r"\s+", " ", str(raw if raw is not None else "")).strip()[:limit]


def _list(raw: Any) -> List[Any]:
    return raw if isinstance(raw, list) else []


# ---------- Mã nguồn ----------


def source_key_from_url(url: Optional[str]) -> Optional[str]:
    """«A<số>» là 1688, «T<số>» là Taobao/Tmall. Link không đọc ra mã số thì None."""
    link = (url or "").strip()
    if not link:
        return None
    from app.services.import_pandamall_scraper import (
        PANDAMALL_PLATFORM_TAOBAO,
        ImportPandamallError,
        resolve_pandamall_import_url,
    )
    from app.services.import_vipomall_scraper import (
        VIPOMALL_PLATFORM_TAOBAO,
        extract_vipomall_offer_id,
        infer_vipomall_platform_type,
    )

    try:
        offer_id = extract_vipomall_offer_id(link)
        if offer_id:
            taobao = infer_vipomall_platform_type(link, offer_id) == VIPOMALL_PLATFORM_TAOBAO
        else:
            page_url, platform = resolve_pandamall_import_url(link)
            offer_id = page_url.rstrip("/").rsplit("/", 1)[-1]
            taobao = platform == PANDAMALL_PLATFORM_TAOBAO
    except (ImportPandamallError, ValueError):
        return None
    if not _SOURCE_ID_RE.fullmatch(offer_id or ""):
        return None
    return f"{'T' if taobao else 'A'}{offer_id}"


def product_source_key(product_id: Optional[str], link_default: Optional[str]) -> Optional[str]:
    """Theo link trước, rồi tới mã sản phẩm. Hàng không có mã nguồn dùng chính product_id."""
    from_link = source_key_from_url(link_default)
    if from_link:
        return from_link
    pid = (product_id or "").strip()
    match = _PRODUCT_ID_KEY_RE.match(pid)
    if match:
        return f"{match.group(1).upper()}{match.group(2)}"
    return pid[:255] or None


# ---------- Dữ liệu cào ----------

_SUPPLIER_ATTR_RE = re.compile(
    r"厂|供应商|店铺|联系|电话|(?:批发|零售|起批|销售|价)价|价格"
    r"|nhà (?:cung cấp|máy)|xưởng|tên (?:shop|cửa hàng|công ty)|liên hệ|điện thoại|giá (?:bán|sỉ|lẻ|nhập|gốc|niêm yết)",
    re.I,
)


def html_to_text(raw: Any) -> str:
    """Bỏ thẻ HTML, giữ xuống dòng và ranh giới ô bảng để còn đọc được bảng size."""
    s = str(raw or "")
    s = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", " ", s, flags=re.I | re.S)
    s = re.sub(r"<br\s*/?>|</(?:p|div|tr|li|h\d)>", "\n", s, flags=re.I)
    s = re.sub(r"</t[dh]>", " | ", s, flags=re.I)
    s = html.unescape(re.sub(r"<[^>]+>", " ", s))
    lines = (re.sub(r"\s+", " ", line).strip(" |") for line in s.split("\n"))
    return "\n".join(line for line in lines if line)[:12_000]


def _slim_vipomall(detail: Dict[str, Any]) -> Dict[str, Any]:
    attributes = []
    for attr in _list(detail.get("product_attribute_list")):
        if not isinstance(attr, dict):
            continue
        name = _text(attr.get("attribute_name"), 120)
        values = [v for v in (_text(x, 200) for x in _list(attr.get("attribute_value_list"))) if v]
        if name and values and not _SUPPLIER_ATTR_RE.search(name):
            attributes.append({"attribute_name": name, "attribute_value_list": values[:40]})
    skus = []
    for sku in _list(detail.get("product_sku_info_list")):
        if not isinstance(sku, dict):
            continue
        props = []
        for prop in _list(sku.get("sku_prop_list")):
            if not isinstance(prop, dict):
                continue
            item = {"value_name": _text(prop.get("value_name") or prop.get("original_value_name"), 120)}
            original = _text(prop.get("original_value_name"), 120)
            # Nhãn gốc ghi 斤: bản dịch có thể đã viết nhầm thành kg, NanoAI đổi lại từ nhãn gốc.
            if "斤" in original:
                item["original_value_name"] = original
            props.append(item)
        skus.append({**{k: sku.get(k) for k in ("weight", "length", "width", "height")}, "sku_prop_list": props})
    return {
        "product_name": _text(detail.get("product_name"), 500),
        "original_product_name": _text(detail.get("original_product_name"), 500),
        "product_attribute_list": attributes[:MAX_ATTRIBUTES],
        "product_sku_info_list": skus[:MAX_SKUS],
        "description": html_to_text(detail.get("description")),
    }


_BODY_SECTION_END_RE = re.compile(r"\n(?:Đóng|Nền tảng mua hàng|Hỗ trợ khách hàng|Trung tâm hỗ trợ)\b")
_PAIR_RE = re.compile(r"^([\w/%％（）(). \-]{1,80}?)\s*[:：]\s*(.*)$")
_BODY_NOISE_RE = re.compile(r"^(?:Xem thêm|Thu gọn|Đóng|Sản phẩm gốc|Nhà bán|Mua ngay|Thêm giỏ)$", re.I)


def _body_spec_pairs(body: str) -> List[str]:
    """Bảng «Thông số sản phẩm» trong chữ của trang. Cả trang thì không lưu: có giá và tên tài khoản đăng nhập."""
    marker = "Thông số sản phẩm"
    at = body.rfind(marker)
    if at < 0:
        return []
    section = _BODY_SECTION_END_RE.split(body[at + len(marker):], maxsplit=1)[0]
    lines = [line.strip() for line in section.split("\n") if line.strip()]
    out: List[str] = []
    i = 0
    while i < len(lines):
        match = _PAIR_RE.match(lines[i])
        i += 1
        if not match:
            continue
        name, value = match.group(1).strip(), match.group(2).strip()
        if not value and i < len(lines) and not re.search(r"[:：]\s*$", lines[i]):
            value = lines[i]
            i += 1
        if value and not _BODY_NOISE_RE.match(name) and not _BODY_NOISE_RE.match(value):
            out.append(f"{name}: {value}")
    return out


def _slim_pandamall(raw: Dict[str, Any]) -> Dict[str, Any]:
    lines: List[str] = []
    seen = set()
    for line in [*_list(raw.get("info_texts")), *_body_spec_pairs(str(raw.get("body_text_sample") or ""))]:
        item = _text(line, 700)
        name = re.split(r"[:：]", item, maxsplit=1)[0].strip()
        if not item or name.casefold() in seen or _SUPPLIER_ATTR_RE.search(name):
            continue
        seen.add(name.casefold())
        lines.append(item)
    return {
        "page_url": _text(raw.get("page_url"), 500),
        "title": _text(raw.get("title") or raw.get("meta_title"), 500),
        "info_texts": lines[:MAX_ATTRIBUTES],
        "description_text": html_to_text(raw.get("description_text")),
    }


def _slim_scraped(raw_payload: Dict[str, Any], product_data: Dict[str, Any]) -> Optional[Tuple[str, Dict[str, Any], bool]]:
    """(kênh, dữ liệu rút gọn, đã đủ thông số chưa). None khi trang không trả nội dung sản phẩm."""
    detail = raw_payload.get(RAW_DETAIL_KEY)
    if isinstance(detail, dict):
        slim = _slim_vipomall(detail)
        if not slim["product_attribute_list"] and not slim["product_sku_info_list"]:
            return None
        names, done = ("shop_name", "original_shop_name"), bool(slim["product_attribute_list"])
        suppliers = [_text(detail.get(k), 200) for k in names]
        return "vipomall", _without_names(slim, suppliers), done
    variants = ((product_data.get("product_info") or {}).get("variants") or {}) if isinstance(product_data.get("product_info"), dict) else {}
    if variants.get("source") == "pandamall":
        # Hết phiên đăng nhập thì PandaMall chuyển sang trang đăng nhập.
        if re.search(r"/login(?:[/?#]|$)", str(raw_payload.get("page_url") or ""), re.I):
            return None
        slim = _slim_pandamall(raw_payload)
        if not slim["info_texts"] and not slim["description_text"]:
            return None
        pairs = [line for line in slim["info_texts"] if re.match(r"^[^:：]{1,60}[:：]\s*\S", line)]
        return "pandamall", slim, len(pairs) >= 3
    return None


def _without_names(value: Any, names: Iterable[str]) -> Any:
    """Gỡ tên xưởng khỏi mọi chuỗi trong dữ liệu."""
    known = [n for n in names if len(n) >= 4]
    if not known:
        return value
    if isinstance(value, str):
        for name in known:
            value = value.replace(name, "").strip()
        return value
    if isinstance(value, list):
        return [_without_names(v, known) for v in value]
    if isinstance(value, dict):
        return {k: _without_names(v, known) for k, v in value.items()}
    return value


# ---------- Ghi ----------


def _upsert(source_key: str, apply: Callable[[ProductSourceInfo, datetime], None]) -> None:
    def write(db: Session) -> None:
        row = (
            db.query(ProductSourceInfo)
            .filter(ProductSourceInfo.source_key == source_key)
            .with_for_update()
            .first()
        )
        now = datetime.now(timezone.utc)
        if row is None:
            row = ProductSourceInfo(source_key=source_key, captured_at=now)
            db.add(row)
        apply(row, now)
        row.captured_at = now

    try:
        run_db_write(SessionLocal, write)
    except IntegrityError:
        # Hai tiến trình cùng tạo dòng đầu tiên của một mã: lần này dòng đã có.
        run_db_write(SessionLocal, write)


def save_scraped_source_info(raw_payload: Any, product_data: Any) -> bool:
    """Gọi ngay khi cào xong, trước khi lưu nháp. Lấy phản hồi API ra khỏi raw_payload."""
    if not isinstance(raw_payload, dict) or not isinstance(product_data, dict):
        return False
    try:
        scraped = _slim_scraped(raw_payload, product_data)
        key = product_source_key(product_data.get("product_id"), product_data.get("link_default"))
        if not scraped or not key:
            return False
        platform, slim, done = scraped
        sizes = [s for s in (_text(x, 120) for x in _list(product_data.get("sizes"))) if s][:60]

        def apply(row: ProductSourceInfo, now: datetime) -> None:
            # Lần cào thiếu bảng thông số không đè bản đã đủ.
            if row.specs_done_at and not done:
                return
            row.platform = platform
            row.source_url = _text(raw_payload.get("page_url"), 500)
            row.raw = slim
            row.sizes = sizes
            if done:
                row.specs_done_at = now

        _upsert(key, apply)
        return True
    except Exception:
        logger.exception("Không lưu được thông tin trang nguồn của %s", product_data.get("product_id"))
        return False
    finally:
        raw_payload.pop(RAW_DETAIL_KEY, None)


def _blocks(items: Any) -> List[List[Any]]:
    out: List[List[Any]] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        text, bbox = _text(item.get("text"), 600), item.get("bbox") or []
        if not text or len(bbox) < 4:
            continue
        out.append([text, *[int(v) for v in bbox[:4]]])
        if len(out) >= MAX_BLOCKS_PER_IMAGE:
            break
    return out


def save_ocr_source_text(
    *,
    product_id: Optional[str],
    link_default: Optional[str],
    images: Dict[str, Any],
    complete: bool,
) -> bool:
    """images: {url ảnh gốc: [{text, bbox}, ...]}. complete: mọi ảnh của sản phẩm đã đọc xong."""
    if not images and not complete:
        return False
    try:
        key = product_source_key(product_id, link_default)
        if not key:
            return False
        fresh = {url: _blocks(items) for url, items in images.items() if url}

        def apply(row: ProductSourceInfo, now: datetime) -> None:
            merged = {item[0]: item[1] for item in _list(row.images)}
            merged.update(fresh)
            # Ảnh không có chữ thì không cần giữ.
            row.images = [[url, blocks] for url, blocks in merged.items() if blocks][:MAX_IMAGES]
            if complete:
                row.ocr_done_at = now

        _upsert(key, apply)
        return True
    except Exception:
        logger.exception("Không lưu được chữ ảnh của %s", product_id)
        return False


def save_batch_ocr_source_text(
    product: Any,
    urls: List[str],
    batches: Dict[str, Any],
    ocr_by_batch: Dict[int, List[Dict[str, Any]]],
    splitter: Any,
    is_shop_cdn_url: Callable[[str], bool],
) -> bool:
    """Lưu ngay sau bước đọc chữ ghép lô của bản địa hóa, trước khi vẽ lại ảnh."""
    try:
        images: Dict[str, Any] = {}
        for batch in batches.get("batches") or []:
            index = batch["batch_index"]
            if index not in ocr_by_batch:
                continue
            positions = splitter.load_merged_info(batch["positions_file"]).get("positions") or {}
            for info in positions.values():
                url = str(info.get("original_url") or "")
                # Ảnh trên CDN của shop là ảnh đã dịch, không phải chữ gốc.
                if url and not is_shop_cdn_url(url):
                    images[url] = splitter.map_ocr_to_original_coordinates(ocr_by_batch[index], info)
        column_mapping = batches.get("column_mapping") or {}

        def settled(url: str) -> bool:
            info = column_mapping.get(url) or {}
            return url in images or info.get("status") == "TOO_SMALL" or bool(info.get("gone"))

        complete = bool(images) and len(urls) < MAX_IMAGES and all(settled(url) for url in urls)
        return save_ocr_source_text(
            product_id=getattr(product, "product_id", None),
            link_default=getattr(product, "link_default", None),
            images=images,
            complete=complete,
        )
    except Exception:
        logger.exception("Không gom được chữ ảnh của %s", getattr(product, "product_id", None))
        return False


# ---------- Gửi NanoAI ----------

_MONEY_RE = re.compile(r"([¥￥]\s*)\d+(?:[.,]\d+)*|\d+(?:[.,]\d+)*(\s*(?:元|块钱))")
_CONTACT_RES = (
    re.compile(r"https?://\S+|www\.\S+|\b[\w.-]+\.(?:com|cn|net|org)\b", re.I),
    re.compile(r"(?:微信|wechat|weixin|v信|vx)\s*[:：]?\s*[A-Za-z0-9_-]{3,}", re.I),
    re.compile(r"qq\s*[:：]?\s*\d{5,}", re.I),
    re.compile(r"(?:\+?86[-\s]?)?\b1[3-9]\d{9}\b|(?:电话|手机|热线|tel|phone)\s*[:：]?\s*\+?\d[\d\s-]{6,}\d", re.I),
    re.compile(r"[\u4e00-\u9fff（）()]{2,24}(?:有限公司|服饰厂|制衣厂|皮具厂|鞋厂|商行|旗舰店|专卖店)"),
)


def public_text(raw: str) -> str:
    """Che số tiền tệ, bỏ liên hệ và tên xưởng. Giữ dấu ¥ để NanoAI vẫn nhận ra khối chữ báo giá mà bỏ qua."""
    s = _MONEY_RE.sub(lambda m: f"{m.group(1)}0" if m.group(1) else f"0{m.group(2)}", raw)
    for pattern in _CONTACT_RES:
        s = pattern.sub("", s)
    return s


def _public(value: Any) -> Any:
    if isinstance(value, str):
        return public_text(value)
    if isinstance(value, list):
        return [_public(v) for v in value]
    if isinstance(value, dict):
        return {k: _public(v) for k, v in value.items()}
    return value


def _json_bytes(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def build_source_info_payload(row: ProductSourceInfo) -> Optional[Dict[str, Any]]:
    """Trường `source_info` của cổng đồng bộ. Dài quá thì cắt bớt ảnh và gỡ dấu «đủ chữ ảnh»."""
    raw = _public(row.raw) if isinstance(row.raw, dict) else None
    if raw and raw.get("page_url"):
        raw["page_url"] = row.raw.get("page_url")
    payload: Dict[str, Any] = {
        "v": 1,
        "platform": row.platform if raw else None,
        "source_url": row.source_url or "",
        "captured_at": _aware(row.captured_at).isoformat(),
        "raw": raw,
        "sizes": _public(_list(row.sizes)),
        "images": [],
        "specs_done": bool(raw and row.specs_done_at),
        "ocr_done": bool(row.ocr_done_at),
    }
    used = _json_bytes(payload)
    for url, blocks in _list(row.images):
        entry = [url, [[public_text(str(b[0])), *b[1:]] for b in blocks]]
        size = _json_bytes(entry) + 1
        if used + size > MAX_FEED_BYTES:
            payload["ocr_done"] = False
            continue
        used += size
        payload["images"].append(entry)
    if not raw and not payload["images"] and not payload["ocr_done"]:
        return None
    return payload


def source_info_by_product_id(db: Session, products: Iterable[Any]) -> Dict[str, Dict[str, Any]]:
    """{product_id: source_info} cho một trang đồng bộ, hỏi DB một lần."""
    keys: Dict[str, str] = {}
    for product in products:
        key = product_source_key(product.product_id, getattr(product, "link_default", None))
        if key:
            keys[product.product_id] = key
    if not keys:
        return {}
    try:
        rows = (
            db.query(ProductSourceInfo)
            .filter(ProductSourceInfo.source_key.in_(sorted(set(keys.values()))))
            .all()
        )
        payloads: Dict[str, Dict[str, Any]] = {}
        budget = MAX_FEED_PAGE_BYTES
        for row in rows:
            payload = build_source_info_payload(row)
            budget -= _json_bytes(payload) if payload else 0
            # Trang quá nặng thì bỏ bớt phần này, không để cả trang đồng bộ kho bị từ chối.
            if payload and budget > 0:
                payloads[row.source_key] = payload
    except Exception:
        # Thiếu bảng hay lỗi đọc không được chặn đồng bộ kho.
        logger.exception("Không đọc được thông tin trang nguồn khi đồng bộ")
        db.rollback()
        return {}
    return {pid: payloads[key] for pid, key in keys.items() if payloads.get(key)}
