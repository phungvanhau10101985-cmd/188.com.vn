"""Email cảnh báo admin (Gmail) khi job bản địa hóa ảnh gặp lỗi."""

from __future__ import annotations

import hashlib
import html
import json
import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from app.core.config import settings

logger = logging.getLogger(__name__)

_LOCK = threading.Lock()
_pending_sends: List[threading.Thread] = []
_KEY_RE = re.compile(r"(AIza[0-9A-Za-z_\-]{10,}|sk-[A-Za-z0-9]{10,}|Bearer\s+\S+)", re.I)
_VN_TZ = timezone(timedelta(hours=7))


def _alert_enabled() -> bool:
    return bool(getattr(settings, "IMAGE_LOCALIZATION_ERROR_ALERT_ENABLED", True))


def _cooldown_seconds() -> float:
    return float(getattr(settings, "IMAGE_LOCALIZATION_ERROR_ALERT_COOLDOWN_SECONDS", 1800) or 0)


def _state_path() -> Path:
    root = Path(getattr(settings, "IMAGE_LOCALIZATION_RUNTIME_DIR", "") or "").expanduser()
    if not str(root).strip():
        root = Path(__file__).resolve().parents[2] / "runtime" / "image_localization"
    root.mkdir(parents=True, exist_ok=True)
    return root / "error_alert_state.json"


def _load_state() -> Dict[str, float]:
    path = _state_path()
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {
                str(k): float(v)
                for k, v in raw.items()
                if isinstance(v, (int, float))
            }
    except Exception:
        logger.debug("image_localization_error_alert state read failed", exc_info=True)
    return {}


def _save_state(state: Dict[str, float]) -> None:
    try:
        # Giữ tối đa 200 khóa gần nhất để file state luôn gọn.
        if len(state) > 200:
            trimmed = dict(sorted(state.items(), key=lambda kv: kv[1], reverse=True)[:150])
        else:
            trimmed = state
        _state_path().write_text(json.dumps(trimmed, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        logger.debug("image_localization_error_alert state write failed", exc_info=True)


def _redact(text: Any, max_len: int = 1200) -> str:
    raw = str(text or "").strip()
    return _KEY_RE.sub("[key]", raw)[:max_len]


def _fingerprint(error_kind: str, title: str, detail: str) -> str:
    normalized = re.sub(r"\s+", " ", f"{error_kind}|{title}|{detail[:240]}").strip().lower()
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]
    return f"{(error_kind or 'error').strip().lower()}:{digest}"


def get_admin_localization_alert_recipients() -> List[str]:
    """Lấy danh sách email admin (ưu tiên Gmail thật của admin đang active + biến env)."""
    seen: set[str] = set()
    out: List[str] = []

    def _add(raw: Any) -> None:
        email = str(raw or "").strip().lower()
        if email and "@" in email and email not in seen:
            seen.add(email)
            out.append(email)

    try:
        from app.services.auth_failure_alert import _get_admin_recipient_emails

        for addr in _get_admin_recipient_emails():
            _add(addr)
    except Exception as exc:
        logger.warning("image_localization_error_alert: không đọc email admin từ DB (%s)", exc)

    for attr in (
        "IMAGE_LOCALIZATION_ALERT_EMAILS",
        "OPS_HEALTH_ALERT_EMAILS",
        "VPS_BACKUP_NOTIFY_EMAILS",
    ):
        for raw in getattr(settings, attr, None) or []:
            _add(raw)

    return out


def _admin_products_url() -> str:
    base = (
        getattr(settings, "FRONTEND_BASE_URL", None)
        or getattr(settings, "WEBSITE_URL", None)
        or "https://188.com.vn"
    ).strip().rstrip("/")
    return f"{base}/admin/products"


def _deliver_email(
    *,
    error_kind: str,
    title: str,
    detail: str,
    job_id: Optional[str],
    auto_triggered: Optional[bool],
    done: Optional[int],
    failed: Optional[int],
    skipped: Optional[int],
    total: Optional[int],
    failed_products: Sequence[Dict[str, Any]],
    action: str,
) -> None:
    if not settings.is_smtp_configured():
        logger.warning(
            "image_localization_error_alert skip: SMTP chưa cấu hình kind=%s job_id=%s",
            error_kind,
            job_id or "—",
        )
        return

    recipients = get_admin_localization_alert_recipients()
    if not recipients:
        logger.warning(
            "image_localization_error_alert skip: không có email admin kind=%s job_id=%s",
            error_kind,
            job_id or "—",
        )
        return

    from app.services.email_service import send_email

    now_vn = datetime.now(_VN_TZ).strftime("%H:%M:%S %d/%m/%Y (UTC+7)")
    clean_title = _redact(title, max_len=160) or "Job bản địa hóa ảnh gặp lỗi"
    clean_detail = _redact(detail, max_len=1500) or clean_title
    source_label = (
        "Tự động tạo job"
        if auto_triggered is True
        else ("Admin chạy thủ công" if auto_triggered is False else "Hệ thống bản địa hóa")
    )
    progress_parts: List[str] = []
    if done is not None:
        progress_parts.append(f"Xong: {done}")
    if failed is not None:
        progress_parts.append(f"Lỗi: {failed}")
    if skipped is not None:
        progress_parts.append(f"Bỏ qua: {skipped}")
    if total is not None:
        progress_parts.append(f"Tổng hàng đợi: {total}")
    progress_line = " · ".join(progress_parts)

    clean_action = (
        action.strip()
        or "Kiểm tra chi tiết lỗi trong Quản trị → Sản phẩm (mục Bản địa hóa ảnh). "
        "Sau khi xử lý nguyên nhân, xóa job lỗi hoặc bấm Chạy để tiếp tục."
    )
    admin_url = _admin_products_url()

    subject = f"[188.com.vn] Lỗi bản địa hóa ảnh: {clean_title}"
    prefix = (getattr(settings, "EMAIL_SUBJECT_PREFIX", "") or "").strip()
    if prefix:
        subject = f"{prefix} {subject}"

    failed_rows = [
        {
            "product_id": str(item.get("product_id") or "").strip(),
            "message": _redact(item.get("message") or "", max_len=300),
        }
        for item in (failed_products or [])[:20]
        if isinstance(item, dict) and str(item.get("product_id") or "").strip()
    ]

    text_lines = [
        clean_title,
        "",
        f"Thời gian: {now_vn}",
        f"Loại lỗi: {error_kind}",
        f"Nguồn: {source_label}",
    ]
    if job_id:
        text_lines.append(f"Mã job: {job_id}")
    if progress_line:
        text_lines.append(f"Tiến độ: {progress_line}")
    text_lines.extend(["", "Chi tiết lỗi:", clean_detail])
    if failed_rows:
        text_lines.extend(["", f"Sản phẩm bị lỗi ({len(failed_rows)}):"])
        for row in failed_rows:
            msg = f" — {row['message']}" if row["message"] else ""
            text_lines.append(f"- {row['product_id']}{msg}")
    text_lines.extend(
        [
            "",
            f"Hướng dẫn: {clean_action}",
            f"Mở trang quản trị: {admin_url}",
        ]
    )
    text_body = "\n".join(text_lines)

    html_parts = [
        '<div style="font-family:Arial,sans-serif;font-size:14px;color:#111;line-height:1.5">',
        f'<h2 style="color:#b91c1c;margin-bottom:8px">{html.escape(clean_title)}</h2>',
        f"<p><b>Thời gian:</b> {html.escape(now_vn)}<br>",
        f"<b>Loại lỗi:</b> <code>{html.escape(error_kind)}</code><br>",
        f"<b>Nguồn:</b> {html.escape(source_label)}",
    ]
    if job_id:
        html_parts.append(f"<br><b>Mã job:</b> <code>{html.escape(job_id)}</code>")
    if progress_line:
        html_parts.append(f"<br><b>Tiến độ:</b> {html.escape(progress_line)}")
    html_parts.append("</p>")
    html_parts.append(
        "<p><b>Chi tiết lỗi:</b></p>"
        '<pre style="background:#fef2f2;border:1px solid #fecaca;padding:10px;border-radius:6px;'
        'white-space:pre-wrap;font-size:13px;color:#7f1d1d">'
        f"{html.escape(clean_detail)}</pre>"
    )
    if failed_rows:
        items_html = "".join(
            f"<li><code>{html.escape(row['product_id'])}</code>"
            + (f": {html.escape(row['message'])}" if row["message"] else "")
            + "</li>"
            for row in failed_rows
        )
        html_parts.append(
            f"<p><b>Sản phẩm bị lỗi ({len(failed_rows)}):</b></p><ul>{items_html}</ul>"
        )
    html_parts.append(f"<p><b>Hướng dẫn:</b> {html.escape(clean_action)}</p>")
    html_parts.append(
        f'<p><a href="{html.escape(admin_url)}" style="color:#6d28d9;font-weight:bold">'
        "Mở Quản trị → Sản phẩm (Bản địa hóa ảnh)</a></p>"
    )
    html_parts.append("</div>")
    html_body = "\n".join(html_parts)

    for addr in recipients:
        try:
            sent = send_email(
                addr,
                subject,
                text_body,
                html_body,
                prevent_threading=True,
            )
            if sent:
                logger.info(
                    "image_localization_error_alert sent kind=%s job_id=%s to=%s",
                    error_kind,
                    job_id or "—",
                    addr,
                )
        except Exception:
            logger.exception(
                "image_localization_error_alert failed kind=%s job_id=%s to=%s",
                error_kind,
                job_id or "—",
                addr,
            )


def _send_thread_target(kwargs: Dict[str, Any]) -> None:
    try:
        _deliver_email(**kwargs)
    finally:
        current = threading.current_thread()
        with _LOCK:
            _pending_sends[:] = [t for t in _pending_sends if t is not current]


def notify_image_localization_error(
    error_kind: str,
    title: str,
    *,
    detail: str = "",
    job_id: Optional[str] = None,
    auto_triggered: Optional[bool] = None,
    done: Optional[int] = None,
    failed: Optional[int] = None,
    skipped: Optional[int] = None,
    total: Optional[int] = None,
    failed_products: Optional[Sequence[Dict[str, Any]]] = None,
    action: str = "",
    force: bool = False,
) -> bool:
    """Gửi email báo lỗi bản địa hóa cho admin (async thread, có chống spam theo cooldown)."""
    if not _alert_enabled():
        return False

    kind = (error_kind or "error").strip().lower()
    clean_title = (title or "Job bản địa hóa ảnh gặp lỗi").strip()
    clean_detail = (detail or clean_title).strip()
    fp = _fingerprint(kind, clean_title, clean_detail)
    cooldown = _cooldown_seconds()
    now = time.time()

    with _LOCK:
        state = _load_state()
        last_ts = state.get(fp, 0.0)
        if not force and cooldown > 0 and last_ts > 0 and (now - last_ts) < cooldown:
            logger.info(
                "image_localization_error_alert skip cooldown kind=%s job_id=%s",
                kind,
                job_id or "—",
            )
            return False
        state[fp] = now
        _save_state(state)

    payload = {
        "error_kind": kind,
        "title": clean_title,
        "detail": clean_detail,
        "job_id": job_id,
        "auto_triggered": auto_triggered,
        "done": done,
        "failed": failed,
        "skipped": skipped,
        "total": total,
        "failed_products": list(failed_products or []),
        "action": action,
    }
    thread = threading.Thread(
        target=_send_thread_target,
        args=(payload,),
        daemon=True,
        name=f"imgloc-err-alert-{kind[:16]}",
    )
    with _LOCK:
        _pending_sends.append(thread)
    thread.start()
    return True


def flush_pending_localization_error_alerts(timeout: float = 30.0) -> None:
    """Đợi email cảnh báo gửi xong trước khi subprocess bản địa hóa thoát."""
    with _LOCK:
        threads = [t for t in _pending_sends if t is not threading.current_thread()]
        _pending_sends.clear()
    for thread in threads:
        if not thread.is_alive():
            continue
        thread.join(timeout)
        if thread.is_alive():
            logger.warning("image_localization_error_alert chưa gửi xong sau %.0fs", timeout)
