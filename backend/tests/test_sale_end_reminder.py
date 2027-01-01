"""Nhắc cọc khi sắp hết sale: chỉ khách đặt trong đợt sale, 2 mốc 3h / 1h, không gửi trùng."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.db.base import Base
from app.models.customer_reminder import CustomerReminderLog as Log
from app.models.order import DepositType, Order, OrderItem, OrderStatus, Payment, PaymentMethod, PaymentStatus
from app.models.user import User
from app.services import sale_end_reminder as svc

VN = timezone(timedelta(hours=7))
SALE_START = datetime(2027, 1, 1, 0, 0, tzinfo=VN)
SALE_END = datetime(2027, 1, 1, 23, 59, 59, tzinfo=VN)
SALE = svc.SaleWindow(
    label="Sale Tết dương 2027",
    percent=6.0,
    start=SALE_START.astimezone(timezone.utc),
    end=SALE_END.astimezone(timezone.utc),
    key="holiday:2027-01-01:2027-01-01",
)


def vn(h, m=0):
    return datetime(2027, 1, 1, h, m, tzinfo=VN).astimezone(timezone.utc)


@pytest.fixture()
def db(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    names = [
        "users", "categories", "products", "orders", "order_items", "payments", "customer_reminder_logs",
        "marketing_email_suppressions",
    ]
    Base.metadata.create_all(engine, tables=[Base.metadata.tables[n] for n in names])
    session = sessionmaker(bind=engine, autoflush=False)()
    monkeypatch.setattr(svc.settings, "SALE_END_REMINDERS_ENABLED", True, raising=False)
    monkeypatch.setattr(svc.settings, "is_smtp_configured", lambda: True)
    monkeypatch.setattr(svc, "SEND_GAP_SECONDS", 0)
    monkeypatch.setattr(svc, "current_sale", lambda _db, _now: SALE)
    monkeypatch.setattr(svc, "_bulk_on_hold", lambda _db: False)
    monkeypatch.setattr("app.services.email_service._skip_marketing_email", lambda *_a, **_k: False)
    monkeypatch.setattr("app.services.sepay.resolve_deposit_qr_image_url", lambda *_a: "https://qr.test/x.png")
    yield session
    session.close()


@pytest.fixture()
def outbox(monkeypatch):
    sent = []
    monkeypatch.setattr(
        "app.services.email_service.send_email",
        lambda to, subject, text, html=None, **_k: sent.append((to, subject, text)) or True,
    )
    return sent


def _order(db, oid, *, at, email="lan@example.com", uid=None, status=OrderStatus.WAITING_DEPOSIT, **kw):
    if uid and not db.get(User, uid):
        db.add(User(id=uid, email=email, full_name="Lan", phone=f"09000000{uid:02d}", is_active=True))
    order = Order(
        id=oid, order_code=f"DH{oid}", user_id=uid, customer_name="Lan", customer_phone="09", customer_address="HN",
        customer_email=email, subtotal=1_000_000, discount_amount=0, total_amount=940_000, requires_deposit=True,
        deposit_type=DepositType.PERCENT_30, deposit_amount=282_000, deposit_paid=kw.pop("deposit_paid", 0),
        remaining_amount=658_000, status=status, created_at=at, fulfillment_source="china",
        order_channel=kw.pop("channel", "web"), **kw,
    )
    order.items.append(OrderItem(product_id=1, product_name="Váy", unit_price=940_000, total_price=940_000, quantity=1))
    db.add(order)
    db.commit()
    return order


def test_due_step_windows():
    assert svc.due_step(SALE, vn(19, 0)) is None  # còn ~5h
    assert svc.due_step(SALE, vn(21, 30)) == 1  # còn ~2.5h
    assert svc.due_step(SALE, vn(23, 10)) == 2  # còn ~50 phút
    assert svc.due_step(SALE, vn(23, 58)) is None  # sát giờ: thôi gửi


def test_only_unpaid_orders_placed_during_sale(db):
    _order(db, 1, at=vn(10), email="a@x.vn")
    _order(db, 2, at=SALE_START.astimezone(timezone.utc) - timedelta(hours=2), email="b@x.vn")  # đặt trước sale
    _order(db, 3, at=vn(11), email="c@x.vn", status=OrderStatus.DEPOSIT_PAID, deposit_paid=282_000)
    _order(db, 4, at=vn(12), email="d@x.vn", deposit_exception=True)
    _order(db, 5, at=vn(12), email="e@x.vn", channel="messenger")
    _order(db, 6, at=vn(13), email="f@x.vn")
    db.add(Payment(order_id=6, amount=282_000, payment_method=PaymentMethod.BANK_TRANSFER,
                   payment_type="deposit", payment_status=PaymentStatus.PENDING))
    db.commit()
    plans = svc.plan_sale_end(db, SALE, 1, vn(21, 30))
    assert [p.email for p in plans] == ["a@x.vn"]


def test_two_stages_no_duplicates_and_after_9pm(db, outbox):
    _order(db, 1, at=vn(9), email="a@x.vn")
    _order(db, 2, at=vn(15), email="a@x.vn")  # cùng khách: gộp 1 email
    r1 = svc.run_sale_end_reminders(db, now=vn(21, 5))
    assert (r1["step"], r1["sent"]) == (1, 1)
    assert "DH2, DH1" in outbox[0][1] and "sắp kết thúc lúc 23:59 hôm nay" in outbox[0][1]
    assert svc.run_sale_end_reminders(db, now=vn(21, 20))["sent"] == 0  # cron chạy lại: không gửi trùng
    r2 = svc.run_sale_end_reminders(db, now=vn(23, 5))  # sau 21h vẫn gửi
    assert (r2["step"], r2["sent"]) == (2, 1)
    assert "Còn chưa đầy 1 tiếng" in outbox[1][1]
    assert svc.run_sale_end_reminders(db, now=vn(23, 20))["sent"] == 0
    assert db.query(Log).filter(Log.flow == "sale_end", Log.status == "sent").count() == 2


def test_missed_stage_one_sends_only_final(db, outbox):
    _order(db, 1, at=vn(9))
    r = svc.run_sale_end_reminders(db, now=vn(23, 15))
    assert (r["step"], r["sent"]) == (2, 1) and len(outbox) == 1


def test_skip_customer_contacted_recently_and_paid_meanwhile(db, outbox):
    _order(db, 1, at=vn(9), email="a@x.vn")
    _order(db, 2, at=vn(10), email="b@x.vn")
    db.add(Log(flow="deposit", subject_key="dep:1", step=1, email="a@x.vn", status="sent",
               attempts=1, sent_at=vn(21, 0), created_at=vn(21, 0)))
    db.commit()
    r = svc.run_sale_end_reminders(db, now=vn(21, 20))
    assert r["sent"] == 1 and outbox[0][0] == "b@x.vn"


def test_no_active_sale_or_disabled(db, outbox, monkeypatch):
    _order(db, 1, at=vn(9))
    monkeypatch.setattr(svc, "current_sale", lambda _db, _now: None)
    assert svc.run_sale_end_reminders(db, now=vn(21, 30))["reason"] == "no_active_sale"
    monkeypatch.setattr(svc, "current_sale", lambda _db, _now: SALE)
    monkeypatch.setattr(svc.settings, "SALE_END_REMINDERS_ENABLED", False, raising=False)
    assert svc.run_sale_end_reminders(db, now=vn(21, 30))["reason"] == "disabled"
    assert outbox == []


def test_current_sale_reads_calendar(db, monkeypatch):
    from app.services import sale_calendar

    state = sale_calendar.SaleCalendarState(
        phase="active", enabled=True, event_date=SALE_START.date(), event_label="Sale 2/2", discount_percent=8.0,
        teaser_days=3, active_start_at=SALE_START, active_end_at=SALE_END, countdown_to=SALE_END,
    )
    monkeypatch.undo()  # bỏ current_sale giả của fixture
    monkeypatch.setattr(sale_calendar, "_resolve_sale_calendar_state_uncached", lambda *_a, **_k: state)
    sale = svc.current_sale(db, vn(21))
    assert sale.label == "Sale 2/2" and sale.percent == 8.0 and sale.end == SALE.end
    teaser = sale_calendar.SaleCalendarState(**{**state.__dict__, "phase": "teaser"})
    monkeypatch.setattr(sale_calendar, "_resolve_sale_calendar_state_uncached", lambda *_a, **_k: teaser)
    assert svc.current_sale(db, vn(21)) is None
