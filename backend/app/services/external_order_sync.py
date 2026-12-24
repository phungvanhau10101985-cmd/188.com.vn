"""
Đồng bộ đơn đã cọc từ cổng xuất bên ngoài (shop SaaS trên nanoai.vn) vào 188.

Hợp đồng: contracts/deposited-orders-export-v1.md
- Admin dán link cổng (có token bí mật) → lưu ở bảng external_order_sources.
- Mỗi lần chạy: GET link?updated_since=<cursor>&page=N&limit=100, lặp hết các trang,
  upsert từng đơn theo (source_id, id đơn bên nguồn) — gọi lại không tạo đơn trùng.
- Chỉ lưu cursor mới (server_time của trang 1) khi mọi trang đã xử lý xong.
- Không ghi đè việc 188 đã làm: dòng hàng chỉ thay khi chưa có mã đơn TQ / mã VC / đã nhận.
"""
from __future__ import annotations

import ipaddress
import json
import logging
import os
import socket
import threading
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.external_order_source import ExternalOrderSource
from app.models.order import Order, OrderItem, OrderStatus, PaymentStatus
from app.services import external_order as external_order_svc

logger = logging.getLogger(__name__)

PAGE_LIMIT = 100
MAX_PAGES = 200
HTTP_TIMEOUT_SECONDS = 25.0
CONTRACT_NAME = "deposited-orders-export"
# Đơn bên nguồn đã giao/đang giao: shop tự gửi rồi — không kéo về luồng đặt TQ của 188.
_REMOTE_DONE_STATUSES = {"shipping", "delivered", "completed", "returned"}
# Đơn đã có trên 188 nhưng shop báo đã tự gửi (188 chưa gửi) → gắn tag cảnh báo, không mua/gửi trùng.
SHOP_SELF_SHIPPED_TAG = "Shop đã tự gửi"
_LOCAL_SHIPPED_STATUSES = {"shipping", "delivered", "completed", "returned"}

FetchFn = Callable[[str], Dict[str, Any]]


class OrderSourceError(ValueError):
    pass


# ---------- URL ----------


def _is_production() -> bool:
    # EXTERNAL_ORDER_SYNC_ALLOW_LOCAL=1: cho phép link http://localhost khi thử 2 app trên cùng máy.
    if (os.getenv("EXTERNAL_ORDER_SYNC_ALLOW_LOCAL") or "").strip().lower() in ("1", "true", "yes"):
        return False
    return (os.getenv("ENVIRONMENT", "development") or "").strip().lower() == "production"


def _host_is_private(host: str) -> bool:
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return True
    return False


def validate_source_url(raw: str) -> str:
    url = (raw or "").strip()
    if not url:
        raise OrderSourceError("Chưa nhập link cổng xuất đơn")
    if len(url) > 2000:
        raise OrderSourceError("Link quá dài")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise OrderSourceError("Link phải bắt đầu bằng https://")
    if parts.username or parts.password:
        raise OrderSourceError("Link không được chứa tài khoản/mật khẩu")
    host = parts.hostname.lower()
    local = host in ("localhost", "127.0.0.1", "::1") or host.endswith(".localhost")
    if _is_production():
        if parts.scheme != "https":
            raise OrderSourceError("Link phải dùng https://")
        if local or _host_is_private(host):
            raise OrderSourceError("Link phải là địa chỉ công khai trên internet")
    elif parts.scheme != "https" and not local:
        raise OrderSourceError("Link phải dùng https:// (http chỉ cho máy local)")
    return url


def mask_url(url: str) -> str:
    """Ẩn token: giữ 4 ký tự đầu + 4 ký tự cuối của đoạn path dài nhất."""
    parts = urlsplit(url or "")
    segs = parts.path.split("/")
    if segs:
        i = max(range(len(segs)), key=lambda k: len(segs[k]))
        s = segs[i]
        if len(s) >= 16:
            segs[i] = f"{s[:4]}…{s[-4:]}"
    query = "&".join(
        f"{k}=…" if len(v) >= 16 else f"{k}={v}" for k, v in parse_qsl(parts.query, keep_blank_values=True)
    )
    return urlunsplit((parts.scheme, parts.netloc, "/".join(segs), query, ""))


def build_page_url(url: str, *, updated_since: Optional[str], page: int, limit: int = PAGE_LIMIT) -> str:
    parts = urlsplit(url)
    q = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k not in ("updated_since", "page", "limit")]
    if updated_since:
        q.append(("updated_since", updated_since))
    q.append(("page", str(page)))
    q.append(("limit", str(limit)))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), ""))


def http_fetch_json(url: str) -> Dict[str, Any]:
    try:
        with httpx.Client(timeout=HTTP_TIMEOUT_SECONDS, follow_redirects=False) as client:
            r = client.get(url, headers={"Accept": "application/json", "User-Agent": "188-order-sync/1"})
    except httpx.HTTPError as exc:
        raise OrderSourceError(f"Không kết nối được cổng: {exc.__class__.__name__}") from exc
    try:
        body = r.json()
    except ValueError:
        body = None
    if r.status_code != 200:
        msg = body.get("error") if isinstance(body, dict) else None
        if r.status_code == 404:
            raise OrderSourceError(msg or "Link không đúng hoặc shop đã tạo link mới (404)")
        if r.status_code == 403:
            raise OrderSourceError(msg or "Shop đang tắt cổng xuất đơn (403)")
        raise OrderSourceError(msg or f"Cổng trả lỗi HTTP {r.status_code}")
    if not isinstance(body, dict):
        raise OrderSourceError("Cổng không trả JSON")
    return body


def _check_page(body: Dict[str, Any]) -> Dict[str, Any]:
    if body.get("success") is not True:
        raise OrderSourceError(str(body.get("error") or "Cổng báo lỗi"))
    if body.get("contract") not in (None, CONTRACT_NAME):
        raise OrderSourceError("Link không phải cổng xuất đơn đã cọc")
    if not isinstance(body.get("data"), list):
        raise OrderSourceError("Dữ liệu cổng thiếu danh sách đơn")
    return body


# ---------- Parse ----------


def _money(v: Any) -> Decimal:
    if v is None or v == "":
        return Decimal("0")
    try:
        d = Decimal(str(v))
    except (InvalidOperation, ValueError):
        return Decimal("0")
    return d if d.is_finite() else Decimal("0")


def _parse_dt(v: Any) -> Optional[datetime]:
    if not v or not isinstance(v, str):
        return None
    try:
        dt = datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _aware_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _s(v: Any, n: int) -> str:
    return ("" if v is None else str(v)).strip()[:n]


def _remote_items(row: Dict[str, Any]) -> List[Dict[str, Any]]:
    out = []
    for it in row.get("items") or []:
        if not isinstance(it, dict):
            continue
        qty = int(_money(it.get("quantity")) or 1)
        unit = _money(it.get("unit_price"))
        if unit <= 0 and qty > 0:
            unit = _money(it.get("total_price")) / qty
        out.append(
            {
                "sku": _s(it.get("sku"), 100),
                "product_name": _s(it.get("name"), 500),
                "image": _s(it.get("image"), 500),
                "color": _s(it.get("color"), 100),
                "size": _s(it.get("size"), 100),
                "quantity": max(1, qty),
                "unit_price": unit,
                "source_url": _s(it.get("source_url"), 1000),
                "shop_name_chinese": _s(it.get("shop_name_chinese"), 255),
                "short_ems_name": _s(it.get("short_name") or it.get("category_l3"), 200),
                "weight_grams": it.get("weight_grams") if it.get("weight_grams") is not None else _s(it.get("weight"), 60),
            }
        )
    return out


def _items_signature(items: List[Dict[str, Any]]) -> List[tuple]:
    return sorted(
        (
            (i.get("product_name") or "").strip().lower(),
            (i.get("color") or "").strip().lower(),
            (i.get("size") or "").strip().lower(),
            int(i.get("quantity") or 1),
            int(_money(i.get("unit_price"))),
        )
        for i in items
    )


def _local_signature(order: Order) -> List[tuple]:
    return sorted(
        (
            (it.product_name or "").strip().lower(),
            (it.selected_color or "").strip().lower(),
            (it.selected_size or "").strip().lower(),
            int(it.quantity or 1),
            int(_money(it.unit_price)),
        )
        for it in order.items or []
    )


def _purchase_started(order: Order) -> bool:
    for it in order.items or []:
        if (it.tq_order_no or "").strip() or (it.tq_tracking_no or "").strip() or it.received_at:
            return True
        if (it.purchase_status or "").strip():
            return True
    return False


def _shipped(order: Order) -> bool:
    return bool(order.shipped_at or (order.tracking_number or "").strip())


def _backfill_item_metadata(order: Order, remote_items: List[Dict[str, Any]]) -> bool:
    """Bổ sung các trường metadata còn trống (Shop TQ, link gốc, ảnh, tên ngắn EMS, KL)
    từ dữ liệu shop nguồn sang OrderItem đã đồng bộ trước đó mà không đụng mã đặt TQ / mã VC."""
    local_items = list(order.items or [])
    if not local_items or not remote_items:
        return False

    def _norm(v: Any) -> str:
        return ("" if v is None else str(v)).strip().lower()

    def _sku_norm(v: Any) -> str:
        return _norm(external_order_svc.sku_base(str(v or "")))

    available = set(range(len(remote_items)))
    matched: List[tuple[OrderItem, Dict[str, Any]]] = []
    unmatched_local: List[tuple[int, OrderItem]] = []

    # 1) Khớp chính xác theo (tên, màu, size)
    for idx, it in enumerate(local_items):
        lkey = (_norm(it.product_name), _norm(it.selected_color or it.selected_color_name), _norm(it.selected_size))
        found = None
        for r_idx in sorted(available):
            r = remote_items[r_idx]
            rkey = (_norm(r.get("product_name")), _norm(r.get("color")), _norm(r.get("size")))
            if lkey == rkey:
                found = r_idx
                break
        if found is not None:
            available.remove(found)
            matched.append((it, remote_items[found]))
        else:
            unmatched_local.append((idx, it))

    # 2) Khớp theo SKU (+ màu/size nếu có)
    still_unmatched: List[tuple[int, OrderItem]] = []
    for idx, it in unmatched_local:
        l_sku = _sku_norm(it.product_sku_snapshot or (it.product.code if it.product else ""))
        l_color = _norm(it.selected_color or it.selected_color_name)
        l_size = _norm(it.selected_size)
        found = None
        if l_sku:
            for r_idx in sorted(available):
                r = remote_items[r_idx]
                if _sku_norm(r.get("sku")) == l_sku and _norm(r.get("color")) == l_color and _norm(r.get("size")) == l_size:
                    found = r_idx
                    break
            if found is None:
                for r_idx in sorted(available):
                    r = remote_items[r_idx]
                    if _sku_norm(r.get("sku")) == l_sku:
                        found = r_idx
                        break
        if found is not None:
            available.remove(found)
            matched.append((it, remote_items[found]))
        else:
            still_unmatched.append((idx, it))

    # 3) Khớp theo vị trí khi số dòng trùng nhau (vd 1-1)
    if len(local_items) == len(remote_items):
        for idx, it in still_unmatched:
            if idx in available:
                available.remove(idx)
                matched.append((it, remote_items[idx]))

    updated = False
    for it, raw in matched:
        shop_cn = (raw.get("shop_name_chinese") or "").strip()[:255]
        if shop_cn and not (it.shop_name_chinese_snapshot or "").strip():
            it.shop_name_chinese_snapshot = shop_cn
            updated = True

        url = (raw.get("source_url") or "").strip()[:1000]
        if url and not (it.source_url or "").strip():
            it.source_url = url
            if not (it.source_platform or "").strip():
                it.source_platform = external_order_svc.detect_source_platform(url)
            updated = True

        img = (raw.get("image") or "").strip()[:500]
        if img and not (it.product_image or "").strip():
            it.product_image = img
            updated = True

        short_ems = (raw.get("short_ems_name") or "").strip()[:200]
        if short_ems and not (it.short_ems_name_snapshot or "").strip():
            it.short_ems_name_snapshot = short_ems
            updated = True

        weight = external_order_svc._parse_weight_grams(raw.get("weight_grams"))
        if weight and not it.weight_grams_snapshot:
            it.weight_grams_snapshot = weight
            updated = True

        sku_snap = external_order_svc.sku_base(raw.get("sku") or "")
        if sku_snap and not (it.product_sku_snapshot or "").strip() and it.product_id is None:
            it.product_sku_snapshot = sku_snap[:100]
            updated = True

    return updated


def _status_val(order: Order) -> str:
    return str(getattr(order.status, "value", order.status) or "")


def _shipped_on_188(db: Session, order: Order) -> bool:
    """188 đã gửi đơn này chưa (trạng thái, mã vận đơn, ngày gửi hoặc bản ghi Vận chuyển EMS)."""
    if _shipped(order) or _status_val(order).lower() in _LOCAL_SHIPPED_STATUSES:
        return True
    from app.services import partner_fulfillment_export as out_svc

    ems = out_svc._load_ems_records_for_orders(db, [order]).get(order.id)
    return out_svc._is_shipped_order(order, ems)


def _flag_shop_self_shipped(order: Order, source: ExternalOrderSource, code: str, remote_status: str) -> bool:
    """Gắn tag «Shop đã tự gửi» + ghi chú một lần. Trả True nếu vừa gắn."""
    from app.services.purchase_flow import MAX_TAGS, tags_from_db, tags_to_db

    cur = tags_from_db(order.admin_tags)
    key = SHOP_SELF_SHIPPED_TAG.lower()
    if any(t.strip().lower() == key for t in cur):
        return False
    if len(cur) < MAX_TAGS:
        order.admin_tags = tags_to_db([*cur, SHOP_SELF_SHIPPED_TAG])
    shop = source.shop_name or source.name or "Shop ngoài"
    label = {"delivered": "giao xong", "completed": "giao xong", "returned": "bị hoàn"}.get(remote_status, "tự gửi")
    line = (
        f"[{shop}] Shop báo đơn {code} đã {label} (trạng thái bên shop: {remote_status}) lúc "
        f"{datetime.now().strftime('%d/%m/%Y %H:%M')} — kiểm tra lại trước khi đặt TQ / gửi EMS."
    )
    order.admin_notes = f"{order.admin_notes}\n{line}" if (order.admin_notes or "").strip() else line
    return True


# ---------- Upsert ----------


def upsert_remote_order(db: Session, source: ExternalOrderSource, row: Dict[str, Any]) -> str:
    """Trả: created | updated | unchanged | cancelled | skipped."""
    ext_id = _s(row.get("id"), 64)
    if not ext_id:
        raise OrderSourceError("Đơn thiếu id")
    code = _s(row.get("order_code"), 60) or ext_id
    remote_status = _s(row.get("status"), 30).lower()
    cust = row.get("customer") if isinstance(row.get("customer"), dict) else {}
    name = _s(cust.get("name"), 255) or "Khách NanoAI"
    phone = _s(cust.get("phone"), 30)
    address = _s(cust.get("address"), 2000) or f"Chưa có địa chỉ — xem đơn {code} bên shop"
    note = _s(cust.get("note"), 2000) or None
    paid = _money(row.get("deposit_paid"))
    remote_paid_at = _parse_dt(row.get("deposit_paid_at"))
    remote_created_at = _parse_dt(row.get("created_at")) or remote_paid_at
    items = _remote_items(row)

    existing = (
        db.query(Order)
        .filter(Order.external_source_id == source.id, Order.external_ref == ext_id)
        .first()
    )

    if existing is None:
        if remote_status == "cancelled" or remote_status in _REMOTE_DONE_STATUSES:
            return "skipped"
        if not items:
            raise OrderSourceError(f"Đơn {code}: không có sản phẩm")
        subtotal = sum((i["unit_price"] * i["quantity"] for i in items), Decimal("0"))
        ship = max(Decimal("0"), _money(row.get("shipping_fee")))
        discount = min(max(Decimal("0"), _money(row.get("discount_amount"))), subtotal + ship)
        total = subtotal + ship - discount
        shop = source.shop_name or source.name or "Shop ngoài"
        header = (
            f"[Đơn {shop}] Mã bên shop: {code} — đồng bộ tự động lúc "
            f"{datetime.now().strftime('%d/%m/%Y %H:%M')}"
        )
        order = external_order_svc.create_external_order(
            db,
            channel="nanoai",
            customer_name=name,
            customer_phone=phone,
            customer_address=address,
            customer_note=note,
            fulfillment_source=_s(row.get("fulfillment_source"), 20) or "china",
            shipping_fee=ship,
            paid_amount=min(paid, total),
            items=items,
            admin_note=None,
            admin_id=None,
            discount_amount=discount,
            paid_at=remote_paid_at,
            created_at=remote_created_at,
            note_header=header,
            external_source_id=source.id,
            external_ref=ext_id,
        )
        return "created"

    order = existing
    st = _status_val(order)
    if remote_status == "cancelled":
        if st == OrderStatus.CANCELLED.value:
            return "unchanged"
        if _shipped(order):
            raise OrderSourceError(f"Đơn {code}: shop báo huỷ nhưng 188 đã gửi ({order.order_code})")
        now = datetime.now(timezone.utc)
        order.status = OrderStatus.CANCELLED
        shop_label = source.shop_name or source.name or "Shop ngoài"
        order.cancelled_reason = f"{shop_label} huỷ đơn {code}"
        order.cancelled_at = now
        order.updated_at = now
        return "cancelled"
    if st == OrderStatus.CANCELLED.value:
        return "unchanged"  # 188 đã huỷ tay — giữ nguyên.
    if remote_status in _REMOTE_DONE_STATUSES and not _shipped_on_188(db, order):
        # Shop đã tự gửi (188 chưa gửi): cảnh báo để không đặt TQ / gửi trùng; không sửa gì thêm.
        if _flag_shop_self_shipped(order, source, code, remote_status):
            order.updated_at = datetime.now(timezone.utc)
            return "updated"
        return "unchanged"

    changed = False
    if remote_created_at is not None and order.created_at is not None:
        cur_cr = _aware_utc(order.created_at)
        cur_dep = _aware_utc(order.deposit_paid_at)
        rem_cr = _aware_utc(remote_created_at)
        # Sửa các đơn đồng bộ cũ từng bị gắn created_at theo giờ sync (sau cả giờ đặt cọc).
        if (
            cur_cr is not None
            and rem_cr is not None
            and cur_dep is not None
            and cur_cr > cur_dep + timedelta(minutes=5)
            and rem_cr < cur_cr - timedelta(minutes=5)
        ):
            order.created_at = remote_created_at
            changed = True
    for attr, val in (
        ("customer_name", name),
        ("customer_phone", (phone or order.customer_phone)[:20]),
        ("customer_note", note),
    ):
        if (getattr(order, attr) or None) != (val or None):
            setattr(order, attr, val)
            changed = True
    if _s(cust.get("address"), 2000) and order.customer_address != address:
        order.customer_address = address
        order.shipping_address = address
        changed = True

    if items and not _purchase_started(order) and not _shipped(order) and _items_signature(items) != _local_signature(order):
        for it in list(order.items or []):
            db.delete(it)
        db.flush()
        source_kind = order.fulfillment_source or "china"
        subtotal = Decimal("0")
        for raw in items:
            product = external_order_svc.lookup_product_for_sku(db, raw["sku"]) if raw["sku"] else None
            unit = raw["unit_price"] if raw["unit_price"] > 0 else (_money(product.price) if product else Decimal("0"))
            total_line = (unit * raw["quantity"]).quantize(Decimal("0.01"))
            subtotal += total_line
            url = raw["source_url"] or ((product.link_default or "").strip() if product else "")
            db.add(
                OrderItem(
                    order_id=order.id,
                    product_id=product.id if product else None,
                    product_name=raw["product_name"] or (product.name if product else "Sản phẩm"),
                    product_image=raw["image"] or (product.main_image if product else None) or None,
                    product_sku_snapshot=((product.code if product else external_order_svc.sku_base(raw["sku"])) or None),
                    unit_price=unit,
                    price=unit,
                    quantity=raw["quantity"],
                    total_price=total_line,
                    selected_size=raw["size"] or None,
                    selected_color=raw["color"] or None,
                    selected_color_name=raw["color"] or None,
                    source_url=url or None,
                    source_platform=external_order_svc.detect_source_platform(url),
                    shop_name_chinese_snapshot=raw.get("shop_name_chinese") or None,
                    short_ems_name_snapshot=raw.get("short_ems_name") or None,
                    weight_grams_snapshot=external_order_svc._parse_weight_grams(raw.get("weight_grams")),
                    requires_deposit=False,
                    deposit_amount=Decimal("0"),
                    fulfillment_source=source_kind,
                    is_warehouse_item=False,
                )
            )
        order.subtotal = subtotal
        order.total_amount = (subtotal + _money(order.shipping_fee) - _money(order.discount_amount)).quantize(Decimal("0.01"))
        changed = True
    elif items and _backfill_item_metadata(order, items):
        changed = True

    total = _money(order.total_amount)
    new_paid = min(paid, total)
    if new_paid != _money(order.deposit_paid) or changed:
        if new_paid != _money(order.deposit_paid):
            if _money(order.deposit_paid) <= 0 and new_paid > 0:
                order.deposit_paid_at = _parse_dt(row.get("deposit_paid_at")) or datetime.now(timezone.utc)
            order.deposit_paid = new_paid
            order.deposit_amount = new_paid
            order.requires_deposit = new_paid > 0
            changed = True
        order.remaining_amount = (total - new_paid).quantize(Decimal("0.01"))
        if new_paid <= 0:
            order.payment_status = PaymentStatus.PENDING
        elif order.remaining_amount <= 0:
            order.payment_status = PaymentStatus.PAID
        else:
            order.payment_status = PaymentStatus.DEPOSIT_PAID

    if changed:
        order.updated_at = datetime.now(timezone.utc)
        return "updated"
    return "unchanged"


# ---------- Run ----------

_proc_locks: Dict[int, threading.Lock] = {}
_proc_locks_guard = threading.Lock()


def _proc_lock(source_id: int) -> threading.Lock:
    with _proc_locks_guard:
        return _proc_locks.setdefault(source_id, threading.Lock())


def sync_source(
    db: Session,
    source: ExternalOrderSource,
    *,
    full: bool = False,
    fetch: FetchFn = http_fetch_json,
) -> Dict[str, Any]:
    """Kéo mọi trang từ cổng và upsert. Lỗi mạng/định dạng → giữ cursor cũ, ghi last_error."""
    lock = _proc_lock(source.id)
    if not lock.acquire(blocking=False):
        raise OrderSourceError("Nguồn này đang đồng bộ, thử lại sau ít phút")
    pg_conn = None
    try:
        bind = db.get_bind()
        if bind.dialect.name == "postgresql":
            # AUTOCOMMIT: khóa advisory tồn tại theo session nhưng không mở transaction → không bao giờ bị idle-in-transaction.
            pg_conn = bind.connect().execution_options(isolation_level="AUTOCOMMIT")
            got = pg_conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": 7_188_000 + source.id}).scalar()
            if not got:
                pg_conn.close()
                pg_conn = None
                raise OrderSourceError("Nguồn này đang đồng bộ ở tiến trình khác, thử lại sau")
        return _sync_source_locked(db, source, full=full, fetch=fetch)
    finally:
        if pg_conn is not None:
            try:
                pg_conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": 7_188_000 + source.id})
            finally:
                pg_conn.close()
        lock.release()


def _sync_source_locked(db: Session, source: ExternalOrderSource, *, full: bool, fetch: FetchFn) -> Dict[str, Any]:
    from app.db.session import release_read_transaction

    stats: Dict[str, Any] = {
        "pages": 0,
        "received": 0,
        "created": 0,
        "updated": 0,
        "unchanged": 0,
        "cancelled": 0,
        "skipped": 0,
        "errors": [],
    }
    source_url = source.url
    since = None if full else (source.cursor or None)
    server_time: Optional[str] = None
    started = time.monotonic()
    try:
        page, total_pages = 1, 1
        while page <= total_pages and page <= MAX_PAGES:
            # Kết thúc transaction đọc trước khi gọi HTTP ra ngoài (tránh idle-in-transaction 12s cắt kết nối).
            release_read_transaction(db)
            body = _check_page(fetch(build_page_url(source_url, updated_since=since, page=page)))
            if page == 1:
                server_time = _s(body.get("server_time"), 40) or None
                shop = body.get("shop") if isinstance(body.get("shop"), dict) else {}
                if _s(shop.get("name"), 255):
                    source.shop_name = _s(shop.get("name"), 255)
            pag = body.get("pagination") if isinstance(body.get("pagination"), dict) else {}
            total_pages = max(1, int(_money(pag.get("total_pages")) or 1))
            for row in body["data"]:
                if not isinstance(row, dict):
                    continue
                stats["received"] += 1
                sp = db.begin_nested()
                try:
                    result = upsert_remote_order(db, source, row)
                    sp.commit()
                    stats[result] += 1
                except (OrderSourceError, external_order_svc.ExternalOrderError, IntegrityError) as exc:
                    sp.rollback()
                    if isinstance(exc, IntegrityError):
                        stats["unchanged"] += 1
                        continue
                    if len(stats["errors"]) < 30:
                        stats["errors"].append(f"{_s(row.get('order_code') or row.get('id'), 60)}: {exc}")
            db.commit()
            stats["pages"] = page
            page += 1
        if page <= total_pages:
            raise OrderSourceError(f"Dừng ở trang {MAX_PAGES}/{total_pages} — bấm đồng bộ lại để chạy tiếp")
    except Exception as exc:
        db.rollback()
        source.last_synced_at = datetime.now(timezone.utc)
        source.last_ok = False
        source.last_error = str(exc)[:1000] if isinstance(exc, OrderSourceError) else f"Lỗi đồng bộ: {exc.__class__.__name__}"
        source.last_stats = json.dumps(stats, ensure_ascii=False)
        db.commit()
        if not isinstance(exc, OrderSourceError):
            logger.exception("external order sync failed (source %s)", source.id)
        raise OrderSourceError(source.last_error) from exc

    source.cursor = server_time or source.cursor
    source.last_synced_at = datetime.now(timezone.utc)
    source.last_ok = True
    source.last_error = ("; ".join(stats["errors"][:5]))[:1000] or None
    stats["seconds"] = round(time.monotonic() - started, 1)
    source.last_stats = json.dumps(stats, ensure_ascii=False)
    db.commit()
    if stats["created"] or stats["updated"] or stats["cancelled"]:
        from app.services.google_sheets_purchase_orders_sync import schedule_purchase_orders_sheet_sync

        schedule_purchase_orders_sheet_sync("external_sync")
    return stats


def test_source_url(url: str, *, fetch: FetchFn = http_fetch_json) -> Dict[str, Any]:
    body = _check_page(fetch(build_page_url(validate_source_url(url), updated_since=None, page=1, limit=1)))
    shop = body.get("shop") if isinstance(body.get("shop"), dict) else {}
    pag = body.get("pagination") if isinstance(body.get("pagination"), dict) else {}
    return {
        "ok": True,
        "shop_name": _s(shop.get("name"), 255) or None,
        "total_orders": int(_money(pag.get("total_records"))),
    }


def source_payload(src: ExternalOrderSource) -> Dict[str, Any]:
    try:
        stats = json.loads(src.last_stats) if src.last_stats else None
    except ValueError:
        stats = None
    return {
        "id": src.id,
        "name": src.name,
        "kind": src.kind,
        "url_masked": mask_url(src.url),
        "enabled": bool(src.enabled),
        "shop_name": src.shop_name,
        "cursor": src.cursor,
        "last_synced_at": src.last_synced_at.isoformat() if src.last_synced_at else None,
        "last_ok": src.last_ok,
        "last_error": src.last_error,
        "last_stats": stats,
        "outbound_token": src.outbound_token,
        "outbound_enabled": bool(True if src.outbound_enabled is None else src.outbound_enabled),
        "outbound_rotated_at": src.outbound_rotated_at.isoformat() if src.outbound_rotated_at else None,
        "outbound_last_access_at": src.outbound_last_access_at.isoformat() if src.outbound_last_access_at else None,
        "last_push_at": src.last_push_at.isoformat() if src.last_push_at else None,
        "last_push_ok": src.last_push_ok,
        "last_push_error": src.last_push_error,
    }


# ---------- Daemon ----------

_daemon_started = False


def sync_interval_seconds() -> int:
    try:
        return max(120, int(os.getenv("EXTERNAL_ORDER_SYNC_INTERVAL_SECONDS", "600")))
    except ValueError:
        return 600


def run_due_syncs() -> int:
    from app.db.export_session import close_export_session, get_export_db_session

    interval = sync_interval_seconds()
    done = 0
    db = get_export_db_session()
    try:
        ids = [s.id for s in db.query(ExternalOrderSource).filter(ExternalOrderSource.enabled.is_(True)).all()]
        for sid in ids:
            src = db.get(ExternalOrderSource, sid)
            if src is None or not src.enabled:
                continue
            last = src.last_synced_at
            if last is not None:
                if last.tzinfo is None:
                    last = last.replace(tzinfo=timezone.utc)
                if (datetime.now(timezone.utc) - last).total_seconds() < interval * 0.8:
                    continue
            try:
                sync_source(db, src)
                done += 1
            except OrderSourceError as exc:
                logger.warning("external order sync %s: %s", sid, exc)
    finally:
        close_export_session(db)
    return done


def start_external_order_sync_daemon_if_enabled() -> None:
    global _daemon_started
    if _daemon_started:
        return
    if (os.getenv("EXTERNAL_ORDER_SYNC_ENABLED", "true") or "").strip().lower() in ("0", "false", "no", "off"):
        return
    _daemon_started = True

    def _loop() -> None:
        time.sleep(30)
        while True:
            try:
                run_due_syncs()
            except Exception:  # noqa: BLE001
                logger.exception("external order sync daemon tick failed")
            time.sleep(60)

    threading.Thread(target=_loop, name="external-order-sync", daemon=True).start()
