"""
Luồng mua hàng TQ → nhận hàng → gửi khách, quản lý theo từng dòng hàng (order_items).

Giai đoạn của đơn hàng TQ chưa gửi EMS (tính từ các dòng còn hiệu lực — bỏ dòng hết hàng / huỷ).
Một dòng «đã mua» khi đã đánh dấu đã mua (purchased_at) hoặc đã có mã đơn TQ.
  need_purchase   : có dòng chưa mua
  purchased       : có dòng đã mua (không bắt buộc đặt đủ cả đơn ghép)
  no_tracking     : có dòng đã mua, chưa về kho mà chưa có mã vận chuyển TQ
  waiting_arrival : có dòng đã mua, chưa về kho VN
  ready_to_ship   : mọi dòng còn hiệu lực đã về kho → ghép đơn và gửi khách
  shipped         : đơn đã gửi khách (có mã vận chuyển / EMS / đã giao) — mọi nguồn hàng
  out_of_stock    : đơn (chưa huỷ) có sản phẩm bị đánh dấu hết hàng — mọi nguồn hàng
  returned        : đơn hoàn — đơn đã chuyển «Đã hoàn», hoặc vận đơn EMS đang báo hoàn (chưa giao / chưa trả COD)
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Sequence

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.orm import Session, selectinload

from app.models.order import Order, OrderItem, OrderStatus

PURCHASE_STAGES = (
    "all_orders",
    "need_purchase",
    "purchased",
    "has_tq_order",
    "no_tq_order",
    "no_tracking",
    "has_tracking",
    "waiting_arrival",
    "ready_to_ship",
    "shipped",
    "out_of_stock",
    "returned",
)
DEFAULT_TAG_OPTIONS = ("Sửa COD", "Đã xác nhận", "Đang đóng hàng", "Chưa đủ thông tin")
COD_EDITED_TAG_NAME = "Sửa COD"
COD_EDITED_TAG_KEY = COD_EDITED_TAG_NAME.lower()
PACKING_TAG_NAME = "Đang đóng hàng"
PACKING_TAG_KEY = PACKING_TAG_NAME.lower()
# Tự gắn khi đơn thiếu SĐT / địa chỉ nhận hàng (admin tạo đơn trước, bổ sung sau); tự gỡ khi đủ.
INCOMPLETE_INFO_TAG_NAME = "Chưa đủ thông tin"
INCOMPLETE_INFO_TAG_KEY = INCOMPLETE_INFO_TAG_NAME.lower()
# Giống shipping_operations._is_ems_return_pending_shop (bản SQL để lọc + phân trang)
_EMS_RETURN_MARKERS = (
    "phát hoàn",
    "chuyển hoàn",
    "hoàn cho người gửi",
    "từ chối nhận hàng",
    "return to sender",
    "returned",
)
MAX_TAGS = 10
MAX_TAG_LEN = 30
INACTIVE_PURCHASE_STATUSES = ("out_of_stock", "cancelled")
ITEM_PURCHASE_STATUSES = ("", "out_of_stock", "defect", "cancelled")
_OPEN_STATUSES = [
    OrderStatus.DEPOSIT_PAID.value,
    OrderStatus.CONFIRMED.value,
    OrderStatus.PROCESSING.value,
    OrderStatus.SHIPPING.value,
]


# Khoá advisory PostgreSQL dùng chung khi cấp số gói / mã EMS trong ngày.
_PACKAGE_NUMBER_LOCK_KEY = 188_080_001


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


def _item_purchased_clause():
    return or_(OrderItem.purchased_at.isnot(None), ~_blank(OrderItem.tq_order_no))


def _ems_code_exists():
    from app.models.order_shipment import EmsShippingRecord

    return exists().where(
        EmsShippingRecord.order_id == Order.id,
        func.length(func.trim(func.coalesce(EmsShippingRecord.ems_tracking_code, ""))) > 0,
    )


def shipped_orders_clause():
    """Đơn đã gửi khách (đã cọc hoặc không cần cọc): có mã EMS / mã vận chuyển, hoặc đang giao / đã giao."""
    from app.crud.order import ready_to_fulfill_clause

    return and_(
        ready_to_fulfill_clause(),
        Order.status.notin_([OrderStatus.CANCELLED.value, OrderStatus.PENDING.value]),
        or_(
            Order.shipped_at.isnot(None),
            ~_blank(Order.tracking_number),
            _ems_code_exists(),
            Order.status.in_(
                [
                    OrderStatus.SHIPPING.value,
                    OrderStatus.DELIVERED.value,
                    OrderStatus.COMPLETED.value,
                ]
            ),
        ),
    )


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


def _ems_link_condition():
    """Khớp EmsShippingRecord với Order (qua order_id, order_code hoặc mã tham chiếu H... đã lưu trên tracking_number)."""
    from app.models.order_shipment import EmsShippingRecord

    return or_(
        EmsShippingRecord.order_id == Order.id,
        and_(
            func.length(func.trim(func.coalesce(EmsShippingRecord.order_code, ""))) > 0,
            func.upper(EmsShippingRecord.order_code) == func.upper(Order.order_code),
        ),
        and_(
            func.length(func.trim(func.coalesce(Order.tracking_number, ""))) > 0,
            func.upper(func.coalesce(EmsShippingRecord.reference_code, ""))
            == func.upper(func.coalesce(Order.tracking_number, "")),
        ),
    )


def returned_orders_clause():
    """Đơn hoàn: trạng thái «Đã hoàn», hoặc vận đơn EMS tương ứng báo hoàn / đã xác nhận hoàn trả shop."""
    from app.models.order_shipment import EmsShippingRecord

    status_text = func.lower(func.coalesce(EmsShippingRecord.ems_status, ""))
    ems_return = exists().where(
        _ems_link_condition(),
        or_(
            EmsShippingRecord.shop_return_received_at.isnot(None),
            func.lower(func.coalesce(EmsShippingRecord.order_status, "")) == OrderStatus.RETURNED.value,
            and_(
                or_(*[status_text.like(f"%{m}%") for m in _EMS_RETURN_MARKERS]),
                func.lower(func.coalesce(EmsShippingRecord.cod_settlement_status, "")).notin_(
                    ["matched", "confirmed_full", "manual_confirmed"]
                ),
                func.lower(func.coalesce(EmsShippingRecord.ems_phase, "")).notin_(
                    ["delivered", "cod_collected", "cod_settled"]
                ),
            ),
        ),
    )
    return and_(
        Order.status != OrderStatus.CANCELLED.value,
        or_(Order.status == OrderStatus.RETURNED.value, ems_return),
    )


def all_orders_clause():
    """Tất cả đơn (cả đơn chưa gửi và đơn đã gửi): đã cọc hoặc không cần cọc, chưa huỷ."""
    from app.crud.order import awaiting_ship_clause

    return or_(awaiting_ship_clause(), shipped_orders_clause())


def purchase_stage_clause(stage: str):
    if stage == "all_orders":
        return all_orders_clause()
    if stage == "shipped":
        return shipped_orders_clause()
    if stage == "returned":
        return returned_orders_clause()
    if stage == "out_of_stock":
        from app.crud.order import ready_to_fulfill_clause

        return and_(
            ready_to_fulfill_clause(),
            Order.status.notin_([OrderStatus.CANCELLED.value, OrderStatus.PENDING.value]),
            exists().where(OrderItem.order_id == Order.id, OrderItem.purchase_status == "out_of_stock"),
        )
    item_of_order = OrderItem.order_id == Order.id
    active = _item_active_clause()
    purchased = _item_purchased_clause()
    has_unpurchased = exists().where(item_of_order, active, ~purchased)
    has_unreceived = exists().where(item_of_order, active, OrderItem.received_at.is_(None))
    has_active = exists().where(item_of_order, active)
    base = china_open_orders_clause()
    if stage == "need_purchase":
        return and_(base, has_unpurchased)
    if stage == "purchased":
        return and_(base, exists().where(item_of_order, active, purchased))
    if stage == "has_tq_order":
        return and_(
            base,
            exists().where(item_of_order, active, ~_blank(OrderItem.tq_order_no)),
        )
    if stage == "no_tq_order":
        return and_(
            base,
            exists().where(item_of_order, active, _blank(OrderItem.tq_order_no)),
        )
    if stage == "no_tracking":
        return and_(
            base,
            exists().where(
                item_of_order,
                active,
                purchased,
                OrderItem.received_at.is_(None),
                _blank(OrderItem.tq_tracking_no),
            ),
        )
    if stage == "has_tracking":
        return and_(
            base,
            exists().where(item_of_order, active, ~_blank(OrderItem.tq_tracking_no)),
        )
    if stage == "waiting_arrival":
        return and_(
            base,
            exists().where(item_of_order, active, purchased, OrderItem.received_at.is_(None)),
        )
    if stage == "ready_to_ship":
        return and_(base, has_active, ~has_unreceived)
    raise PurchaseFlowError(f"Giai đoạn không hợp lệ: {stage}")


# ---------- Lọc ngày theo dữ liệu admin nhập (không theo ngày khách đặt) ----------

_VN_TZ = timezone(timedelta(hours=7))

DATE_BASIS_LABELS: Dict[str, str] = {
    "confirmed": "Ngày vào hàng chờ (xác nhận cọc / đơn)",
    "purchased": "Ngày bấm «Đã đặt»",
    "tq_order": "Ngày nhập mã đơn TQ",
    "tq_tracking": "Ngày nhập mã VC TQ",
    "received_full": "Ngày hàng về đủ",
    "shipped": "Ngày gửi EMS",
    "out_of_stock": "Ngày báo hết hàng",
    "returned": "Ngày xác nhận hoàn",
}
# Mốc ngày mặc định của từng mục giai đoạn.
STAGE_DATE_BASIS: Dict[str, str] = {
    "all_orders": "confirmed",
    "awaiting_ship": "confirmed",
    "need_purchase": "confirmed",
    "no_tq_order": "purchased",
    "purchased": "purchased",
    "no_tracking": "purchased",
    "waiting_arrival": "purchased",
    "has_tq_order": "tq_order",
    "has_tracking": "tq_tracking",
    "ready_to_ship": "received_full",
    "shipped": "shipped",
    "out_of_stock": "out_of_stock",
    "returned": "returned",
}
# Mốc theo từng dòng sản phẩm → chỉ hiện/xuất các SP có thao tác trong khoảng ngày.
ITEM_DATE_BASIS_COLUMNS: Dict[str, str] = {
    "purchased": "purchased_at",
    "tq_order": "tq_order_at",
    "tq_tracking": "tq_tracking_at",
    "out_of_stock": "out_of_stock_at",
}
TAG_BASIS_PREFIX = "tag:"


def _aware(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=_VN_TZ)
    return value


def _between(col, start: Optional[datetime], end: Optional[datetime]):
    conds = []
    if start is not None:
        conds.append(col >= start)
    if end is not None:
        conds.append(col <= end)
    return and_(col.isnot(None), *conds)


def _stamp_between(col, start: Optional[datetime], end: Optional[datetime]):
    from app.models.order import TAG_STAMP_FORMAT

    conds = [col.isnot(None)]
    if start is not None:
        conds.append(col >= start.astimezone(timezone.utc).strftime(TAG_STAMP_FORMAT))
    if end is not None:
        conds.append(col <= end.astimezone(timezone.utc).strftime(TAG_STAMP_FORMAT))
    return and_(*conds)


def validate_date_basis(basis: Optional[str]) -> Optional[str]:
    b = (basis or "").strip()
    if not b:
        return None
    if b.lower().startswith(TAG_BASIS_PREFIX):
        tag = normalize_tags([b[len(TAG_BASIS_PREFIX):]])
        if not tag:
            raise PurchaseFlowError("Mốc ngày theo tag không hợp lệ")
        return f"{TAG_BASIS_PREFIX}{tag[0]}"
    if b not in DATE_BASIS_LABELS:
        raise PurchaseFlowError(f"Mốc ngày lọc không hợp lệ: {b}")
    return b


def date_basis_clause(basis: str, date_from: Optional[datetime], date_to: Optional[datetime]):
    """Điều kiện «admin đã làm thao tác X trong khoảng ngày» cho mốc `basis`."""
    from app.models.order import tag_stamp_key
    from app.models.order_shipment import EmsShippingRecord

    b = validate_date_basis(basis)
    start, end = _aware(date_from), _aware(date_to)
    if b is None:
        return _between(Order.created_at, start, end)
    if b.startswith(TAG_BASIS_PREFIX):
        tag = b[len(TAG_BASIS_PREFIX):]
        key = tag_stamp_key(tag)
        clause = _stamp_between(Order.admin_tag_stamps[key].as_string(), start, end)
        if key == COD_EDITED_TAG_KEY:
            clause = or_(
                clause,
                exists().where(_ems_link_condition(), _between(EmsShippingRecord.cod_edited_at, start, end)),
            )
        elif key == PACKING_TAG_KEY:
            clause = or_(
                clause,
                exists().where(OrderItem.order_id == Order.id, _between(OrderItem.packing_at, start, end)),
            )
        return clause
    if b == "confirmed":
        return _between(func.coalesce(Order.deposit_paid_at, Order.confirmed_at, Order.created_at), start, end)
    if b in ITEM_DATE_BASIS_COLUMNS:
        col = getattr(OrderItem, ITEM_DATE_BASIS_COLUMNS[b])
        return exists().where(OrderItem.order_id == Order.id, _between(col, start, end))
    if b == "received_full":
        last_received = (
            select(func.max(OrderItem.received_at))
            .where(OrderItem.order_id == Order.id, _item_active_clause())
            .correlate(Order)
            .scalar_subquery()
        )
        return _between(last_received, start, end)
    if b == "shipped":
        return _between(Order.shipped_at, start, end)
    if b == "returned":
        return or_(
            _between(Order.returned_at, start, end),
            exists().where(
                EmsShippingRecord.order_id == Order.id,
                _between(EmsShippingRecord.shop_return_received_at, start, end),
            ),
        )
    raise PurchaseFlowError(f"Mốc ngày lọc không hợp lệ: {b}")


def item_matches_date_basis(
    it: OrderItem, basis: Optional[str], date_from: Optional[datetime], date_to: Optional[datetime]
) -> bool:
    col = ITEM_DATE_BASIS_COLUMNS.get((basis or "").strip())
    if not col or (date_from is None and date_to is None):
        return True
    val = _aware(getattr(it, col, None))
    if val is None:
        return False
    start, end = _aware(date_from), _aware(date_to)
    if start is not None and val < start:
        return False
    if end is not None and val > end:
        return False
    return True


def purchase_stage_counts(
    db: Session,
    date_from: Optional[datetime] = None,
    date_to: Optional[datetime] = None,
    order_channel: Optional[str] = None,
    external_source_id: Optional[int] = None,
) -> Dict[str, int]:
    """Số đơn từng mục; có khoảng ngày thì mỗi mục đếm theo mốc ngày admin nhập của mục đó."""
    from app.crud.order import awaiting_ship_clause, order_platform_clause

    has_range = date_from is not None or date_to is not None
    platform_clause = order_platform_clause(order_channel, external_source_id)

    def _count(stage: str, clause) -> int:
        q = db.query(func.count(Order.id)).filter(clause)
        if platform_clause is not None:
            q = q.filter(platform_clause)
        if has_range:
            q = q.filter(date_basis_clause(STAGE_DATE_BASIS[stage], date_from, date_to))
        return int(q.scalar() or 0)

    out = {st: _count(st, purchase_stage_clause(st)) for st in PURCHASE_STAGES}
    out["awaiting_ship"] = _count("awaiting_ship", awaiting_ship_clause())
    return out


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


def _recalculate_order_totals_for_active_items(order: Order) -> None:
    """Tính lại tổng tiền & tiền còn phải thu (COD) của đơn theo các dòng sản phẩm còn hiệu lực
    (loại bỏ các dòng đã đánh dấu hết hàng / lỗi / huỷ)."""
    items = list(order.items or [])
    if not items:
        return
    active = [it for it in items if (it.purchase_status or "") not in INACTIVE_PURCHASE_STATUSES]
    if not active:
        order.subtotal = Decimal("0.00")
        order.total_amount = Decimal("0.00")
        order.remaining_amount = Decimal("0.00")
        return

    subtotal = Decimal("0.00")
    for it in active:
        line = it.total_price
        if line is None:
            line = Decimal(str(it.unit_price or 0)) * max(1, int(it.quantity or 1))
        else:
            line = Decimal(str(line))
        if line > 0:
            subtotal += line
    subtotal = subtotal.quantize(Decimal("0.01"))
    ship = Decimal(str(order.shipping_fee or 0))
    discount = Decimal(str(order.discount_amount or 0))
    new_total = max(Decimal("0.00"), (subtotal + ship - discount).quantize(Decimal("0.01")))
    dep = Decimal(str(order.deposit_paid or 0))
    new_remaining = max(Decimal("0.00"), (new_total - dep).quantize(Decimal("0.01")))

    order.subtotal = subtotal
    order.total_amount = new_total
    order.remaining_amount = new_remaining


def _assert_items_allow_china_purchase_flow(
    items: Sequence[OrderItem],
    *,
    wants_purchased: bool,
    wants_tq_order: bool,
    wants_tq_tracking: bool,
    wants_received: bool,
) -> None:
    """Đơn Kho VN không đi luồng mua hàng TQ — phải đổi nguồn đơn sang Đặt TQ trước."""
    if not (wants_purchased or wants_tq_order or wants_tq_tracking or wants_received):
        return
    actions: List[str] = []
    if wants_tq_order:
        actions.append("mã đơn TQ")
    elif wants_purchased:
        actions.append("«Đã đặt»")
    if wants_tq_tracking:
        actions.append("mã VC TQ")
    if wants_received:
        actions.append("«Về kho»")
    action_label = " / ".join(actions) or "«Đã đặt»"
    for it in items:
        order = it.order
        src = (
            (getattr(order, "fulfillment_source", None) if order is not None else None)
            or getattr(it, "fulfillment_source", None)
            or "vietnam"
        ).strip().lower()
        if src != "china":
            code = (getattr(order, "order_code", None) if order is not None else None) or f"#{it.order_id}"
            raise PurchaseFlowError(
                f"Đơn {code} đang ở nguồn «Kho VN» nên không thể cập nhật {action_label} — "
                "hãy sửa nguồn kho đơn sang «Đặt TQ» trước."
            )


def update_items(
    db: Session,
    item_ids: Sequence[int],
    *,
    product_sku: Optional[str] = None,
    tq_order_no: Optional[str] = None,
    tq_tracking_no: Optional[str] = None,
    purchase_status: Optional[str] = None,
    received: Optional[bool] = None,
    purchased: Optional[bool] = None,
    packing: Optional[bool] = None,
) -> List[OrderItem]:
    """Cập nhật hàng loạt; tham số None = không đổi, chuỗi rỗng = xoá."""
    ids = sorted({int(i) for i in item_ids or []})
    if not ids:
        raise PurchaseFlowError("Chưa chọn dòng hàng nào")
    items = (
        db.query(OrderItem)
        .options(selectinload(OrderItem.order))
        .filter(OrderItem.id.in_(ids))
        .all()
    )
    if len(items) != len(ids):
        raise PurchaseFlowError("Có dòng hàng không tồn tại")
    if purchase_status is not None and purchase_status not in ITEM_PURCHASE_STATUSES:
        raise PurchaseFlowError("Trạng thái dòng hàng không hợp lệ")
    _assert_items_allow_china_purchase_flow(
        items,
        wants_purchased=purchased is True,
        wants_tq_order=tq_order_no is not None and bool(normalize_code(tq_order_no)),
        wants_tq_tracking=tq_tracking_no is not None and bool(normalize_code(tq_tracking_no)),
        wants_received=received is True,
    )
    now = _now()
    recalc_order_ids = set()
    packing_sync_order_ids = set()
    for it in items:
        if product_sku is not None:
            sku_val = str(product_sku).strip()[:100]
            it.product_sku_snapshot = sku_val or None
        if tq_order_no is not None:
            code = normalize_code(tq_order_no)
            it.tq_order_no = code or None
            if code and it.purchased_at is None:
                it.purchased_at = now
            if not code:
                it.purchased_at = None
        if purchased is not None:
            if purchased:
                it.purchased_at = it.purchased_at or now
            elif it.tq_order_no:
                raise PurchaseFlowError("Dòng đã có mã đơn TQ — xoá mã đơn TQ trước khi bỏ «đã mua»")
            else:
                it.purchased_at = None
        if tq_tracking_no is not None:
            it.tq_tracking_no = normalize_code(tq_tracking_no) or None
        if purchase_status is not None:
            old_inactive = (it.purchase_status or "") in INACTIVE_PURCHASE_STATUSES
            new_status = purchase_status or None
            new_inactive = (new_status or "") in INACTIVE_PURCHASE_STATUSES
            it.purchase_status = new_status
            if old_inactive != new_inactive and it.order_id is not None:
                recalc_order_ids.add(int(it.order_id))
            if new_inactive and it.packing_at is not None:
                it.packing_at = None
                if it.order_id is not None:
                    packing_sync_order_ids.add(int(it.order_id))
        if received is not None:
            it.received_at = (it.received_at or now) if received else None
        if packing is not None:
            if packing and it.packing_at is None:
                _assert_item_can_be_packed(db, it)
            it.packing_at = (it.packing_at or now) if packing else None
            if it.order_id is not None:
                packing_sync_order_ids.add(int(it.order_id))
    affected_order_ids = sorted({it.order_id for it in items if it.order_id is not None})
    if affected_order_ids:
        db.flush()
        need_order_load = sorted(recalc_order_ids | packing_sync_order_ids)
        if need_order_load:
            orders = (
                db.query(Order)
                .options(selectinload(Order.items))
                .filter(Order.id.in_(need_order_load))
                .all()
            )
            for order in orders:
                if order.id in recalc_order_ids:
                    _recalculate_order_totals_for_active_items(order)
                if order.id in packing_sync_order_ids:
                    any_packing = any(
                        x.packing_at is not None
                        and (x.purchase_status or "") not in INACTIVE_PURCHASE_STATUSES
                        for x in (order.items or [])
                    )
                    cur_tags = tags_from_db(order.admin_tags)
                    has_tag = any(t.strip().lower() == PACKING_TAG_KEY for t in cur_tags)
                    if any_packing and not has_tag:
                        cur_tags.append(PACKING_TAG_NAME)
                        order.admin_tags = tags_to_db(cur_tags)
                    elif not any_packing and has_tag:
                        order.admin_tags = tags_to_db(
                            [t for t in cur_tags if t.strip().lower() != PACKING_TAG_KEY]
                        )
            sync_packing_seq(
                db,
                sorted((o for o in orders if o.id in packing_sync_order_ids), key=lambda o: o.id),
            )
        db.query(Order).filter(Order.id.in_(affected_order_ids)).update(
            {Order.updated_at: now}, synchronize_session=False
        )
    db.flush()
    return items


def set_tracking_for_tq_orders(db: Session, pairs: Sequence[Dict[str, str]]) -> Dict[str, Any]:
    """Dán danh sách «mã đơn TQ → mã VC»: gán mã VC cho mọi dòng thuộc mã đơn TQ đó."""
    updated = 0
    not_found: List[str] = []
    affected_order_ids = set()
    now = _now()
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
            if it.order_id is not None:
                affected_order_ids.add(int(it.order_id))
            updated += 1
    if affected_order_ids:
        db.query(Order).filter(Order.id.in_(sorted(affected_order_ids))).update(
            {Order.updated_at: now}, synchronize_session=False
        )
    db.flush()
    return {"updated_items": updated, "not_found": not_found, "affected_order_ids": sorted(affected_order_ids)}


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


# ---------- Tag đơn (admin) ----------


def normalize_tags(raw: Sequence[str]) -> List[str]:
    """Bỏ trùng (không phân biệt hoa thường), cắt khoảng trắng; bỏ dấu phẩy vì dùng làm dấu phân cách."""
    out: List[str] = []
    seen = set()
    for t in raw or []:
        tag = re.sub(r"\s+", " ", str(t or "").replace(",", " ")).strip()
        if not tag:
            continue
        if len(tag) > MAX_TAG_LEN:
            raise PurchaseFlowError(f"Tag tối đa {MAX_TAG_LEN} ký tự")
        key = tag.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(tag)
    if len(out) > MAX_TAGS:
        raise PurchaseFlowError(f"Tối đa {MAX_TAGS} tag mỗi đơn")
    return out


def tags_to_db(tags: Sequence[str]) -> Optional[str]:
    return f",{','.join(tags)}," if tags else None


def tags_from_db(raw: Optional[str]) -> List[str]:
    return [t for t in str(raw or "").split(",") if t.strip()]


def recipient_info_missing(
    phone: Optional[str], address: Optional[str], name: Optional[str] = "x"
) -> List[str]:
    """Các thông tin nhận hàng còn thiếu (rỗng = đủ)."""
    missing: List[str] = []
    if not str(name or "").strip():
        missing.append("tên người nhận")
    if len(re.sub(r"\D", "", str(phone or ""))) < 9:
        missing.append("SĐT")
    if not str(address or "").strip():
        missing.append("địa chỉ")
    return missing


def sync_incomplete_info_tag(order: Order) -> bool:
    """Gắn tag «Chưa đủ thông tin» khi đơn thiếu tên / SĐT / địa chỉ; tự gỡ khi đã đủ. Trả True nếu đổi tag."""
    missing = recipient_info_missing(order.customer_phone, order.customer_address, order.customer_name)
    cur = tags_from_db(order.admin_tags)
    has = any(t.strip().lower() == INCOMPLETE_INFO_TAG_KEY for t in cur)
    if missing and not has:
        order.admin_tags = tags_to_db([*cur, INCOMPLETE_INFO_TAG_NAME])
        return True
    if not missing and has:
        order.admin_tags = tags_to_db([t for t in cur if t.strip().lower() != INCOMPLETE_INFO_TAG_KEY])
        return True
    return False


def tag_filter_clause(tag: str):
    t = normalize_tags([tag])
    if not t:
        return None
    low = t[0].lower()
    esc = low.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    tag_match = func.lower(func.coalesce(Order.admin_tags, "")).like(f"%,{esc},%", escape="\\")
    if low == COD_EDITED_TAG_KEY:
        from app.models.order_shipment import EmsShippingRecord

        ems_cod_edited = exists().where(
            _ems_link_condition(),
            EmsShippingRecord.cod_edited_at.isnot(None),
        )
        return or_(tag_match, ems_cod_edited)
    return tag_match


def set_order_tags(db: Session, order_id: int, tags: Sequence[str]) -> Order:
    order = db.query(Order).filter(Order.id == order_id).first()
    if order is None:
        raise PurchaseFlowError("Không tìm thấy đơn")
    clean = normalize_tags(tags)
    adds_packing = any(t.strip().lower() == PACKING_TAG_KEY for t in clean)
    if adds_packing and not _order_has_packing_tag(order):
        _assert_order_can_be_packed(db, order)
    order.admin_tags = tags_to_db(clean)
    if not adds_packing:
        for it in order.items or []:
            if it.packing_at is not None:
                it.packing_at = None
    sync_packing_seq(db, [order])
    db.flush()
    return order


def _order_has_packing_tag(order: Order) -> bool:
    return any(t.strip().lower() == PACKING_TAG_KEY for t in tags_from_db(order.admin_tags))


def _order_is_shipped(db: Session, order: Order) -> bool:
    """Đơn đang hiện «Đã gửi» (cùng điều kiện với nhãn trên bảng và shipped_orders_clause)."""
    status = getattr(order.status, "value", order.status) or ""
    if status in (OrderStatus.SHIPPING.value, OrderStatus.DELIVERED.value, OrderStatus.COMPLETED.value):
        return True
    if order.shipped_at is not None or (order.tracking_number or "").strip():
        return True
    return bool(db.query(Order.id).filter(Order.id == order.id, _ems_code_exists()).first())


def _assert_order_can_be_packed(db: Session, order: Order) -> None:
    status = getattr(order.status, "value", order.status) or ""
    if status == OrderStatus.RETURNED.value:
        raise PurchaseFlowError(f"Đơn {order.order_code} đã hoàn — không gắn «{PACKING_TAG_NAME}» được")
    if status == OrderStatus.CANCELLED.value:
        raise PurchaseFlowError(f"Đơn {order.order_code} đã huỷ — không gắn «{PACKING_TAG_NAME}» được")
    if _order_is_shipped(db, order):
        raise PurchaseFlowError(f"Đơn {order.order_code} đã gửi — không gắn «{PACKING_TAG_NAME}» được")


def _assert_item_can_be_packed(db: Session, item: OrderItem) -> None:
    if (item.purchase_status or "").strip():
        raise PurchaseFlowError(
            f"«{(item.product_name or '')[:40]}» đã hết hàng / lỗi / huỷ — không gắn «{PACKING_TAG_NAME}» được"
        )
    if item.order is not None:
        _assert_order_can_be_packed(db, item.order)


def clear_order_packing(order: Order) -> None:
    """Gỡ «Đang đóng hàng» khỏi đơn, từng dòng hàng và số gói."""
    cur_tags = tags_from_db(order.admin_tags)
    rem_tags = [t for t in cur_tags if t.strip().lower() != PACKING_TAG_KEY]
    if len(rem_tags) != len(cur_tags):
        order.admin_tags = tags_to_db(rem_tags)
    order.packing_seq = None
    order.packing_seq_date = None
    for it in order.items or []:
        if it.packing_at is not None:
            it.packing_at = None


def lock_package_numbers(db: Session) -> None:
    """Khoá cấp số gói tới hết transaction để 2 người gõ cùng lúc không trùng số (chỉ PostgreSQL)."""
    if db.get_bind().dialect.name == "postgresql":
        db.execute(select(func.pg_advisory_xact_lock(_PACKAGE_NUMBER_LOCK_KEY)))


def max_reserved_packing_seq(db: Session) -> int:
    """Số gói lớn nhất đang nằm trong kho chờ gửi, kể cả gói đóng dở từ hôm trước."""
    return int(
        db.query(func.max(Order.packing_seq)).filter(Order.shipped_at.is_(None)).scalar() or 0
    )


def _next_packing_seq(db: Session, day: date) -> int:
    """
    Số gói kế tiếp = lớn nhất (mã EMS đã cấp trong ngày, số các gói chưa gửi) + 1.

    Số đã ghi lên kiện hàng không bao giờ đổi: còn gói chưa gửi từ hôm trước thì đếm tiếp,
    chỉ về 1 khi sang ngày mới và trong kho không còn gói nào đang giữ số.
    """
    from app.services.purchase_ems_dispatch import used_ems_ref_numbers

    return max(max(used_ems_ref_numbers(db, day), default=0), max_reserved_packing_seq(db)) + 1


def sync_packing_seq(db: Session, orders: Sequence[Order]) -> None:
    """Cấp số gói cho đơn vừa vào «Đang đóng hàng»; xoá số khi đơn rời trạng thái này."""
    from app.services.purchase_ems_dispatch import vn_today

    for order in orders:
        if order is None:
            continue
        has_tag = _order_has_packing_tag(order)
        if has_tag and order.packing_seq is None:
            db.flush()
            lock_package_numbers(db)
            today = vn_today()
            order.packing_seq = _next_packing_seq(db, today)
            order.packing_seq_date = today
            db.flush()
        elif not has_tag and order.packing_seq is not None:
            order.packing_seq = None
            order.packing_seq_date = None


def _tag_counts(db: Session) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for (raw,) in db.query(Order.admin_tags).filter(Order.admin_tags.isnot(None)).all():
        for tag in tags_from_db(raw):
            counts[tag.lower()] = counts.get(tag.lower(), 0) + 1
    # Đồng bộ tự động số đơn «Sửa COD» với vận đơn đã sửa COD bên Vận chuyển EMS
    cod_clause = tag_filter_clause(COD_EDITED_TAG_NAME)
    if cod_clause is not None:
        counts[COD_EDITED_TAG_KEY] = int(
            db.query(func.count(Order.id)).filter(cod_clause).scalar() or 0
        )
    return counts


def list_tag_options(
    db: Session,
    date_from: Optional[datetime] = None,
    date_to: Optional[datetime] = None,
    order_channel: Optional[str] = None,
    external_source_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Tag có sẵn (luôn đảm bảo có bộ mặc định Sửa COD / Đã xác nhận / Đang đóng hàng) + số đơn đang gắn."""
    from app.crud.order import order_platform_clause
    from app.models.order_tag_option import OrderTagOption

    existing = db.query(OrderTagOption).all()
    by_lower = {r.name.strip().lower(): r for r in existing}
    changed = False
    max_order = max([r.sort_order for r in existing] or [-1])
    for i, name in enumerate(DEFAULT_TAG_OPTIONS):
        key = name.lower()
        row = by_lower.get(key)
        if row is None:
            max_order += 1
            db.add(OrderTagOption(name=name, sort_order=i if not existing else max_order))
            changed = True
        elif row.is_deleted:
            row.is_deleted = False
            row.name = name
            changed = True
    if changed:
        db.commit()
    rows = (
        db.query(OrderTagOption)
        .filter(OrderTagOption.is_deleted.is_(False))
        .order_by(OrderTagOption.sort_order.asc(), OrderTagOption.id.asc())
        .all()
    )
    platform_clause = order_platform_clause(order_channel, external_source_id)
    has_range = date_from is not None or date_to is not None
    if has_range or platform_clause is not None:
        counts = {}
        for r in rows:
            clause = tag_filter_clause(r.name)
            if clause is None:
                continue
            q = db.query(func.count(Order.id)).filter(clause)
            if platform_clause is not None:
                q = q.filter(platform_clause)
            if has_range:
                q = q.filter(date_basis_clause(f"{TAG_BASIS_PREFIX}{r.name}", date_from, date_to))
            counts[r.name.lower()] = int(q.scalar() or 0)
    else:
        counts = _tag_counts(db)
    return [
        {
            "id": r.id,
            "tag": r.name,
            "count": counts.get(r.name.lower(), 0),
        }
        for r in rows
    ]


def add_tag_option(db: Session, name: str) -> Dict[str, Any]:
    """Thêm tag vào danh sách. Tag đã thêm là cố định, không xoá được (chỉ gỡ khỏi từng đơn)."""
    from app.models.order_tag_option import OrderTagOption

    tags = normalize_tags([name])
    if not tags:
        raise PurchaseFlowError("Nhập tên tag")
    tag = tags[0]
    rows = db.query(OrderTagOption).all()
    for r in rows:
        if r.name.lower() == tag.lower():
            if not r.is_deleted:
                raise PurchaseFlowError(f"Đã có tag «{r.name}»")
            r.is_deleted = False
            r.name = tag
            db.flush()
            return {"id": r.id, "tag": r.name}
    row = OrderTagOption(name=tag, sort_order=max([r.sort_order for r in rows] or [0]) + 1)
    db.add(row)
    db.flush()
    return {"id": row.id, "tag": row.name}


# ---------- Xuất Excel danh sách đơn đặt và gửi ----------

_EXPORT_CHANNEL_LABELS = {
    "zalo": "Zalo",
    "facebook": "Facebook",
    "other": "Đơn ngoài",
    "nanoai": "NanoAI",
    "web": "Web",
}


def _export_item_status_label(order: Order, item: Optional[OrderItem]) -> str:
    if item is not None:
        ps = (item.purchase_status or "").strip()
        if ps == "out_of_stock":
            return "Hết hàng"
        if ps == "defect":
            return "Hàng lỗi"
        if ps == "cancelled":
            return "Khách huỷ"
    st = getattr(order.status, "value", order.status) or ""
    if st == OrderStatus.RETURNED.value:
        return "Đơn hoàn"
    if (
        st in (OrderStatus.SHIPPING.value, OrderStatus.DELIVERED.value, OrderStatus.COMPLETED.value)
        or order.shipped_at is not None
        or (order.tracking_number or "").strip()
    ):
        return "Đã gửi"
    if item is None:
        return "Chưa gửi"
    if item.received_at is not None:
        return "Về kho"
    if item.purchased_at is not None or (item.tq_order_no or "").strip():
        return "Đã đặt"
    return "Chưa đặt"


def _fmt_dt(dt: Optional[datetime]) -> str:
    if not dt:
        return ""
    try:
        return dt.astimezone().strftime("%d/%m/%Y %H:%M")
    except Exception:
        return dt.strftime("%d/%m/%Y %H:%M")


_ITEM_LEVEL_EXPORT_STAGES = {
    "need_purchase",
    "purchased",
    "has_tq_order",
    "no_tq_order",
    "no_tracking",
    "has_tracking",
    "waiting_arrival",
    "out_of_stock",
}


def _export_item_matches_stage(it: OrderItem, stage: str) -> bool:
    inactive = (it.purchase_status or "") in INACTIVE_PURCHASE_STATUSES
    has_tq_order = bool((it.tq_order_no or "").strip())
    is_purchased = it.purchased_at is not None or has_tq_order
    has_tracking = bool((it.tq_tracking_no or "").strip())
    if stage == "need_purchase":
        return not inactive and not is_purchased
    if stage == "purchased":
        return not inactive and is_purchased
    if stage == "has_tq_order":
        return not inactive and has_tq_order
    if stage == "no_tq_order":
        return not inactive and not has_tq_order
    if stage == "no_tracking":
        return not inactive and is_purchased and it.received_at is None and not has_tracking
    if stage == "has_tracking":
        return not inactive and has_tracking
    if stage == "waiting_arrival":
        return not inactive and is_purchased and it.received_at is None
    if stage == "out_of_stock":
        return (it.purchase_status or "") == "out_of_stock"
    return True


def _filter_export_items_for_order(
    order: Order,
    *,
    purchase_stage: Optional[str] = None,
    tag: Optional[str] = None,
    shop_name_chinese: Optional[str] = None,
    date_basis: Optional[str] = None,
    date_from: Optional[datetime] = None,
    date_to: Optional[datetime] = None,
) -> List[OrderItem]:
    all_items = list(order.items or [])
    if not all_items:
        return []
    date_item_filter = bool(
        (date_basis or "").strip() in ITEM_DATE_BASIS_COLUMNS and (date_from is not None or date_to is not None)
    )
    stages = [
        s.strip().lower()
        for s in str(purchase_stage or "").split(",")
        if s.strip().lower() in _ITEM_LEVEL_EXPORT_STAGES
    ]
    tag_keys = {t.strip().lower() for t in str(tag or "").split(",") if t.strip()}
    filter_packing = PACKING_TAG_KEY in tag_keys and any(
        getattr(x, "packing_at", None) is not None for x in all_items
    )
    shop_key = (shop_name_chinese or "").strip().lower()
    if not stages and not filter_packing and not shop_key and not date_item_filter:
        return all_items

    matched = all_items
    if date_item_filter:
        matched = [it for it in matched if item_matches_date_basis(it, date_basis, date_from, date_to)]
    if stages:
        strict = [it for it in matched if all(_export_item_matches_stage(it, st) for st in stages)]
        matched = (
            strict
            if (strict or len(stages) == 1)
            else [it for it in matched if any(_export_item_matches_stage(it, st) for st in stages)]
        )
    if filter_packing:
        matched = [it for it in matched if getattr(it, "packing_at", None) is not None]
    if shop_key:
        shop_matched = [
            it for it in matched if (it.shop_name_chinese or "").strip().lower() == shop_key
        ]
        if shop_matched:
            matched = shop_matched
    return matched


def _safe_excel_cell(val: Any) -> Any:
    """Chặn Excel Formula Injection (=, +, -, @, tab, CR/LF ở đầu ô văn bản)."""
    if not isinstance(val, str) or not val:
        return val
    if val[0] in ("=", "+", "-", "@", "\t", "\r", "\n"):
        return "'" + val
    return val


def export_purchase_orders_excel(
    orders: Sequence[Order],
    *,
    purchase_stage: Optional[str] = None,
    tag: Optional[str] = None,
    shop_name_chinese: Optional[str] = None,
    date_basis: Optional[str] = None,
    date_from: Optional[datetime] = None,
    date_to: Optional[datetime] = None,
) -> bytes:
    """Xuất danh sách đơn đặt & gửi ra file Excel (.xlsx), mỗi dòng 1 sản phẩm."""
    from io import BytesIO
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Don dat va gui"

    headers = [
        "STT",
        "Mã đơn",
        "Nguồn đơn",
        "Tuyến",
        "Ngày cọc / tạo",
        "Tên khách",
        "SĐT",
        "Địa chỉ",
        "Mã SP",
        "Tên sản phẩm",
        "Màu",
        "Size",
        "SL",
        "Link TQ",
        "Shop TQ",
        "Mã đơn TQ",
        "Mã vận chuyển TQ",
        "Trạng thái",
        "Tag",
        "Tổng đơn",
        "Đã cọc",
        "Cần thu (COD)",
        "Ghi chú khách",
        "Ghi chú nội bộ",
    ]
    ws.append(headers)

    header_fill = PatternFill(start_color="EA580C", end_color="EA580C", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF", size=10)
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    ws.row_dimensions[1].height = 24
    ws.freeze_panes = "A2"

    has_item_filter = bool(
        any(
            s.strip().lower() in _ITEM_LEVEL_EXPORT_STAGES
            for s in str(purchase_stage or "").split(",")
            if s.strip()
        )
        or (shop_name_chinese or "").strip()
        or PACKING_TAG_KEY in {t.strip().lower() for t in str(tag or "").split(",") if t.strip()}
        or (
            (date_basis or "").strip() in ITEM_DATE_BASIS_COLUMNS
            and (date_from is not None or date_to is not None)
        )
    )

    row_num = 1
    stt = 0
    for order in orders:
        items = _filter_export_items_for_order(
            order,
            purchase_stage=purchase_stage,
            tag=tag,
            shop_name_chinese=shop_name_chinese,
            date_basis=date_basis,
            date_from=date_from,
            date_to=date_to,
        )
        if has_item_filter and order.items and not items:
            continue
        channel = (
            (getattr(order, "external_source_name", None) or "").strip()
            or _EXPORT_CHANNEL_LABELS.get((order.order_channel or "web").strip().lower(), "Web")
        )
        route = "TQ" if (order.fulfillment_source or "").lower() == "china" else "VN"
        dt_str = _fmt_dt(order.deposit_paid_at or order.created_at)
        tags_str = ", ".join(tags_from_db(order.admin_tags))
        total_amt = float(order.total_amount or 0)
        dep_amt = float(order.deposit_paid or 0)
        cod_amt = max(0.0, total_amt - dep_amt)
        phone_str = str(order.customer_phone or "")

        row_items: List[Optional[OrderItem]] = items if items else [None]
        for idx, it in enumerate(row_items):
            stt += 1
            row_num += 1
            is_first = idx == 0
            status_label = _export_item_status_label(order, it)
            if (
                it is not None
                and getattr(it, "packing_at", None) is not None
                and status_label not in ("Đã gửi", "Đơn hoàn", "Hết hàng", "Hàng lỗi", "Khách huỷ")
            ):
                status_label = "Đang đóng hàng"
            row_values = [
                stt,
                _safe_excel_cell(order.order_code or ""),
                _safe_excel_cell(channel),
                route,
                dt_str,
                _safe_excel_cell(order.customer_name or ""),
                _safe_excel_cell(phone_str),
                _safe_excel_cell(order.customer_address or ""),
                _safe_excel_cell((it.product_sku or "") if it else ""),
                _safe_excel_cell((it.product_name or "") if it else ""),
                _safe_excel_cell((it.selected_color_name or it.selected_color or "") if it else ""),
                _safe_excel_cell((it.selected_size or "") if it else ""),
                int(it.quantity or 0) if it else 0,
                _safe_excel_cell((it.product_url or "") if it else ""),
                _safe_excel_cell((it.shop_name_chinese or "") if it else ""),
                _safe_excel_cell((it.tq_order_no or "") if it else ""),
                _safe_excel_cell((it.tq_tracking_no or "") if it else ""),
                status_label,
                _safe_excel_cell(tags_str) if is_first else "",
                total_amt if is_first else None,
                dep_amt if is_first else None,
                cod_amt if is_first else None,
                _safe_excel_cell(order.customer_note or "") if is_first else "",
                _safe_excel_cell(
                    "\n".join(
                        p.strip()
                        for p in (getattr(order, "purchase_note", None), order.admin_notes)
                        if p and str(p).strip()
                    )
                )
                if is_first
                else "",
            ]
            ws.append(row_values)

            # Giữ SĐT / mã đơn TQ / mã VC dạng text để Excel không làm mất số 0 đầu hoặc chuyển thành số mũ
            for text_col in (7, 9, 16, 17):
                ws.cell(row=row_num, column=text_col).number_format = "@"
            for money_col in (20, 21, 22):
                c = ws.cell(row=row_num, column=money_col)
                if c.value is not None:
                    c.number_format = "#,##0"
            ws.cell(row=row_num, column=1).alignment = Alignment(horizontal="center")
            ws.cell(row=row_num, column=4).alignment = Alignment(horizontal="center")
            ws.cell(row=row_num, column=13).alignment = Alignment(horizontal="center")

    col_widths = [
        6, 14, 11, 7, 17, 22, 15, 34, 16, 32, 12, 8, 6, 36, 22, 20, 20, 14, 18, 14, 14, 15, 22, 26,
    ]
    for idx, width in enumerate(col_widths, start=1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(idx)].width = width

    if row_num >= 1:
        ws.auto_filter.ref = f"A1:{openpyxl.utils.get_column_letter(len(headers))}{row_num}"

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()
