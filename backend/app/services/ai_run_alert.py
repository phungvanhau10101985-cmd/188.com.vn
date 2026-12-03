"""Email admin khi model AI không chạy. Job thử lại sau 1 giờ. Email nhắc lại sau 24 giờ."""
from __future__ import annotations

import html
import json
import logging
import re
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict

from app.core.config import settings

logger = logging.getLogger(__name__)


class AiApiStopped(RuntimeError):
    """API AI không chạy. Job phải dừng, không gọi tiếp."""

_LOCK = threading.Lock()
_RETRY_AFTER = timedelta(hours=1)
_EMAIL_AFTER = timedelta(hours=24)
_bypass_pause = threading.local()
_pending_sends: list[threading.Thread] = []
_KEY_RE = re.compile(r"(AIza[0-9A-Za-z_\-]{10,}|sk-[A-Za-z0-9]{10,}|Bearer\s+\S+)", re.I)
_MESSAGE_RE = re.compile(r'"message"\s*:\s*"((?:\\.|[^"\\])*)"')
_GEMINI_MODEL_RE = re.compile(r"gemini[-0-9.a-z]*")


def _stamp_is_due(sent_at: str, now: datetime, wait: timedelta) -> bool:
    raw = (sent_at or "").strip()
    if not raw:
        return True
    try:
        sent = datetime.fromisoformat(raw)
    except ValueError:
        return True
    if sent.tzinfo is None:
        sent = sent.replace(tzinfo=timezone.utc)
    return now - sent >= wait


def alert_is_due(sent_at: str, now: datetime) -> bool:
    """Email nhắc lại sau 24 giờ nếu lỗi còn."""
    return _stamp_is_due(sent_at, now, _EMAIL_AFTER)


def retry_is_due(sent_at: str, now: datetime) -> bool:
    """Job được gọi lại sau 1 giờ kể từ lần lỗi."""
    return _stamp_is_due(sent_at, now, _RETRY_AFTER)


class allow_paused_ai_write:
    """Nút quản trị gửi được trong lúc job tự động đang nghỉ."""

    def __enter__(self) -> "allow_paused_ai_write":
        self._previous = bool(getattr(_bypass_pause, "on", False))
        _bypass_pause.on = True
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        _bypass_pause.on = self._previous
        return False


def ai_write_bypasses_pause() -> bool:
    return bool(getattr(_bypass_pause, "on", False))


def _state_path() -> Path:
    root = Path(settings.IMAGE_LOCALIZATION_RUNTIME_DIR)
    root.mkdir(parents=True, exist_ok=True)
    return root / "ai_run_alerts.json"


def _load() -> Dict[str, Any]:
    path = _state_path()
    if not path.exists():
        return {"open": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"open": {}}
    if not isinstance(data, dict):
        return {"open": {}}
    data.setdefault("open", {})
    return data


def _save(state: Dict[str, Any]) -> None:
    _state_path().write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")


def _redact(detail: str) -> str:
    return _KEY_RE.sub("[key]", (detail or "").strip())[:800]


@dataclass(frozen=True)
class AiFailure:
    provider: str
    kind: str
    headline: str
    action: str
    sentence: str


def _provider_label(model: str, detail: str) -> str:
    named = (model or "").strip()
    blob = f"{named} {detail}".lower()
    if "openai" in blob or "platform.openai.com" in blob:
        if "gpt image" in blob or "/images" in blob or "images/edits" in blob:
            return "OpenAI GPT Image"
        return "OpenAI"
    if "deepseek" in blob:
        return "DeepSeek"
    if "google vision" in blob or "cloud vision" in blob or "vision api" in blob:
        return "Google Vision"
    if "gemini" in blob or "generativelanguage" in blob or "ai.studio" in blob or "ai.google" in blob:
        found = _GEMINI_MODEL_RE.search(blob)
        if found and found.group(0) != "gemini":
            return f"Gemini ({found.group(0)})"
        return "Gemini"
    return named or "AI"


def _provider_sentence(detail: str) -> str:
    raw = (detail or "").strip()
    match = _MESSAGE_RE.search(raw)
    if not match:
        return raw[:500]
    try:
        text = json.loads(f'"{match.group(1)}"')
    except json.JSONDecodeError:
        text = match.group(1)
    return str(text).strip()[:500] or raw[:500]


def _failure_kind(text: str) -> str:
    raw = (text or "").lower()
    if any(
        token in raw
        for token in (
            "credit_balance_exhausted",
            "no credits remaining",
            "credits are depleted",
            "prepayment credits",
            "insufficient_quota",
            "insufficient quota",
            "insufficient balance",
            "insufficient credit",
            "余额不足",
            "欠费",
            "账户余额",
        )
    ):
        return "credit"
    if any(token in raw for token in ("thiếu ", "missing ", "chưa cấu hình", "not configured")) and (
        "key" in raw or "api_key" in raw
    ):
        return "missing_key"
    if any(
        token in raw
        for token in (
            "billing_disabled",
            "billing not enabled",
            "payment required",
            "chưa bật billing",
        )
    ) or " 402" in f" {raw}" or raw.startswith("http 402"):
        return "billing"
    if any(
        token in raw
        for token in (
            "invalid api key",
            "unauthorized",
            "authentication failed",
            "permission_denied",
            "api key not valid",
        )
    ) or " 401" in f" {raw}" or raw.startswith("http 401"):
        return "auth"
    if any(
        token in raw
        for token in (
            "quota exceeded",
            "rate limit",
            "resource_exhausted",
            "resource exhausted",
            "too many requests",
            "limit exceeded",
        )
    ) or " 429" in f" {raw}" or raw.startswith("http 429"):
        return "quota"
    return "other"


def _account_name(provider: str) -> str:
    if provider.startswith("OpenAI"):
        return "OpenAI"
    if provider.startswith("Gemini"):
        return "Gemini"
    return provider


def describe_ai_failure(model: str, detail: str) -> AiFailure:
    """Tên đúng dịch vụ và đúng loại lỗi. Hết credit không ghi chung với thiếu key."""
    provider = _provider_label(model, detail)
    account = _account_name(provider)
    kind = _failure_kind(f"{model}\n{detail}")
    sentence = _provider_sentence(detail)
    if kind == "credit":
        headline = f"{provider} hết credit"
        action = f"Nạp credit cho {account} rồi chạy lại."
    elif kind == "billing":
        headline = f"{provider} chưa bật billing"
        action = f"Bật billing của {account} rồi chạy lại."
    elif kind == "missing_key":
        headline = f"{provider} thiếu API key"
        action = f"Thêm API key của {account} rồi chạy lại."
    elif kind == "auth":
        headline = f"{provider} sai API key"
        action = f"Sửa API key của {account} rồi chạy lại."
    elif kind == "quota":
        headline = f"{provider} bị giới hạn quota"
        action = f"Đợi hết giới hạn hoặc tăng quota {account} rồi chạy lại."
    else:
        headline = f"{provider} không gọi được"
        action = f"Job dừng gọi {provider} và tự thử lại sau 1 giờ."
    return AiFailure(provider, kind, headline, action, sentence)


def _site_label() -> str:
    return "188.com.vn"


def _recipients() -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in getattr(settings, "VPS_BACKUP_NOTIFY_EMAILS", None) or []:
        email = str(raw).strip().lower()
        if email and "@" in email and email not in seen:
            seen.add(email)
            out.append(email)
    try:
        from app.services.auth_failure_alert import _get_admin_recipient_emails

        for addr in _get_admin_recipient_emails():
            email = (addr or "").strip().lower()
            if email and "@" in email and email not in seen:
                seen.add(email)
                out.append(email)
    except Exception as exc:
        logger.warning("ai_run_alert: không đọc email admin (%s)", exc)
    return out


def _send(model: str, detail: str) -> None:
    try:
        _deliver(model, detail)
    finally:
        current = threading.current_thread()
        with _LOCK:
            _pending_sends[:] = [item for item in _pending_sends if item is not current]


def _deliver(model: str, detail: str) -> None:
    info = describe_ai_failure(model, detail)
    if not settings.is_smtp_configured():
        logger.warning("ai_run_alert skip: SMTP chưa cấu hình provider=%s", info.provider)
        return
    recipients = _recipients()
    if not recipients:
        logger.warning("ai_run_alert skip: không có email admin provider=%s", info.provider)
        return
    from app.services.email_service import send_email

    site = _site_label()
    subject = f"[{site}] {info.headline}"
    text_body = (
        f"{info.headline}.\n\n"
        f"Dịch vụ: {info.provider}\n"
        f"Lỗi từ nhà cung cấp: {info.sentence}\n\n"
        f"{info.action}\n"
        "Còn lỗi thì sau 24 giờ gửi lại email này.\n"
    )
    html_body = (
        f"<p><b>{html.escape(info.headline)}</b></p>"
        f"<p>Dịch vụ: {html.escape(info.provider)}<br>"
        f"Lỗi từ nhà cung cấp: {html.escape(info.sentence)}</p>"
        f"<p>{html.escape(info.action)}</p>"
        "<p>Còn lỗi thì sau 24 giờ gửi lại email này.</p>"
    )
    for addr in recipients:
        try:
            send_email(addr, subject, text_body, html_body)
            logger.info("ai_run_alert sent provider=%s kind=%s to=%s", info.provider, info.kind, addr)
        except Exception:
            logger.exception("ai_run_alert failed provider=%s to=%s", info.provider, addr)


def _same_ai(needle: str, name: str) -> bool:
    left = needle.strip().lower()
    right = name.strip().lower()
    if not left:
        return True
    if left in right or right in left:
        return True
    return any(token in left and token in right for token in ("gemini", "openai", "deepseek", "vision"))


def _pause_stamp(row: Dict[str, Any]) -> str:
    return str(row.get("paused_at") or row.get("sent_at") or "")


def ai_is_paused(name_part: str = "") -> bool:
    """Còn lỗi trong 1 giờ thì job tự động không gọi API lại."""
    needle = (name_part or "").strip().lower()
    now = datetime.now(timezone.utc)
    with _LOCK:
        issues = _load().get("open") or {}
    if not isinstance(issues, dict):
        return False
    for name, row in issues.items():
        if needle and not _same_ai(needle, str(name)):
            continue
        if isinstance(row, dict) and not retry_is_due(_pause_stamp(row), now):
            return True
    return False


def failure_should_auto_resume(kind: str, detail: str) -> bool:
    """Lỗi máy chủ tạm thời: job giữ tiến độ và tự chạy lại, không đóng Error."""
    if (kind or "").strip().lower() != "other":
        return False
    text = (detail or "").lower()
    if "gpt_image_failed" in text or "gemini_review_failed" in text:
        return False
    if "mực loang vẫn còn sau" in text:
        return False
    return True


def format_pause_retry_local(name_part: str = "") -> str:
    """Giờ Việt Nam job được gọi lại. Rỗng nếu hiện không bị khóa."""
    raw = ai_pause_retry_at(name_part)
    if not raw:
        return ""
    try:
        stamp = datetime.fromisoformat(raw)
    except ValueError:
        return ""
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    local = stamp.astimezone(timezone(timedelta(hours=7)))
    return local.strftime("%H:%M %d/%m")


_PAUSE_NEEDLES = (
    ("openai", "openai"),
    ("gemini", "gemini"),
    ("deepseek", "deepseek"),
    ("vision", "vision"),
)


def ai_wait_still_blocked(message: str) -> bool:
    """True khi nhà cung cấp nêu trong thông báo job vẫn còn trong giờ nghỉ."""
    text = (message or "").lower()
    named = [needle for token, needle in _PAUSE_NEEDLES if token in text]
    if not named:
        return ai_is_paused("")
    return any(ai_is_paused(needle) for needle in named)


def ai_pause_retry_at(name_part: str = "") -> str:
    """Mốc UTC job được gọi lại. Rỗng nếu hiện không bị khóa."""
    needle = (name_part or "").strip().lower()
    now = datetime.now(timezone.utc)
    with _LOCK:
        issues = _load().get("open") or {}
    if not isinstance(issues, dict):
        return ""
    latest = None
    for name, row in issues.items():
        if needle and not _same_ai(needle, str(name)):
            continue
        if not isinstance(row, dict):
            continue
        stamp = _pause_stamp(row)
        if retry_is_due(stamp, now):
            continue
        try:
            sent = datetime.fromisoformat(stamp)
        except ValueError:
            continue
        if sent.tzinfo is None:
            sent = sent.replace(tzinfo=timezone.utc)
        until = sent + _RETRY_AFTER
        if latest is None or until > latest:
            latest = until
    return latest.isoformat() if latest else ""


def notify_ai_down(model: str, detail: str) -> None:
    name = (model or "AI").strip() or "AI"
    message = _redact(detail) or "Không rõ lỗi"
    now = datetime.now(timezone.utc)
    with _LOCK:
        state = _load()
        issues = state.setdefault("open", {})
        row = issues.get(name) if isinstance(issues.get(name), dict) else {}
        paused_at = now.isoformat()
        if not alert_is_due(str(row.get("sent_at") or ""), now):
            row["detail"] = message
            row["seen_at"] = paused_at
            row["paused_at"] = paused_at
            issues[name] = row
            _save(state)
            return
        issues[name] = {
            "detail": message,
            "sent_at": paused_at,
            "seen_at": paused_at,
            "paused_at": paused_at,
        }
        _save(state)
    failure = describe_ai_failure(name, message)
    logger.info("ai_run_alert queue provider=%s kind=%s", failure.provider, failure.kind)
    thread = threading.Thread(target=_send, args=(name, message), daemon=True)
    with _LOCK:
        _pending_sends.append(thread)
    thread.start()


def flush_pending_ai_alerts(timeout: float = 60) -> None:
    """Đợi mail gửi xong trước khi process job thoát. Thread nền bị cắt thì thư không ra khỏi máy."""
    with _LOCK:
        threads = [item for item in _pending_sends if item is not threading.current_thread()]
        _pending_sends.clear()
    for thread in threads:
        join = getattr(thread, "join", None)
        alive = getattr(thread, "is_alive", None)
        if not callable(join) or not callable(alive) or not alive():
            continue
        join(timeout)
        if alive():
            logger.warning("ai_run_alert chưa gửi xong sau %.0fs", timeout)


def mark_ai_ok(model: str) -> None:
    name = (model or "").strip()
    if not name:
        return
    with _LOCK:
        state = _load()
        issues = state.get("open") or {}
        removed = [key for key in list(issues) if _same_ai(name, str(key))]
        if not removed:
            return
        for key in removed:
            issues.pop(key, None)
        state["open"] = issues
        _save(state)


def raise_ai_stopped(model: str, detail: str) -> None:
    """Báo admin rồi dừng. Không trả về."""
    notify_ai_down(model, detail)
    raise AiApiStopped(f"AI_API_STOPPED {model}: {detail}")
