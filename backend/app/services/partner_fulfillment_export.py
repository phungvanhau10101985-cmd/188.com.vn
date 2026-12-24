"""
Cổng đồng bộ đơn đã gửi & trạng thái xử lý từ 188.com.vn sang đối tác / shop NanoAI.

Hợp đồng: contracts/partner-fulfillment-sync-v1.md
- Chiều Kéo (Pull Portal): GET /api/v1/orders/partner-fulfillment/export/<outbound_token>
  trả danh sách đơn thuộc ExternalOrderSource đó kèm đầy đủ trạng thái mua TQ, về kho,
  đang đóng hàng, thông tin vận đơn EMS (mã H..., mã EMS, COD, khối lượng...), giao / hoàn / huỷ.
- Chiều Đẩy tức thời (Push Webhook): POST <source.url>/fulfillment-sync
  188 tự đẩy ngay trong luồng nền khi admin bấm «Gửi hàng EMS» hoặc đổi trạng thái đơn.
"""
from __future__ import annotations

import logging
import os
import re
import secrets
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit, urlunsplit

import httpx
from sqlalchemy import func
from sqlalchemy.orm import Session, selectinload

from app.models.external_order_source import ExternalOrderSource
from app.models.order import Order, OrderItem, OrderStatus
from app.models.order_shipment import EmsShippingRecord
from app.services.purchase_flow import INACTIVE_PURCHASE_STATUSES, tags_from_db

logger = logging.getLogger(__name__)

FULFILLMENT_SYNC_CONTRACT = "partner-fulfillment-sync"
FULFILLMENT_SYNC_VERSION = 1
DEFAULT_EXPORT_LIMIT = 100
MAX_EXPORT_LIMIT = 200
OUTBOUND_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{24,80}$")
_PARTNER_CODE_RE = re.compile(r"Mã bên shop:\s*([A-Za-z0-9_-]{2,64})", re.IGNORECASE)
_PUSH_TIMEOUT_SECONDS = 15.0
# NanoAI nhận tối đa 500 đơn / lần POST — chia lô nhỏ hơn để «Push toàn bộ» không bị 400.
PUSH_BATCH_SIZE = 200
_PACKING_TAG = "đang đóng hàng"

PostFn = Callable[[str, Dict[str, Any]], Tuple[int, str]]


class PartnerFulfillmentExportError(ValueError):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def generate_outbound_token() -> str:
    return f"fs_{secrets.token_urlsafe(24)}"


def ensure_outbound_token(src: ExternalOrderSource) -> str:
    if not (src.outbound_token or "").strip():
        src.outbound_token = generate_outbound_token()
        src.outbound_rotated_at = datetime.now(timezone.utc)
        if src.outbound_enabled is None:
            src.outbound_enabled = True
    return str(src.outbound_token)


def rotate_outbound_token(src: ExternalOrderSource) -> str:
    src.outbound_token = generate_outbound_token()
    src.outbound_enabled = True
    src.outbound_rotated_at = datetime.now(timezone.utc)
    return str(src.outbound_token)


def build_push_url_from_source_url(source_url: str) -> Optional[str]:
    """Biến đổi https://nanoai.vn/api/shop-orders/export/<tok>?... → .../export/<tok>/fulfillment-sync."""
    raw = (source_url or "").strip()
    if not raw:
        return None
    parts = urlsplit(raw)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    path = parts.path.rstrip("/")
    if not path:
        return None
    if not path.endswith("/fulfillment-sync"):
        path = f"{path}/fulfillment-sync"
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def _aware_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso_utc(dt: Optional[datetime]) -> Optional[str]:
    norm = _aware_utc(dt)
    if norm is None:
        return None
    return norm.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_updated_since(raw: Optional[str]) -> Optional[datetime]:
    s = (raw or "").strip()
    if not s:
        return None
    if not re.search(r"(?:[zZ]|[+-]\d\d:?\d\d)$", s):
        raise PartnerFulfillmentExportError(
            "updated_since phải là ISO-8601 có múi giờ, vd 2026-12-19T01:00:00Z",
            status_code=400,
        )
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError as exc:
        raise PartnerFulfillmentExportError("updated_since không hợp lệ", status_code=400) from exc
    return dt.astimezone(timezone.utc)


def _money_int(v: Any) -> int:
    try:
        return max(0, int(round(float(v or 0))))
    except (TypeError, ValueError):
        return 0


def _order_status_val(order: Order) -> str:
    return str(getattr(order.status, "value", order.status) or "").strip().lower()


def extract_partner_order_code(order: Order) -> Optional[str]:
    notes = str(order.admin_notes or "")
    m = _PARTNER_CODE_RE.search(notes)
    if m:
        return m.group(1).strip().upper()
    return None


def _is_shipped_order(order: Order, ems_record: Optional[EmsShippingRecord]) -> bool:
    st = _order_status_val(order)
    if st in (
        OrderStatus.SHIPPING.value,
        OrderStatus.DELIVERED.value,
        OrderStatus.COMPLETED.value,
        OrderStatus.RETURNED.value,
    ):
        return True
    if order.shipped_at is not None or (order.tracking_number or "").strip():
        return True
    if ems_record is not None and (ems_record.reference_code or "").strip():
        return True
    return False


def compute_fulfillment_stage(order: Order, ems_record: Optional[EmsShippingRecord] = None) -> str:
    st = _order_status_val(order)
    ems_phase = str((ems_record.ems_phase if ems_record else "") or "").strip().lower()
    if st == OrderStatus.CANCELLED.value:
        return "cancelled"
    if st == OrderStatus.RETURNED.value or ems_phase == "returned" or (
        ems_record is not None and ems_record.shop_return_received_at is not None
    ):
        return "returned"
    if st in (OrderStatus.DELIVERED.value, OrderStatus.COMPLETED.value) or ems_phase == "delivered":
        return "delivered"
    if _is_shipped_order(order, ems_record):
        return "shipping"

    items = list(order.items or [])
    if any((it.purchase_status or "").strip().lower() == "out_of_stock" for it in items):
        return "out_of_stock"

    tags = [t.strip().lower() for t in tags_from_db(order.admin_tags)]
    if _PACKING_TAG in tags:
        return "packing"

    active = [it for it in items if (it.purchase_status or "").strip().lower() not in INACTIVE_PURCHASE_STATUSES]
    if active and all(it.received_at is not None for it in active):
        return "arrived_vn"
    if any((it.tq_tracking_no or "").strip() for it in active):
        return "in_transit_cn"
    if any(it.purchased_at is not None or (it.tq_order_no or "").strip() for it in active):
        return "purchased"
    return "need_purchase"


def _primary_sku(order: Order) -> Optional[str]:
    for it in order.items or []:
        if (it.purchase_status or "").strip().lower() in INACTIVE_PURCHASE_STATUSES:
            continue
        sku = (it.product_sku or "").strip()
        if sku:
            return sku[:100]
    return None


def _ems_payload(order: Order, ems_record: Optional[EmsShippingRecord]) -> Optional[Dict[str, Any]]:
    ref_code = (
        (ems_record.reference_code if ems_record else None)
        or (order.tracking_number or "").strip()
        or None
    )
    if not ref_code and not _is_shipped_order(order, ems_record):
        return None
    cod_amount = (
        _money_int(ems_record.cod_amount)
        if ems_record is not None and ems_record.cod_amount is not None
        else max(0, _money_int(order.total_amount) - _money_int(order.deposit_paid))
    )
    weight_grams = (
        int(order.shipping_weight_grams)
        if order.shipping_weight_grams and int(order.shipping_weight_grams) > 0
        else order.auto_weight_grams
    )
    return {
        "reference_code": (ref_code or "").strip().upper() or None,
        "ems_tracking_code": (
            (ems_record.ems_tracking_code if ems_record else None)
            or ((order.tracking_number or "").strip() or None)
        ),
        "ems_reference_code": (
            (ems_record.ems_reference_code if ems_record else None)
            or ((ref_code or "").strip().upper() or None)
        ),
        "shipping_provider": (order.shipping_provider or "EMS").strip() or "EMS",
        "ems_status": (ems_record.ems_status if ems_record else None),
        "ems_phase": (ems_record.ems_phase if ems_record else None)
        or (
            "delivered"
            if _order_status_val(order) in (OrderStatus.DELIVERED.value, OrderStatus.COMPLETED.value)
            else "returned"
            if _order_status_val(order) == OrderStatus.RETURNED.value
            else "posted"
        ),
        "cod_amount": cod_amount,
        "weight_grams": weight_grams,
        "recipient_label": (ems_record.recipient_label if ems_record else None)
        or f"{(order.customer_name or '').strip()} shop188 {order.order_code}".strip(),
        "product_code": (ems_record.product_code if ems_record else None) or _primary_sku(order),
        "source_filename": (ems_record.import_source_filename if ems_record else None),
        "dispatched_at": _iso_utc(order.shipped_at or (ems_record.created_at if ems_record else None)),
        "shop_return_received_at": _iso_utc(ems_record.shop_return_received_at if ems_record else None),
    }


def serialize_fulfillment_order(
    order: Order,
    ems_record: Optional[EmsShippingRecord] = None,
) -> Dict[str, Any]:
    stage = compute_fulfillment_stage(order, ems_record)
    total = _money_int(order.total_amount)
    deposit = _money_int(order.deposit_paid)
    cod = max(0, total - deposit)
    effective_updated = max(
        [
            norm
            for dt in (
                order.updated_at,
                order.created_at,
                ems_record.updated_at if ems_record else None,
            )
            if (norm := _aware_utc(dt)) is not None
        ],
        default=datetime.now(timezone.utc),
    )
    items_out: List[Dict[str, Any]] = []
    for it in order.items or []:
        items_out.append(
            {
                "sku": (it.product_sku or "").strip() or None,
                "product_name": (it.product_name or "").strip(),
                "color": (it.selected_color_name or it.selected_color or "").strip() or None,
                "size": (it.selected_size or "").strip() or None,
                "quantity": max(1, int(it.quantity or 1)),
                "tq_order_no": (it.tq_order_no or "").strip() or None,
                "tq_tracking_no": (it.tq_tracking_no or "").strip() or None,
                "purchase_status": (it.purchase_status or "").strip() or None,
                "purchased_at": _iso_utc(it.purchased_at),
                "received_at": _iso_utc(it.received_at),
            }
        )

    return {
        "external_order_id": str(order.external_ref or "").strip(),
        "partner_order_code": extract_partner_order_code(order),
        "hub_order_code": str(order.order_code or "").strip(),
        "fulfillment_stage": stage,
        "order_status": _order_status_val(order),
        "updated_at": _iso_utc(effective_updated),
        "shipped_at": _iso_utc(order.shipped_at),
        "delivered_at": _iso_utc(order.delivered_at),
        "returned_at": _iso_utc(order.returned_at),
        "cancelled_at": _iso_utc(order.cancelled_at),
        "cancelled_reason": (order.cancelled_reason or "").strip() or None,
        "shipping_weight_grams": (
            int(order.shipping_weight_grams)
            if order.shipping_weight_grams and int(order.shipping_weight_grams) > 0
            else order.auto_weight_grams
        ),
        "total_amount": total,
        "deposit_paid": deposit,
        "cod_amount": cod,
        "admin_tags": tags_from_db(order.admin_tags),
        "ems": _ems_payload(order, ems_record),
        "items": items_out,
    }


def _load_ems_records_for_orders(db: Session, orders: Sequence[Order]) -> Dict[int, EmsShippingRecord]:
    order_ids = [o.id for o in orders if o.id is not None]
    order_codes = [str(o.order_code or "").strip().upper() for o in orders if (o.order_code or "").strip()]
    tracking_refs = [
        str(o.tracking_number or "").strip().upper()
        for o in orders
        if (o.tracking_number or "").strip()
    ]
    if not order_ids and not order_codes and not tracking_refs:
        return {}
    filters = []
    if order_ids:
        filters.append(EmsShippingRecord.order_id.in_(order_ids))
    if order_codes:
        filters.append(func.upper(EmsShippingRecord.order_code).in_(order_codes))
    if tracking_refs:
        filters.append(func.upper(EmsShippingRecord.reference_code).in_(tracking_refs))
        filters.append(func.upper(func.coalesce(EmsShippingRecord.ems_tracking_code, "")).in_(tracking_refs))
    from sqlalchemy import or_

    records = (
        db.query(EmsShippingRecord)
        .filter(or_(*filters))
        .order_by(EmsShippingRecord.updated_at.desc(), EmsShippingRecord.id.desc())
        .all()
    )
    by_order_id: Dict[int, EmsShippingRecord] = {}
    by_code: Dict[str, EmsShippingRecord] = {}
    by_ref: Dict[str, EmsShippingRecord] = {}
    for rec in records:
        if rec.order_id and rec.order_id not in by_order_id:
            by_order_id[int(rec.order_id)] = rec
        code_k = str(rec.order_code or "").strip().upper()
        if code_k and code_k not in by_code:
            by_code[code_k] = rec
        ref_k = str(rec.reference_code or "").strip().upper()
        if ref_k and ref_k not in by_ref:
            by_ref[ref_k] = rec
        trk_k = str(rec.ems_tracking_code or "").strip().upper()
        if trk_k and trk_k not in by_ref:
            by_ref[trk_k] = rec
    out: Dict[int, EmsShippingRecord] = {}
    for o in orders:
        rec = (
            by_order_id.get(o.id)
            or by_code.get(str(o.order_code or "").strip().upper())
            or by_ref.get(str(o.tracking_number or "").strip().upper())
        )
        if rec is not None:
            out[o.id] = rec
    return out


def export_partner_fulfillment_page(
    db: Session,
    token: str,
    *,
    updated_since: Optional[str] = None,
    only_shipped: bool = False,
    page: int = 1,
    limit: int = DEFAULT_EXPORT_LIMIT,
) -> Dict[str, Any]:
    tok = (token or "").strip()
    if not tok or not OUTBOUND_TOKEN_RE.match(tok):
        raise PartnerFulfillmentExportError("Link cổng không tồn tại hoặc đã bị thay.", status_code=404)
    if page < 1 or page > 100_000:
        raise PartnerFulfillmentExportError("page không hợp lệ", status_code=400)
    if limit < 1 or limit > MAX_EXPORT_LIMIT:
        raise PartnerFulfillmentExportError(f"limit phải từ 1 đến {MAX_EXPORT_LIMIT}", status_code=400)
    since_dt = parse_updated_since(updated_since)

    src = (
        db.query(ExternalOrderSource)
        .filter(ExternalOrderSource.outbound_token == tok)
        .first()
    )
    if src is None:
        raise PartnerFulfillmentExportError("Link cổng không tồn tại hoặc đã bị thay.", status_code=404)
    if not src.outbound_enabled:
        raise PartnerFulfillmentExportError("188 đang tạm tắt cổng đồng bộ đơn đã gửi cho nguồn này.", status_code=403)

    q = (
        db.query(Order)
        .options(selectinload(Order.items).selectinload(OrderItem.product))
        .filter(
            Order.external_source_id == src.id,
            Order.external_ref.isnot(None),
        )
    )
    if since_dt is not None:
        from sqlalchemy import exists, or_

        ems_updated = exists().where(
            or_(
                EmsShippingRecord.order_id == Order.id,
                func.upper(EmsShippingRecord.reference_code) == func.upper(func.coalesce(Order.tracking_number, "")),
            ),
            func.coalesce(EmsShippingRecord.updated_at, EmsShippingRecord.created_at) >= since_dt,
        )
        q = q.filter(
            or_(
                func.coalesce(Order.updated_at, Order.created_at) >= since_dt,
                ems_updated,
            )
        )
    if only_shipped:
        q = q.filter(
            (Order.shipped_at.isnot(None))
            | (func.length(func.trim(func.coalesce(Order.tracking_number, ""))) > 0)
            | (
                Order.status.in_(
                    [
                        OrderStatus.SHIPPING,
                        OrderStatus.DELIVERED,
                        OrderStatus.COMPLETED,
                        OrderStatus.RETURNED,
                    ]
                )
            )
        )

    total = q.count()
    orders = (
        q.order_by(func.coalesce(Order.updated_at, Order.created_at).asc(), Order.id.asc())
        .offset((page - 1) * limit)
        .limit(limit)
        .all()
    )
    ems_by_oid = _load_ems_records_for_orders(db, orders)
    now_utc = datetime.now(timezone.utc)
    src.outbound_last_access_at = now_utc
    db.commit()

    return {
        "success": True,
        "contract": FULFILLMENT_SYNC_CONTRACT,
        "version": FULFILLMENT_SYNC_VERSION,
        "server_time": _iso_utc(now_utc),
        "hub": {"name": "188.com.vn"},
        "shop": {"source_id": src.id, "name": src.shop_name or src.name},
        "pagination": {
            "page": page,
            "limit": limit,
            "total_records": total,
            "total_pages": max(1, (total + limit - 1) // limit),
        },
        "data": [serialize_fulfillment_order(o, ems_by_oid.get(o.id)) for o in orders],
    }


def _http_post_json(url: str, payload: Dict[str, Any]) -> Tuple[int, str]:
    with httpx.Client(timeout=_PUSH_TIMEOUT_SECONDS, follow_redirects=False) as client:
        resp = client.post(
            url,
            json=payload,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "188-fulfillment-push/1",
            },
        )
    return resp.status_code, (resp.text or "")[:500]


def push_orders_to_partner_sync(
    db: Session,
    order_ids: Sequence[int],
    *,
    post_fn: Optional[PostFn] = None,
) -> Dict[str, Any]:
    """Đẩy ngay danh sách đơn thuộc nguồn đối tác (NanoAI) sang cổng nhận /fulfillment-sync."""
    clean_ids = sorted({int(oid) for oid in order_ids if oid is not None})
    if not clean_ids:
        return {"pushed": 0, "sources": 0, "errors": []}

    orders = (
        db.query(Order)
        .options(selectinload(Order.items).selectinload(OrderItem.product))
        .filter(
            Order.id.in_(clean_ids),
            Order.external_source_id.isnot(None),
            Order.external_ref.isnot(None),
        )
        .order_by(Order.id.asc())
        .all()
    )
    if not orders:
        return {"pushed": 0, "sources": 0, "errors": []}

    by_source: Dict[int, List[Order]] = {}
    for o in orders:
        by_source.setdefault(int(o.external_source_id), []).append(o)

    sources = (
        db.query(ExternalOrderSource)
        .filter(ExternalOrderSource.id.in_(list(by_source.keys())))
        .all()
    )
    source_map = {s.id: s for s in sources}
    ems_by_oid = _load_ems_records_for_orders(db, orders)
    sender = post_fn or _http_post_json

    pushed_count = 0
    touched_sources = 0
    errors: List[str] = []
    now_utc = datetime.now(timezone.utc)

    # Chuẩn bị toàn bộ payload trước rồi trả transaction đọc trước khi gọi HTTP ra đối tác,
    # tránh giữ kết nối PostgreSQL ở trạng thái idle-in-transaction trong lúc chờ mạng.
    prepared_batches: List[Tuple[int, str, str, List[Dict[str, Any]]]] = []
    for sid, src_orders in by_source.items():
        src = source_map.get(sid)
        if src is None or not src.enabled:
            continue
        push_url = build_push_url_from_source_url(src.url)
        if not push_url:
            continue
        src_name = src.name or str(sid)
        payloads: List[Dict[str, Any]] = []
        for start in range(0, len(src_orders), PUSH_BATCH_SIZE):
            chunk = src_orders[start : start + PUSH_BATCH_SIZE]
            payloads.append(
                {
                    "contract": FULFILLMENT_SYNC_CONTRACT,
                    "version": FULFILLMENT_SYNC_VERSION,
                    "hub_name": "188.com.vn",
                    "sent_at": _iso_utc(now_utc),
                    "data": [serialize_fulfillment_order(o, ems_by_oid.get(o.id)) for o in chunk],
                }
            )
        prepared_batches.append((sid, src_name, push_url, payloads))

    from app.db.session import release_read_transaction

    release_read_transaction(db)

    results_by_source: List[Tuple[int, str, int, List[str]]] = []
    for sid, src_name, push_url, payloads in prepared_batches:
        touched_sources += 1
        src_errors: List[str] = []
        src_pushed = 0
        for payload in payloads:
            try:
                status_code, body_text = sender(push_url, payload)
                if 200 <= status_code < 300:
                    src_pushed += len(payload["data"])
                else:
                    src_errors.append(f"HTTP {status_code}: {body_text[:200]}")
            except Exception as exc:  # noqa: BLE001
                err_msg = f"{exc.__class__.__name__}: {exc}"
                src_errors.append(err_msg)
                logger.warning("partner fulfillment push failed (source=%s): %s", sid, err_msg)
        pushed_count += src_pushed
        results_by_source.append((sid, src_name, src_pushed, src_errors))

    for sid, src_name, _src_pushed, src_errors in results_by_source:
        src = db.get(ExternalOrderSource, sid)
        if src is None:
            continue
        src.last_push_at = now_utc
        if not src_errors:
            src.last_push_ok = True
            src.last_push_error = None
        else:
            src.last_push_ok = False
            src.last_push_error = src_errors[0][:1000]
            errors.extend(f"{src_name}: {e}" for e in src_errors)

    db.commit()
    return {"pushed": pushed_count, "sources": touched_sources, "errors": errors}


def push_all_source_orders(
    db: Session,
    source: ExternalOrderSource,
    *,
    only_shipped: bool = False,
    post_fn: Optional[PostFn] = None,
) -> Dict[str, Any]:
    """Đẩy toàn bộ đơn (hoặc các đơn đã gửi) của một nguồn sang NanoAI ngay lập tức."""
    q = db.query(Order.id).filter(
        Order.external_source_id == source.id,
        Order.external_ref.isnot(None),
    )
    if only_shipped:
        q = q.filter(
            (Order.shipped_at.isnot(None))
            | (func.length(func.trim(func.coalesce(Order.tracking_number, ""))) > 0)
            | (
                Order.status.in_(
                    [
                        OrderStatus.SHIPPING,
                        OrderStatus.DELIVERED,
                        OrderStatus.COMPLETED,
                        OrderStatus.RETURNED,
                    ]
                )
            )
        )
    ids = [int(r[0]) for r in q.order_by(Order.id.asc()).all()]
    if not ids:
        return {"pushed": 0, "sources": 0, "errors": []}
    return push_orders_to_partner_sync(db, ids, post_fn=post_fn)


def enqueue_partner_fulfillment_push(order_ids: Sequence[int]) -> None:
    """Đẩy trạng thái sang NanoAI ở luồng nền — không chặn thao tác admin trên 188."""
    if (os.getenv("PARTNER_FULFILLMENT_PUSH_ENABLED", "true") or "").strip().lower() in (
        "0",
        "false",
        "no",
        "off",
    ):
        return
    clean_ids = sorted({int(oid) for oid in order_ids if oid is not None})
    if not clean_ids:
        return

    def _worker() -> None:
        from app.db.export_session import close_export_session, get_export_db_session

        db = get_export_db_session()
        try:
            push_orders_to_partner_sync(db, clean_ids)
        except Exception:  # noqa: BLE001
            logger.exception("background partner fulfillment push failed for orders %s", clean_ids[:10])
        finally:
            close_export_session(db)

    threading.Thread(target=_worker, name="partner-fulfillment-push", daemon=True).start()


# ---------- Cổng báo đơn thay đổi (NanoAI → 188, kéo ngay thay vì chờ 10 phút) ----------

_NOTIFY_RETRY_SECONDS = 5.0
_NOTIFY_MAX_LOCK_RETRIES = 3
_notify_guard = threading.Lock()
_notify_state: Dict[int, Dict[str, bool]] = {}

SyncRunner = Callable[[int], None]


def resolve_notify_source(db: Session, token: str) -> ExternalOrderSource:
    """Tra nguồn đơn theo token cổng (fs_...). 404 token sai, 403 nguồn/cổng đang tắt."""
    tok = (token or "").strip()
    if not tok or not OUTBOUND_TOKEN_RE.match(tok):
        raise PartnerFulfillmentExportError("Link cổng không tồn tại hoặc đã bị thay.", status_code=404)
    src = db.query(ExternalOrderSource).filter(ExternalOrderSource.outbound_token == tok).first()
    if src is None:
        raise PartnerFulfillmentExportError("Link cổng không tồn tại hoặc đã bị thay.", status_code=404)
    if not src.outbound_enabled:
        raise PartnerFulfillmentExportError("188 đang tạm tắt cổng đồng bộ cho nguồn này.", status_code=403)
    if not src.enabled:
        raise PartnerFulfillmentExportError("188 đang tắt kéo đơn từ nguồn này.", status_code=403)
    return src


def _default_sync_runner(source_id: int) -> None:
    from app.db.export_session import close_export_session, get_export_db_session
    from app.services import external_order_sync as sync_svc

    for attempt in range(_NOTIFY_MAX_LOCK_RETRIES + 1):
        db = get_export_db_session()
        try:
            src = db.get(ExternalOrderSource, source_id)
            if src is None or not src.enabled:
                return
            sync_svc.sync_source(db, src)
            return
        except sync_svc.OrderSourceError as exc:
            # Nguồn đang đồng bộ (daemon/tiến trình khác) → thử lại để không sót đơn vừa báo.
            if "đang đồng bộ" in str(exc) and attempt < _NOTIFY_MAX_LOCK_RETRIES:
                time.sleep(_NOTIFY_RETRY_SECONDS)
                continue
            logger.warning("order source notify sync %s: %s", source_id, exc)
            return
        finally:
            close_export_session(db)


def enqueue_source_sync(source_id: int, *, runner: Optional[SyncRunner] = None, background: bool = True) -> bool:
    """Xếp hàng kéo đơn ngay cho 1 nguồn. Gọi dồn dập chỉ chạy tối đa 1 luồng + 1 lượt bù.

    Trả True nếu bắt đầu luồng mới, False nếu đã gộp vào luồng đang chạy.
    """
    run = runner or _default_sync_runner
    sid = int(source_id)
    with _notify_guard:
        st = _notify_state.setdefault(sid, {"running": False, "pending": False})
        if st["running"]:
            st["pending"] = True
            return False
        st["running"] = True
        st["pending"] = False

    def _loop() -> None:
        try:
            while True:
                try:
                    run(sid)
                except Exception:  # noqa: BLE001
                    logger.exception("order source notify sync failed (source=%s)", sid)
                with _notify_guard:
                    st = _notify_state[sid]
                    if not st["pending"]:
                        st["running"] = False
                        return
                    st["pending"] = False
        except BaseException:
            with _notify_guard:
                _notify_state[sid]["running"] = False
            raise

    if background:
        threading.Thread(target=_loop, name=f"order-source-notify-{sid}", daemon=True).start()
    else:
        _loop()
    return True


def handle_partner_order_notify(
    db: Session,
    token: str,
    *,
    runner: Optional[SyncRunner] = None,
    background: bool = True,
) -> Dict[str, Any]:
    """NanoAI báo có đơn đã cọc / không cần cọc / huỷ vừa đổi → 188 kéo ngay cổng xuất của nguồn."""
    if (os.getenv("EXTERNAL_ORDER_NOTIFY_ENABLED", "true") or "").strip().lower() in ("0", "false", "no", "off"):
        raise PartnerFulfillmentExportError("188 đang tắt nhận báo đơn tức thời.", status_code=403)
    src = resolve_notify_source(db, token)
    started = enqueue_source_sync(int(src.id), runner=runner, background=background)
    return {
        "success": True,
        "accepted": True,
        "source": {"id": src.id, "name": src.shop_name or src.name},
        "queued": "started" if started else "merged",
        "server_time": _iso_utc(datetime.now(timezone.utc)),
    }
