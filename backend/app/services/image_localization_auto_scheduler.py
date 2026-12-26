"""Tự động phát hiện sản phẩm pending và tạo job bản địa hóa ảnh."""

from __future__ import annotations

import logging
import os
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from sqlalchemy.orm import Session

from app.core.config import settings
from app.crud import image_localization_job as image_loc_job_crud
from app.db.retry import release_db_session
from app.db.session import SessionLocal
from app.models.image_localization_job import ImageLocalizationJob
from app.models.product import Product
from app.services.image_localization_runtime_prefs import (
    auto_run_effective,
    auto_run_env_default,
    auto_run_runtime_overridden,
    auto_run_toggled_at,
)

logger = logging.getLogger(__name__)

_ACTIVE_STATUSES = ("queued", "running")
_scan_lock = threading.Lock()
_last_scan_mono = 0.0


def _lock_file_path() -> Path:
    root = Path(getattr(settings, "IMAGE_LOCALIZATION_RUNTIME_DIR", "") or "").expanduser()
    if not str(root).strip():
        root = Path(__file__).resolve().parents[2] / "runtime" / "image_localization"
    root.mkdir(parents=True, exist_ok=True)
    return root / "auto_scheduler.lock"


@contextmanager
def _cross_process_auto_lock() -> Iterator[bool]:
    """Khóa ngắn tránh 188-api và 188-imgloc-worker tạo trùng 2 job cùng lúc."""
    with _scan_lock:
        lock_path = _lock_file_path()
        fh = None
        try:
            import fcntl  # type: ignore[import-not-found]
        except ImportError:
            fcntl = None

        if fcntl is not None:
            try:
                fh = open(lock_path, "a+", encoding="utf-8")
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if fh is not None:
                    fh.close()
                yield False
                return
            except OSError:
                if fh is not None:
                    fh.close()
                yield True
                return
            try:
                yield True
            finally:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
                try:
                    fh.close()
                except OSError:
                    pass
            return

        # Windows fallback: file độc quyền kèm timeout dọn lock cũ.
        acquired_fd: Optional[int] = None
        for _ in range(2):
            try:
                acquired_fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_RDWR)
                break
            except FileExistsError:
                try:
                    age = time.time() - lock_path.stat().st_mtime
                    if age > 60:
                        lock_path.unlink(missing_ok=True)
                        continue
                except OSError:
                    pass
                yield False
                return
            except OSError:
                yield True
                return
        try:
            yield True
        finally:
            if acquired_fd is not None:
                try:
                    os.close(acquired_fd)
                except OSError:
                    pass
                try:
                    lock_path.unlink(missing_ok=True)
                except OSError:
                    pass


def _to_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _job_timestamp(row: ImageLocalizationJob) -> Optional[datetime]:
    return _to_utc(row.finished_at or row.updated_at or row.created_at)


def count_pending_localization_products(db: Session) -> int:
    """Số SP đang chờ bản địa hóa (khớp đúng chỉ số Pending trên màn hình admin)."""
    return (
        db.query(Product.id)
        .filter(
            (Product.image_localization_status.is_(None))
            | (Product.image_localization_status.in_(["", "pending"]))
        )
        .count()
    )


def has_any_active_localization_job(db: Session) -> bool:
    """Có ít nhất 1 job queued/running (kể cả đang chờ hủy / chờ kiểm hàng giả / chờ AI)."""
    row = (
        db.query(ImageLocalizationJob.job_id)
        .filter(ImageLocalizationJob.status.in_(_ACTIVE_STATUSES))
        .first()
    )
    return row is not None


def _auto_language() -> str:
    raw = (getattr(settings, "IMAGE_LOCALIZATION_AUTO_LANGUAGE", "vi") or "vi").strip().lower()
    return raw if raw in ("vi", "en", "th", "id") else "vi"


def build_auto_localization_payload() -> Dict[str, Any]:
    """Cấu hình chuẩn cho job tự động — luôn OCR + DeepSeek + vẽ local (không tự đốt Gemini/GPT toàn bộ)."""
    return {
        "language": _auto_language(),
        "force": False,
        "dry_run": False,
        "product_ids": None,
        "limit": None,
        "gemini_mode": "api",
        "gemini_image_model": None,
        "gemini_image_size": None,
        "openai_image_model": None,
        "openai_image_quality": None,
        "openai_image_size": None,
        "inference_tier": "standard",
        "allow_ai_image_models": False,
        "include_failed": False,
        "auto_triggered": True,
    }


def evaluate_auto_run_block_reason(
    db: Session,
    *,
    now: Optional[datetime] = None,
) -> Optional[str]:
    """Trả lý do tạm dừng tự tạo job (tiếng Việt) nếu chưa nên tạo job mới; None = sẵn sàng."""
    if not getattr(settings, "IMAGE_LOCALIZATION_ENABLED", True):
        return "Bản địa hóa ảnh đang tắt trong cấu hình server (IMAGE_LOCALIZATION_ENABLED=false)."

    if not auto_run_effective():
        return None

    try:
        from app.services.ai_run_alert import ai_is_paused

        if ai_is_paused("deepseek") or ai_is_paused("vision"):
            return (
                "Tạm chờ vì DeepSeek hoặc Google Vision vừa báo lỗi "
                "(hệ thống tự thử lại sau khi hết thời gian nghỉ)."
            )
    except Exception:
        logger.debug("check ai_is_paused failed", exc_info=True)

    if has_any_active_localization_job(db):
        return None

    recent = (
        db.query(ImageLocalizationJob)
        .order_by(ImageLocalizationJob.created_at.desc())
        .limit(5)
        .all()
    )
    if not recent:
        return None

    clock = _to_utc(now or datetime.now(timezone.utc)) or datetime.now(timezone.utc)
    toggled = auto_run_toggled_at()
    latest = recent[0]
    latest_ts = _job_timestamp(latest)

    # Nếu admin vừa bật lại công tắc tự động sau khi job cũ kết thúc → bỏ qua cooldown của job cũ.
    if toggled is not None and latest_ts is not None and toggled > latest_ts:
        return None

    latest_status = (latest.status or "").strip().lower()
    if latest_status == "cancelled":
        cancel_cd = int(getattr(settings, "IMAGE_LOCALIZATION_AUTO_CANCEL_COOLDOWN_SECONDS", 1800) or 0)
        if cancel_cd > 0 and latest_ts is not None:
            elapsed = (clock - latest_ts).total_seconds()
            if elapsed < cancel_cd:
                remain_min = max(1, int((cancel_cd - elapsed + 59) // 60))
                return (
                    f"Tạm nghỉ ~{remain_min} phút vì job gần nhất vừa bị hủy "
                    "(xóa job đã dừng hoặc bật lại công tắc để chạy ngay)."
                )
        return None

    if latest_status == "error":
        max_consec = max(
            1, int(getattr(settings, "IMAGE_LOCALIZATION_AUTO_MAX_CONSECUTIVE_ERRORS", 2) or 2)
        )
        consec_errors = 0
        for row in recent:
            ts = _job_timestamp(row)
            if toggled is not None and ts is not None and toggled > ts:
                break
            if (row.status or "").strip().lower() == "error":
                consec_errors += 1
            else:
                break

        if consec_errors >= max_consec:
            return (
                f"Tạm dừng tự tạo job vì {consec_errors} job gần nhất liên tiếp lỗi — "
                "kiểm tra email báo lỗi, xử lý nguyên nhân rồi xóa job lỗi hoặc bấm Chạy để tiếp tục."
            )

        err_cd = int(getattr(settings, "IMAGE_LOCALIZATION_AUTO_ERROR_COOLDOWN_SECONDS", 1800) or 0)
        if err_cd > 0 and latest_ts is not None:
            elapsed = (clock - latest_ts).total_seconds()
            if elapsed < err_cd:
                remain_min = max(1, int((err_cd - elapsed + 59) // 60))
                return (
                    f"Job gần nhất bị lỗi — tạm chờ ~{remain_min} phút rồi tự thử lại "
                    "(xóa job lỗi hoặc bật lại công tắc để chạy ngay)."
                )
    return None


def reset_auto_scan_throttle() -> None:
    global _last_scan_mono
    with _scan_lock:
        _last_scan_mono = 0.0


def maybe_enqueue_auto_localization_job(
    *,
    force_scan: bool = False,
) -> Optional[str]:
    """
    Kiểm tra nếu có sản phẩm pending và chưa có job nào chạy thì tự tạo 1 job queued trong DB.
    Trả job_id nếu vừa tạo mới, ngược lại None.
    """
    global _last_scan_mono

    if not getattr(settings, "IMAGE_LOCALIZATION_ENABLED", True):
        return None
    if not auto_run_effective():
        return None

    interval = max(
        10, int(getattr(settings, "IMAGE_LOCALIZATION_AUTO_SCAN_INTERVAL_SECONDS", 30) or 30)
    )
    now_mono = time.monotonic()
    if not force_scan and _last_scan_mono > 0 and (now_mono - _last_scan_mono) < interval:
        return None

    with _cross_process_auto_lock() as acquired:
        if not acquired:
            return None
        _last_scan_mono = time.monotonic()

        db = SessionLocal()
        try:
            if has_any_active_localization_job(db):
                return None

            block_reason = evaluate_auto_run_block_reason(db)
            if block_reason:
                logger.debug("IMAGE_LOCALIZATION_AUTO_JOB skip: %s", block_reason)
                return None

            pending_count = count_pending_localization_products(db)
            if pending_count <= 0:
                return None

            payload_dict = build_auto_localization_payload()
            job_id = uuid.uuid4().hex
            image_loc_job_crud.create_job(
                db,
                job_id,
                {
                    "status": "queued",
                    "phase": "queued",
                    "message": f"Tự động tạo job bản địa hóa ({pending_count} sản phẩm pending).",
                    "payload": payload_dict,
                    "language": payload_dict["language"],
                    "force": False,
                    "dry_run": False,
                    "gemini_mode": payload_dict["gemini_mode"],
                    "local_image_only": True,
                    "current": 0,
                    "total": None,
                    "done": 0,
                    "failed": 0,
                    "skipped": 0,
                    "percent": None,
                    "queue_product_ids": [],
                    "processed_product_ids": [],
                    "job_queue_truncated": False,
                    "recent_results": [],
                    "skipped_product_reports": [],
                },
            )
            logger.info(
                "IMAGE_LOCALIZATION_AUTO_JOB created job_id=%s pending=%s",
                job_id,
                pending_count,
            )
            return job_id
        except Exception as exc:
            logger.exception("IMAGE_LOCALIZATION_AUTO_JOB failed to create auto job")
            try:
                from app.services.image_localization_error_alert import (
                    notify_image_localization_error,
                )

                notify_image_localization_error(
                    "auto_enqueue_failed",
                    "Không thể tự động tạo job bản địa hóa",
                    detail=str(exc),
                    auto_triggered=True,
                )
            except Exception:
                logger.exception("Không gửi được email báo lỗi auto_enqueue_failed")
            return None
        finally:
            release_db_session(db)


def get_auto_run_status_for_admin(db: Session) -> Dict[str, Any]:
    """Trạng thái công tắc tự động bản địa hóa & cảnh báo Gmail cho UI quản trị."""
    from app.services.admin_otp_email import mask_email_for_display
    from app.services.image_localization_error_alert import (
        get_admin_localization_alert_recipients,
    )

    enabled = auto_run_effective()
    recipients = get_admin_localization_alert_recipients()
    masked_recipients: List[str] = [mask_email_for_display(e) for e in recipients]
    pause_reason = evaluate_auto_run_block_reason(db) if enabled else None
    return {
        "enabled": enabled,
        "env_default": auto_run_env_default(),
        "runtime_overridden": auto_run_runtime_overridden(),
        "scan_interval_seconds": max(
            10, int(getattr(settings, "IMAGE_LOCALIZATION_AUTO_SCAN_INTERVAL_SECONDS", 30) or 30)
        ),
        "smtp_configured": bool(settings.is_smtp_configured()),
        "alert_recipients": masked_recipients,
        "alert_recipients_count": len(recipients),
        "pause_reason_vi": pause_reason,
    }
