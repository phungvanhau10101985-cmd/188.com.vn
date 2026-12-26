"""Tuỳ chọn bản địa hóa ảnh do admin bật trên UI (persist JSON, không cần restart)."""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from app.core.config import settings

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_prefs_cache: Dict[str, Any] | None = None
_prefs_cache_path: Optional[Path] = None
_prefs_cache_mtime_ns: Optional[int] = None


def _prefs_path() -> Path:
    root = Path(getattr(settings, "IMAGE_LOCALIZATION_RUNTIME_DIR", "") or "").expanduser()
    if not str(root).strip():
        root = Path(__file__).resolve().parents[2] / "runtime" / "image_localization"
    path = root / "admin_prefs.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _load_prefs_unlocked() -> Dict[str, Any]:
    global _prefs_cache, _prefs_cache_path, _prefs_cache_mtime_ns
    path = _prefs_path()
    try:
        stat = path.stat()
        mtime_ns: Optional[int] = stat.st_mtime_ns
    except FileNotFoundError:
        mtime_ns = None
    except OSError:
        mtime_ns = None

    if (
        _prefs_cache is not None
        and _prefs_cache_path == path
        and _prefs_cache_mtime_ns == mtime_ns
    ):
        return dict(_prefs_cache)

    _prefs_cache_path = path
    _prefs_cache_mtime_ns = mtime_ns
    if mtime_ns is None:
        _prefs_cache = {}
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        _prefs_cache = raw if isinstance(raw, dict) else {}
    except Exception as exc:
        logger.warning("image_localization admin_prefs read failed: %s", exc)
        _prefs_cache = {}
    return dict(_prefs_cache)


def _save_prefs_unlocked(data: Dict[str, Any]) -> None:
    global _prefs_cache, _prefs_cache_path, _prefs_cache_mtime_ns
    path = _prefs_path()
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    _prefs_cache = dict(data)
    _prefs_cache_path = path
    try:
        _prefs_cache_mtime_ns = path.stat().st_mtime_ns
    except OSError:
        _prefs_cache_mtime_ns = None


def deepseek_off_peak_only_env_default() -> bool:
    return bool(getattr(settings, "IMAGE_LOCALIZATION_DEEPSEEK_OFF_PEAK_ONLY", False))


def deepseek_off_peak_only_effective() -> bool:
    with _lock:
        prefs = _load_prefs_unlocked()
    if "deepseek_off_peak_only" in prefs:
        return bool(prefs["deepseek_off_peak_only"])
    return deepseek_off_peak_only_env_default()


def deepseek_off_peak_only_runtime_overridden() -> bool:
    with _lock:
        prefs = _load_prefs_unlocked()
    return "deepseek_off_peak_only" in prefs


def set_deepseek_off_peak_only(enabled: bool) -> bool:
    with _lock:
        prefs = _load_prefs_unlocked()
        prefs["deepseek_off_peak_only"] = bool(enabled)
        _save_prefs_unlocked(prefs)
    return deepseek_off_peak_only_effective()


def auto_run_env_default() -> bool:
    return bool(getattr(settings, "IMAGE_LOCALIZATION_AUTO_RUN_ENABLED", True))


def auto_run_effective() -> bool:
    with _lock:
        prefs = _load_prefs_unlocked()
    if "auto_run_enabled" in prefs:
        return bool(prefs["auto_run_enabled"])
    return auto_run_env_default()


def auto_run_runtime_overridden() -> bool:
    with _lock:
        prefs = _load_prefs_unlocked()
    return "auto_run_enabled" in prefs


def auto_run_toggled_at() -> Optional[datetime]:
    with _lock:
        prefs = _load_prefs_unlocked()
    raw = str(prefs.get("auto_run_toggled_at") or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def set_auto_run_enabled(enabled: bool) -> bool:
    with _lock:
        prefs = _load_prefs_unlocked()
        prefs["auto_run_enabled"] = bool(enabled)
        prefs["auto_run_toggled_at"] = datetime.now(timezone.utc).isoformat()
        _save_prefs_unlocked(prefs)
    return auto_run_effective()
