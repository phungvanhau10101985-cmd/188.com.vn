"""
Nhắc cọc khi sắp hết sale — cron gọi 10–15 phút/lần (gộp trong /promotions/cron/customer-reminders).

Đối tượng: khách ĐẶT ĐƠN TRONG ĐỢT SALE đang chạy (lịch sale tháng hoặc sale dịp lễ) mà chưa cọc.
Hết sale thì giá sale không còn giữ, nên nhắc đúng 2 lần trước giờ kết thúc:
  - Lần 1: còn ≤ 3 tiếng.
  - Lần 2: còn ≤ 1 tiếng (gửi cả sau 21h vì sale thường hết lúc 23:59).
Cron lỡ lần 1 thì chỉ gửi lần 2, không gửi dồn 2 mail cùng lúc.

Chống trùng: nhật ký customer_reminder_logs (flow="sale_end", UNIQUE flow+subject_key+step), ghi TRƯỚC khi gửi.
Bỏ qua: khách đã hủy nhận tin, đã báo chuyển khoản chờ duyệt, đơn ngoại lệ cọc / đơn không đặt trên web,
khách vừa nhận một email nhắc khác trong 40 phút gần nhất.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload, selectinload

from app.core.config import settings
from app.models.customer_reminder import CustomerReminderLog as Log
from app.models.order import Order, OrderItem, OrderStatus, Payment, PaymentStatus
from app.services.customer_reminder_email import ReminderEmail, ReminderLine, render, vnd

logger = logging.getLogger(__name__)

FLOW = "sale_end"
VN_TZ = timezone(timedelta(hours=7))
# (còn lại tối đa, step) — xét từ mốc gần giờ hết sale nhất.
STAGES = ((timedelta(hours=1), 2), (timedelta(hours=3), 1))
STOP_BEFORE_END = timedelta(minutes=3)  # sát giờ hết sale: khách không kịp cọc, thôi gửi
SEND_FROM_HOUR = 8
RECENT_CONTACT = timedelta(minutes=40)
MAX_ATTEMPTS = 3
RUN_SECONDS = 80
SEND_GAP_SECONDS = 0.8


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _enabled() -> bool:
    return bool(getattr(settings, "SALE_END_REMINDERS_ENABLED", True))


@dataclass
class SaleWindow:
    label: str
    percent: float
    start: datetime  # UTC
    end: datetime  # UTC
    key: str  # định danh đợt sale trong nhật ký


@dataclass
class Plan:
    email: str
    name: str
    user_id: Optional[int]
    step: int
    subject_key: str
    orders: List[Order] = field(default_factory=list)


# ---------------------------------------------------------------- đợt sale đang chạy


def current_sale(db: Session, now: datetime) -> Optional[SaleWindow]:
    """Đợt sale đang active (không tính chế độ test của admin)."""
    from app.services import sale_calendar

    state = sale_calendar._resolve_sale_calendar_state_uncached(db, now=_utc(now).astimezone(VN_TZ), user=None)
    if not state or not state.enabled or not state.is_active or not state.active_start_at or not state.active_end_at:
        return None
    if float(state.discount_percent or 0) <= 0:
        return None
    start, end = _utc(state.active_start_at), _utc(state.active_end_at)
    label = (state.event_label or "Sale").strip()
    key = f"{state.kind or 'month'}:{start.astimezone(VN_TZ).date().isoformat()}:{end.astimezone(VN_TZ).date().isoformat()}"
    return SaleWindow(label=label, percent=float(state.discount_percent), start=start, end=end, key=key)


def due_step(sale: SaleWindow, now: datetime) -> Optional[int]:
    left = sale.end - _utc(now)
    if left <= STOP_BEFORE_END:
        return None
    for limit, step in STAGES:
        if left <= limit:
            return step
    return None


# ---------------------------------------------------------------- lập danh sách


def _done(log: Log) -> bool:
    return not (log.status == "failed" and int(log.attempts or 0) < MAX_ATTEMPTS)


def plan_sale_end(db: Session, sale: SaleWindow, step: int, now: datetime) -> List[Plan]:
    rows = (
        db.query(Order)
        .options(joinedload(Order.user), selectinload(Order.items))
        .filter(
            Order.status == OrderStatus.WAITING_DEPOSIT,
            Order.created_at >= sale.start,
            Order.created_at <= sale.end,
            func.coalesce(Order.deposit_paid, 0) <= 0,
            Order.deposit_paid_at.is_(None),
            Order.deposit_exception.is_(False),
            or_(Order.order_channel.is_(None), Order.order_channel.in_(("", "web"))),
        )
        .order_by(Order.created_at.desc(), Order.id.asc())
        .all()
    )
    if not rows:
        return []
    ids = [o.id for o in rows]
    reported = {
        r[0]
        for r in db.query(Payment.order_id)
        .filter(
            Payment.order_id.in_(ids),
            Payment.payment_type == "deposit",
            Payment.payment_status == PaymentStatus.PENDING,
        )
        .all()
    }
    by_email: Dict[str, List[Order]] = {}
    for order in rows:  # mới nhất trước
        email = (order.customer_email or (order.user.email if order.user else "") or "").strip().lower()
        if "@" not in email:
            continue
        by_email.setdefault(email, []).append(order)

    keys = {email: f"{FLOW}:{sale.key}:{email}"[:120] for email in by_email}
    logs: Dict[str, List[Log]] = {}
    key_list = list(keys.values())
    for i in range(0, len(key_list), 500):
        for row in db.query(Log).filter(Log.flow == FLOW, Log.subject_key.in_(key_list[i : i + 500])).all():
            logs.setdefault(row.subject_key, []).append(row)

    recent = {
        (r[0] or "").lower()
        for r in db.query(Log.email)
        .filter(
            Log.email.in_(list(by_email)),
            Log.flow != FLOW,
            Log.status == "sent",
            Log.sent_at >= _utc(now) - RECENT_CONTACT,
        )
        .all()
    }

    plans: List[Plan] = []
    for email, orders in by_email.items():
        if any(o.id in reported for o in orders) or email in recent:
            continue
        key = keys[email]
        done_steps = {l.step for l in logs.get(key, []) if _done(l)}
        # Đã nhận lần 2 thì thôi; đang ở mốc lần 1 mà đã nhận lần 1 cũng thôi.
        if step in done_steps or (step == 1 and 2 in done_steps):
            continue
        head = orders[0]
        plans.append(
            Plan(
                email=email,
                name=head.customer_name or (head.user.full_name if head.user else "") or "",
                user_id=head.user_id,
                step=step,
                subject_key=key,
                orders=orders,
            )
        )
    return plans


# ---------------------------------------------------------------- nội dung


def _end_label(sale: SaleWindow, now: datetime) -> str:
    end_vn = sale.end.astimezone(VN_TZ)
    day = "hôm nay" if end_vn.date() == _utc(now).astimezone(VN_TZ).date() else f"ngày {end_vn:%d/%m}"
    return f"{end_vn:%H:%M} {day}"


def build_email(db: Session, sale: SaleWindow, plan: Plan, now: datetime) -> ReminderEmail:
    from app.services.email_service import _frontend_origin

    orders = plan.orders
    head = orders[0]
    codes = ", ".join(o.order_code or f"#{o.id}" for o in orders)
    until = _end_label(sale, now)
    pct = f"{sale.percent:g}%"
    path = f"/account/orders/{head.id}/deposit" if len(orders) == 1 else "/account/orders"
    if plan.step == 2:
        subject = f"⏰ Còn chưa đầy 1 tiếng! {sale.label} kết thúc lúc {until} — đặt cọc đơn {codes}"
        intro = (
            f"Đơn {codes} bạn đặt trong {sale.label} (giảm {pct}) vẫn chưa được đặt cọc. "
            f"Chương trình kết thúc lúc {until}, sau giờ này giá sale không còn giữ. "
            "Đặt cọc ngay để giữ giá ưu đãi nhé!"
        )
    else:
        subject = f"⏰ {sale.label} sắp kết thúc lúc {until} — đặt cọc đơn {codes} để giữ giá sale"
        intro = (
            f"Đơn {codes} bạn đặt trong {sale.label} (giảm {pct}) đang chờ đặt cọc. "
            f"Chương trình kết thúc lúc {until}. Đặt cọc trước giờ này để giữ giá ưu đãi "
            "và để shop xử lý đơn sớm nhất nhé."
        )
    mail = ReminderEmail(
        subject=subject,
        name=plan.name,
        intro=intro,
        cta_label="Đặt cọc ngay" if len(orders) == 1 else "Xem đơn và đặt cọc",
        cta_url=(
            f"{_frontend_origin()}{path}?utm_source=email&utm_medium=reminder&utm_campaign=sale_end_{plan.step}"
        ),
        lines=[
            ReminderLine(
                name=i.product_name or "Sản phẩm",
                quantity=int(i.quantity or 1),
                price=int(i.unit_price or 0),
                image=i.product_image or "",
            )
            for o in orders
            for i in (o.items or [])
        ][:5],
        facts=[
            (f"Tiền cọc đơn {o.order_code or o.id}" if len(orders) > 1 else "Số tiền cọc", vnd(o.deposit_amount))
            for o in orders
        ],
        show_support=True,
        marketing=True,
    )
    if len(orders) == 1:
        try:
            from app.services import sepay as sepay_svc

            mail.facts.append(("Nội dung chuyển khoản", sepay_svc.build_transfer_content_for_order(head)))
            mail.qr_url = sepay_svc.resolve_deposit_qr_image_url(db, head) or ""
        except Exception:
            logger.debug("sale_end qr skip order=%s", head.id, exc_info=True)
    return mail


# ---------------------------------------------------------------- gửi


def _claim(db: Session, plan: Plan) -> Optional[Log]:
    row = (
        db.query(Log)
        .filter(Log.flow == FLOW, Log.subject_key == plan.subject_key, Log.step == plan.step)
        .first()
    )
    if row:
        if _done(row):
            return None
        row.status = "sending"
        row.attempts = int(row.attempts or 0) + 1
        db.commit()
        return row
    row = Log(
        flow=FLOW,
        subject_key=plan.subject_key,
        step=plan.step,
        user_id=plan.user_id,
        email=plan.email,
        order_id=plan.orders[0].id,
        variant="plain",
        is_backlog=0,
        status="sending",
        attempts=1,
        created_at=utcnow(),
    )
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return None
    return row


def _send_plan(db: Session, sale: SaleWindow, plan: Plan, now: datetime) -> str:
    from app.services.email_service import _skip_marketing_email, send_email

    if _skip_marketing_email(plan.email, kind="sale_end_reminder"):
        return "skipped"
    for order in plan.orders:  # khách có thể vừa cọc trong lúc cron chạy
        db.refresh(order, attribute_names=["status", "deposit_paid"])
        if order.status != OrderStatus.WAITING_DEPOSIT:
            return "skipped"
    log = _claim(db, plan)
    if log is None:
        return "skipped"
    log_id = log.id
    try:
        mail = build_email(db, sale, plan, now)
        text_body, html_body = render(mail, plan.email)
        db.commit()  # nhả kết nối DB trước khi chờ SMTP
        ok = send_email(plan.email, mail.subject, text_body, html_body, prevent_threading=True)
    except Exception:
        logger.exception("sale_end reminder failed step=%s log=%s", plan.step, log_id)
        db.rollback()
        ok = False
    db.query(Log).filter(Log.id == log_id).update(
        {"status": "sent", "sent_at": utcnow()} if ok else {"status": "failed"}, synchronize_session=False
    )
    db.commit()
    return "sent" if ok else "failed"


def _bulk_on_hold(db: Session) -> bool:
    try:
        from app.services.email_outbox import bulk_on_hold
    except ImportError:
        return False
    try:
        return bool(bulk_on_hold(db))
    except Exception:
        db.rollback()
        return False


def _mask(email: str) -> str:
    name, _, domain = email.partition("@")
    return f"{name[:3]}***@{domain}"


def run_sale_end_reminders(db: Session, *, dry_run: bool = False, now: Optional[datetime] = None) -> Dict[str, Any]:
    now = _utc(now or utcnow())
    out: Dict[str, Any] = {"enabled": _enabled(), "dry_run": dry_run, "sent": 0, "failed": 0, "skipped": 0}
    if not dry_run and not out["enabled"]:
        return {**out, "reason": "disabled"}
    sale = current_sale(db, now)
    if sale is None:
        return {**out, "reason": "no_active_sale"}
    out.update(sale=sale.label, sale_end=sale.end.astimezone(VN_TZ).isoformat())
    step = due_step(sale, now)
    if step is None:
        return {**out, "reason": "not_due"}
    out["step"] = step
    if now.astimezone(VN_TZ).hour < SEND_FROM_HOUR:
        return {**out, "reason": "quiet_hours"}
    if not dry_run and not settings.is_smtp_configured():
        return {**out, "reason": "smtp_not_configured"}

    plans = plan_sale_end(db, sale, step, now)
    out["planned"] = len(plans)
    if dry_run:
        return {**out, "sample": [{"email": _mask(p.email), "orders": [o.order_code for o in p.orders]} for p in plans[:30]]}

    started = time.monotonic()
    for plan in plans:
        if _bulk_on_hold(db):
            out["reason"] = "mail_throttled"
            break
        if time.monotonic() - started > RUN_SECONDS:
            out["reason"] = "time_budget"
            break
        result = _send_plan(db, sale, plan, now)
        out[result] += 1
        if result == "sent" and SEND_GAP_SECONDS:
            time.sleep(SEND_GAP_SECONDS)
    return out
