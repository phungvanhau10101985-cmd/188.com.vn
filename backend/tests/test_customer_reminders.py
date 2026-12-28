"""Nhắc giỏ / nhắc cọc, quy tắc một ưu đãi và trần 15%."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.crud.promotion import PromoValidationError
from app.db.base import Base
from app.models.cart import Cart, CartItem
from app.models.customer_reminder import CustomerReminderLog as Log
from app.models.order import DepositType, Order, OrderItem, OrderStatus, Payment, PaymentMethod, PaymentStatus
from app.models.product import Product
from app.models.promotion import Promotion, PromotionUsage, UserPromotionGrant
from app.models.user import User
from app.services import customer_reminders as svc
from app.services import deposit_offer, order_discounts, promotion_grants

NOW = datetime(2026, 12, 28, 3, 0, tzinfo=timezone.utc)  # 10h sáng VN
D = Decimal


@pytest.fixture()
def db(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    names = [
        "users", "categories", "products", "carts", "cart_items", "orders", "order_items", "payments",
        "promotions", "user_promotion_grants", "promotion_usages", "customer_reminder_logs", "loyalty_tiers",
        "notifications", "marketing_email_suppressions", "email_outbox",
    ]
    Base.metadata.create_all(engine, tables=[Base.metadata.tables[n] for n in names])
    session = sessionmaker(bind=engine, autoflush=False)()
    promotion_grants.ensure_promotion_templates(session)

    monkeypatch.setattr(svc.settings, "CUSTOMER_REMINDERS_ENABLED", True)
    monkeypatch.setattr(svc.settings, "CUSTOMER_REMINDER_HOLDOUT_PERCENT", 0)
    monkeypatch.setattr(svc.settings, "is_smtp_configured", lambda: True)
    monkeypatch.setattr("app.services.email_service._skip_marketing_email", lambda *_a, **_k: False)
    monkeypatch.setattr("app.services.sepay.resolve_deposit_qr_image_url", lambda *_a: "https://qr.test/x.png")
    monkeypatch.setattr(promotion_grants, "_notify_grant", lambda *_a, **_k: None)
    monkeypatch.setattr(svc, "_cart_pricing", lambda _db, plan: plan_price["v"])
    monkeypatch.setattr(
        "app.services.birthday_discount.get_birthday_discount_for_user", lambda *_a: SimpleNamespace(active=False, percent=0)
    )
    monkeypatch.setattr(
        order_discounts, "get_birthday_discount_for_user", lambda *_a: SimpleNamespace(active=False, percent=0)
    )
    clock["t"] = NOW
    monkeypatch.setattr(svc, "utcnow", lambda: clock["t"])
    monkeypatch.setattr(promotion_grants, "_utc_now", lambda: clock["t"])
    plan_price["v"] = (D(1_000_000), D(1_000_000), D(1_000_000))
    yield session
    session.close()


clock = {"t": NOW}
plan_price = {"v": None}


@pytest.fixture()
def outbox(monkeypatch):
    sent = []
    monkeypatch.setattr(
        "app.services.email_service.send_email",
        lambda to, subject, text, html=None, **_k: sent.append((to, subject, text)) or True,
    )
    return sent


def run(db, at):
    clock["t"] = at
    return svc.run_customer_reminders(db, now=at)


def _user(db, uid=1, email="lan@example.com"):
    db.add(User(id=uid, email=email, full_name="Lan", phone=f"09000000{uid:02d}", is_active=True))
    db.commit()


def _product(db, pid=1, price=1_000_000):
    db.add(Product(id=pid, product_id=f"A{pid}", name="Váy", price=price, is_active=True))
    db.commit()


def _cart(db, at, uid=1):
    db.add(Cart(id=uid, user_id=uid))
    db.add(
        CartItem(cart_id=uid, user_id=uid, product_id=1, product_data={}, product_name="Váy", quantity=1,
                 unit_price=1, total_price=1, created_at=at, added_at=at)
    )
    db.commit()


def _order(db, oid=1, *, at=NOW, uid=1, price=1_000_000, group=None, discount=0, **kw):
    total = price - discount
    order = Order(
        id=oid, order_code=f"DH{oid}", user_id=uid, customer_name="Lan", customer_phone="09", customer_address="HN",
        customer_email="lan@example.com", subtotal=price, discount_amount=discount, total_amount=total,
        requires_deposit=True, deposit_type=kw.pop("deposit_type", DepositType.PERCENT_30), deposit_amount=total * 0.3,
        deposit_paid=0, remaining_amount=kw.pop("remaining", total * 0.7), status=kw.pop("status", OrderStatus.WAITING_DEPOSIT),
        checkout_group_id=group, created_at=at, fulfillment_source=kw.pop("source", "china"), order_channel="web", **kw,
    )
    order.items.append(
        OrderItem(product_id=1, product_name="Váy", unit_price=price, total_price=price, quantity=1, fulfillment_source="china")
    )
    db.add(order)
    db.commit()
    return order


# ---------------------------------------------------------------- một ưu đãi + trần 15%


@pytest.mark.parametrize(
    "lst,sale,code,bday,tier,expected",
    [
        (3_000_000, 0, 150_000, 0, 180_000, (0, 0, 180_000)),  # hạng lợi hơn mã
        (1_000_000, 0, 100_000, 0, 60_000, (100_000, 0, 0)),
        (1_000_000, 0, 0, 100_000, 60_000, (0, 100_000, 0)),
        (1_000_000, 100_000, 90_000, 0, 0, (50_000, 0, 0)),  # sale 10% + mã 9% → cắt còn đúng 15%
        (1_000_000, 200_000, 80_000, 0, 80_000, (0, 0, 0)),  # sale đã vượt trần
    ],
)
def test_single_offer_and_cap(lst, sale, code, bday, tier, expected):
    w, b, l, _ = order_discounts.pick_single_offer(
        list_subtotal=D(lst), site_sale_savings=D(sale), welcome=D(code), birthday=D(bday), loyalty=D(tier)
    )
    assert (w, b, l) == tuple(map(D, expected))
    assert sale >= lst * 0.15 or sale + w + b + l <= D(lst) * D("0.15")


def test_better_tier_keeps_code_unused(db, monkeypatch):
    _user(db)
    promotion_grants.grant_voucher(db, user_id=1, promo_code="CARTSAVE188", source="t")
    monkeypatch.setattr(order_discounts.crud_loyalty, "calculate_user_spend_6_months", lambda *_a: 1)
    monkeypatch.setattr(
        order_discounts.crud_loyalty, "get_tier_by_spend", lambda *_a: SimpleNamespace(discount_percent=10, name="L5")
    )
    monkeypatch.setattr("app.crud.promotion.datetime", SimpleNamespace(now=lambda _tz: NOW))
    out = order_discounts.calculate_order_discounts(
        db, user=db.get(User, 1), subtotal=D(3_000_000), promo_code="CARTSAVE188", full_price_subtotal=D(3_000_000)
    )
    assert out.total_discount == 300_000
    assert out.applied_promotion is None and not out.welcome_applied


def test_reminder_code_only_on_full_price_lines(db, monkeypatch):
    _user(db)
    promotion_grants.grant_voucher(db, user_id=1, promo_code="CARTSAVE188", source="t")
    monkeypatch.setattr("app.crud.promotion.datetime", SimpleNamespace(now=lambda _tz: NOW))
    calc = lambda full: order_discounts.calculate_order_discounts(  # noqa: E731
        db, user=db.get(User, 1), subtotal=D(950_000), list_subtotal=D(1_000_000), promo_code="CARTSAVE188",
        full_price_subtotal=D(full),
    )
    assert calc(500_000).total_discount == 50_000
    with pytest.raises(PromoValidationError):
        calc(0)


def test_admin_edits_survive_and_legacy_cartsave_upgrades_once(db):
    promo = db.query(Promotion).filter_by(code="CARTSAVE188").one()
    promo.description = promotion_grants.LEGACY_CARTSAVE_DESCRIPTION
    promo.discount_percent, promo.max_discount_amount = 5, 80000
    db.commit()
    promotion_grants.ensure_promotion_templates(db)
    assert (promo.discount_percent, promo.max_discount_amount) == (10, 150000)
    promo.discount_percent, promo.is_active = 7, False
    db.commit()
    promotion_grants.ensure_promotion_templates(db)
    assert promo.discount_percent == 7 and promo.is_active is False


# ---------------------------------------------------------------- luồng giỏ


def test_cart_flow_three_steps_then_stops(db, outbox):
    _user(db)
    _product(db)
    t0 = NOW
    _cart(db, t0)
    assert run(db, t0 + timedelta(hours=2))["sent"] == 0
    assert run(db, t0 + timedelta(hours=4))["sent"] == 1
    assert "CARTSAVE188" not in outbox[0][2]
    assert run(db, t0 + timedelta(hours=5))["sent"] == 0  # không gửi lặp
    assert run(db, t0 + timedelta(hours=25))["sent"] == 1
    assert "CARTSAVE188" in outbox[1][2] and "150.000đ" in outbox[1][2]
    exp = db.query(UserPromotionGrant).one().expires_at
    assert run(db, t0 + timedelta(hours=26))["sent"] == 0
    assert run(db, svc.last_call_due(exp, svc.CART_STEP3_BEFORE) + timedelta(minutes=5))["sent"] == 1
    assert "hết hạn" in outbox[2][1]
    for day in range(4, 29):
        run(db, t0 + timedelta(days=day))
    assert len(outbox) == 3


def test_cart_skips_when_ordered_or_waiting_deposit(db, outbox):
    _user(db)
    _product(db)
    _cart(db, NOW)
    _order(db, at=NOW - timedelta(minutes=30))
    plans = svc.plan_cart(db, NOW + timedelta(hours=4))
    assert plans == []


def test_cart_reuses_wallet_code_instead_of_new_grant(db, outbox, monkeypatch):
    _user(db)
    _product(db)
    _cart(db, NOW)
    promotion_grants.grant_voucher(db, user_id=1, promo_code="WELCOME188", source="signup")
    monkeypatch.setattr("app.crud.promotion.datetime", SimpleNamespace(now=lambda _tz: clock["t"]))
    run(db, NOW + timedelta(hours=4))
    run(db, NOW + timedelta(hours=25))
    assert "WELCOME188" in outbox[1][2]
    assert db.query(UserPromotionGrant).count() == 1


def test_cart_email_does_not_promise_code_when_cap_reached(db, outbox):
    _user(db)
    _product(db)
    _cart(db, NOW)
    plan_price["v"] = (D(850_000), D(1_000_000), D(0))
    run(db, NOW + timedelta(hours=4))
    run(db, NOW + timedelta(hours=25))
    assert len(outbox) == 2 and "Mã " not in outbox[1][2]
    assert db.query(UserPromotionGrant).count() == 0


def test_quiet_hours_disabled_and_dry_run_send_nothing(db, outbox, monkeypatch):
    _user(db)
    _product(db)
    _cart(db, NOW)
    night = NOW + timedelta(hours=12)  # 22h VN
    assert run(db, night)["reason"] == "quiet_hours"
    out = svc.run_customer_reminders(db, now=night, dry_run=True)
    assert out["counts"] == {"cart_1": 1}
    monkeypatch.setattr(svc.settings, "CUSTOMER_REMINDERS_ENABLED", False)
    assert run(db, NOW + timedelta(hours=4))["reason"] == "disabled"
    assert outbox == [] and db.query(Log).count() == 0


# ---------------------------------------------------------------- luồng cọc


def test_deposit_flow_offer_applied_once_and_deposit_unchanged(db, outbox):
    _user(db)
    _product(db)
    order = _order(db)
    assert run(db, NOW + timedelta(hours=2))["sent"] == 1
    assert "Giảm" not in outbox[0][2]
    t2 = NOW + timedelta(hours=25)
    assert run(db, t2)["sent"] == 1
    db.refresh(order)
    assert order.deposit_offer_amount == 100_000 and order.deposit_amount == 300_000
    assert "100.000đ" in outbox[1][1]
    exp = svc._utc(order.deposit_offer_expires_at)
    assert run(db, svc.last_call_due(exp, svc.DEPOSIT_STEP3_BEFORE) + timedelta(minutes=1))["sent"] == 1
    assert len(outbox) == 3

    got = deposit_offer.apply_deposit_offer(db, order, D(300_000), paid_at=exp - timedelta(hours=1))
    db.commit()
    assert got == 100_000
    assert order.total_amount == 900_000 and order.discount_amount == 100_000
    assert deposit_offer.apply_deposit_offer(db, order, D(300_000), paid_at=exp) == 0
    assert db.query(PromotionUsage).count() == 1


def test_deposit_offer_expired_or_already_discounted_not_applied(db):
    _user(db)
    _product(db)
    order = _order(db, deposit_offer_amount=100_000, deposit_offer_expires_at=NOW)
    late = NOW + timedelta(hours=1)
    assert deposit_offer.apply_deposit_offer(db, order, D(300_000), paid_at=late) == 0
    assert deposit_offer.apply_deposit_offer(
        db, order, D(300_000), paid_at=late, grace=deposit_offer.ADMIN_GRACE) == 100_000
    other = _order(db, 2, discount=50_000, deposit_offer_amount=100_000, deposit_offer_expires_at=NOW)
    assert deposit_offer.apply_deposit_offer(db, other, D(285_000), paid_at=NOW) == 0


def test_split_checkout_shares_one_cap(db):
    _user(db)
    _product(db, price=3_000_000)
    orders = [_order(db, 1, price=3_000_000, group="g"), _order(db, 2, price=3_000_000, group="g")]
    promo = db.query(Promotion).filter_by(code="DEPOSIT10").one()
    shares = deposit_offer.quote_group_offer(orders, promo)
    assert shares == {1: 75_000, 2: 75_000}


@pytest.mark.parametrize("case", ["discounted", "full_payment", "on_sale"])
def test_deposit_no_offer_cases_still_get_plain_email(db, outbox, case):
    _user(db)
    _product(db, price=2_000_000 if case == "on_sale" else 1_000_000)
    kw = {"discounted": {"discount": 60_000}, "full_payment": {"deposit_type": DepositType.PERCENT_100, "remaining": 0}}
    order = _order(db, **kw.get(case, {}))
    run(db, NOW + timedelta(hours=2))
    assert run(db, NOW + timedelta(hours=25))["sent"] == 1
    db.refresh(order)
    assert order.deposit_offer_amount is None and "khi cọc trước" not in outbox[1][2]


def test_one_offer_per_customer_across_flows(db, outbox):
    _user(db)
    _product(db)
    db.add(Log(flow="cart", subject_key="cart:1:0", step=2, user_id=1, email="lan@example.com", variant="offer",
               status="sent", created_at=NOW - timedelta(days=30)))
    db.commit()
    order = _order(db)
    run(db, NOW + timedelta(hours=2))
    run(db, NOW + timedelta(hours=25))
    db.refresh(order)
    assert len(outbox) == 2 and order.deposit_offer_amount is None


def test_deposit_skips_reported_transfer_and_later_purchase(db):
    _user(db)
    _user(db, 2, "b@example.com")
    _product(db)
    _order(db, 1)
    db.add(Payment(order_id=1, amount=300_000, payment_method=PaymentMethod.BANK_TRANSFER, payment_type="deposit",
                   payment_status=PaymentStatus.PENDING))
    second = _order(db, 2, uid=2)
    second.customer_email = "b@example.com"
    _order(db, 3, uid=2, at=NOW + timedelta(hours=1), status=OrderStatus.DEPOSIT_PAID)
    db.commit()
    assert svc.plan_deposit(db, NOW + timedelta(hours=3)) == []


def test_backlog_rules_and_daily_limit(db, outbox, monkeypatch):
    monkeypatch.setattr(svc.settings, "CUSTOMER_REMINDER_BACKLOG_PER_DAY", 2)
    _product(db)
    for uid, days in ((1, 3), (2, 10), (3, 40), (4, 4)):
        _user(db, uid, f"u{uid}@example.com")
        _order(db, uid, uid=uid, at=NOW - timedelta(days=days)).customer_email = f"u{uid}@example.com"
    db.commit()
    plans = {p.user_id: p.step for p in svc.plan_deposit(db, NOW)}
    assert plans == {1: 2, 2: svc.STEP_WINBACK, 4: 2}  # đơn 40 ngày không gửi
    assert run(db, NOW)["sent"] == 2
    assert run(db, NOW + timedelta(hours=1))["sent"] == 0
    assert run(db, NOW + timedelta(days=1))["sent"] == 1


def test_failed_send_retries_same_offer_and_gives_up(db, monkeypatch):
    _user(db)
    _product(db)
    _cart(db, NOW)
    monkeypatch.setattr("app.services.email_service.send_email", lambda *_a, **_k: False)
    db.add(Log(flow="cart", subject_key="x", step=1, user_id=1, email="lan@example.com", status="sent", created_at=NOW))
    db.commit()
    for i in range(6):
        run(db, NOW + timedelta(hours=25, minutes=15 * i))
    row = db.query(Log).filter_by(step=2).one()
    assert (row.status, row.attempts) == ("failed", svc.MAX_ATTEMPTS)
    assert db.query(UserPromotionGrant).count() == 1


def test_reminders_yield_while_order_mail_is_throttled(db, outbox):
    from app.models.email_outbox import EmailOutbox

    _user(db)
    _product(db)
    _order(db)
    waiting = EmailOutbox(
        priority=0, kind="order_created", to_email="a@x.vn", subject="s", message_id="<1@x>",
        throttled=True, next_attempt_at=NOW, expires_at=NOW + timedelta(days=2),
    )
    db.add(waiting)
    db.commit()
    out = run(db, NOW + timedelta(hours=2))
    assert (out["sent"], out["reason"], outbox) == (0, "mail_throttled", [])

    waiting.status, waiting.throttled = "sent", False
    db.commit()
    assert run(db, NOW + timedelta(hours=2, minutes=15))["sent"] == 1


def test_holdout_gets_email_without_offer(db, outbox, monkeypatch):
    monkeypatch.setattr(svc.settings, "CUSTOMER_REMINDER_HOLDOUT_PERCENT", 100)
    _user(db)
    _product(db)
    order = _order(db)
    run(db, NOW + timedelta(hours=2))
    run(db, NOW + timedelta(hours=25))
    db.refresh(order)
    assert order.deposit_offer_amount is None
    assert db.query(Log).filter_by(step=2).one().variant == "holdout"
    assert {(r["step"], r["sent"]) for r in svc.reminder_stats(db)} == {(1, 1), (2, 1)}

# ---------------------------------------------------------------- giờ thêm giỏ không lệch theo múi giờ máy chủ


def test_cart_timestamps_are_timezone_aware(db, monkeypatch):
    from app.crud import cart as cart_module

    import app.models.sale_calendar  # noqa: F401

    Base.metadata.create_all(db.get_bind())

    seen = []

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            seen.append(tz)
            return datetime.now(tz)

    monkeypatch.setattr(cart_module, "datetime", Clock)
    _user(db)
    _product(db)
    from app.schemas.cart import CartItemCreate, CartItemUpdate

    repo = cart_module.cart
    item = repo.create_cart_item(db, user_id=1, cart_item=CartItemCreate(product_id=1, quantity=1))
    repo.update_cart_item(db, item.id, CartItemUpdate(quantity=2))
    assert seen and all(tz is not None for tz in seen)


# ---------------------------------------------------------------- lỗi tìm thấy khi rà soát


def test_released_stock_gets_check_mail_without_offer_or_qr(db, outbox):
    _user(db)
    _product(db)
    order = _order(db, at=NOW - timedelta(hours=60), source="vietnam", stock_hold_released_at=NOW - timedelta(hours=12))
    run(db, NOW)
    assert [m[1] for m in outbox] == ["Bạn còn muốn mua đơn DH1 không? · 188.com.vn"]
    assert order.deposit_offer_amount is None
    run(db, NOW + timedelta(days=1))
    assert len(outbox) == 1


def test_offer_respects_promo_end_date_and_usage_limit(db):
    promo = db.query(Promotion).filter_by(code=promotion_grants.PROMO_DEPOSIT).one()
    assert deposit_offer.offer_promotion_open(db, promo, now=NOW)
    promo.valid_to = NOW - timedelta(hours=1)
    assert not deposit_offer.offer_promotion_open(db, promo, now=NOW)
    promo.valid_to, promo.usage_limit = None, 0
    assert not deposit_offer.offer_promotion_open(db, promo, now=NOW)


def test_full_payment_order_is_not_reminded_of_an_offer(db):
    _user(db)
    _product(db)
    order = _order(db, deposit_offer_amount=100_000, deposit_offer_expires_at=NOW + timedelta(hours=5))
    assert svc._live_offer([order], NOW) == 100_000
    order.deposit_type = DepositType.PERCENT_100
    assert svc._live_offer([order], NOW) == 0


def test_offer_uses_bank_time_and_admin_is_told_when_it_lapsed(db):
    from app.services import sepay

    assert sepay._bank_transfer_time({"transactionDate": "2026-12-28 09:50:00"}) == NOW - timedelta(minutes=10)
    assert sepay._bank_transfer_time({"transactionDate": "sai"}) is None and sepay._bank_transfer_time({}) is None
    _user(db)
    _product(db)
    offer = dict(deposit_offer_amount=100_000, deposit_offer_expires_at=NOW)
    on_time, late = _order(db, 1, **offer), _order(db, 2, **offer)
    assert deposit_offer.apply_deposit_offer(db, on_time, D(300_000), paid_at=NOW - timedelta(minutes=10)) == 100_000
    assert deposit_offer.apply_deposit_offer(db, late, D(300_000), paid_at=NOW + timedelta(hours=2)) == 0
    assert "KHÔNG trừ 100.000 đ vì quá hạn 10:00 28/12" in late.admin_notes


@pytest.mark.parametrize("reminders_on,granted", [(False, 1), (True, 0)])
def test_comeback_mail_only_yields_when_cart_reminders_run(db, monkeypatch, reminders_on, granted):
    monkeypatch.setattr(promotion_grants.settings, "CUSTOMER_REMINDERS_ENABLED", reminders_on)
    monkeypatch.setattr("app.services.email_service.send_email", lambda *_a, **_k: True)
    monkeypatch.setattr("app.services.email_outbox.queue_bulk", lambda *_a, **_k: "queued")
    _user(db)
    _product(db)
    _order(db, at=NOW - timedelta(days=90), status=OrderStatus.DELIVERED)
    touched = NOW - timedelta(days=3)
    _cart(db, touched)
    for model in (Cart, CartItem):
        db.query(model).update({"updated_at": touched, "created_at": touched}, synchronize_session=False)
    db.commit()
    db.expire_all()
    assert promotion_grants.process_comeback_grants_for_all(db)["granted"] == granted


def test_sla_rechecks_each_order_and_keeps_live_offers(db, monkeypatch):
    from app.services import deposit_sla

    now = datetime.now(timezone.utc)
    monkeypatch.setattr(deposit_sla.settings, "AUTO_CANCEL_EXPIRED_DEPOSIT", True)
    monkeypatch.setattr(deposit_sla.affiliate_svc, "handle_order_status_change", lambda *_a: None)
    _user(db)
    _product(db)
    old = now - timedelta(hours=80)
    paid = _order(db, 1, at=old, source="vietnam")
    live = _order(db, 2, at=old + timedelta(minutes=1), source="vietnam",
                  deposit_offer_amount=100_000, deposit_offer_expires_at=now + timedelta(hours=5))
    due = _order(db, 3, at=old - timedelta(minutes=1), source="vietnam")
    released = []

    def release(_db, order):
        released.append(order.id)
        # Khách cọc đơn 1 đúng lúc cron đang xử lý đơn 3.
        _db.query(Order).filter(Order.id == 1).update({"status": OrderStatus.DEPOSIT_PAID}, synchronize_session=False)

    monkeypatch.setattr(deposit_sla, "release_warehouse_stock_for_order", release)
    deposit_sla.process_deposit_sla(db)
    for order in (paid, live, due):
        db.refresh(order)
    assert released == [3]
    assert paid.status == OrderStatus.DEPOSIT_PAID and paid.stock_hold_released_at is None
    assert live.status == OrderStatus.WAITING_DEPOSIT and not live.deposit_hold_overdue
    assert due.status == OrderStatus.CANCELLED


def test_overdue_flag_clears_when_china_order_is_deposited(db):
    from app.services.warehouse_stock import reserve_warehouse_stock_for_order

    _user(db)
    _product(db)
    order = _order(db, status=OrderStatus.DEPOSIT_PAID, deposit_hold_overdue=True)
    reserve_warehouse_stock_for_order(db, order)
    assert order.deposit_hold_overdue is False
