"""
Feed TSV cho Meta Commerce Manager (Facebook/Instagram) và TikTok Catalog (Ads / Shop).
Định dạng gần Google Product Specification; Meta/TikTok chấp nhận TSV/CSV qua URL.

- Meta: https://www.facebook.com/business/help/120325381656392
- TikTok: https://ads.tiktok.com/help/article/catalog-product-parameters

Cột `sale_price` / `sale_price_effective_date` luôn có (để trống khi chưa sale); giá trị cùng logic
`merchant_feed_tsv` (`CATALOG_SALE_*` hoặc nguồn ghép sau).

Các trường khác (gender, age_group, item group, custom labels, video): đồng bộ `merchant_feed_tsv` + `product_info` (AK).
Meta dùng `video_url` (link video).

- Danh mục Meta (`fb_product_category`) và fallback Google (`CATALOG_FEED_DEFAULT_GOOGLE_PRODUCT_CATEGORY`).
"""
from __future__ import annotations

import json
import math
import re
from typing import Any, Dict, Iterable, Iterator, Optional

from sqlalchemy.orm import Session

from app.models.product import Product
from app.services.catalog_internal_labels import meta_internal_labels_for_product
from app.services.consult_image_text import build_image_consult_context
from app.services.merchant_feed_tsv import (
    _apply_sale_status_custom_label,
    _custom_label_0_value,
    _custom_labels_1_to_4,
    _is_blankish,
    _item_group_id_value,
    _normalized_age_group,
    _normalized_gender,
    _pick_additional_images,
    _pick_main_image,
    _price_gmc,
    _product_canonical_link,
    _product_info_dict,
    _product_type_breadcrumb,
    _sale_price_and_effective,
    _sizes_string,
    _strip_html,
    _tsv_cell,
    _video_feed_url,
    _weight_value,
    resolved_google_product_category,
)

_META_TITLE_MAX_LEN = 200
_META_DESCRIPTION_MAX_LEN = 9500
_META_ATTRIBUTE_MAX_LEN = 200
_META_BASE_DESC_MAX_LEN = 3500
_META_OCR_MAX_LEN = 2400
_URL_IN_DESC_RE = re.compile(r"(?:https?://\S+|www\.\S+)", re.IGNORECASE)
_BLANK_EXTRA = frozenset({"n/a", "na", "undefined", "-", "—", "--"})


def _is_meta_blank(value: object) -> bool:
    if _is_blankish(value):
        return True
    if isinstance(value, str) and value.strip().lower() in _BLANK_EXTRA:
        return True
    return False


def _clip_cell(text: Optional[str], max_len: int) -> str:
    clean = _tsv_cell(text)
    if not clean or len(clean) <= max_len:
        return clean
    if max_len <= 1:
        return clean[:max_len]
    cut = clean[: max_len - 1]
    if " " in cut:
        head = cut.rsplit(" ", 1)[0].strip()
        if len(head) >= max_len // 2:
            cut = head
    return cut.rstrip(" ,;:-|/") + "…"


def _scrub_urls(text: str) -> str:
    if not text:
        return ""
    return _tsv_cell(_URL_IN_DESC_RE.sub(" ", text))


def _unique_texts(values: Iterable[object]) -> list[str]:
    cleaned: list[str] = []
    for raw in values:
        if _is_meta_blank(raw):
            continue
        item = _scrub_urls(str(raw))
        if not item:
            continue
        low = item.casefold()
        if any(low == existing.casefold() or low in existing.casefold() for existing in cleaned):
            continue
        cleaned = [existing for existing in cleaned if existing.casefold() not in low]
        cleaned.append(item)
    return cleaned


def _nested_dict(data: dict, key: str) -> dict:
    val = data.get(key)
    return val if isinstance(val, dict) else {}


def _short_sku_for_meta(product: Product) -> str:
    code = getattr(product, "code", None)
    if not _is_meta_blank(code):
        return _tsv_cell(str(code)).upper()
    pi = _product_info_dict(product)
    pi_info = _nested_dict(pi, "product_info")
    sku = pi_info.get("sku")
    if not _is_meta_blank(sku):
        return _tsv_cell(str(sku)).upper()
    pid = _tsv_cell(getattr(product, "product_id", None) or "")
    low = pid.lower()
    marker = "a188"
    if marker in low:
        tail = pid[low.rfind(marker) + len(marker) :].strip(" -_/")
        if tail:
            return tail.upper()
    return ""


def _meta_material_full(product: Product) -> str:
    pi = _product_info_dict(product)
    pi_info = _nested_dict(pi, "product_info")
    pi_specs = _nested_dict(pi, "specifications")
    parts = _unique_texts(
        [
            getattr(product, "material", None),
            pi_info.get("material_vi"),
            pi_specs.get("upper_material"),
        ]
    )
    return "; ".join(parts)


def _meta_color_names(product: Product) -> list[str]:
    candidates: list[str] = []

    raw_colors = getattr(product, "colors", None)
    if isinstance(raw_colors, str) and raw_colors.strip():
        try:
            raw_colors = json.loads(raw_colors)
        except json.JSONDecodeError:
            raw_colors = [x.strip() for x in re.split(r"[,;]+", raw_colors) if x.strip()]
    if isinstance(raw_colors, list):
        for item in raw_colors[:60]:
            if isinstance(item, dict):
                val = item.get("name") or item.get("label") or item.get("color") or item.get("sku") or ""
                if not _is_meta_blank(val):
                    candidates.append(str(val))
            elif not _is_meta_blank(item):
                candidates.append(str(item))

    raw_color_str = getattr(product, "color", None)
    if not _is_meta_blank(raw_color_str):
        for piece in re.split(r"[,;]+", str(raw_color_str)):
            if not _is_meta_blank(piece):
                candidates.append(piece.strip())

    pi = _product_info_dict(product)
    variants = _nested_dict(pi, "variants")
    var_colors = variants.get("colors")
    if isinstance(var_colors, list):
        for item in var_colors[:60]:
            if not _is_meta_blank(item):
                candidates.append(str(item))
    elif not _is_meta_blank(var_colors):
        for piece in re.split(r"[,;]+", str(var_colors)):
            if not _is_meta_blank(piece):
                candidates.append(piece.strip())

    out: list[str] = []
    seen: set[str] = set()
    for c in candidates:
        clean = _scrub_urls(c)
        if not clean:
            continue
        key = clean.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(clean)
    return out


def _meta_sizes_full(product: Product) -> str:
    sizes_str = _tsv_cell(_sizes_string(product))
    if sizes_str:
        return sizes_str
    pi = _product_info_dict(product)
    variants = _nested_dict(pi, "variants")
    raw = variants.get("sizes")
    if isinstance(raw, list):
        bits = [_tsv_cell(str(x)) for x in raw[:40] if not _is_meta_blank(x)]
        return ", ".join(b for b in bits if b)
    if not _is_meta_blank(raw):
        return _tsv_cell(str(raw))
    return ""


def _format_vnd_amount(amount: float) -> str:
    return f"{int(round(amount)):,}đ".replace(",", ".")


def _meta_variant_price_range(product: Product, currency: str) -> str:
    pi = _product_info_dict(product)
    variants = _nested_dict(pi, "variants")
    pairs = variants.get("price_pairs")
    if not isinstance(pairs, list) or not pairs:
        return ""
    prices: list[float] = []
    for item in pairs[:100]:
        if not isinstance(item, dict):
            continue
        raw_p = item.get("price")
        if raw_p is None:
            continue
        try:
            p = float(raw_p)
        except (TypeError, ValueError):
            continue
        if math.isfinite(p) and p > 0:
            prices.append(p)
    if not prices:
        return ""
    lo, hi = min(prices), max(prices)
    if abs(hi - lo) < 1.0:
        return ""
    cur = (currency or "VND").upper().strip()
    if cur == "VND":
        return f"{_format_vnd_amount(lo)} – {_format_vnd_amount(hi)}"
    return f"{lo:.2f} – {hi:.2f} {cur}"


def _meta_features_text(product: Product) -> str:
    raw = getattr(product, "features", None)
    if _is_meta_blank(raw):
        return ""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return _scrub_urls(raw)
    if isinstance(raw, list):
        parts = _unique_texts(raw[:30])
        return "; ".join(parts)
    return _scrub_urls(str(raw))


def _meta_consult_image_summary(product: Product, max_chars: int = _META_OCR_MAX_LEN) -> str:
    ctx = build_image_consult_context(getattr(product, "consult_image_text", None))
    if not ctx:
        return ""
    lines = ctx.get("lines")
    if not isinstance(lines, list) or not lines:
        return ""
    kept: list[str] = []
    seen: set[str] = set()
    total = 0
    for row in lines:
        if not isinstance(row, dict):
            continue
        text = _scrub_urls(str(row.get("vi") or row.get("src") or ""))
        if not text:
            continue
        key = text.casefold()
        if key in seen:
            continue
        seen.add(key)
        extra_len = len(text) + (2 if kept else 0)
        if total + extra_len > max_chars:
            break
        kept.append(text)
        total += extra_len
    return "; ".join(kept)


def _meta_rich_description(
    product: Product,
    *,
    full_title: str,
    title_was_clipped: bool,
    material_full: str,
    colors: list[str],
    sizes_full: str,
    currency: str,
) -> str:
    pi = _product_info_dict(product)
    pi_info = _nested_dict(pi, "product_info")
    pi_specs = _nested_dict(pi, "specifications")

    sections: list[str] = []
    base_desc = _scrub_urls(_strip_html(getattr(product, "description", None), max_len=_META_BASE_DESC_MAX_LEN))
    full_title_clean = _scrub_urls(full_title)
    if full_title_clean and title_was_clipped and full_title_clean.casefold() not in base_desc.casefold():
        sections.append(f"Tên đầy đủ: {full_title_clean}")
    if base_desc:
        sections.append(base_desc)

    short_sku = _short_sku_for_meta(product)
    if short_sku and short_sku.casefold() not in base_desc.casefold():
        sections.append(f"Mã sản phẩm: {short_sku}")

    if material_full:
        sections.append(f"Chất liệu: {material_full}")

    thong_so = _scrub_urls(str(pi_specs.get("thong_so_kich_thuoc_vi") or ""))
    if thong_so and not _is_meta_blank(thong_so):
        sections.append(f"Thông số & kích thước: {thong_so}")

    heel_height = _scrub_urls(str(pi_specs.get("heel_height") or ""))
    if heel_height and not _is_meta_blank(heel_height):
        sections.append(f"Chiều cao gót: {heel_height}")

    weight_parts = _unique_texts([pi_specs.get("weight_note_vi"), _weight_value(product)])
    if weight_parts:
        sections.append(f"Trọng lượng / độ dày: {'; '.join(weight_parts)}")

    if colors:
        sections.append(f"Màu sắc: {', '.join(colors)}")

    if sizes_full:
        sections.append(f"Size: {sizes_full}")

    price_range = _meta_variant_price_range(product, currency)
    if price_range:
        sections.append(f"Giá theo phân loại: {price_range}")

    style_parts = _unique_texts([getattr(product, "style", None), pi_specs.get("style")])
    if style_parts:
        sections.append(f"Phong cách: {'; '.join(style_parts)}")

    occasion_parts = _unique_texts([getattr(product, "occasion", None), pi_specs.get("occasion")])
    if occasion_parts:
        sections.append(f"Dịp sử dụng: {'; '.join(occasion_parts)}")

    audience = _scrub_urls(str(pi_info.get("target_audience_suggestion_vi") or ""))
    if audience and not _is_meta_blank(audience):
        sections.append(f"Đối tượng phù hợp: {audience}")

    features = _meta_features_text(product)
    if features:
        sections.append(f"Đặc điểm nổi bật: {features}")

    origin_parts = _unique_texts([getattr(product, "origin", None), pi_info.get("origin")])
    if origin_parts:
        sections.append(f"Xuất xứ: {'; '.join(origin_parts)}")

    breadcrumb = _tsv_cell(_product_type_breadcrumb(product))
    if breadcrumb:
        sections.append(f"Danh mục: {breadcrumb}")

    if getattr(product, "is_warehouse_clearance", False):
        sections.append("Tình trạng kho: Hàng thanh lý kho có sẵn tại Việt Nam")

    ocr_summary = _meta_consult_image_summary(product)
    if ocr_summary:
        sections.append(f"Thông tin chi tiết từ ảnh sản phẩm: {ocr_summary}")

    combined = " | ".join(s for s in sections if s)
    if not combined:
        combined = full_title_clean or short_sku or "Sản phẩm 188.com.vn"
    return _clip_cell(combined, _META_DESCRIPTION_MAX_LEN)


def _availability_human(product: Product) -> str:
    """Meta và TikTok: 'in stock' / 'out of stock'."""
    av = getattr(product, "available", None)
    try:
        n = int(av) if av is not None else 0
    except (TypeError, ValueError):
        n = 0
    return "in stock" if n > 0 else "out of stock"


# --- Meta / TikTok: sale_price & sale_price_effective_date luôn có trong header (ô trống khi chưa KM) ---
META_TSV_COLUMNS = (
    "id",
    "title",
    "description",
    "availability",
    "condition",
    "price",
    "link",
    "image_link",
    "brand",
    "additional_image_link",
    "google_product_category",
    "fb_product_category",
    "product_type",
    "color",
    "size",
    "sale_price",
    "sale_price_effective_date",
    "item_group_id",
    "gender",
    "age_group",
    "custom_label_0",
    "custom_label_1",
    "custom_label_2",
    "custom_label_3",
    "custom_label_4",
    "internal_label",
    "video_url",
    "shipping_weight",
    "material",
)

TIKTOK_TSV_COLUMNS = (
    "sku_id",
    "title",
    "description",
    "availability",
    "condition",
    "price",
    "link",
    "image_link",
    "brand",
    "google_product_category",
    "additional_image_link",
    "product_type",
    "color",
    "size",
    "sale_price",
    "sale_price_effective_date",
    "item_group_id",
    "gender",
    "age_group",
    "shipping_weight",
    "video_link",
)


def meta_row_values(
    product: Product,
    shop_base_url: str,
    image_site_base: str,
    currency: str,
    *,
    fb_product_category: str,
    google_product_category_default: str,
    sale_state=None,
    db: Optional[Session] = None,
    ladipage_links: Optional[Dict[int, str]] = None,
) -> list[str]:
    from app.services import sale_calendar as sale_calendar_svc

    if sale_state is None and db is not None:
        sale_state = sale_calendar_svc.resolve_sale_calendar_state(db)
    raw_title = getattr(product, "name", "") or ""
    full_title = (
        sale_calendar_svc.feed_title_with_sale_prefix(raw_title, sale_state)
        if sale_state
        else raw_title
    )
    title = _clip_cell(full_title, _META_TITLE_MAX_LEN)
    brand = _tsv_cell(getattr(product, "brand_name", "") or "") or "188"
    link = _product_canonical_link(product, shop_base_url, ladipage_links=ladipage_links)
    price = _price_gmc(getattr(product, "price", None), currency)
    gcat = resolved_google_product_category(product, google_product_category_default)
    fb = _tsv_cell(fb_product_category) or gcat
    sale_price, sale_eff = _sale_price_and_effective(product, currency, sale_state=sale_state, db=db)
    c0 = _custom_label_0_value(product)
    c1, c2, c3, c4 = _apply_sale_status_custom_label(
        _custom_labels_1_to_4(product),
        sale_state,
    )
    material_full = _meta_material_full(product)
    colors = _meta_color_names(product)
    sizes_full = _meta_sizes_full(product)
    description = _meta_rich_description(
        product,
        full_title=raw_title,
        title_was_clipped=len(_tsv_cell(full_title)) > _META_TITLE_MAX_LEN,
        material_full=material_full,
        colors=colors,
        sizes_full=sizes_full,
        currency=currency,
    )

    return [
        _tsv_cell(getattr(product, "product_id", "") or ""),
        title,
        description,
        _availability_human(product),
        "new",
        price,
        link,
        _pick_main_image(product, image_site_base),
        brand,
        _pick_additional_images(product, image_site_base),
        gcat,
        fb,
        _tsv_cell(_product_type_breadcrumb(product)),
        _clip_cell(", ".join(colors), _META_ATTRIBUTE_MAX_LEN),
        _clip_cell(sizes_full, _META_ATTRIBUTE_MAX_LEN),
        sale_price,
        sale_eff,
        _item_group_id_value(product),
        _normalized_gender(product),
        _normalized_age_group(product),
        c0,
        c1,
        c2,
        c3,
        c4,
        meta_internal_labels_for_product(product),
        _video_feed_url(product),
        _weight_value(product),
        _clip_cell(material_full, _META_ATTRIBUTE_MAX_LEN),
    ]


def tiktok_row_values(
    product: Product,
    shop_base_url: str,
    image_site_base: str,
    currency: str,
    *,
    google_product_category_default: str,
    sale_state=None,
    db: Optional[Session] = None,
    ladipage_links: Optional[Dict[int, str]] = None,
) -> list[str]:
    from app.services import sale_calendar as sale_calendar_svc

    if sale_state is None and db is not None:
        sale_state = sale_calendar_svc.resolve_sale_calendar_state(db)
    raw_title = getattr(product, "name", "") or ""
    title = _tsv_cell(
        sale_calendar_svc.feed_title_with_sale_prefix(raw_title, sale_state) if sale_state else raw_title
    )
    brand = _tsv_cell(getattr(product, "brand_name", "") or "") or "188"
    link = _product_canonical_link(product, shop_base_url, ladipage_links=ladipage_links)
    price = _price_gmc(getattr(product, "price", None), currency)
    gcat = resolved_google_product_category(product, google_product_category_default)
    sale_price, sale_eff = _sale_price_and_effective(product, currency, sale_state=sale_state, db=db)

    return [
        _tsv_cell(getattr(product, "product_id", "") or ""),
        title,
        _strip_html(getattr(product, "description", None)),
        _availability_human(product),
        "new",
        price,
        link,
        _pick_main_image(product, image_site_base),
        brand,
        gcat,
        _pick_additional_images(product, image_site_base),
        _tsv_cell(_product_type_breadcrumb(product)),
        _tsv_cell(getattr(product, "color", None)),
        _sizes_string(product),
        sale_price,
        sale_eff,
        _item_group_id_value(product),
        _normalized_gender(product),
        _normalized_age_group(product),
        _weight_value(product),
        _video_feed_url(product),
    ]


def iter_meta_catalog_lines(
    db: Session,
    shop_base_url: str,
    *,
    currency: str,
    image_site_base: str | None,
    fb_product_category: str,
    google_product_category_default: str,
    only_active: bool = True,
    yield_per: int = 1000,
) -> Iterator[str]:
    from app.services import sale_calendar as sale_calendar_svc

    img_base = (image_site_base or shop_base_url).rstrip("/")
    sale_state = sale_calendar_svc.resolve_sale_calendar_state(db)
    from app.services.ladipage_catalog_feed import build_published_ladipage_product_links

    ladipage_links = build_published_ladipage_product_links(db, shop_base_url)
    yield "\t".join(META_TSV_COLUMNS)
    from app.services.warehouse_clearance import apply_catalog_visibility_filter

    q = db.query(Product).order_by(Product.id)
    if only_active:
        q = q.filter(Product.is_active.is_(True))
    q = apply_catalog_visibility_filter(q, include_warehouse_in_catalog=True)
    from app.services.consult_image_text import distribution_ready_clause

    q = q.filter(distribution_ready_clause())
    for p in q.yield_per(max(50, yield_per)):
        vals = meta_row_values(
            p,
            shop_base_url,
            img_base,
            currency,
            fb_product_category=fb_product_category,
            google_product_category_default=google_product_category_default,
            sale_state=sale_state,
            db=db,
            ladipage_links=ladipage_links,
        )
        yield "\t".join(vals)


def iter_tiktok_catalog_lines(
    db: Session,
    shop_base_url: str,
    *,
    currency: str,
    image_site_base: str | None,
    google_product_category_default: str,
    only_active: bool = True,
    yield_per: int = 1000,
) -> Iterator[str]:
    from app.services import sale_calendar as sale_calendar_svc

    img_base = (image_site_base or shop_base_url).rstrip("/")
    sale_state = sale_calendar_svc.resolve_sale_calendar_state(db)
    from app.services.ladipage_catalog_feed import build_published_ladipage_product_links

    ladipage_links = build_published_ladipage_product_links(db, shop_base_url)
    yield "\t".join(TIKTOK_TSV_COLUMNS)
    from app.services.warehouse_clearance import apply_catalog_visibility_filter

    q = db.query(Product).order_by(Product.id)
    if only_active:
        q = q.filter(Product.is_active.is_(True))
    q = apply_catalog_visibility_filter(q, include_warehouse_in_catalog=True)
    from app.services.consult_image_text import distribution_ready_clause

    q = q.filter(distribution_ready_clause())
    for p in q.yield_per(max(50, yield_per)):
        vals = tiktok_row_values(
            p,
            shop_base_url,
            img_base,
            currency,
            google_product_category_default=google_product_category_default,
            sale_state=sale_state,
            db=db,
            ladipage_links=ladipage_links,
        )
        yield "\t".join(vals)
