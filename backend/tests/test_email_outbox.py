"""Hàng đợi email: mail đơn hàng tự gửi lại, mail nhắc gửi giãn cách và nhường mail đơn hàng."""

import smtplib
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import settings
from app.models.email_outbox import EmailOutbox
from app.services import email_outbox as outbox
from app.services import email_service

THROTTLE = smtplib.SMTPDataError(554, b"5.7.1 End-of-data rejected: Throttling quota exceeded")
NOON = datetime(2026, 12, 29, 5, 0, tzinfo=timezone.utc)  # 12h trưa VN


class Mailer:
    def __init__(self):
        self.sent, self.ids, self.error = [], [], None

    def __call__(self, to, subject, text, html=None, *, message_id=None, **_):
        self.ids.append(message_id)
        if self.error:
            raise self.error
        self.sent.append((to, subject))
        return True


@pytest.fixture
def env(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    EmailOutbox.__table__.create(engine)
    factory = sessionmaker(bind=engine)
    mailer = Mailer()
    clock = {"now": NOON}
    monkeypatch.setattr(outbox, "_session", factory)
    monkeypatch.setattr(outbox, "utcnow", lambda: clock["now"])
    monkeypatch.setattr(email_service, "send_email", mailer)
    monkeypatch.setattr(type(settings), "is_smtp_configured", lambda self: True)
    monkeypatch.setattr(settings, "EMAIL_OUTBOX_ENABLED", True)
    monkeypatch.setattr(settings, "EMAIL_BULK_INTERVAL_SECONDS", 90)
    monkeypatch.setattr(
        "app.services.marketing_email_unsubscribe.is_marketing_email_suppressed", lambda email: email == "off@x.vn"
    )
    db = factory()

    def tick(minutes=0, seconds=0):
        clock["now"] += timedelta(minutes=minutes, seconds=seconds)
        return outbox.process_outbox(db)

    yield mailer, db, tick, clock
    db.close()


def _order(to="khach@x.vn"):
    return outbox.send_now_or_retry(to, "Đơn A", "t", "<p>h</p>", kind="order_created")


def _bulk(to, kind="review_reminder"):
    return outbox.queue_bulk(to, "Nhắc", "t", "<p>h</p>", kind=kind)


def test_order_mail_goes_out_immediately(env):
    mailer, db, _, _ = env
    assert _order() == outbox.SENT
    assert mailer.sent == [("khach@x.vn", "Đơn A")]
    assert db.query(EmailOutbox).count() == 0


def test_throttled_order_mail_is_retried_until_sent_with_same_message_id(env):
    mailer, db, tick, _ = env
    mailer.error = THROTTLE
    assert _order() == outbox.QUEUED
    assert tick()["sent"] == 0 and len(mailer.ids) == 1  # chưa tới giờ hẹn
    assert tick(minutes=3)["throttled"] == 1
    mailer.error = None
    assert tick(minutes=6)["sent"] == 1
    assert len(set(mailer.ids)) == 1
    row = db.query(EmailOutbox).one()
    assert (row.status, row.attempts, row.text_body, row.html_body) == ("sent", 3, "", None)
    assert tick(minutes=60)["sent"] == 0


def test_permanent_error_still_raises_and_is_not_queued(env):
    mailer, db, _, _ = env
    mailer.error = smtplib.SMTPRecipientsRefused({"khach@x.vn": (550, b"no such user")})
    with pytest.raises(smtplib.SMTPRecipientsRefused):
        _order()
    assert db.query(EmailOutbox).count() == 0


@pytest.mark.parametrize(
    "exc,expected",
    [
        (THROTTLE, True),
        (smtplib.SMTPAuthenticationError(454, b"Temporary authentication failure"), True),
        (smtplib.SMTPAuthenticationError(535, b"authentication failed"), False),
        (smtplib.SMTPRecipientsRefused({"a": (451, b"Temporary lookup failure")}), True),
        (smtplib.SMTPDataError(554, b"message rejected as spam"), False),
        (smtplib.SMTPServerDisconnected("closed"), True),
        (smtplib.SMTPNotSupportedError("x"), False),
        (TimeoutError("timed out"), True),
        (ValueError("bug"), False),
    ],
)
def test_error_classification(exc, expected):
    assert outbox.is_temporary_error(exc) is expected


def test_bulk_mail_is_queued_and_spaced_out(env):
    mailer, _, tick, _ = env
    for i in range(3):
        assert _bulk(f"k{i}@x.vn") == outbox.QUEUED
    assert mailer.sent == []
    assert tick()["sent"] == 1
    assert tick(seconds=30)["sent"] == 0
    assert tick(seconds=60)["sent"] == 1
    assert tick(seconds=90)["sent"] == 1


def test_bulk_spacing_also_applies_when_mail_server_is_down(env):
    mailer, _, tick, _ = env
    mailer.error = ConnectionRefusedError("down")
    _bulk("a@x.vn"), _bulk("b@x.vn")
    assert tick()["retry"] == 1
    assert tick(seconds=10)["retry"] == 0


def test_bulk_waits_for_daytime(env):
    mailer, _, tick, clock = env
    clock["now"] = datetime(2026, 12, 29, 15, 0, tzinfo=timezone.utc)  # 22h VN
    _bulk("a@x.vn")
    assert tick()["sent"] == 0
    assert tick(minutes=11 * 60)["sent"] == 1  # 9h sáng hôm sau


def test_bulk_yields_while_order_mail_is_throttled(env):
    mailer, db, tick, _ = env
    _bulk("nhac@x.vn")
    mailer.error = THROTTLE
    _order()
    mailer.error = None
    assert outbox.bulk_on_hold(db)
    assert tick(minutes=1)["sent"] == 0
    tick(minutes=2)
    assert mailer.sent == [("khach@x.vn", "Đơn A"), ("nhac@x.vn", "Nhắc")]


def test_throttled_bulk_pauses_all_bulk_for_an_hour_but_not_orders(env):
    mailer, _, tick, _ = env
    _bulk("a@x.vn"), _bulk("b@x.vn")
    mailer.error = THROTTLE
    assert tick()["throttled"] == 1
    mailer.error = None
    assert tick(minutes=30)["sent"] == 0
    assert _order() == outbox.SENT
    assert tick(minutes=31)["sent"] == 1


def test_one_throttled_order_delays_the_other_waiting_orders(env):
    mailer, _, tick, _ = env
    mailer.error = THROTTLE
    _order("a@x.vn"), _order("b@x.vn")
    tick(minutes=3)
    assert len(mailer.ids) == 3
    tick(seconds=10)
    assert len(mailer.ids) == 3


def test_unsubscribed_while_waiting_is_not_mailed(env):
    mailer, db, tick, _ = env
    _bulk("off@x.vn", kind="birthday")
    assert tick()["skipped"] == 1
    assert mailer.sent == [] and db.query(EmailOutbox).one().status == "skipped"


def test_expired_mail_is_dropped(env):
    mailer, db, tick, _ = env
    mailer.error = THROTTLE
    _order()
    assert tick(minutes=49 * 60)["failed"] == 1
    assert db.query(EmailOutbox).one().status == "failed"
    assert not outbox.bulk_on_hold(db)


def test_mail_claimed_by_crashed_process_is_recovered(env):
    mailer, db, tick, clock = env
    _bulk("a@x.vn")
    row = db.query(EmailOutbox).one()
    row.status, row.claimed_at = "sending", clock["now"]
    db.commit()
    assert tick(minutes=5)["sent"] == 0
    assert tick(minutes=6)["sent"] == 1


def test_disabled_outbox_keeps_old_behaviour(env, monkeypatch):
    mailer, db, _, _ = env
    monkeypatch.setattr(settings, "EMAIL_OUTBOX_ENABLED", False)
    assert _bulk("a@x.vn") == outbox.SENT
    mailer.error = THROTTLE
    with pytest.raises(smtplib.SMTPDataError):
        _order()
    assert db.query(EmailOutbox).count() == 0


def test_otp_mail_is_never_stored(env):
    mailer, db, _, _ = env
    mailer.error = THROTTLE
    with pytest.raises(smtplib.SMTPDataError):
        email_service.send_login_otp_email("a@x.vn", "123456", 5)
    assert db.query(EmailOutbox).count() == 0


def test_birthday_mail_is_queued_but_admin_test_is_immediate(env):
    mailer, db, _, _ = env
    args = ("a@x.vn", "Lan", 10, "2027-01-05", "https://188.com.vn")
    email_service.send_birthday_promo_email(*args)
    assert mailer.sent == [] and db.query(EmailOutbox).one().kind == "birthday"
    email_service.send_birthday_promo_email(*args, immediate=True)
    assert len(mailer.sent) == 1
