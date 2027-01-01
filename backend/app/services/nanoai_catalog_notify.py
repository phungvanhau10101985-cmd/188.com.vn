"""Thông báo nền sang NanoAI để kéo catalog gia tăng ngay khi kho có thay đổi sản phẩm."""
from __future__ import annotations

import logging
import os
import threading
from typing import Callable, Dict, Optional, Tuple

import requests

from app.core.config import settings
from app.services import nanoai_partner_search

logger = logging.getLogger(__name__)

_DEFAULT_DEBOUNCE_SECONDS = 2.0
_NOTIFY_TIMEOUT_SECONDS = 20.0
_DEFAULT_SOURCE_ORIGIN = "https://188.com.vn"

PostNotifyFn = Callable[[str, Dict[str, str], Dict[str, str]], Tuple[int, str]]

_lock = threading.Lock()
_timer: Optional[threading.Timer] = None
_pending_reason: str = ""
_running = False
_rerun_requested = False


def _notify_enabled() -> bool:
    raw = (os.getenv("NANOAI_CATALOG_SYNC_NOTIFY_ENABLED", "1") or "1").strip().lower()
    if raw in ("0", "false", "no", "off"):
        return False
    if os.getenv("PYTEST_CURRENT_TEST") and os.getenv("NANOAI_ALLOW_NOTIFY_IN_PYTEST") != "1":
        return False
    return nanoai_partner_search.is_configured()


def build_nanoai_catalog_notify_url() -> Optional[str]:
    if not nanoai_partner_search.is_configured():
        return None
    base = (getattr(settings, "NANOAI_API_BASE", None) or "https://nanoai.vn").rstrip("/")
    partner = (getattr(settings, "NANOAI_PARTNER_ID", None) or "").strip()
    if not base or not partner:
        return None
    return f"{base}/api/messaging/partners/{partner}/inventory/external-sync-notify"


def _resolve_source_origin() -> str:
    site = (
        getattr(settings, "PUBLIC_SITE_URL", None)
        or getattr(settings, "FRONTEND_URL", None)
        or os.getenv("PUBLIC_SITE_URL")
        or _DEFAULT_SOURCE_ORIGIN
    )
    return str(site or _DEFAULT_SOURCE_ORIGIN).strip().rstrip("/") or _DEFAULT_SOURCE_ORIGIN


def _default_post(url: str, headers: Dict[str, str], payload: Dict[str, str]) -> Tuple[int, str]:
    resp = requests.post(url, headers=headers, json=payload, timeout=_NOTIFY_TIMEOUT_SECONDS)
    return resp.status_code, (resp.text or "")[:300]


def send_nanoai_catalog_sync_notify_now(
    *,
    reason: str = "product_changed",
    source_origin: Optional[str] = None,
    post_fn: Optional[PostNotifyFn] = None,
) -> bool:
    url = build_nanoai_catalog_notify_url()
    token = (getattr(settings, "NANOAI_BEARER_TOKEN", None) or "").strip()
    if not url or not token:
        return False
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    payload = {
        "source": (source_origin or _resolve_source_origin()).strip(),
        "reason": (reason or "product_changed").strip()[:120],
    }
    fn = post_fn or _default_post
    try:
        status, snippet = fn(url, headers, payload)
        if 200 <= status < 300:
            return True
        logger.warning(
            "NanoAI catalog sync notify returned status=%s reason=%s body=%s",
            status,
            reason,
            snippet,
        )
        return False
    except Exception as exc:
        logger.warning("NanoAI catalog sync notify failed reason=%s: %s", reason, exc)
        return False


def _drain_notify_worker() -> None:
    global _running, _rerun_requested, _pending_reason
    while True:
        with _lock:
            reason = _pending_reason or "product_changed"
            _rerun_requested = False
        send_nanoai_catalog_sync_notify_now(reason=reason)
        with _lock:
            if _rerun_requested:
                continue
            _running = False
            return


def schedule_nanoai_catalog_sync_notify(
    reason: str = "product_changed",
    *,
    debounce_seconds: float = _DEFAULT_DEBOUNCE_SECONDS,
) -> bool:
    """Gom các thay đổi sản phẩm liên tiếp trong vài giây thành một tín hiệu đẩy nền sang NanoAI."""
    global _timer, _pending_reason, _running, _rerun_requested
    if not _notify_enabled():
        return False

    def _fire() -> None:
        global _timer, _running, _rerun_requested
        with _lock:
            _timer = None
            if _running:
                _rerun_requested = True
                return
            _running = True
        _drain_notify_worker()

    delay = max(0.05, float(debounce_seconds))
    with _lock:
        _pending_reason = (reason or "product_changed").strip()[:120]
        if _running:
            _rerun_requested = True
            return True
        if _timer is not None:
            _timer.cancel()
        timer = threading.Timer(delay, _fire)
        timer.daemon = True
        _timer = timer
        timer.start()
    return True
