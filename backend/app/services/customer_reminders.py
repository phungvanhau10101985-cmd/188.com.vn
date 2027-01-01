"""
Nhắc khách tự động — cron gọi mỗi 15 phút.

Luồng giỏ (cart):     L1 sau 3h (không mã) → L2 sau 24h (10%, hạn 48h) → L3 ~12h trước khi mã hết hạn.
Luồng cọc (deposit):  L1 sau 1h (không giảm) → L2 sau 24h (10% nếu cọc trong 24h) → L3 ~42h (nhắc cuối).

Nguyên tắc: tối đa một ưu đãi / khách / 60 ngày tính chung hai luồng; chỉ gửi 8h–21h giờ VN;
nhóm đối chứng không nhận ưu đãi để đo hiệu quả; ghi nhật ký TRƯỚC khi gửi để không bao giờ gửi trùng.
"""

from __future__ import annotations

import hashlib
import logging
import time
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Sequence

from sqlalchemy import and_, func, or_, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload, selectinload

from app.core.config import settings
from app.models.cart import CartItem
from app.models.customer_reminder import CustomerReminderLog as Log
from app.models.order import Order, OrderItem, OrderStatus, Payment, PaymentStatus
from app.models.promotion import GrantStatus, UserPromotionGrant
from app.models.user import User
from app.services import promotion_grants as grant_svc
from app.services.customer_reminder_email import ReminderEmail, ReminderLine, render, vnd
from app.services.deposit_offer import (
    active_offer_amount,
    is_full_payment,
    offer_promotion_open,
    quote_group_offer,
)

logger = logging.getLogger(__name__)

VN_TZ = timezone(timedelta(hours=7))
SEND_FROM_HOUR, SEND_TO_HOUR = 8, 21

CART_STEP1 = timedelta(hours=3)
CART_STEP2 = timedelta(hours=24)
CART_STEP3_BEFORE = timedelta(hours=12)
CART_MAX_AGE = timedelta(days=30)
CART_STEP1_COOLDOWN = timedelta(days=7)

DEPOSIT_STEP1 = timedelta(hours=1)
DEPOSIT_STEP2 = timedelta(hours=24)
DEPOSIT_STEP3 = timedelta(hours=42)
DEPOSIT_STEP3_BEFORE = timedelta(hours=6)
DEPOSIT_FRESH = timedelta(days=7)
DEPOSIT_MAX_AGE = timedelta(days=30)
STEP_WINBACK = 9

OFFER_COOLDOWN = timedelta(days=60)
MIN_OFFER_VND = Decimal("10000")
MAX_ATTEMPTS = 3
RUN_SECONDS = 100
LOCK_KEY = 188_2026_12


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _vn_label(dt: datetime) -> str:
    return _utc(dt).astimezone(VN_TZ).strftime("%H:%M ngày %d/%m")


def in_send_window(now: datetime) -> bool:
    return SEND_FROM_HOUR <= _utc(now).astimezone(VN_TZ).hour < SEND_TO_HOUR


def last_call_due(expires_at: datetime, before: timedelta) -> datetime:
    """Giờ nhắc cuối trước hạn; rơi vào giờ nghỉ thì lùi về 20h tối trước đó."""
    due = (_utc(expires_at) - before).astimezone(VN_TZ)
    if due.hour >= SEND_TO_HOUR:
        due = due.replace(hour=20, minute=0, second=0, microsecond=0)
    elif due.hour < SEND_FROM_HOUR:
        due = (due - timedelta(days=1)).replace(hour=20, minute=0, second=0, microsecond=0)
    return due.astimezone(timezone.utc)


def is_holdout(email: str) -> bool:
    pct = int(settings.CUSTOMER_REMINDER_HOLDOUT_PERCENT)
    bucket = int(hashlib.md5(f"reminder:{email}".encode()).hexdigest()[:8], 16) % 100
    return bucket < pct


def _origin() -> str:
    from app.services.email_service import _frontend_origin

    return _frontend_origin()


@dataclass
class Plan:
    flow: str
    subject_key: str
    step: int
    email: str
    name: str
    user_id: Optional[int]
    backlog: bool = False
    orders: List[Order] = field(default_factory=list)
    items: List[CartItem] = field(default_factory=list)
    touched_at: Optional[datetime] = None
    prior: Optional[Log] = None  # nhật ký lần 2 (dùng cho lần 3)


# ---------------------------------------------------------------- truy vấn chung


def _logs_by(db: Session, flow: str, column, values: Sequence[Any]) -> Dict[Any, List[Log]]:
    out: Dict[Any, List[Log]] = defaultdict(list)
    vals = list(values)
    for i in range(0, len(vals), 500):
        for row in db.query(Log).filter(Log.flow == flow, column.in_(vals[i : i + 500])).all():
            out[getattr(row, column.key)].append(row)
    return out


def _done(log: Log) -> bool:
    """Lần gửi hỏng còn lượt thử lại thì coi như chưa gửi."""
    return not (log.status == "failed" and int(log.attempts or 0) < MAX_ATTEMPTS)


def recent_offer_exists(db: Session, plan: Plan, now: datetime) -> bool:
    who = [Log.email == plan.email]
    if plan.user_id:
        who.append(Log.user_id == plan.user_id)
    return (
        db.query(Log.id)
        .filter(
            or_(*who),
            Log.variant == "offer",
            Log.created_at >= now - OFFER_COOLDOWN,
            ~and_(Log.flow == plan.flow, Log.subject_key == plan.subject_key),
        )
        .first()
        is not None
    )


# ---------------------------------------------------------------- lập kế hoạch


def plan_cart(db: Session, now: datetime) -> List[Plan]:
    touched = func.max(func.coalesce(CartItem.updated_at, CartItem.created_at, CartItem.added_at))
    rows = (
        db.query(CartItem.user_id, touched)
        .filter(CartItem.user_id.isnot(None))
        .group_by(CartItem.user_id)
        .having(touched <= now - CART_STEP1)
        .having(touched >= now - CART_MAX_AGE)
        .order_by(touched.desc())
        .all()
    )
    if not rows:
        return []
    ids = [r[0] for r in rows]
    users = {u.id: u for u in db.query(User).filter(User.id.in_(ids), User.is_active.is_(True)).all()}
    logs = _logs_by(db, "cart", Log.user_id, ids)
    orders: Dict[int, List[Order]] = defaultdict(list)
    for uid, created, status in (
        db.query(Order.user_id, Order.created_at, Order.status)
        .filter(
            Order.user_id.in_(ids),
            Order.status != OrderStatus.CANCELLED,
            Order.created_at >= now - CART_MAX_AGE,
        )
        .all()
    ):
        orders[uid].append((_utc(created), status))

    plans: List[Plan] = []
    for uid, raw_touch in rows:
        user = users.get(uid)
        if not user:
            continue
        touch = _utc(raw_touch)
        age = now - touch
        # Đã đặt sau khi thêm giỏ, hoặc đang có đơn chờ cọc (luồng cọc sẽ nhắc).
        if any(created >= touch for created, _s in orders[uid]) or any(
            status == OrderStatus.WAITING_DEPOSIT and created >= now - DEPOSIT_FRESH
            for created, status in orders[uid]
        ):
            continue
        mine = [l for l in logs[uid] if _done(l)]
        step1 = max((_utc(l.created_at) for l in mine if l.step == 1), default=None)
        step2 = max(
            (l for l in mine if l.step == 2 and _utc(l.created_at) >= now - OFFER_COOLDOWN),
            key=lambda l: l.id,
            default=None,
        )
        key = f"cart:{uid}:{int(touch.timestamp())}"
        base = dict(flow="cart", email="", name=user.full_name or "", user_id=uid, touched_at=touch)

        if step2 is not None:
            key3 = f"cart:{uid}:after:{step2.id}"
            exp = _utc(step2.offer_expires_at) if step2.offer_expires_at else None
            if (
                step2.variant == "offer"
                and step2.status == "sent"
                and exp
                and last_call_due(exp, CART_STEP3_BEFORE) <= now < exp
                and not any(l.subject_key == key3 for l in mine)
            ):
                plans.append(Plan(subject_key=key3, step=3, prior=step2, **base))
                continue
            if exp and now < exp:
                continue

        fresh1 = step1 is not None and step1 >= now - CART_STEP1_COOLDOWN
        if age < CART_STEP2:
            if not fresh1:
                plans.append(Plan(subject_key=key, step=1, **base))
        elif step2 is None:
            if not fresh1:
                plans.append(Plan(subject_key=key, step=2, backlog=True, **base))
            elif now - step1 >= timedelta(hours=12):
                plans.append(Plan(subject_key=key, step=2, **base))
    for p in plans:
        p.email = (grant_svc._resolve_user_email(db, users[p.user_id]) or "").strip().lower()
    return [p for p in plans if p.email]


def _group_key(order: Order) -> str:
    return f"dep:{order.checkout_group_id or order.id}"


def plan_deposit(db: Session, now: datetime) -> List[Plan]:
    rows = (
        db.query(Order)
        .options(joinedload(Order.user), selectinload(Order.items).joinedload(OrderItem.product))
        .filter(
            Order.status == OrderStatus.WAITING_DEPOSIT,
            Order.created_at <= now - DEPOSIT_STEP1,
            Order.created_at >= now - DEPOSIT_MAX_AGE,
            func.coalesce(Order.deposit_paid, 0) <= 0,
            Order.deposit_exception.is_(False),
            or_(Order.order_channel.is_(None), Order.order_channel.in_(("", "web"))),
        )
        .order_by(Order.created_at.desc(), Order.id.asc())
        .all()
    )
    if not rows:
        return []
    ids = [o.id for o in rows]
    # Khách đã gửi form báo chuyển khoản, đang chờ admin duyệt → không nhắc nữa.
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
    groups: Dict[str, List[Order]] = {}
    for order in rows:
        groups.setdefault(_group_key(order), []).append(order)

    user_ids = {o.user_id for o in rows if o.user_id}
    bought: Dict[int, datetime] = {}
    if user_ids:
        for uid, latest in (
            db.query(Order.user_id, func.max(Order.created_at))
            .filter(
                Order.user_id.in_(user_ids),
                Order.status.notin_([OrderStatus.WAITING_DEPOSIT, OrderStatus.CANCELLED]),
            )
            .group_by(Order.user_id)
            .all()
        ):
            bought[uid] = _utc(latest)

    logs = _logs_by(db, "deposit", Log.subject_key, list(groups))
    plans: List[Plan] = []
    seen: set[str] = set()
    for key, orders in groups.items():  # mới nhất trước
        head = orders[0]
        email = (head.customer_email or (head.user.email if head.user else "") or "").strip().lower()
        if "@" not in email or email in seen:
            continue
        seen.add(email)  # mỗi khách chỉ nhắc lần mua mới nhất
        if any(o.id in reported for o in orders):
            continue
        created = min(_utc(o.created_at) for o in orders)
        if head.user_id and bought.get(head.user_id) and bought[head.user_id] > created:
            continue
        age = now - created
        done = {l.step: l for l in logs[key] if _done(l)}
        s1, s2, s3 = done.get(1), done.get(2), done.get(3)
        base = dict(
            flow="deposit",
            subject_key=key,
            email=email,
            name=head.customer_name or "",
            user_id=head.user_id,
            orders=orders,
        )
        # Hàng Việt Nam đã nhả giữ chỗ: có thể hết hàng, không gửi QR hay ưu đãi nữa.
        released = any(o.stock_hold_released_at for o in orders)
        if age >= DEPOSIT_FRESH or released:
            if not done:
                plans.append(Plan(step=STEP_WINBACK, backlog=True, **base))
        elif s2 is None:
            if age >= DEPOSIT_STEP2:
                if s1 is None:
                    plans.append(Plan(step=2, backlog=True, **base))
                elif now - _utc(s1.created_at) >= timedelta(hours=6):
                    plans.append(Plan(step=2, **base))
            elif s1 is None:
                plans.append(Plan(step=1, **base))
        elif s3 is None and s1 is not None and s2.status == "sent":
            if s2.offer_expires_at:
                exp = _utc(s2.offer_expires_at)
                if last_call_due(exp, DEPOSIT_STEP3_BEFORE) <= now < exp:
                    plans.append(Plan(step=3, prior=s2, **base))
            elif age >= DEPOSIT_STEP3 and now - _utc(s2.created_at) >= timedelta(hours=12):
                plans.append(Plan(step=3, prior=s2, **base))
    return plans


# ---------------------------------------------------------------- ưu đãi + nội dung


def _cart_pricing(db: Session, plan: Plan) -> tuple[Decimal, Decimal, Decimal]:
    """(tạm tính, giá gốc, phần nguyên giá) của hàng thường trong giỏ — không gồm thanh lý kho."""
    from app.services.warehouse_clearance import is_warehouse_cart_product, resolve_checkout_line_prices

    sub = lst = full = Decimal("0")
    for item in plan.items:
        if item.product is None or is_warehouse_cart_product(item.product):
            continue
        unit, base = resolve_checkout_line_prices(
            db,
            item.product,
            user_id=plan.user_id,
            selected_color=item.selected_color,
            selected_size=item.selected_size,
        )
        qty = int(item.quantity or 0)
        unit_d, base_d = Decimal(str(unit)), Decimal(str(base))
        sub += unit_d * qty
        lst += base_d * qty
        if unit_d >= base_d:
            full += unit_d * qty
    return sub, lst, full


def _cart_code_value(db: Session, plan: Plan, promo, pricing) -> Decimal:
    """Số tiền mã thực sự giảm thêm được; 0 nếu bị trần 15% hoặc hạng/sinh nhật đã lợi hơn."""
    from app.crud.promotion import FULL_PRICE_ONLY_CODES, calculate_percent_discount
    from app.services.order_discounts import apply_grand_discount_cap, calculate_order_discounts

    sub, lst, full = pricing
    if sub <= 0:
        return Decimal("0")
    raw = calculate_percent_discount(
        full if promo.code in FULL_PRICE_ONLY_CODES else sub,
        percent=Decimal(str(promo.discount_percent)),
        max_discount=Decimal(str(promo.max_discount_amount)) if promo.max_discount_amount is not None else None,
    )
    value, _b, _l, _c = apply_grand_discount_cap(
        list_subtotal=lst,
        site_sale_savings=max(Decimal("0"), lst - sub),
        welcome=raw,
        birthday=Decimal("0"),
        loyalty=Decimal("0"),
    )
    user = db.query(User).filter(User.id == plan.user_id).first()
    other = calculate_order_discounts(db, user=user, subtotal=sub, list_subtotal=lst).total_discount
    return value if value > other and value >= MIN_OFFER_VND else Decimal("0")


def _prepare_cart_offer(db: Session, plan: Plan, log: Log, now: datetime):
    """Trả (promotion, grant) để nhắc trong email lần 2, hoặc None."""
    from app.crud import promotion as crud_promotion

    if log.grant_id:  # thử gửi lại: dùng đúng mã đã cấp
        grant = db.query(UserPromotionGrant).filter(UserPromotionGrant.id == log.grant_id).first()
        if grant and grant.status == GrantStatus.ACTIVE.value:
            return grant.promotion, grant
        return None
    pricing = _cart_pricing(db, plan)
    user = db.query(User).filter(User.id == plan.user_id).first()

    # Khách còn mã tốt trong ví (vd WELCOME188) → nhắc mã đó, không tặng thêm.
    best = None
    for grant in (
        db.query(UserPromotionGrant)
        .filter(UserPromotionGrant.user_id == plan.user_id, UserPromotionGrant.status == GrantStatus.ACTIVE.value)
        .all()
    ):
        promo = grant.promotion
        if not promo or Decimal(str(promo.discount_percent)) < 10:
            continue
        if not crud_promotion.is_promotion_eligible(db, plan.user_id, promo, user=user, grant=grant)[0]:
            continue
        value = _cart_code_value(db, plan, promo, pricing)
        if value > 0 and (best is None or value > best[0]):
            best = (value, promo, grant)
    if best:
        log.variant, log.grant_id = "wallet", best[2].id
        return best[1], best[2]

    if is_holdout(plan.email):
        log.variant = "holdout"
        return None
    if recent_offer_exists(db, plan, now):
        return None
    promo = crud_promotion.get_promotion_by_code(db, grant_svc.PROMO_CART_ABANDON)
    if not promo or not promo.is_active or _cart_code_value(db, plan, promo, pricing) <= 0:
        return None
    grant = grant_svc.grant_voucher(
        db,
        user_id=plan.user_id,
        promo_code=promo.code,
        source="cart_abandon",
        skip_if_active=False,
        grant_message="Bạn còn sản phẩm trong giỏ — shop gửi ưu đãi để bạn hoàn tất đơn nhé.",
    )
    if not grant:
        return None
    log.variant, log.grant_id, log.offer_expires_at = "offer", grant.id, grant.expires_at
    return promo, grant


def _build_cart_email(db: Session, plan: Plan, log: Log, now: datetime) -> Optional[ReminderEmail]:
    plan.items = (
        db.query(CartItem)
        .options(joinedload(CartItem.product))
        .filter(CartItem.user_id == plan.user_id)
        .order_by(CartItem.id.desc())
        .all()
    )
    if not plan.items:
        return None
    lines = [
        ReminderLine(
            name=(i.product_name or (i.product.name if i.product else "") or "Sản phẩm"),
            quantity=int(i.quantity or 1),
            image=(i.product_image or (i.product.main_image if i.product else "") or ""),
        )
        for i in plan.items[:5]
    ]
    mail = ReminderEmail(
        subject="Bạn còn sản phẩm trong giỏ hàng · 188.com.vn",
        name=plan.name,
        intro="Sản phẩm bạn chọn vẫn đang ở trong giỏ hàng. Bạn có thể hoàn tất đơn bất cứ lúc nào.",
        cta_label="Xem giỏ hàng",
        cta_url=f"{_origin()}/cart?utm_source=email&utm_medium=reminder&utm_campaign=cart_{plan.step}",
        lines=lines,
        show_support=True,
        marketing=True,
    )
    offer = None
    if plan.step == 2:
        offer = _prepare_cart_offer(db, plan, log, now)
    elif plan.step == 3:
        grant = db.query(UserPromotionGrant).filter(UserPromotionGrant.id == plan.prior.grant_id).first()
        if not grant or grant.status != GrantStatus.ACTIVE.value:
            return None  # mã đã dùng
        offer = (grant.promotion, grant)
    if offer:
        promo, grant = offer
        percent = f"{float(promo.discount_percent):g}%"
        limit = f", tối đa {vnd(promo.max_discount_amount)}" if promo.max_discount_amount else ""
        scope = " cho sản phẩm chưa giảm giá" if promo.code == grant_svc.PROMO_CART_ABANDON else ""
        until = f" Hạn dùng đến {_vn_label(grant.expires_at)}." if grant.expires_at else ""
        mail.offer_title = f"Mã {promo.code}: giảm {percent}{limit}"
        mail.offer_detail = f"Áp dụng{scope}, không cộng dồn ưu đãi khác. Chọn mã ở trang giỏ hàng.{until}"
        if plan.step == 3:
            mail.subject = f"Mã giảm {percent} của bạn sắp hết hạn · 188.com.vn"
            mail.intro = f"Mã ưu đãi cho giỏ hàng của bạn sẽ hết hạn lúc {_vn_label(grant.expires_at)}."
        else:
            mail.subject = f"Tặng bạn mã giảm {percent} cho giỏ hàng · 188.com.vn"
            if log.variant == "wallet":
                mail.subject = f"Bạn còn mã giảm {percent} chưa dùng · 188.com.vn"
    return mail


def _live_offer(orders: Sequence[Order], now: datetime) -> Decimal:
    """Ưu đãi còn dùng được; khách đã đổi sang trả 100% thì không được giảm nên không nhắc tới."""
    return sum((active_offer_amount(o, now=now) for o in orders if not is_full_payment(o)), Decimal("0"))


def _prepare_deposit_offer(db: Session, plan: Plan, log: Log, now: datetime, suppressed: bool) -> Decimal:
    from app.crud import promotion as crud_promotion

    if log.offer_amount:  # thử gửi lại
        return _live_offer(plan.orders, now)
    promo = crud_promotion.get_promotion_by_code(db, grant_svc.PROMO_DEPOSIT)
    shares = quote_group_offer(plan.orders, promo) if offer_promotion_open(db, promo, now=now) else {}
    # Lần mua tách đơn mà một phần đã cọc/đã giảm thì không tặng thêm cho phần còn lại.
    group_id = plan.orders[0].checkout_group_id
    if shares and group_id:
        total_in_group = (
            db.query(func.count(Order.id))
            .filter(Order.checkout_group_id == group_id, Order.status != OrderStatus.CANCELLED)
            .scalar()
        )
        if total_in_group != len(plan.orders):
            shares = {}
    total = sum(shares.values(), Decimal("0"))
    if total < MIN_OFFER_VND or suppressed:
        return Decimal("0")
    if is_holdout(plan.email):
        log.variant = "holdout"
        return Decimal("0")
    if recent_offer_exists(db, plan, now):
        return Decimal("0")
    expires = now + timedelta(days=int(promo.grant_valid_days or 1))
    for order in plan.orders:
        if order.id in shares:
            order.deposit_offer_amount = shares[order.id]
            order.deposit_offer_expires_at = expires
        if order.stock_hold_expires_at and _utc(order.stock_hold_expires_at) < expires:
            order.stock_hold_expires_at = expires
    log.variant, log.offer_amount, log.offer_expires_at = "offer", total, expires
    return total


def _build_deposit_email(db: Session, plan: Plan, log: Log, now: datetime, suppressed: bool) -> ReminderEmail:
    from app.services import sepay as sepay_svc

    orders = plan.orders
    head = orders[0]
    codes = ", ".join(o.order_code or f"#{o.id}" for o in orders)
    origin = _origin()
    path = f"/account/orders/{head.id}/deposit" if len(orders) == 1 else "/account/orders"
    offer = Decimal("0")
    if plan.step == 2:
        offer = _prepare_deposit_offer(db, plan, log, now, suppressed)
    elif plan.step == 3:
        offer = _live_offer(orders, now)

    mail = ReminderEmail(
        subject=f"Nhắc đặt cọc đơn {codes} · 188.com.vn",
        name=plan.name,
        intro=f"Đơn {codes} đang chờ đặt cọc để shop bắt đầu xử lý. Nếu bạn vừa chuyển khoản, vui lòng bỏ qua email này.",
        cta_label="Đặt cọc ngay" if len(orders) == 1 else "Xem đơn và đặt cọc",
        cta_url=f"{origin}{path}?utm_source=email&utm_medium=reminder&utm_campaign=deposit_{plan.step}",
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
        show_support=plan.step != 1,
        marketing=offer > 0,
    )
    if len(orders) == 1:
        mail.facts.append(("Nội dung chuyển khoản", sepay_svc.build_transfer_content_for_order(head)))
        mail.qr_url = sepay_svc.resolve_deposit_qr_image_url(db, head) or ""
    if offer > 0:
        until = _vn_label(orders[0].deposit_offer_expires_at or now)
        mail.offer_title = f"Giảm {vnd(offer)} khi cọc trước {until}"
        mail.offer_detail = (
            "Số tiền cọc giữ nguyên. Phần giảm tự trừ vào tiền bạn trả khi nhận hàng, "
            "áp dụng khi đặt cọc một phần, không cộng dồn ưu đãi khác."
        )
        mail.subject = f"Giảm {vnd(offer)} cho đơn {codes} nếu cọc trước {until}"
        if plan.step == 3:
            mail.subject = f"Ưu đãi {vnd(offer)} cho đơn {codes} sắp hết hạn"
    elif plan.step == 3:
        mail.subject = f"Nhắc lần cuối: đơn {codes} chưa đặt cọc · 188.com.vn"
        mail.intro = f"Đây là lời nhắc cuối cho đơn {codes}. Bạn vẫn muốn mua thì đặt cọc giúp shop nhé."
    elif plan.step == STEP_WINBACK:
        mail.subject = f"Bạn còn muốn mua đơn {codes} không? · 188.com.vn"
        mail.intro = (
            f"Đơn {codes} vẫn chưa được đặt cọc. Giá và tồn kho có thể đã thay đổi, "
            "bạn nhắn shop kiểm tra lại trước khi chuyển khoản nhé."
        )
        # Đơn cũ: không đưa QR để khách khỏi chuyển tiền khi chưa kiểm tra lại hàng.
        mail.qr_url, mail.facts = "", []
        mail.cta_label = "Xem lại đơn"
        mail.cta_url = f"{origin}/account/orders/{head.id}?utm_source=email&utm_medium=reminder&utm_campaign=deposit_winback"
    return mail


# ---------------------------------------------------------------- gửi


def _claim(db: Session, plan: Plan) -> Optional[Log]:
    """Giữ chỗ trong nhật ký trước khi gửi; None nếu lượt này đã có tiến trình khác xử lý."""
    row = (
        db.query(Log)
        .filter(Log.flow == plan.flow, Log.subject_key == plan.subject_key, Log.step == plan.step)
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
        flow=plan.flow,
        subject_key=plan.subject_key,
        step=plan.step,
        user_id=plan.user_id,
        email=plan.email,
        order_id=plan.orders[0].id if plan.orders else None,
        is_backlog=1 if plan.backlog else 0,
        created_at=utcnow(),
    )
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return None
    return row


def _send_plan(db: Session, plan: Plan, now: datetime) -> str:
    from app.services.email_service import _skip_marketing_email, send_email

    suppressed = _skip_marketing_email(plan.email, kind=f"{plan.flow}_reminder")
    if suppressed and (plan.flow == "cart" or plan.step == STEP_WINBACK):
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
        mail = (
            _build_cart_email(db, plan, log, now)
            if plan.flow == "cart"
            else _build_deposit_email(db, plan, log, now, suppressed)
        )
        if mail is None:
            db.delete(log)
            db.commit()
            return "skipped"
        text_body, html_body = render(mail, plan.email)
        db.commit()  # nhả kết nối DB trước khi chờ SMTP
        ok = send_email(plan.email, mail.subject, text_body, html_body, prevent_threading=True)
    except Exception:
        logger.exception("customer reminder failed flow=%s step=%s log=%s", plan.flow, plan.step, log_id)
        db.rollback()
        ok = False
    db.query(Log).filter(Log.id == log_id).update(
        {"status": "sent", "sent_at": utcnow()} if ok else {"status": "failed"}, synchronize_session=False
    )
    db.commit()
    return "sent" if ok else "failed"


@contextmanager
def _single_runner(db: Session):
    """Khóa liên tiến trình (uvicorn 2 worker + cron chồng nhau). Kết nối riêng vì commit trả kết nối về pool."""
    bind = db.get_bind()
    if bind.dialect.name != "postgresql":
        yield True
        return
    with bind.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        got = bool(conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": LOCK_KEY}).scalar())
        try:
            yield got
        finally:
            if got:
                conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": LOCK_KEY})


def _mask(email: str) -> str:
    from app.crud.marketing_email import mask_email

    return mask_email(email)


def run_customer_reminders(
    db: Session,
    *,
    dry_run: bool = False,
    flows: Sequence[str] = ("deposit", "cart"),
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    now = now or utcnow()
    enabled = bool(settings.CUSTOMER_REMINDERS_ENABLED)
    out: Dict[str, Any] = {"enabled": enabled, "dry_run": dry_run, "sent": 0, "failed": 0, "skipped": 0}
    if not dry_run:
        if not enabled:
            return {**out, "reason": "disabled"}
        if not in_send_window(now):
            return {**out, "reason": "quiet_hours"}
        if not settings.is_smtp_configured():
            return {**out, "reason": "smtp_not_configured"}
        grant_svc.ensure_promotion_templates(db)

    def collect() -> List[Plan]:
        plans: List[Plan] = []
        if "deposit" in flows:
            plans += plan_deposit(db, now)
        if "cart" in flows:
            plans += plan_cart(db, now)
        # Nhắc đúng hẹn đi trước, hàng tồn đọng lấp chỗ còn lại.
        return sorted(plans, key=lambda p: p.backlog)

    if dry_run:
        plans = collect()
        counts: Dict[str, int] = defaultdict(int)
        for p in plans:
            counts[f"{p.flow}_{p.step}{'_backlog' if p.backlog else ''}"] += 1
        return {
            **out,
            "planned": len(plans),
            "counts": dict(counts),
            "sample": [
                {"flow": p.flow, "step": p.step, "backlog": p.backlog, "email": _mask(p.email)} for p in plans[:30]
            ],
        }

    with _single_runner(db) as got:
        if not got:
            return {**out, "reason": "already_running"}
        plans = collect()
        out["planned"] = len(plans)
        day_start = now.astimezone(VN_TZ).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
        backlog_left = int(settings.CUSTOMER_REMINDER_BACKLOG_PER_DAY) - (
            db.query(func.count(Log.id)).filter(Log.is_backlog == 1, Log.created_at >= day_start).scalar() or 0
        )
        started = time.monotonic()
        # Khách vừa nhận mail nhắc cọc sắp hết sale thì lượt này không nhắc thêm.
        contacted: set[str] = {
            (r[0] or "").lower()
            for r in db.query(Log.email)
            .filter(Log.flow == "sale_end", Log.status == "sent", Log.sent_at >= now - timedelta(minutes=40))
            .all()
        }
        from app.services.email_outbox import bulk_on_hold

        for plan in plans:
            if bulk_on_hold(db):  # nhà cung cấp đang chặn vì vượt hạn mức: nhường mail đơn hàng
                out["reason"] = "mail_throttled"
                break
            if out["sent"] + out["failed"] >= int(settings.CUSTOMER_REMINDER_MAX_PER_RUN):
                break
            if time.monotonic() - started > RUN_SECONDS:
                break
            if plan.email in contacted or (plan.backlog and backlog_left <= 0):
                continue
            result = _send_plan(db, plan, now)
            out[result] += 1
            if result != "skipped":
                contacted.add(plan.email)
                backlog_left -= 1 if plan.backlog else 0
    return out


def reminder_stats(db: Session, *, days: int = 30) -> List[Dict[str, Any]]:
    """Hiệu quả theo luồng / lần / nhóm: khách cọc hoặc đặt đơn trong 3 ngày sau email."""
    since = utcnow() - timedelta(days=days)
    logs = db.query(Log).filter(Log.status == "sent", Log.sent_at >= since).all()
    order_ids = [l.order_id for l in logs if l.flow == "deposit" and l.order_id]
    user_ids = [l.user_id for l in logs if l.flow == "cart" and l.user_id]
    paid = (
        {i: _utc(t) for i, t in db.query(Order.id, Order.deposit_paid_at).filter(Order.id.in_(order_ids)).all() if t}
        if order_ids
        else {}
    )
    placed: Dict[int, List[datetime]] = defaultdict(list)
    if user_ids:
        for uid, created in (
            db.query(Order.user_id, Order.created_at)
            .filter(Order.user_id.in_(user_ids), Order.created_at >= since, Order.status != OrderStatus.CANCELLED)
            .all()
        ):
            placed[uid].append(_utc(created))
    agg: Dict[tuple, Dict[str, int]] = defaultdict(lambda: {"sent": 0, "converted": 0})
    for l in logs:
        at = _utc(l.sent_at)
        end = at + timedelta(days=3)
        times = [paid[l.order_id]] if l.flow == "deposit" and l.order_id in paid else placed.get(l.user_id, [])
        if l.flow == "deposit" and l.order_id not in paid:
            times = []
        cell = agg[(l.flow, l.step, l.variant)]
        cell["sent"] += 1
        cell["converted"] += 1 if any(at <= t <= end for t in times) else 0
    return [
        {"flow": f, "step": s, "variant": v, **c, "rate": round(100 * c["converted"] / c["sent"], 1)}
        for (f, s, v), c in sorted(agg.items())
    ]
