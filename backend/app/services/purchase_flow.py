"""
Luồng mua hàng TQ → nhận hàng → gửi khách, quản lý theo từng dòng hàng (order_items).

Giai đoạn của đơn hàng TQ chưa gửi EMS (tính từ các dòng còn hiệu lực — bỏ dòng hết hàng / huỷ):
  need_purchase   : còn dòng chưa có mã đơn TQ
  waiting_arrival : đã đặt hết, còn dòng chưa về kho VN
  ready_to_ship   : mọi dòng đã về kho → ghép đơn và gửi khách
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence

from sqlalchemy import and_, exists, func, or_
from sqlalchemy.orm import Session, selectinload

from app.models.order import Order, OrderItem, OrderStatus

PURCHASE_STAGES = ("need_purchase", "waiting_arrival", "ready_to_ship")
INACTIVE_PURCHASE_STATUSES = ("out_of_stock", "cancelled")
ITEM_PURCHASE_STATUSES = ("", "out_of_stock", "defect", "cancelled")
_OPEN_STATUSES = [
    OrderStatus.DEPOSIT_PAID.value,
    OrderStatus.CONFIRMED.value,
    OrderStatus.PROCESSING.value,
    OrderStatus.SHIPPING.value,
]


class PurchaseFlowError(ValueError):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def normalize_code(raw: Optional[str]) -> str:
    """Mã đơn / mã VC: bỏ khoảng trắng, viết hoa."""
    return re.sub(r"\s+", "", str(raw or "")).upper()


def _blank(col):
    return func.length(func.trim(func.coalesce(col, ""))) == 0


def _item_active_clause():
    return func.coalesce(OrderItem.purchase_status, "").notin_(INACTIVE_PURCHASE_STATUSES)


def china_open_orders_clause():
    """Đơn hàng TQ đang mở (đã cọc / xác nhận), chưa có mã vận chuyển EMS."""
    from app.models.order_shipment import EmsShippingRecord

    has_ems_code = exists().where(
        EmsShippingRecord.order_id == Order.id,
        func.length(func.trim(func.coalesce(EmsShippingRecord.ems_tracking_code, ""))) > 0,
    )
    from app.crud.order import ready_to_fulfill_clause

    return and_(
        Order.fulfillment_source == "china",
        ready_to_fulfill_clause(),
        Order.status.in_(_OPEN_STATUSES),
        Order.shipped_at.is_(None),
        _blank(Order.tracking_number),
        ~has_ems_code,
    )


def purchase_stage_clause(stage: str):
    item_of_order = OrderItem.order_id == Order.id
    active = _item_active_clause()
    has_unpurchased = exists().where(item_of_order, active, _blank(OrderItem.tq_order_no))
    has_unreceived = exists().where(item_of_order, active, OrderItem.received_at.is_(None))
    has_active = exists().where(item_of_order, active)
    base = china_open_orders_clause()
    if stage == "need_purchase":
        return and_(base, has_unpurchased)
    if stage == "waiting_arrival":
        return and_(base, ~has_unpurchased, has_unreceived)
    if stage == "ready_to_ship":
        return and_(base, has_active, ~has_unreceived)
    raise PurchaseFlowError(f"Giai đoạn không hợp lệ: {stage}")


def purchase_stage_counts(db: Session) -> Dict[str, int]:
    return {
        st: int(db.query(func.count(Order.id)).filter(purchase_stage_clause(st)).scalar() or 0)
        for st in PURCHASE_STAGES
    }


def item_is_active(item: OrderItem) -> bool:
    return (item.purchase_status or "") not in INACTIVE_PURCHASE_STATUSES


def order_progress(order: Order) -> Dict[str, Any]:
    active = [it for it in order.items if item_is_active(it)]
    received = [it for it in active if it.received_at is not None]
    return {
        "order_id": order.id,
        "order_code": order.order_code,
        "customer_name": order.customer_name,
        "customer_phone": order.customer_phone,
        "active_items": len(active),
        "received_items": len(received),
        "complete": bool(active) and len(received) == len(active),
        "missing": [
            {
                "item_id": it.id,
                "product_name": it.product_name,
                "tq_tracking_no": it.tq_tracking_no or None,
                "tq_order_no": it.tq_order_no or None,
            }
            for it in active
            if it.received_at is None
        ],
    }


def update_items(
    db: Session,
    item_ids: Sequence[int],
    *,
    tq_order_no: Optional[str] = None,
    tq_tracking_no: Optional[str] = None,
    purchase_status: Optional[str] = None,
    received: Optional[bool] = None,
) -> List[OrderItem]:
    """Cập nhật hàng loạt; tham số None = không đổi, chuỗi rỗng = xoá."""
    ids = sorted({int(i) for i in item_ids or []})
    if not ids:
        raise PurchaseFlowError("Chưa chọn dòng hàng nào")
    items = db.query(OrderItem).filter(OrderItem.id.in_(ids)).all()
    if len(items) != len(ids):
        raise PurchaseFlowError("Có dòng hàng không tồn tại")
    if purchase_status is not None and purchase_status not in ITEM_PURCHASE_STATUSES:
        raise PurchaseFlowError("Trạng thái dòng hàng không hợp lệ")
    now = _now()
    for it in items:
        if tq_order_no is not None:
            code = normalize_code(tq_order_no)
            it.tq_order_no = code or None
            if code and it.purchased_at is None:
                it.purchased_at = now
            if not code:
                it.purchased_at = None
        if tq_tracking_no is not None:
            it.tq_tracking_no = normalize_code(tq_tracking_no) or None
        if purchase_status is not None:
            it.purchase_status = purchase_status or None
        if received is not None:
            it.received_at = (it.received_at or now) if received else None
    db.flush()
    return items


def set_tracking_for_tq_orders(db: Session, pairs: Sequence[Dict[str, str]]) -> Dict[str, Any]:
    """Dán danh sách «mã đơn TQ → mã VC»: gán mã VC cho mọi dòng thuộc mã đơn TQ đó."""
    updated = 0
    not_found: List[str] = []
    for p in pairs:
        order_no = normalize_code(p.get("tq_order_no"))
        tracking = normalize_code(p.get("tq_tracking_no"))
        if not order_no or not tracking:
            continue
        rows = db.query(OrderItem).filter(func.upper(OrderItem.tq_order_no) == order_no).all()
        if not rows:
            not_found.append(order_no)
            continue
        for it in rows:
            it.tq_tracking_no = tracking
            updated += 1
    db.flush()
    return {"updated_items": updated, "not_found": not_found}


def parse_tracking_pairs(text: str) -> List[Dict[str, str]]:
    """Mỗi dòng: «mã đơn TQ <tab/khoảng trắng/,/;> mã VC»."""
    out: List[Dict[str, str]] = []
    for line in (text or "").splitlines():
        parts = [p for p in re.split(r"[\t,; ]+", line.strip()) if p]
        if len(parts) >= 2:
            out.append({"tq_order_no": parts[0], "tq_tracking_no": parts[1]})
    return out


def _load_orders(db: Session, order_ids: Sequence[int]) -> List[Order]:
    if not order_ids:
        return []
    return (
        db.query(Order)
        .options(selectinload(Order.items))
        .filter(Order.id.in_(list(order_ids)))
        .order_by(Order.id.asc())
        .all()
    )


def _item_payload(it: OrderItem, order: Order) -> Dict[str, Any]:
    return {
        "item_id": it.id,
        "order_id": order.id,
        "order_code": order.order_code,
        "customer_name": order.customer_name,
        "customer_phone": order.customer_phone,
        "product_name": it.product_name,
        "product_image": it.product_image,
        "product_sku": it.product_sku,
        "selected_color": it.selected_color_name or it.selected_color,
        "selected_size": it.selected_size,
        "quantity": it.quantity,
        "tq_order_no": it.tq_order_no or None,
        "tq_tracking_no": it.tq_tracking_no or None,
        "purchase_status": it.purchase_status or "",
        "received_at": it.received_at,
    }


def scan_tracking(db: Session, code: str) -> Dict[str, Any]:
    """Kiện hàng về: tra theo mã VC TQ (hoặc mã đơn TQ) → các dòng hàng trong kiện + tiến độ từng đơn."""
    key = normalize_code(code)
    if not key:
        raise PurchaseFlowError("Nhập mã vận chuyển")
    rows = (
        db.query(OrderItem)
        .filter(
            or_(
                func.upper(OrderItem.tq_tracking_no) == key,
                func.upper(OrderItem.tq_order_no) == key,
            )
        )
        .all()
    )
    orders = {o.id: o for o in _load_orders(db, sorted({r.order_id for r in rows}))}
    items = [_item_payload(r, orders[r.order_id]) for r in rows if r.order_id in orders]
    return {
        "code": key,
        "items": items,
        "orders": [order_progress(o) for o in orders.values()],
        "same_phone_ready": _same_phone_ready(db, list(orders.values())),
    }


def receive_items(db: Session, item_ids: Sequence[int]) -> Dict[str, Any]:
    items = update_items(db, item_ids, received=True)
    orders = _load_orders(db, sorted({it.order_id for it in items}))
    return {
        "received_items": len(items),
        "orders": [order_progress(o) for o in orders],
        "same_phone_ready": _same_phone_ready(db, orders),
    }


def _phone_key(raw: str) -> str:
    d = re.sub(r"\D", "", raw or "")
    return d[-9:] if len(d) >= 9 else ""


def _same_phone_ready(db: Session, orders: List[Order]) -> List[Dict[str, Any]]:
    """Đơn khác của cùng khách (SĐT) cũng đủ hàng, chưa gửi → gợi ý ghép gửi chung."""
    keys = {_phone_key(o.customer_phone) for o in orders} - {""}
    if not keys:
        return []
    seen = {o.id for o in orders}
    # Tập «đủ hàng chờ gửi» nhỏ (vài chục đơn) → lọc SĐT bằng Python, không phụ thuộc SQL dialect.
    cands = db.query(Order).filter(purchase_stage_clause("ready_to_ship")).all()
    return [
        {"order_id": o.id, "order_code": o.order_code, "customer_name": o.customer_name}
        for o in cands
        if o.id not in seen and _phone_key(o.customer_phone) in keys
    ]
