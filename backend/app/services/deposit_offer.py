"""Ưu đãi cọc sớm: trừ vào tiền còn lại khi nhận hàng, KHÔNG đổi tiền cọc / QR SePay."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import ROUND_DOWN, Decimal
from typing import Optional, Sequence

from sqlalchemy.orm import Session

from app.models.order import DepositType, Order
from app.services.order_discounts import max_order_discount_amount

# Ngân hàng / webhook báo chậm vài phút; admin xác nhận tay có thể sang hôm sau.
SEPAY_GRACE = timedelta(minutes=30)
ADMIN_GRACE = timedelta(hours=12)

INACTIVE_ITEM_STATUSES = {"cancelled", "out_of_stock"}


def _dec(value) -> Decimal:
    return Decimal(str(value or 0))


def _utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def is_full_payment(order: Order) -> bool:
    dt = getattr(order.deposit_type, "value", order.deposit_type)
    return dt == DepositType.PERCENT_100.value


def order_offer_bases(order: Order) -> tuple[Decimal, Decimal, Decimal]:
    """(tiền hàng nguyên giá được giảm, tổng giá gốc, tổng giá bán) — không tính hàng thanh lý kho."""
    from app.services.variant_sale_price import resolve_variant_quote
    from app.services.warehouse_clearance import is_warehouse_cart_product

    full = list_total = sale_total = Decimal("0")
    for item in order.items or []:
        if (item.purchase_status or "") in INACTIVE_ITEM_STATUSES:
            continue
        product = item.product
        # Không còn sản phẩm để đối chiếu giá gốc thì không dám coi là nguyên giá.
        if product is None or getattr(item, "is_warehouse_item", False) or is_warehouse_cart_product(product):
            continue
        qty = int(item.quantity or 0)
        unit = _dec(item.unit_price)
        base = _dec(product.price)
        quote = resolve_variant_quote(product, item.selected_color, item.selected_size)
        if quote and quote.get("price"):
            base = _dec(quote["price"])
        list_unit = max(base, unit)
        list_total += list_unit * qty
        sale_total += unit * qty
        if unit >= base - 1:
            full += unit * qty
    return full, list_total, sale_total


def offer_promotion_open(db: Session, promotion, *, now: Optional[datetime] = None) -> bool:
    """Admin đã đặt hạn hoặc số lượt cho mã ưu đãi cọc thì phải tôn trọng."""
    from app.models.promotion import PromotionUsage

    if not promotion or not promotion.is_active:
        return False
    current = _utc(now or datetime.now(timezone.utc))
    if promotion.valid_from and current < _utc(promotion.valid_from):
        return False
    if promotion.valid_to and current > _utc(promotion.valid_to):
        return False
    if promotion.usage_limit is not None:
        used = db.query(PromotionUsage).filter(PromotionUsage.promotion_id == promotion.id).count()
        return used < promotion.usage_limit
    return True


def quote_group_offer(orders: Sequence[Order], promotion) -> dict[int, Decimal]:
    """Chia ưu đãi cho các đơn cùng lần mua; trần tiền tính CHUNG cả nhóm."""
    from app.crud.promotion import calculate_percent_discount

    if not promotion or not promotion.is_active or not orders:
        return {}
    if any(is_full_payment(o) or _dec(o.discount_amount) > 0 for o in orders):
        return {}
    bases: dict[int, Decimal] = {}
    list_total = sale_total = Decimal("0")
    for order in orders:
        full, lst, sale = order_offer_bases(order)
        bases[order.id] = full
        list_total += lst
        sale_total += sale
    base_total = sum(bases.values(), Decimal("0"))
    if base_total <= 0:
        return {}
    budget = max(Decimal("0"), max_order_discount_amount(list_total) - (list_total - sale_total))
    max_amount = promotion.max_discount_amount
    total = min(
        calculate_percent_discount(
            base_total,
            percent=_dec(promotion.discount_percent),
            max_discount=_dec(max_amount) if max_amount is not None else None,
        ),
        budget,
    )
    out: dict[int, Decimal] = {}
    for order in orders:
        share = (total * bases[order.id] / base_total).quantize(Decimal("1"), rounding=ROUND_DOWN)
        share = min(share, _dec(order.remaining_amount))
        if share > 0:
            out[order.id] = share
    return out


def active_offer_amount(order: Order, *, now: Optional[datetime] = None, grace: timedelta = timedelta(0)) -> Decimal:
    amount = _dec(getattr(order, "deposit_offer_amount", None))
    expires = getattr(order, "deposit_offer_expires_at", None)
    if amount <= 0 or not expires or getattr(order, "deposit_offer_applied_at", None):
        return Decimal("0")
    current = now or datetime.now(timezone.utc)
    return amount if _utc(current) <= _utc(expires) + grace else Decimal("0")


def _note_lapsed_offer(order: Order) -> None:
    """Khách được hứa giảm nhưng quá hạn: báo admin, vì COD sẽ thu đủ."""
    amount = _dec(getattr(order, "deposit_offer_amount", None))
    expires = getattr(order, "deposit_offer_expires_at", None)
    if amount <= 0 or not expires or getattr(order, "deposit_offer_applied_at", None):
        return
    until = _utc(expires).astimezone(timezone(timedelta(hours=7))).strftime("%H:%M %d/%m")
    amount_txt = f"{int(amount):,}".replace(",", ".")
    order.admin_notes = (order.admin_notes or "") + (
        f"\n[Ưu đãi cọc sớm] KHÔNG trừ {amount_txt} đ vì quá hạn {until}. "
        "Nếu khách đã chuyển đúng hạn, admin giảm tay."
    )


def apply_deposit_offer(
    db: Session,
    order: Order,
    received: Decimal,
    *,
    paid_at: Optional[datetime] = None,
    grace: timedelta = SEPAY_GRACE,
) -> Decimal:
    """Gọi NGAY TRƯỚC khi tính remaining lúc xác nhận cọc. Trả số tiền đã giảm (0 nếu không áp dụng)."""
    offer = active_offer_amount(order, now=paid_at, grace=grace)
    # Đơn đã có giảm giá (kể cả admin tự nhập) thì không cộng thêm.
    if is_full_payment(order) or _dec(order.discount_amount) > 0:
        return Decimal("0")
    if offer <= 0:
        _note_lapsed_offer(order)
        return Decimal("0")
    total = _dec(order.total_amount)
    offer = min(offer, total - _dec(received), max_order_discount_amount(_dec(order.subtotal)))
    if offer <= 0:
        return Decimal("0")

    order.discount_amount = offer
    order.total_amount = total - offer
    order.deposit_offer_applied_at = datetime.now(timezone.utc)
    amount_txt = f"{int(offer):,}".replace(",", ".")
    order.admin_notes = (order.admin_notes or "") + f"\n[Ưu đãi cọc sớm] Giảm {amount_txt} đ vào tiền khi nhận hàng"

    if order.user_id:
        from app.crud import promotion as crud_promotion
        from app.services.promotion_grants import PROMO_DEPOSIT

        promo = crud_promotion.get_promotion_by_code(db, PROMO_DEPOSIT)
        if promo:
            crud_promotion.record_promotion_usage(
                db, promotion=promo, user_id=order.user_id, order_id=order.id, discount_amount=offer
            )
    return offer
