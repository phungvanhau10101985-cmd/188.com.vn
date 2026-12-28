"""
Gửi email có ưu tiên, giãn cách và tự gửi lại.

- Mail đơn hàng / tài khoản: gửi ngay; lỗi tạm thời (vượt hạn mức, mất kết nối) thì xếp hàng gửi lại.
- Mail nhắc / khuyến mãi: luôn xếp hàng, mỗi EMAIL_BULK_INTERVAL_SECONDS gửi một mail, chỉ trong 8h–21h.
- Nhà cung cấp báo vượt hạn mức: mail nhắc dừng, nhường hạn mức cho mail đơn hàng.

OTP và liên kết đăng nhập KHÔNG đi qua đây: mã hết hạn nhanh và không được lưu vào DB.
"""

from __future__ import annotations

import logging
import smtplib
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.email_outbox import EmailOutbox

logger = logging.getLogger(__name__)

PRIORITY_ORDER = 0
PRIORITY_ACCOUNT = 10
PRIORITY_BULK = 20

SENT, QUEUED, SKIPPED = "sent", "queued", "skipped"

VN_TZ = timezone(timedelta(hours=7))
BULK_FROM_HOUR, BULK_TO_HOUR = 8, 21
RETRY_MINUTES = (2, 5, 10, 15, 30, 60)
THROTTLE_GAP = timedelta(minutes=2)
BULK_RETRY = timedelta(hours=1)
LIFETIME = {
    PRIORITY_ORDER: timedelta(hours=48),
    PRIORITY_ACCOUNT: timedelta(hours=24),
    PRIORITY_BULK: timedelta(hours=72),
}
STUCK_SENDING = timedelta(minutes=10)
KEEP_ROWS = timedelta(days=30)
TICK_SECONDS = 10
MAX_URGENT_PER_TICK = 10
# Khách có thể bấm ngừng nhận tin trong lúc mail đang chờ.
UNSUBSCRIBABLE_KINDS = frozenset({"birthday", "comeback", "marketing"})

_worker_lock = threading.Lock()
_worker_started = False


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _session() -> Session:
    from app.db.session import SessionLocal

    return SessionLocal()


def _enabled() -> bool:
    return bool(getattr(settings, "EMAIL_OUTBOX_ENABLED", True))


# ---------------------------------------------------------------- phân loại lỗi


def is_throttle_error(exc: BaseException) -> bool:
    text = str(exc).lower()
    return "throttl" in text or "quota exceeded" in text


def is_temporary_error(exc: BaseException) -> bool:
    """Lỗi gửi lại sẽ có cơ hội thành công. Sai địa chỉ, sai mật khẩu SMTP thì không."""
    if is_throttle_error(exc):
        return True
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        codes = [int(reply[0]) for reply in exc.recipients.values()]
        return bool(codes) and all(400 <= code < 500 for code in codes)
    if isinstance(exc, smtplib.SMTPResponseException):
        return 400 <= int(exc.smtp_code or 0) < 500
    if isinstance(exc, smtplib.SMTPServerDisconnected):
        return True
    # SMTPException cũng là OSError: loại các lỗi SMTP còn lại trước khi nhận lỗi mạng.
    return isinstance(exc, OSError) and not isinstance(exc, smtplib.SMTPException)


# ---------------------------------------------------------------- xếp hàng


def _enqueue(
    *,
    priority: int,
    kind: str,
    to_email: str,
    subject: str,
    text_body: str,
    html_body: Optional[str],
    message_id: str,
    error: Optional[BaseException] = None,
) -> None:
    now = utcnow()
    db = _session()
    try:
        db.add(
            EmailOutbox(
                priority=priority,
                kind=kind,
                to_email=to_email,
                subject=subject,
                text_body=text_body or "",
                html_body=html_body,
                message_id=message_id,
                status="pending",
                attempts=1 if error else 0,
                throttled=bool(error and is_throttle_error(error)),
                last_error=str(error)[:500] if error else None,
                next_attempt_at=now + timedelta(minutes=RETRY_MINUTES[0]) if error else now,
                expires_at=now + LIFETIME[priority],
                created_at=now,
            )
        )
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def send_now_or_retry(
    to_email: str,
    subject: str,
    text_body: str,
    html_body: Optional[str] = None,
    *,
    kind: str,
    priority: int = PRIORITY_ORDER,
) -> str:
    """Gửi ngay. Lỗi tạm thời thì xếp hàng gửi lại và trả QUEUED; lỗi vĩnh viễn thì ném ra như cũ."""
    from app.services import email_service

    message_id = email_service.new_message_id()
    try:
        ok = email_service.send_email(to_email, subject, text_body, html_body, message_id=message_id)
        return SENT if ok else SKIPPED
    except Exception as exc:
        if not _enabled() or not is_temporary_error(exc):
            raise
        try:
            _enqueue(
                priority=priority,
                kind=kind,
                to_email=to_email.strip(),
                subject=subject,
                text_body=text_body,
                html_body=html_body,
                message_id=message_id,
                error=exc,
            )
        except Exception:
            logger.exception("email_outbox: không xếp hàng gửi lại được kind=%s", kind)
            raise exc
        logger.warning("email_outbox: %s chưa gửi được, sẽ tự gửi lại (%s)", kind, str(exc)[:200])
        return QUEUED


def queue_bulk(
    to_email: str,
    subject: str,
    text_body: str,
    html_body: Optional[str] = None,
    *,
    kind: str,
) -> str:
    """Mail nhắc / khuyến mãi: không gửi ngay, worker gửi dần."""
    from app.services import email_service

    if not _enabled():
        return SENT if email_service.send_email(to_email, subject, text_body, html_body) else SKIPPED
    recipient = (to_email or "").strip()
    if not recipient or not settings.is_smtp_configured():
        return SKIPPED
    _enqueue(
        priority=PRIORITY_BULK,
        kind=kind,
        to_email=recipient,
        subject=subject,
        text_body=text_body,
        html_body=html_body,
        message_id=email_service.new_message_id(),
    )
    return QUEUED


# ---------------------------------------------------------------- worker


def bulk_on_hold(db: Session, now: Optional[datetime] = None) -> bool:
    """True khi nhà cung cấp đang chặn vì vượt hạn mức: mail nhắc phải nhường mail đơn hàng."""
    now = now or utcnow()
    return (
        db.query(EmailOutbox.id)
        .filter(EmailOutbox.status.in_(("pending", "sending")), EmailOutbox.throttled.is_(True))
        .filter(or_(EmailOutbox.priority < PRIORITY_BULK, EmailOutbox.next_attempt_at > now))
        .first()
        is not None
    )


def _bulk_allowed(db: Session, now: datetime) -> bool:
    if not BULK_FROM_HOUR <= now.astimezone(VN_TZ).hour < BULK_TO_HOUR:
        return False
    if bulk_on_hold(db, now):
        return False
    last = (  # tính theo lần thử, không chỉ lần thành công: máy chủ mail lỗi cũng không bắn dồn
        db.query(EmailOutbox.claimed_at)
        .filter(EmailOutbox.priority == PRIORITY_BULK, EmailOutbox.claimed_at.isnot(None))
        .order_by(EmailOutbox.claimed_at.desc())
        .first()
    )
    return last is None or now - _utc(last[0]) >= timedelta(seconds=settings.EMAIL_BULK_INTERVAL_SECONDS)


def _claim(db: Session, now: datetime, *, bulk: bool) -> Optional[EmailOutbox]:
    """Giữ một mail tới hạn. UPDATE có điều kiện nên hai tiến trình không gửi trùng."""
    group = EmailOutbox.priority == PRIORITY_BULK if bulk else EmailOutbox.priority < PRIORITY_BULK
    for _ in range(3):
        row = (
            db.query(EmailOutbox)
            .filter(EmailOutbox.status == "pending", group, EmailOutbox.next_attempt_at <= now)
            .order_by(EmailOutbox.priority, EmailOutbox.next_attempt_at, EmailOutbox.id)
            .first()
        )
        if row is None:
            return None
        taken = (
            db.query(EmailOutbox)
            .filter(EmailOutbox.id == row.id, EmailOutbox.status == "pending")
            .update({"status": "sending", "claimed_at": now}, synchronize_session=False)
        )
        db.commit()
        if taken:
            db.refresh(row)
            return row
    return None


def _finish(row: EmailOutbox, status: str, now: datetime) -> None:
    row.status = status
    row.throttled = False
    if status == "sent":
        row.sent_at = now
        row.last_error = None
    # Mail đã xong thì không giữ lại nội dung của khách.
    row.text_body, row.html_body = "", None


def _send_claimed(db: Session, row: EmailOutbox, now: datetime) -> str:
    """Trả: sent | skipped | retry | throttled | failed."""
    from app.services import email_service
    from app.services.marketing_email_unsubscribe import is_marketing_email_suppressed

    if _utc(row.expires_at) <= now:
        row.last_error = f"Quá hạn gửi. {row.last_error or ''}"[:500]
        row.status, row.throttled = "failed", False
        db.commit()
        logger.error("email_outbox: bỏ mail quá hạn id=%s kind=%s lỗi=%s", row.id, row.kind, row.last_error)
        return "failed"
    if row.kind in UNSUBSCRIBABLE_KINDS and is_marketing_email_suppressed(row.to_email):
        _finish(row, "skipped", now)
        db.commit()
        return "skipped"

    row_id, bulk = row.id, row.priority == PRIORITY_BULK
    mail = (row.to_email, row.subject, row.text_body, row.html_body)
    message_id = row.message_id
    db.commit()  # nhả kết nối DB trước khi chờ SMTP
    error: Optional[Exception] = None
    try:
        if not email_service.send_email(*mail, message_id=message_id):
            error = OSError("SMTP chưa cấu hình đủ")
    except Exception as exc:
        error = exc

    row = db.get(EmailOutbox, row_id)
    if row is None:
        return "failed"
    row.attempts = int(row.attempts or 0) + 1
    if error is None:
        _finish(row, "sent", now)
        db.commit()
        logger.info("email_outbox: đã gửi id=%s kind=%s lần=%s", row_id, row.kind, row.attempts)
        return "sent"

    row.last_error = str(error)[:500]
    row.throttled = is_throttle_error(error)
    if not is_temporary_error(error):
        row.status = "failed"
        db.commit()
        logger.error("email_outbox: gửi hỏng hẳn id=%s kind=%s lỗi=%s", row_id, row.kind, row.last_error)
        return "failed"
    row.status = "pending"
    row.next_attempt_at = now + (
        BULK_RETRY if bulk else timedelta(minutes=RETRY_MINUTES[min(row.attempts, len(RETRY_MINUTES)) - 1])
    )
    throttled = row.throttled
    if throttled and not bulk:
        # Đừng thử dồn các mail khác khi nhà cung cấp vừa từ chối.
        db.query(EmailOutbox).filter(
            and_(
                EmailOutbox.id != row_id,
                EmailOutbox.status == "pending",
                EmailOutbox.priority < PRIORITY_BULK,
                EmailOutbox.next_attempt_at < now + THROTTLE_GAP,
            )
        ).update({"next_attempt_at": now + THROTTLE_GAP}, synchronize_session=False)
    db.commit()
    logger.warning("email_outbox: hẹn gửi lại id=%s kind=%s lỗi=%s", row_id, row.kind, row.last_error)
    return "throttled" if throttled else "retry"


def process_outbox(db: Session, now: Optional[datetime] = None) -> dict[str, int]:
    """Một lượt: mail đơn hàng / tài khoản tới hạn trước, rồi tối đa một mail nhắc."""
    now = now or utcnow()
    out = {"sent": 0, "skipped": 0, "retry": 0, "throttled": 0, "failed": 0}
    # Tiến trình chết giữa lúc gửi thì trả mail về hàng chờ.
    db.query(EmailOutbox).filter(
        EmailOutbox.status == "sending", EmailOutbox.claimed_at < now - STUCK_SENDING
    ).update({"status": "pending"}, synchronize_session=False)
    db.commit()

    for _ in range(MAX_URGENT_PER_TICK):
        row = _claim(db, now, bulk=False)
        if row is None:
            break
        result = _send_claimed(db, row, now)
        out[result] += 1
        if result == "throttled":
            return out
    if _bulk_allowed(db, now):
        row = _claim(db, now, bulk=True)
        if row is not None:
            out[_send_claimed(db, row, now)] += 1
    return out


def purge_old(db: Session, now: Optional[datetime] = None) -> int:
    now = now or utcnow()
    deleted = (
        db.query(EmailOutbox)
        .filter(EmailOutbox.status.in_(("sent", "failed", "skipped")), EmailOutbox.created_at < now - KEEP_ROWS)
        .delete(synchronize_session=False)
    )
    db.commit()
    return deleted


def _worker_loop() -> None:
    time.sleep(20)
    next_purge = 0.0
    while True:
        try:
            if settings.is_smtp_configured():
                db = _session()
                try:
                    process_outbox(db)
                    if time.monotonic() >= next_purge:
                        purge_old(db)
                        next_purge = time.monotonic() + 3600
                finally:
                    db.close()
        except Exception:
            logger.exception("email_outbox worker tick failed")
            time.sleep(50)
        time.sleep(TICK_SECONDS)


def start_email_outbox_worker_if_enabled() -> bool:
    global _worker_started
    if not _enabled():
        return False
    with _worker_lock:
        if not _worker_started:
            threading.Thread(target=_worker_loop, name="email-outbox", daemon=True).start()
            _worker_started = True
    return True
