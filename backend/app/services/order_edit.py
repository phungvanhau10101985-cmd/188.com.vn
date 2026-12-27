"""
Admin sửa đơn hàng (tên/SĐT/địa chỉ người nhận, sản phẩm, tiền…) và lưu lịch sử sửa.

- Mỗi lần lưu tạo một bản ghi `OrderRevision` gồm bản chụp đầy đủ đơn TRƯỚC và SAU khi sửa
  + danh sách thay đổi (cũ → mới) để xem lại bất cứ lúc nào; sửa được nhiều lần.
- Tiền: tổng = tiền hàng (dòng còn hiệu lực) + phí ship − giảm giá − ví affiliate;
  thu khi nhận hàng = tổng − đã cọc (hoặc − cần cọc nếu đơn cần cọc mà chưa cọc).
- Không đổi trạng thái đơn ở đây (dùng các nút trạng thái/cọc/hoàn có sẵn).
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import func
from sqlalchemy.orm import Session, selectinload

from app.models.order import (
    DepositType,
    Order,
    OrderItem,
    OrderRevision,
    OrderStatus,
    PaymentStatus,
)

INACTIVE_PURCHASE_STATUSES = ("out_of_stock", "cancelled")

ORDER_FIELD_LABELS: Dict[str, str] = {
    "customer_name": "Tên người nhận",
    "customer_phone": "SĐT người nhận",
    "customer_email": "Email",
    "customer_address": "Địa chỉ nhận hàng",
    "customer_note": "Ghi chú của khách",
    "fulfillment_source": "Nguồn kho",
    "subtotal": "Tiền hàng",
    "shipping_fee": "Phí ship",
    "discount_amount": "Giảm giá",
    "total_amount": "Tổng đơn",
    "deposit_amount": "Cần cọc",
    "deposit_paid": "Đã cọc",
    "remaining_amount": "Thu khi nhận hàng",
    "payment_status": "Thanh toán",
}

ITEM_FIELD_LABELS: Dict[str, str] = {
    "product_name": "Tên sản phẩm",
    "product_sku": "Mã SP (SKU)",
    "selected_size": "Size",
    "selected_color": "Màu",
    "quantity": "Số lượng",
    "unit_price": "Đơn giá",
    "total_price": "Thành tiền",
    "source_url": "Link Trung Quốc",
    "product_image": "Ảnh",
    "shop_name_chinese": "Shop TQ",
}

_MONEY_FIELDS = {
    "subtotal",
    "shipping_fee",
    "discount_amount",
    "total_amount",
    "deposit_amount",
    "deposit_paid",
    "remaining_amount",
    "unit_price",
    "total_price",
}


class OrderEditError(ValueError):
    pass


def _money(v: Any) -> Decimal:
    try:
        d = Decimal(str(v if v is not None else 0))
    except Exception:
        return Decimal("0.00")
    return d.quantize(Decimal("0.01"))


def _num(v: Any) -> float:
    return float(_money(v))


def _enum_val(v: Any) -> Optional[str]:
    if v is None:
        return None
    return str(getattr(v, "value", v))


def _clean(v: Any, max_len: Optional[int] = None) -> Optional[str]:
    if v is None:
        return None
    s = str(v).strip()
    if max_len:
        s = s[:max_len]
    return s or None


def _item_color(item: OrderItem) -> Optional[str]:
    return _clean(item.selected_color_name) or _clean(item.selected_color)


def snapshot_item(item: OrderItem) -> Dict[str, Any]:
    return {
        "id": item.id,
        "product_id": item.product_id,
        "product_name": item.product_name,
        "product_image": item.product_image,
        "product_sku": item.product_sku,
        "source_url": item.product_url,
        "shop_name_chinese": item.shop_name_chinese,
        "selected_size": _clean(item.selected_size),
        "selected_color": _item_color(item),
        "quantity": int(item.quantity or 0),
        "unit_price": _num(item.unit_price),
        "total_price": _num(item.total_price),
        "purchase_status": item.purchase_status or None,
        "tq_order_no": item.tq_order_no or None,
        "tq_tracking_no": item.tq_tracking_no or None,
    }


def build_order_snapshot(order: Order) -> Dict[str, Any]:
    """Bản chụp đầy đủ thông tin đơn (để xem lại đơn cũ)."""
    items = sorted(list(order.items or []), key=lambda it: (it.id or 0))
    return {
        "order_code": order.order_code,
        "customer_name": order.customer_name,
        "customer_phone": order.customer_phone,
        "customer_email": order.customer_email,
        "customer_address": order.customer_address,
        "customer_note": order.customer_note,
        "fulfillment_source": (order.fulfillment_source or "vietnam").strip().lower(),
        "subtotal": _num(order.subtotal),
        "shipping_fee": _num(order.shipping_fee),
        "discount_amount": _num(order.discount_amount),
        "wallet_amount_used": _num(order.wallet_amount_used),
        "total_amount": _num(order.total_amount),
        "requires_deposit": bool(order.requires_deposit),
        "deposit_amount": _num(order.deposit_amount),
        "deposit_paid": _num(order.deposit_paid),
        "remaining_amount": _num(order.remaining_amount),
        "status": _enum_val(order.status),
        "payment_status": _enum_val(order.payment_status),
        "items": [snapshot_item(it) for it in items],
    }


def _same(field: str, old: Any, new: Any) -> bool:
    if field in _MONEY_FIELDS:
        return _money(old) == _money(new)
    if isinstance(old, str) or isinstance(new, str):
        return (old or "").strip() == (new or "").strip()
    return old == new


def diff_snapshots(before: Dict[str, Any], after: Dict[str, Any]) -> List[Dict[str, Any]]:
    changes: List[Dict[str, Any]] = []
    for field, label in ORDER_FIELD_LABELS.items():
        old, new = before.get(field), after.get(field)
        if not _same(field, old, new):
            changes.append(
                {"scope": "order", "action": "changed", "field": field, "label": label, "old": old, "new": new}
            )

    old_items = {it["id"]: it for it in before.get("items") or []}
    new_items = {it["id"]: it for it in after.get("items") or []}
    for iid, old_it in old_items.items():
        if iid not in new_items:
            changes.append(
                {
                    "scope": "item",
                    "action": "removed",
                    "item_id": iid,
                    "item_name": old_it.get("product_name"),
                    "label": "Xoá sản phẩm",
                    "old": old_it,
                    "new": None,
                }
            )
            continue
        new_it = new_items[iid]
        for field, label in ITEM_FIELD_LABELS.items():
            if not _same(field, old_it.get(field), new_it.get(field)):
                changes.append(
                    {
                        "scope": "item",
                        "action": "changed",
                        "item_id": iid,
                        "item_name": new_it.get("product_name"),
                        "field": field,
                        "label": label,
                        "old": old_it.get(field),
                        "new": new_it.get(field),
                    }
                )
    for iid, new_it in new_items.items():
        if iid not in old_items:
            changes.append(
                {
                    "scope": "item",
                    "action": "added",
                    "item_id": iid,
                    "item_name": new_it.get("product_name"),
                    "label": "Thêm sản phẩm",
                    "old": None,
                    "new": new_it,
                }
            )
    return changes


# ---------------------------------------------------------------------------
# Tồn kho Việt Nam: giữ chỗ phải khớp số lượng sau khi sửa
# ---------------------------------------------------------------------------
def _reserved_not_deducted(item: OrderItem) -> bool:
    return item.warehouse_stock_reserved_at is not None and item.warehouse_stock_deducted_at is None


def _adjust_reserved(db: Session, product_id: Optional[int], delta: int) -> None:
    if not product_id or not delta:
        return
    from app.models.product import Product

    product = db.query(Product).filter(Product.id == int(product_id)).first()
    if product is None:
        return
    product.warehouse_reserved = max(0, int(getattr(product, "warehouse_reserved", 0) or 0) + int(delta))


def _release_item_reservation(db: Session, item: OrderItem) -> None:
    if _reserved_not_deducted(item):
        _adjust_reserved(db, item.product_id, -max(0, int(item.quantity or 0)))
        item.warehouse_stock_reserved_at = None


# ---------------------------------------------------------------------------
# Dòng sản phẩm
# ---------------------------------------------------------------------------
def _validate_line(idx: int, raw: Dict[str, Any]) -> Tuple[int, Decimal]:
    try:
        qty = int(raw.get("quantity") or 0)
    except (TypeError, ValueError):
        qty = 0
    if qty < 1:
        raise OrderEditError(f"Dòng {idx}: số lượng phải ≥ 1")
    unit = _money(raw.get("unit_price"))
    if unit < 0:
        raise OrderEditError(f"Dòng {idx}: đơn giá không hợp lệ")
    return qty, unit


def _apply_existing_item(db: Session, idx: int, item: OrderItem, raw: Dict[str, Any]) -> bool:
    """Cập nhật dòng có sẵn. Trả True nếu dòng cần giữ chỗ kho lại (đổi sản phẩm)."""
    from app.services.external_order import (
        detect_source_platform,
        lookup_product_for_sku,
        normalize_order_sku,
    )

    need_reserve = False
    name = _clean(raw.get("product_name"), 500)
    if "product_name" in raw and not name:
        raise OrderEditError(f"Dòng {idx}: thiếu tên sản phẩm")
    qty, unit = _validate_line(idx, raw)

    # Đổi mã SP → gắn lại sản phẩm web (nếu tra được)
    if raw.get("sku") is not None:
        new_sku = normalize_order_sku(str(raw.get("sku") or ""))
        old_sku = (item.product_sku or "").strip()
        if new_sku and new_sku.upper() != old_sku.upper():
            product = lookup_product_for_sku(db, new_sku)
            new_pid = product.id if product else None
            if new_pid != item.product_id:
                _release_item_reservation(db, item)
                item.product_id = new_pid
                item.product = product
                need_reserve = True
            item.product_sku_snapshot = new_sku
        elif not new_sku:
            item.product_sku_snapshot = None

    if name:
        item.product_name = name
    if "product_image" in raw:
        item.product_image = _clean(raw.get("product_image"), 500)
    if "source_url" in raw:
        url = _clean(raw.get("source_url"), 2000)
        item.source_url = url
        item.source_platform = detect_source_platform(url or "")
    if "shop_name_chinese" in raw:
        item.shop_name_chinese_snapshot = _clean(raw.get("shop_name_chinese"), 255)
    if "size" in raw:
        item.selected_size = _clean(raw.get("size"), 500)
    if "color" in raw:
        color = _clean(raw.get("color"), 500)
        if (color or "") != (_item_color(item) or ""):
            item.selected_color = color
            item.selected_color_name = color

    old_qty = int(item.quantity or 0)
    if qty != old_qty and _reserved_not_deducted(item) and not need_reserve:
        _adjust_reserved(db, item.product_id, qty - old_qty)
    item.quantity = qty
    item.unit_price = unit
    item.price = unit
    item.total_price = (unit * qty).quantize(Decimal("0.01"))
    return need_reserve


def _build_new_item(db: Session, idx: int, order: Order, raw: Dict[str, Any]) -> OrderItem:
    from app.services.external_order import (
        detect_source_platform,
        infer_size_from_sku,
        infer_source_url_from_sku,
        lookup_product_for_sku,
        normalize_order_sku,
    )

    code_raw = (raw.get("sku") or "").strip()
    product = lookup_product_for_sku(db, code_raw) if code_raw else None
    qty, unit = _validate_line(idx, raw)
    if unit <= 0 and product is not None:
        unit = _money(product.price)
    name = _clean(raw.get("product_name"), 500) or (_clean(product.name, 500) if product else None)
    if not name:
        raise OrderEditError(f"Dòng {idx}: thiếu tên sản phẩm")
    url = (
        _clean(raw.get("source_url"), 2000)
        or (_clean(product.link_default) if product else None)
        or infer_source_url_from_sku(code_raw)
    )
    image = _clean(raw.get("product_image"), 500) or (_clean(product.main_image, 500) if product else None)
    shop_cn = _clean(raw.get("shop_name_chinese"), 255) or (
        _clean(product.shop_name_chinese, 255) if product else None
    )
    color = _clean(raw.get("color"), 500)
    size = _clean(raw.get("size"), 500) or infer_size_from_sku(code_raw)
    return OrderItem(
        order_id=order.id,
        product_id=product.id if product else None,
        product_name=name,
        product_image=image,
        unit_price=unit,
        price=unit,
        quantity=qty,
        total_price=(unit * qty).quantize(Decimal("0.01")),
        selected_size=size,
        selected_color=color,
        selected_color_name=color,
        requires_deposit=False,
        deposit_amount=Decimal("0"),
        fulfillment_source=(order.fulfillment_source or "vietnam"),
        source_url=url,
        source_platform=detect_source_platform(url or ""),
        product_sku_snapshot=normalize_order_sku(code_raw, fallback_code=(product.code or "") if product else ""),
        shop_name_chinese_snapshot=shop_cn,
        is_warehouse_item=False,
    )


def _apply_items(db: Session, order: Order, items_in: List[Dict[str, Any]]) -> bool:
    if not items_in:
        raise OrderEditError("Đơn phải có ít nhất 1 sản phẩm")
    existing = {it.id: it for it in list(order.items or [])}
    seen: set[int] = set()
    for idx, raw in enumerate(items_in, start=1):
        iid = raw.get("id")
        if iid is None:
            continue
        iid = int(iid)
        if iid not in existing:
            raise OrderEditError(f"Dòng {idx}: sản phẩm #{iid} không thuộc đơn này")
        if iid in seen:
            raise OrderEditError(f"Dòng {idx}: sản phẩm #{iid} bị lặp")
        seen.add(iid)

    for iid, item in existing.items():
        if iid not in seen:
            _release_item_reservation(db, item)
            order.items.remove(item)

    need_reserve = False
    for idx, raw in enumerate(items_in, start=1):
        iid = raw.get("id")
        if iid is not None:
            need_reserve = _apply_existing_item(db, idx, existing[int(iid)], raw) or need_reserve
        else:
            order.items.append(_build_new_item(db, idx, order, raw))
            need_reserve = True
    return need_reserve


# ---------------------------------------------------------------------------
# Tiền
# ---------------------------------------------------------------------------
def _min_deposit_amount(db: Session) -> int:
    from app.crud.deposit_settings import DEFAULT_MIN_AMOUNT, get_min_amount

    try:
        return int(get_min_amount(db))
    except Exception:  # noqa: BLE001 — thiếu bảng cấu hình (test/legacy) → mặc định
        return int(DEFAULT_MIN_AMOUNT)


def _recalculate_money(
    db: Session,
    order: Order,
    *,
    totals_changed: bool,
    deposit_amount_in: Optional[Decimal],
    deposit_paid_in: Optional[Decimal],
) -> None:
    if totals_changed:
        subtotal = Decimal("0.00")
        for it in order.items or []:
            if (it.purchase_status or "") in INACTIVE_PURCHASE_STATUSES:
                continue
            subtotal += _money(it.total_price)
        subtotal = subtotal.quantize(Decimal("0.01"))
        ship = _money(order.shipping_fee)
        discount = _money(order.discount_amount)
        wallet = _money(order.wallet_amount_used)
        if discount > subtotal + ship:
            raise OrderEditError("Giảm giá không được lớn hơn tiền hàng + phí ship")
        order.subtotal = subtotal
        order.total_amount = max(Decimal("0.00"), (subtotal + ship - discount - wallet).quantize(Decimal("0.01")))

    total = _money(order.total_amount)
    old_paid = _money(order.deposit_paid)
    paid = old_paid
    status_val = _enum_val(order.status) or ""

    if deposit_paid_in is not None and _money(deposit_paid_in) != old_paid:
        paid = _money(deposit_paid_in)
        if paid < 0:
            raise OrderEditError("Số tiền đã cọc không hợp lệ")
        if old_paid > 0 and paid <= 0:
            raise OrderEditError("Muốn bỏ tiền cọc, dùng nút «Duyệt hoàn cọc» thay vì sửa về 0")
        if old_paid <= 0 and paid > 0 and status_val == OrderStatus.WAITING_DEPOSIT.value:
            raise OrderEditError("Đơn đang chờ cọc — dùng nút «Xác nhận cọc» để ghi nhận tiền cọc")
        order.deposit_paid = paid
        if old_paid <= 0 and paid > 0:
            order.requires_deposit = True
            order.deposit_paid_at = order.deposit_paid_at or datetime.now(timezone.utc)
            if _enum_val(order.payment_status) == PaymentStatus.PENDING.value:
                order.payment_status = PaymentStatus.DEPOSIT_PAID

    if deposit_amount_in is not None:
        dep = _money(deposit_amount_in)
        if dep < 0:
            raise OrderEditError("Số tiền cần cọc không hợp lệ")
        order.deposit_amount = dep
        order.requires_deposit = dep > 0 or paid > 0
    elif totals_changed and paid <= 0 and order.requires_deposit:
        pct = int(order.deposit_percentage or 0)
        dtype = _enum_val(order.deposit_type)
        goods = max(Decimal("0.00"), total - _money(order.shipping_fee))
        if pct >= 100 or dtype == DepositType.PERCENT_100.value:
            order.deposit_amount = total
        elif pct > 0:
            from app.crud.deposit_settings import apply_partial_deposit

            order.deposit_amount = min(total, apply_partial_deposit(goods, pct, _min_deposit_amount(db)))
    elif paid > 0 and _money(order.deposit_amount) <= 0:
        order.deposit_amount = paid

    if paid > 0:
        remaining = total - paid
    elif order.requires_deposit:
        remaining = total - _money(order.deposit_amount)
    else:
        remaining = total
    order.remaining_amount = max(Decimal("0.00"), remaining.quantize(Decimal("0.01")))


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------
def _load_order(db: Session, order_id: int) -> Optional[Order]:
    return (
        db.query(Order)
        .options(selectinload(Order.items).selectinload(OrderItem.product))
        .filter(Order.id == order_id)
        .first()
    )


_LOCKED_SOURCE_STATUSES = {
    OrderStatus.SHIPPING.value,
    OrderStatus.DELIVERED.value,
    OrderStatus.COMPLETED.value,
    OrderStatus.CANCELLED.value,
    OrderStatus.RETURNED.value,
}


def _order_is_locked_for_source_change(db: Session, order: Order) -> bool:
    st = _enum_val(order.status) or ""
    if st in _LOCKED_SOURCE_STATUSES:
        return True
    if order.shipped_at is not None or bool((order.tracking_number or "").strip()):
        return True
    from app.models.order_shipment import EmsShippingRecord

    has_ems = (
        db.query(EmsShippingRecord.id)
        .filter(
            EmsShippingRecord.order_id == order.id,
            func.length(func.trim(func.coalesce(EmsShippingRecord.ems_tracking_code, ""))) > 0,
        )
        .first()
    )
    return has_ems is not None


def _item_has_china_purchase_data(item: OrderItem) -> bool:
    return bool(
        item.purchased_at is not None
        or (item.tq_order_no or "").strip()
        or (item.tq_tracking_no or "").strip()
        or item.received_at is not None
    )


def _apply_fulfillment_source(db: Session, order: Order, raw_source: Any) -> Tuple[bool, bool]:
    """Đổi nguồn kho (china ↔ vietnam) cho đơn và toàn bộ dòng SP. Trả (changed, need_reserve)."""
    new_source = str(raw_source or "").strip().lower()
    if new_source not in ("china", "vietnam"):
        raise OrderEditError("Nguồn kho phải là «Đặt TQ» (china) hoặc «Kho VN» (vietnam)")
    old_source = (order.fulfillment_source or "vietnam").strip().lower()
    if new_source == old_source:
        return False, False
    if _order_is_locked_for_source_change(db, order):
        raise OrderEditError("Đơn đã gửi / hoàn / huỷ — không thể đổi nguồn kho")

    items = list(order.items or [])
    if new_source == "vietnam":
        if any(_item_has_china_purchase_data(it) for it in items):
            raise OrderEditError(
                "Đơn đã có dữ liệu đặt hàng TQ (Đã đặt / mã đơn TQ / mã VC / về kho) — "
                "xoá dữ liệu đặt TQ trước khi chuyển sang Kho VN"
            )
        from app.services.warehouse_clearance import is_warehouse_cart_product

        order.fulfillment_source = "vietnam"
        has_tracked_warehouse_item = False
        for it in items:
            it.fulfillment_source = "vietnam"
            if it.product is not None and (
                bool(it.is_warehouse_item) or is_warehouse_cart_product(it.product)
            ):
                has_tracked_warehouse_item = True
        return True, has_tracked_warehouse_item

    # vietnam → china
    if any(it.warehouse_stock_deducted_at is not None for it in items):
        raise OrderEditError("Đơn đã trừ tồn kho Việt Nam — không thể đổi sang Đặt TQ")
    for it in items:
        _release_item_reservation(db, it)
        it.fulfillment_source = "china"
        it.is_warehouse_item = False
    order.fulfillment_source = "china"
    return True, False


def edit_order(
    db: Session,
    order_id: int,
    payload: Dict[str, Any],
    *,
    admin_id: Optional[int],
    admin_name: Optional[str],
) -> Tuple[Order, OrderRevision]:
    """Sửa đơn + ghi một bản lịch sử. Caller chịu trách nhiệm commit/rollback."""
    order = _load_order(db, order_id)
    if order is None:
        raise OrderEditError("Không tìm thấy đơn hàng")

    before = build_order_snapshot(order)

    # --- Thông tin người nhận ---
    if "customer_name" in payload and payload["customer_name"] is not None:
        name = _clean(payload["customer_name"], 255)
        if not name:
            raise OrderEditError("Thiếu tên người nhận")
        order.customer_name = name
    if "customer_phone" in payload and payload["customer_phone"] is not None:
        phone = re.sub(r"[^0-9+]", "", str(payload["customer_phone"]))
        # Để trống = khách chưa cho SĐT (đơn tự gắn tag «Chưa đủ thông tin»)
        if phone and len(re.sub(r"\D", "", phone)) < 9:
            raise OrderEditError("Số điện thoại người nhận không hợp lệ")
        order.customer_phone = phone[:20]
    if "customer_email" in payload and payload["customer_email"] is not None:
        email = _clean(payload["customer_email"], 255)
        if email and not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
            raise OrderEditError("Email không hợp lệ")
        order.customer_email = email
    if "customer_address" in payload and payload["customer_address"] is not None:
        address = _clean(payload["customer_address"]) or ""
        order.customer_address = address
        order.shipping_address = address or None
    if "customer_note" in payload and payload["customer_note"] is not None:
        order.customer_note = _clean(payload["customer_note"])

    # --- Nguồn kho (đổi trước khi sửa sản phẩm để SP mới kế thừa đúng nguồn) ---
    source_changed = False
    need_reserve = False
    if "fulfillment_source" in payload and payload["fulfillment_source"] is not None:
        source_changed, source_need_reserve = _apply_fulfillment_source(
            db, order, payload["fulfillment_source"]
        )
        need_reserve = need_reserve or source_need_reserve

    # --- Sản phẩm & tiền ---
    totals_changed = False
    if payload.get("items") is not None:
        need_reserve = _apply_items(db, order, list(payload["items"])) or need_reserve
        totals_changed = True
    for field in ("shipping_fee", "discount_amount"):
        if payload.get(field) is not None:
            val = _money(payload[field])
            if val < 0:
                raise OrderEditError(f"{ORDER_FIELD_LABELS[field]} không hợp lệ")
            if val != _money(getattr(order, field)):
                setattr(order, field, val)
                totals_changed = True

    db.flush()
    _recalculate_money(
        db,
        order,
        totals_changed=totals_changed,
        deposit_amount_in=_money(payload["deposit_amount"]) if payload.get("deposit_amount") is not None else None,
        deposit_paid_in=_money(payload["deposit_paid"]) if payload.get("deposit_paid") is not None else None,
    )

    if need_reserve:
        from app.services.warehouse_stock import WarehouseStockError, reserve_warehouse_stock_for_order

        try:
            reserve_warehouse_stock_for_order(db, order)
        except WarehouseStockError as exc:
            raise OrderEditError(str(exc)) from exc

    if source_changed:
        from app.services import order_shipment_timeline as shipment_svc

        shipment_svc.ensure_shipment_timeline(db, order, force=True)

    db.flush()
    db.refresh(order)
    after = build_order_snapshot(order)
    changes = diff_snapshots(before, after)
    if not changes:
        raise OrderEditError("Không có thay đổi nào để lưu")

    from app.services.purchase_flow import sync_incomplete_info_tag

    sync_incomplete_info_tag(order)

    last_no = (
        db.query(func.coalesce(func.max(OrderRevision.revision_no), 0))
        .filter(OrderRevision.order_id == order.id)
        .scalar()
        or 0
    )
    revision = OrderRevision(
        order_id=order.id,
        revision_no=int(last_no) + 1,
        admin_id=admin_id,
        admin_name=_clean(admin_name, 255),
        reason=_clean(payload.get("reason"), 2000),
        changes=changes,
        snapshot_before=before,
        snapshot_after=after,
    )
    db.add(revision)
    order.processed_by = admin_id if admin_id is not None else order.processed_by
    order.updated_at = datetime.now(timezone.utc)
    db.flush()
    return order, revision


def list_revisions(db: Session, order_id: int) -> List[OrderRevision]:
    return (
        db.query(OrderRevision)
        .filter(OrderRevision.order_id == order_id)
        .order_by(OrderRevision.revision_no.desc(), OrderRevision.id.desc())
        .all()
    )
