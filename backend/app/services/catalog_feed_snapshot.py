"""Feed Google / Meta / TikTok ghi ra file, rồi mới trả file.

Quét ~50k sản phẩm ngay trong StreamingResponse giữ transaction Postgres suốt
lúc mạng đối tác tải chậm (idle in transaction nhiều phút) và chiếm GIL của
process API. Ba feed cùng lúc là ba lần quét. File snapshot đóng connection
trước khi client tải, và chỉ một lần quét chạy tại một thời điểm.
"""

from __future__ import annotations

import contextlib
import logging
import os
import threading
import time
from pathlib import Path
from typing import Callable, Iterator

from sqlalchemy.orm import Session

try:
    import fcntl as _fcntl
except ImportError:  # Windows local dev
    _fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

CATALOG_FEED_MAX_AGE_SECONDS = 900

_BUILD_LOCK = threading.Lock()
_SCHEDULE_LOCK = threading.Lock()
_BUILDING: set[str] = set()


@contextlib.contextmanager
def _cross_worker_lock(path: Path):
    """Khóa liên tiến trình (nhiều Uvicorn worker) để không ghi đè cùng 1 feed TSV."""
    if _fcntl is None:
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(f".{path.name}.lock")
    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        _fcntl.flock(lock_fh.fileno(), _fcntl.LOCK_EX)
        try:
            yield
        finally:
            try:
                _fcntl.flock(lock_fh.fileno(), _fcntl.LOCK_UN)
            except Exception:
                pass


def catalog_feed_dir() -> Path:
    root = Path(__file__).resolve().parents[2] / "temp_uploads" / "catalog_feeds"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _snapshot_path(name: str, directory: Path | None = None) -> Path:
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in name)
    return (directory or catalog_feed_dir()) / f"{safe}.tsv"


def _is_fresh(path: Path, max_age_seconds: int) -> bool:
    if not path.is_file() or path.stat().st_size <= 0:
        return False
    age = time.time() - path.stat().st_mtime
    return age < max_age_seconds


def _write_lines(path: Path, lines: Iterator[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as handle:
            for index, line in enumerate(lines):
                handle.write(line)
                if not line.endswith("\n"):
                    handle.write("\n")
                if index and index % 100 == 0:
                    time.sleep(0)
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if attempt >= 4:
                    raise
                time.sleep(0.02 * (attempt + 1))
    except Exception:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        raise


def _build(name: str, produce: Callable[[Session], Iterator[str]], path: Path) -> None:
    from app.db.export_session import close_export_session, get_export_db_session

    db = get_export_db_session()
    try:
        _write_lines(path, produce(db))
    finally:
        close_export_session(db)
    logger.info("catalog feed snapshot written: %s (%s bytes)", name, path.stat().st_size)


def _schedule(name: str, produce: Callable[[Session], Iterator[str]], path: Path, max_age_seconds: int) -> None:
    with _SCHEDULE_LOCK:
        if name in _BUILDING:
            return
        _BUILDING.add(name)

    def _run() -> None:
        try:
            with _BUILD_LOCK, _cross_worker_lock(path):
                if _is_fresh(path, max_age_seconds):
                    return
                _build(name, produce, path)
        except Exception:
            logger.exception("catalog feed snapshot failed: %s", name)
        finally:
            with _SCHEDULE_LOCK:
                _BUILDING.discard(name)

    threading.Thread(target=_run, name=f"catalog-feed-{name}", daemon=True).start()


def ensure_catalog_feed_file(
    name: str,
    produce: Callable[[Session], Iterator[str]],
    *,
    max_age_seconds: int = CATALOG_FEED_MAX_AGE_SECONDS,
    directory: Path | None = None,
) -> Path:
    """Trả file TSV. Lần đầu chưa có file thì dựng ngay; lần sau trả file cũ và dựng nền."""
    path = _snapshot_path(name, directory)
    if _is_fresh(path, max_age_seconds):
        return path
    if path.is_file() and path.stat().st_size > 0:
        _schedule(name, produce, path, max_age_seconds)
        return path
    with _BUILD_LOCK, _cross_worker_lock(path):
        if _is_fresh(path, max_age_seconds):
            return path
        _build(name, produce, path)
    return path
