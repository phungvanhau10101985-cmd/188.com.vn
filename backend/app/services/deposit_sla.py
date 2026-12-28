"""Đơn chờ cọc quá hạn: nhả giữ tồn kho VN và đánh dấu quá hạn. Email nhắc nằm ở customer_reminders."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
from typing import Any

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session, selectinload

from app.core.config import settings
from app.models.order import Order, OrderItem, OrderStatus
from app.services import affiliate_wallet as affiliate_svc
from app.services.deposit_offer import active_offer_amount
from app.services.warehouse_stock import release_warehouse_stock_for_order

logger = logging.getLogger(__name__)


def process_deposit_sla(db: Session, *, limit: int = 200) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    hold_cutoff = now - timedelta(hours=settings.VN_STOCK_HOLD_HOURS)
    overdue_cutoff = now - timedelta(hours=settings.DEPOSIT_OVERDUE_HOURS)

    due = (
        Order.status == OrderStatus.WAITING_DEPOSIT,
        or_(
            and_(Order.deposit_hold_overdue.is_(False), Order.created_at <= overdue_cutoff),
            and_(
                Order.fulfillment_source == "vietnam",
                Order.stock_hold_released_at.is_(None),
                Order.created_at <= hold_cutoff,
            ),
        ),
    )
    ids = [
        r[0]
        for r in db.query(Order.id)
        .filter(*due)
        .order_by(Order.created_at.asc())
        .limit(max(1, min(limit, 1000)))
        .all()
    ]
    overdue = released = cancelled = 0
    for order_id in ids:
        # Khoá từng đơn và xét lại điều kiện: khách có thể vừa cọc xong sau khi lấy danh sách.
        order = (
            db.query(Order)
            .options(selectinload(Order.items).selectinload(OrderItem.product))
            .filter(Order.id == order_id, *due)
            .populate_existing()
            .with_for_update(skip_locked=True, of=Order)
            .first()
        )
        if order is None:
            db.rollback()
            continue
        # Còn trong hạn ưu đãi cọc sớm: vẫn giữ hàng, chưa tính quá hạn, chưa huỷ.
        if active_offer_amount(order, now=now) > 0:
            db.rollback()
            continue
        is_vietnam = (order.fulfillment_source or "").lower() == "vietnam"
        created = order.created_at
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        if is_vietnam and order.stock_hold_released_at is None and created <= hold_cutoff:
            release_warehouse_stock_for_order(db, order)
            order.stock_hold_released_at = now
            released += 1
        if created <= overdue_cutoff and not order.deposit_hold_overdue:
            order.deposit_hold_overdue = True
            overdue += 1
            # Tự hủy (mặc định tắt) chỉ dành cho đơn hàng Việt Nam, như trước đây.
            if settings.AUTO_CANCEL_EXPIRED_DEPOSIT and is_vietnam:
                order.status = OrderStatus.CANCELLED
                order.cancelled_at = now
                order.cancelled_reason = "Tự động hủy do quá hạn đặt cọc"
                affiliate_svc.handle_order_status_change(
                    db,
                    order,
                    OrderStatus.WAITING_DEPOSIT.value,
                    OrderStatus.CANCELLED.value,
                )
                cancelled += 1
        db.commit()

    return {
        "ok": True,
        "checked": len(ids),
        "overdue": overdue,
        "stock_released": released,
        "cancelled": cancelled,
    }
