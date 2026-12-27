from __future__ import annotations

import logging
import os
import random
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from itertools import islice
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.session import SessionLocal
from app.models.product import Product
from app.services.import_batch_url_coercion import (
    FETCH_TARGET_CSSBUY,
    FETCH_TARGET_PANDAMALL,
    FETCH_TARGET_VIPOMALL,
    coerce_url_for_excel_batch_import,
)
from app.services.import_cssbuy_client import evaluate_cssbuy_pdp_stock
from app.services.import_source_ids import (
    legacy_mirror_link_ilike_patterns,
    legacy_mirror_link_markers,
    normalize_product_import_url,
)
from app.services.source_variant_oos import apply_source_stock_variant_policy
from app.services.vipomall_source_stock import (
    VIPOMALL_REDIRECT_CROSS_CHECK_MARKER,
    evaluate_vipomall_source_stock_from_url,
)

logger = logging.getLogger(__name__)

_queue: deque[int] = deque()
_queued_ids: set[int] = set()
_queue_lock = threading.Lock()
_worker_started = False
_worker_thread_ref: Optional[threading.Thread] = None
_worker_lock = threading.Lock()

SOURCE_STOCK_WORKER_STATE_ROW_ID = 1
# checking/queued lâu hơn khoảng này = worker chết giữa chừng, đưa lại hàng chờ.
SOURCE_STOCK_IN_PROGRESS_STALE_MINUTES = 30
_HEARTBEAT_FILE = os.environ.get(
    "SOURCE_STOCK_WORKER_HEARTBEAT_FILE",
    "/tmp/188-stock-worker.heartbeat",
)
_worker_pause_cached_at_mono: float = -1000.0
_worker_pause_cached: bool = False
_worker_pause_updated_at: Optional[datetime] = None
_worker_pause_lock = threading.Lock()
_WORKER_PAUSE_CACHE_SECONDS = 2.5
_last_stale_reclaim_mono: float = -1000.0
_STALE_RECLAIM_INTERVAL_SECONDS = 60.0


def touch_source_stock_worker_heartbeat() -> None:
    """Báo process 188-stock-worker còn sống. API đọc file này, không đọc thread của chính nó."""
    path = _HEARTBEAT_FILE
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "a", encoding="utf-8"):
            pass
        os.utime(path, None)
    except Exception:
        logger.debug("source stock heartbeat failed", exc_info=True)


def source_stock_worker_heartbeat_age_seconds() -> Optional[float]:
    try:
        return max(0.0, time.time() - os.path.getmtime(_HEARTBEAT_FILE))
    except OSError:
        return None


def invalidate_source_stock_worker_pause_cache() -> None:
    global _worker_pause_cached_at_mono
    with _worker_pause_lock:
        _worker_pause_cached_at_mono = -1000.0


def worker_pause_db_snapshot(*, force_refresh: bool = False) -> Tuple[bool, Optional[datetime]]:
    """Đọc cờ paused từ DB (cache ngắn giữa các lần trong worker)."""
    global _worker_pause_cached_at_mono, _worker_pause_cached, _worker_pause_updated_at
    now_m = time.monotonic()
    with _worker_pause_lock:
        if (
            not force_refresh
            and (now_m - _worker_pause_cached_at_mono) < _WORKER_PAUSE_CACHE_SECONDS
        ):
            return _worker_pause_cached, _worker_pause_updated_at
    from app.models.source_stock_worker_state import SourceStockWorkerState

    db = SessionLocal()
    try:
        row = (
            db.query(SourceStockWorkerState)
            .filter(SourceStockWorkerState.id == SOURCE_STOCK_WORKER_STATE_ROW_ID)
            .first()
        )
        paused = bool(row.paused) if row else False
        upd = row.updated_at if row else None
    finally:
        db.close()

    with _worker_pause_lock:
        _worker_pause_cached = paused
        _worker_pause_updated_at = upd
        _worker_pause_cached_at_mono = time.monotonic()

    return paused, upd


def set_source_stock_worker_paused(db: Session, paused: bool) -> None:
    """Ghi cờ paused (singleton id=1); commit trong session được truyền."""
    from app.models.source_stock_worker_state import SourceStockWorkerState

    row = (
        db.query(SourceStockWorkerState)
        .filter(SourceStockWorkerState.id == SOURCE_STOCK_WORKER_STATE_ROW_ID)
        .first()
    )
    upd = _utcnow()
    if row is None:
        row = SourceStockWorkerState(
            id=SOURCE_STOCK_WORKER_STATE_ROW_ID,
            paused=paused,
            updated_at=upd,
        )
        db.add(row)
    else:
        row.paused = paused
        row.updated_at = upd
    db.commit()
    invalidate_source_stock_worker_pause_cache()


def get_source_stock_worker_memory_queue_depth() -> int:
    with _queue_lock:
        return len(_queue)


def clear_source_stock_in_memory_queue() -> Dict[str, int]:
    """Xóa deque id trong-process (worker của process nhận request). Không xóa hàng chờ/ghi nhận của process khác."""
    with _queue_lock:
        n = len(_queue)
        _queue.clear()
        _queued_ids.clear()
    return {"cleared_count": n}


def _utc_iso(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    u = dt
    if u.tzinfo is None:
        u = u.replace(tzinfo=timezone.utc)
    return u.isoformat()


def _bulk_product_mini_payloads(sess: Session, ids: Sequence[int]) -> Dict[int, Dict[str, Any]]:
    uniq: List[int] = []
    seen_ids: set[int] = set()
    for raw in ids:
        try:
            xi = int(raw)
        except (TypeError, ValueError):
            continue
        if xi <= 0 or xi in seen_ids:
            continue
        seen_ids.add(xi)
        uniq.append(xi)
    if not uniq:
        return {}
    rows = sess.query(Product).filter(Product.id.in_(uniq)).all()
    out: Dict[int, Dict[str, Any]] = {}
    for p in rows:
        pk = int(p.id)
        out[pk] = {
            "product_db_id": pk,
            "product_code": ((p.product_id or "").strip() or None),
            "name": (p.name or "")[:220],
            "link_default": ((p.link_default or "").strip() or None),
            "source_stock_check_platform": ((p.source_stock_check_platform or "").strip() or None),
        }
    return out


def _peek_memory_queue_product_ids(limit: int = 8) -> List[int]:
    n = max(0, limit)
    if not n:
        return []
    with _queue_lock:
        return list(islice(_queue, 0, n))


def _worker_progress_mark_started(product_id: int) -> None:
    from app.models.source_stock_worker_state import SourceStockWorkerState

    pid = int(product_id)
    if pid <= 0:
        return
    db = SessionLocal()
    try:
        row = db.query(SourceStockWorkerState).filter(SourceStockWorkerState.id == SOURCE_STOCK_WORKER_STATE_ROW_ID).first()
        now = _utcnow()
        if row is None:
            row = SourceStockWorkerState(
                id=SOURCE_STOCK_WORKER_STATE_ROW_ID,
                paused=False,
                updated_at=now,
                checking_product_db_id=pid,
                checking_started_at=now,
            )
            db.add(row)
        else:
            row.checking_product_db_id = pid
            row.checking_started_at = now
            row.updated_at = now
        db.commit()
    except Exception as exc:
        db.rollback()
        logger.warning("worker progress mark_started failed pid=%s: %s", product_id, exc)
    finally:
        db.close()


def _worker_progress_mark_finished(
    product_id: int,
    status: str,
    *,
    products_commit_ok: Optional[bool] = None,
    products_commit_detail: Optional[str] = None,
) -> None:
    from app.models.source_stock_worker_state import SourceStockWorkerState

    pid = int(product_id)
    if pid <= 0:
        return
    st = (status or "unknown")[:64]
    db = SessionLocal()
    try:
        row = db.query(SourceStockWorkerState).filter(SourceStockWorkerState.id == SOURCE_STOCK_WORKER_STATE_ROW_ID).first()
        now = _utcnow()
        if row is None:
            row = SourceStockWorkerState(
                id=SOURCE_STOCK_WORKER_STATE_ROW_ID,
                paused=False,
                updated_at=now,
                last_done_product_db_id=pid,
                last_done_finished_at=now,
                last_done_source_stock_status=st,
            )
            db.add(row)
        else:
            row.checking_product_db_id = None
            row.checking_started_at = None
            row.last_done_product_db_id = pid
            row.last_done_finished_at = now
            row.last_done_source_stock_status = st
            row.updated_at = now

        if products_commit_ok is not None:
            row.last_products_commit_ok = bool(products_commit_ok)
            row.last_products_commit_at = now
            row.last_products_commit_detail = (products_commit_detail or "")[:920] or (
                "Đã ghi vào worker state (không kèm mô tả)."
            )

        db.commit()
    except Exception as exc:
        db.rollback()
        logger.warning("worker progress mark_finished failed pid=%s: %s", product_id, exc)
    finally:
        db.close()


def get_source_stock_worker_admin_snapshot(*, force_refresh_pause: bool = False) -> Dict[str, Any]:
    paused, pause_updated = worker_pause_db_snapshot(force_refresh=force_refresh_pause)
    env_on = bool(getattr(settings, "SOURCE_STOCK_CHECK_ENABLED", True))
    runs_in_this_process = bool(getattr(settings, "SOURCE_STOCK_CHECK_RUN_DAEMON", True))
    depth = get_source_stock_worker_memory_queue_depth()
    thread_alive = bool(_worker_thread_ref and _worker_thread_ref.is_alive())
    daemon_flag = bool(_worker_started)

    idle: Optional[str]
    reason_vi = ""
    if not env_on:
        idle = "disabled_by_env"
        reason_vi = "Đã tắt SOURCE_STOCK_CHECK_ENABLED — worker không được khởi động."
    elif paused:
        idle = "paused_via_db"
        reason_vi = "Tạm dừng qua DB — mọi process backend có quyền DB đều không scrape trong vòng lặp."
    elif not runs_in_this_process:
        # Playwright nằm ở PM2 188-stock-worker. Nhịp file được ghi mỗi vòng lặp.
        age = source_stock_worker_heartbeat_age_seconds()
        fresh_sec = max(180, int(settings.SOURCE_STOCK_CHECK_INTERVAL_SECONDS) * 3)
        thread_alive = age is not None and age <= fresh_sec
        daemon_flag = thread_alive
        if thread_alive:
            idle = None
            reason_vi = ""
        else:
            idle = "external_worker_down"
            reason_vi = (
                "Không thấy nhịp 188-stock-worker. "
                "Kiểm tra: pm2 describe 188-stock-worker"
            )
    elif not daemon_flag:
        idle = "daemon_not_started"
        reason_vi = "Daemon chưa bật trong process báo snapshot này."
    elif not thread_alive:
        idle = "thread_not_alive"
        reason_vi = "Luồng worker không còn sống trong process này — nên khởi động lại tiến trình backend."
    else:
        idle = None

    if not runs_in_this_process and env_on:
        age = source_stock_worker_heartbeat_age_seconds()
        fresh_sec = max(180, int(settings.SOURCE_STOCK_CHECK_INTERVAL_SECONDS) * 3)
        thread_alive = age is not None and age <= fresh_sec
        daemon_flag = thread_alive

    pu_iso = _utc_iso(pause_updated)

    checking: Optional[Dict[str, Any]] = None
    last_completed: Optional[Dict[str, Any]] = None
    upcoming_candidates: List[Dict[str, Any]] = []

    from app.models.source_stock_worker_state import SourceStockWorkerState

    products_commit_audit: Optional[Dict[str, Any]] = None

    dbx = SessionLocal()
    try:
        row_ws = (
            dbx.query(SourceStockWorkerState)
            .filter(SourceStockWorkerState.id == SOURCE_STOCK_WORKER_STATE_ROW_ID)
            .first()
        )
        peek_mem = _peek_memory_queue_product_ids(8)
        db_due_ids: List[int] = []
        try:
            db_due_ids = _preview_upcoming_db_product_ids(dbx, 12)
        except Exception as exc:
            logger.warning("preview upcoming db product ids failed: %s", exc)

        agg_ids: List[int] = []
        if row_ws and row_ws.checking_product_db_id:
            agg_ids.append(int(row_ws.checking_product_db_id))
        if row_ws and row_ws.last_done_product_db_id:
            agg_ids.append(int(row_ws.last_done_product_db_id))
        agg_ids.extend(peek_mem)
        agg_ids.extend(db_due_ids)
        mins = _bulk_product_mini_payloads(dbx, agg_ids)

        if row_ws and row_ws.checking_product_db_id:
            cid = int(row_ws.checking_product_db_id)
            chk = dict(
                mins.get(cid)
                or {"product_db_id": cid, "product_code": None, "name": None, "link_default": None}
            )
            chk["checking_started_at_utc_iso"] = _utc_iso(row_ws.checking_started_at)
            checking = chk

        if row_ws and row_ws.last_done_product_db_id:
            lid = int(row_ws.last_done_product_db_id)
            lc = dict(
                mins.get(lid)
                or {"product_db_id": lid, "product_code": None, "name": None, "link_default": None}
            )
            lc["finished_at_utc_iso"] = _utc_iso(row_ws.last_done_finished_at)
            st_done = (row_ws.last_done_source_stock_status or "").strip()
            lc["source_stock_status"] = st_done or None
            last_completed = lc

        seen_next: set[int] = set()
        for pid in peek_mem:
            if pid in seen_next:
                continue
            seen_next.add(pid)
            m = dict(
                mins.get(pid)
                or {"product_db_id": pid, "product_code": None, "name": None, "link_default": None}
            )
            m["queue_hint"] = "memory_fifo"
            m["queue_hint_vi"] = "Đầu hàng chờ RAM của process báo KPI này (ưu tiên trước scheduler DB)."
            upcoming_candidates.append(m)
        for pid in db_due_ids:
            if pid in seen_next:
                continue
            seen_next.add(pid)
            m = dict(
                mins.get(pid)
                or {"product_db_id": pid, "product_code": None, "name": None, "link_default": None}
            )
            m["queue_hint"] = "db_due_next"
            m["queue_hint_vi"] = "Dự kiến lần «claim» từ DB nếu hàng chờ RAM trống hoặc hết FIFO."
            upcoming_candidates.append(m)

        if row_ws is not None and getattr(row_ws, "last_products_commit_at", None) is not None:
            lid_done = int(row_ws.last_done_product_db_id) if row_ws.last_done_product_db_id else None
            products_commit_audit = {
                "ok": row_ws.last_products_commit_ok,
                "at_utc_iso": _utc_iso(row_ws.last_products_commit_at),
                "detail": ((row_ws.last_products_commit_detail or "").strip() or None),
                "product_db_id": lid_done,
                "consistency_hint_vi": None,
            }
            co_ok = row_ws.last_products_commit_ok
            if co_ok is False:
                products_commit_audit["consistency_hint_vi"] = (
                    "Audit: lần scrape gần nhất không xác nhận được commit bảng products — xem detail."
                )
            elif co_ok is True and lid_done:
                pr = (
                    dbx.query(Product.source_stock_checked_at, Product.source_stock_status)
                    .filter(Product.id == lid_done)
                    .first()
                )
                if pr is None:
                    products_commit_audit["consistency_hint_vi"] = (
                        f"Đối chiếu DB: không còn products.id={lid_done} — không đọc được checked_at."
                    )
                else:
                    ca, stp = pr
                    if ca is None:
                        products_commit_audit["consistency_hint_vi"] = (
                            f"Đối chiếu DB: products.id={lid_done} có source_stock_checked_at = NULL — "
                            "lệch với audit commit OK."
                        )
                    else:
                        done_t = row_ws.last_done_finished_at
                        cax = ca
                        if cax.tzinfo is None:
                            cax = cax.replace(tzinfo=timezone.utc)
                        if done_t is not None:
                            dt = done_t
                            if dt.tzinfo is None:
                                dt = dt.replace(tzinfo=timezone.utc)
                            skew_sec = abs((cax - dt).total_seconds())
                        else:
                            skew_sec = 0.0
                        st_match = (stp or "").strip().lower() == (
                            (row_ws.last_done_source_stock_status or "").strip().lower()
                        )
                        if skew_sec > 125 or not st_match:
                            products_commit_audit["consistency_hint_vi"] = (
                                "Đối chiếu DB: worker state và dòng products có thể lệch (thời gian checked_at >2 phút "
                                f"so với last_done_* hoặc khác status). products.status={stp!r}, worker={row_ws.last_done_source_stock_status!r}."
                            )
                        else:
                            products_commit_audit["consistency_hint_vi"] = (
                                f"Đối chiếu DB: khớp products.id={lid_done} "
                                "(status + checked_at gần thời điểm last_done)."
                            )
    finally:
        dbx.close()

    if paused and last_completed and (last_completed.get("source_stock_status") or "") == "blocked":
        idle = "paused_all_platforms_blocked"
        reason_vi = (
            "Vipomall, PandaMall và CSSBuy đều bị Cloudflare — worker đã dừng và đã gửi email admin. "
            "Bật lại khi hết chặn."
        )

    next_primary = upcoming_candidates[0] if upcoming_candidates else None

    return {
        "env_source_stock_check_enabled": env_on,
        "worker_runs_in_api": runs_in_this_process,
        "worker_process_name": "188-api" if runs_in_this_process else "188-stock-worker",
        "db_paused": paused,
        "db_pause_updated_at_utc_iso": pu_iso,
        "daemon_thread_started_flag": daemon_flag,
        "daemon_thread_alive": thread_alive,
        "process_in_memory_queue_depth": depth,
        "check_interval_seconds": int(settings.SOURCE_STOCK_CHECK_INTERVAL_SECONDS),
        "effective_idle_reason": idle,
        "effective_idle_hint_vi": reason_vi or None,
        "deployment_notes_vi": (
            "Trên VPS, Chromium chạy trong PM2 188-stock-worker (pool DB 2+1). "
            "188-api chỉ ghi hàng chờ vào DB và không mở browser. "
            "Máy dev: SOURCE_STOCK_CHECK_RUN_DAEMON=true thì daemon nằm trong process API."
            if not runs_in_this_process
            else (
                "Daemon source-stock-checker đang nằm trong process API này. "
                "Trên VPS hãy tắt SOURCE_STOCK_CHECK_RUN_DAEMON ở 188-api và chạy 188-stock-worker."
            )
        ),
        "checking": checking,
        "last_completed": last_completed,
        "next_upcoming_primary": next_primary,
        "upcoming_candidates": upcoming_candidates[:10],
        "products_commit_audit": products_commit_audit,
        "progress_notes_vi": (
            "«Đang scrape» và «Vừa xong» ghi vào DB (chia sẻ giữa mọi process). "
            "«Sắp tới» là ước lượng: SP đầu hàng chờ RAM của process này, rồi SP đến hạn trong DB "
            "(cùng thứ tự claim) — không đảm bảo từng-bytes nếu có nhiều replica khác chiếm claim."
        ),
    }


@dataclass
class SourceStockCheckResult:
    status: str
    error: Optional[str] = None
    checked_via: Optional[str] = None  # cssbuy | vipomall | pandamall


def _result_is_conclusive_stock(r: SourceStockCheckResult) -> bool:
    return (r.status or "").strip().lower() in {"in_stock", "out_of_stock"}


def _result_should_fallback_next_platform(r: SourceStockCheckResult) -> bool:
    """Chỉ Cloudflare/CAPTCHA (blocked) mới chuyển nền. Hết hàng, còn hàng, lỗi kỹ thuật thì dừng."""
    return (r.status or "").strip().lower() == "blocked"


def _vipomall_result_needs_pandamall_cross_check(r: SourceStockCheckResult) -> bool:
    return (
        (r.status or "").strip().lower() == "error"
        and (r.checked_via or "").strip().lower() == "vipomall"
        and VIPOMALL_REDIRECT_CROSS_CHECK_MARKER in (r.error or "")
    )


def _compute_worker_sleep_seconds(
    base_seconds: int,
    jitter_seconds: int = 0,
    *,
    rng: Any = random,
) -> int:
    base = max(5, int(base_seconds))
    jitter = min(max(0, int(jitter_seconds)), max(0, base // 2))
    if jitter <= 0:
        return base
    return max(5, base + int(rng.randint(-jitter, jitter)))


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def source_stock_in_progress_is_stale(
    status: Optional[str],
    next_check_at: Optional[datetime],
    *,
    now: Optional[datetime] = None,
    stale_minutes: int = SOURCE_STOCK_IN_PROGRESS_STALE_MINUTES,
) -> bool:
    """queued/checking mà không còn lần chạy sống (next_check trống hoặc quá hạn)."""
    st = (status or "").strip().lower()
    if st not in {"checking", "queued"}:
        return False
    stamp = _as_utc(next_check_at)
    if stamp is None:
        return True
    current = _as_utc(now) or _utcnow()
    return stamp <= current - timedelta(minutes=max(1, int(stale_minutes)))


def reclaim_stale_source_stock_in_progress(db: Session, *, now: Optional[datetime] = None) -> int:
    """
    Gỡ cờ checking/queued bị bỏ dở. Xóa lịch next_check để SP vào lại nhóm chưa có lịch
    (worker đang ưu tiên nhóm này), không nằm mãi sau toàn bộ backlog.
    Không đụng dòng vừa được claim (next_check còn mới).
    """
    from app.models.source_stock_worker_state import SourceStockWorkerState

    current = _as_utc(now) or _utcnow()
    rows = (
        db.query(Product)
        .filter(Product.source_stock_status.in_(["checking", "queued"]))
        .all()
    )
    released = 0
    for product in rows:
        if not source_stock_in_progress_is_stale(
            product.source_stock_status,
            product.source_stock_next_check_at,
            now=current,
        ):
            continue
        product.source_stock_status = None
        product.source_stock_next_check_at = None
        released += 1

    row = (
        db.query(SourceStockWorkerState)
        .filter(SourceStockWorkerState.id == SOURCE_STOCK_WORKER_STATE_ROW_ID)
        .first()
    )
    ghost_cleared = False
    pointer_stale = False
    if row is not None and row.checking_product_db_id:
        pointer_stale = row.checking_started_at is None or source_stock_in_progress_is_stale(
            "checking",
            row.checking_started_at,
            now=current,
        )
    if pointer_stale and row is not None:
        row.checking_product_db_id = None
        row.checking_started_at = None
        row.updated_at = current
        ghost_cleared = True

    if released or ghost_cleared:
        db.commit()
        logger.info(
            "source stock reclaimed stale in-progress: products=%s ghost_worker_pointer=%s",
            released,
            ghost_cleared,
        )
    return released


def _link_eligible_for_source_stock_check(url: str) -> bool:
    u = (url or "").strip().lower()
    if len(u) < 12:
        return False
    return any(
        marker in u
        for marker in (
            *legacy_mirror_link_markers(),
            "1688.com",
            "offer.1688",
            "detail.1688",
            "taobao.com",
            "tmall.com",
            "vipomall.vn",
            "cssbuy.com",
            "pandamall.vn",
        )
    )


def _eligible_due_products_query(sess: Session):
    """Truy vấn SP đến hạn TTL / next_check — thứ tự giống _claim_due_product_id (không sửa DB)."""
    now = _utcnow()
    stale_cutoff = now - timedelta(minutes=settings.SOURCE_STOCK_CHECK_STALE_MINUTES)
    return (
        sess.query(Product)
            .filter(Product.is_active == True)  # noqa: E712
            .filter(Product.link_default.isnot(None))
            .filter(
                or_(
                    *[Product.link_default.ilike(p) for p in legacy_mirror_link_ilike_patterns()],
                    Product.link_default.ilike("%1688.com%"),
                    Product.link_default.ilike("%offer.1688%"),
                    Product.link_default.ilike("%detail.1688%"),
                    Product.link_default.ilike("%taobao.com%"),
                    Product.link_default.ilike("%tmall.com%"),
                    Product.link_default.ilike("%cssbuy.com%"),
                    Product.link_default.ilike("%vipomall.vn%"),
                    Product.link_default.ilike("%pandamall.vn%"),
                )
            )
            .filter(
                or_(
                    Product.source_stock_next_check_at.is_(None),
                    Product.source_stock_next_check_at <= now,
                    Product.source_stock_checked_at.is_(None),
                    Product.source_stock_checked_at <= stale_cutoff,
                )
            )
            .order_by(Product.source_stock_next_check_at.isnot(None), Product.source_stock_next_check_at.asc(), Product.id.asc())
    )


def _preview_upcoming_db_product_ids(sess: Session, limit: int = 8) -> List[int]:
    q = _eligible_due_products_query(sess)
    out: List[int] = []
    lim = max(1, limit)
    for p in q.limit(200).all():
        if not _link_eligible_for_source_stock_check(p.link_default or ""):
            continue
        out.append(int(p.id))
        if len(out) >= lim:
            break
    return out


def _evaluate_stock_via_cssbuy(raw_url: str) -> SourceStockCheckResult:
    """Playwright CSSBuy: bấm «I accept the risks», đọc Add to Cart / Buy now. blocked → fallback."""
    canonical_url = (normalize_product_import_url((raw_url or "").strip()) or (raw_url or "").strip()).strip()
    cssbuy_page, coercion_err = coerce_url_for_excel_batch_import(canonical_url, FETCH_TARGET_CSSBUY)
    if coercion_err:
        return SourceStockCheckResult(
            status="error",
            error=f"Không quy đổi được sang URL CSSBuy hợp lệ: {coercion_err}"[:1000],
            checked_via="cssbuy",
        )
    canonical_url = (cssbuy_page or "").strip() or canonical_url
    try:
        probe = evaluate_cssbuy_pdp_stock(canonical_url)
        return SourceStockCheckResult(
            status=(probe.status or "error").strip() or "error",
            error=probe.error,
            checked_via="cssbuy",
        )
    except Exception as exc:
        logger.warning("cssbuy source stock evaluate failed: %s", exc)
        low = (str(exc) or "").lower()
        if any(n in low for n in ("captcha", "cloudflare", "cf-ray", "challenge", "access denied")):
            return SourceStockCheckResult(
                status="blocked",
                error=("CSSBuy bị chặn bảo mật / CAPTCHA / Cloudflare — fallback nền khác. " + str(exc))[:1000],
                checked_via="cssbuy",
            )
        return SourceStockCheckResult(
            status="error",
            error=((str(exc) or "unexpected_error")[:920] + " — chưa kiểm tra được.")[:1000],
            checked_via="cssbuy",
        )


def _evaluate_stock_via_vipomall(
    raw_url: str, *, fallback_product_id: Optional[str] = None
) -> SourceStockCheckResult:
    st, err, via = evaluate_vipomall_source_stock_from_url(
        raw_url, fallback_product_id=fallback_product_id
    )
    return SourceStockCheckResult(status=st, error=err, checked_via=via)


def _evaluate_stock_via_pandamall(raw_url: str) -> SourceStockCheckResult:
    from app.services.pandamall_source_stock import evaluate_pandamall_source_stock

    st, err, via = evaluate_pandamall_source_stock(raw_url)
    return SourceStockCheckResult(status=st, error=err, checked_via=via)


def _merge_all_platforms_blocked_or_error(
    css: SourceStockCheckResult,
    vm: SourceStockCheckResult,
    panda: SourceStockCheckResult,
) -> SourceStockCheckResult:
    attempts = [css, vm, panda]
    real = [a for a in attempts if (a.status or "").strip().lower() not in {"skipped", ""}]
    if real and all((a.status or "").strip().lower() == "blocked" for a in real):
        return SourceStockCheckResult(
            status="blocked",
            error=(
                "Vipomall, PandaMall và CSSBuy đều bị Cloudflare/CAPTCHA — dừng."
            )[:1000],
            checked_via="cssbuy+vipomall+pandamall",
        )
    last = panda if (panda.status or "") not in {"skipped", ""} else (vm if (vm.status or "") not in {"skipped", ""} else css)
    parts = []
    for a in attempts:
        st = (a.status or "").strip()
        if st and st != "skipped":
            parts.append(f"{a.checked_via or '?'}:{st}")
    err = (last.error or "Không đọc được nút giỏ/mua trên mọi nền.")[:800]
    if parts:
        err = (err + " [" + ", ".join(parts) + "]")[:1000]
    return SourceStockCheckResult(
        status=(last.status or "error"),
        error=err,
        checked_via=last.checked_via or "cssbuy+vipomall+pandamall",
    )


def _evaluate_stock_primary_cssbuy_with_vipomall_fallback(
    raw_url: str, *, fallback_product_id: Optional[str] = None
) -> SourceStockCheckResult:
    """
    Vipomall trước. Chỉ khi bị Cloudflare/CAPTCHA mới sang PandaMall, rồi mới sang CSSBuy.
    Hết hàng hoặc còn hàng thì dừng, không mở nền sau.
    """
    vm = _evaluate_stock_via_vipomall(raw_url, fallback_product_id=fallback_product_id)
    if _vipomall_result_needs_pandamall_cross_check(vm):
        panda = _evaluate_stock_via_pandamall(raw_url)
        if _result_is_conclusive_stock(panda):
            return panda
        if _result_should_fallback_next_platform(panda):
            css = _evaluate_stock_via_cssbuy(raw_url)
            if _result_is_conclusive_stock(css):
                return css
            return SourceStockCheckResult(
                status="error",
                error=f"{vm.error} | PandaMall bị chặn, CSSBuy={css.status}: {css.error or ''}"[:1000],
                checked_via="vipomall+pandamall+cssbuy",
            )
        return SourceStockCheckResult(
            status="error",
            error=f"{vm.error} | PandaMall: {panda.error or panda.status}"[:1000],
            checked_via="vipomall+pandamall",
        )
    if not _result_should_fallback_next_platform(vm):
        return vm
    panda = _evaluate_stock_via_pandamall(raw_url)
    if not _result_should_fallback_next_platform(panda):
        return panda
    css = _evaluate_stock_via_cssbuy(raw_url)
    if not _result_should_fallback_next_platform(css):
        return css
    return _merge_all_platforms_blocked_or_error(css, vm, panda)



def admin_preview_source_stock_by_url(raw_url: str) -> Dict[str, Any]:
    """
    Admin thử giống worker: Vipomall trước. Chỉ khi Cloudflare/CAPTCHA mới sang PandaMall, rồi CSSBuy.
    Không ghi DB.
    """
    stripped = (raw_url or "").strip()
    canon = (normalize_product_import_url(stripped) or stripped).strip()

    cssbuy_page, coercion_css_err = coerce_url_for_excel_batch_import(canon, FETCH_TARGET_CSSBUY)
    vipomall_page, coercion_vm_err = coerce_url_for_excel_batch_import(canon, FETCH_TARGET_VIPOMALL)
    pandamall_page, coercion_pd_err = coerce_url_for_excel_batch_import(canon, FETCH_TARGET_PANDAMALL)

    def _bubble(r: SourceStockCheckResult) -> Dict[str, Any]:
        return {"status": (r.status or "").strip(), "error": r.error, "checked_via": r.checked_via}

    coercion = {
        "cssbuy_url": (cssbuy_page or "").strip(),
        "cssbuy_coercion_error": (coercion_css_err or "").strip(),
        "vipomall_url": (vipomall_page or "").strip(),
        "vipomall_coercion_error": (coercion_vm_err or "").strip(),
        "pandamall_url": (pandamall_page or "").strip(),
        "pandamall_coercion_error": (coercion_pd_err or "").strip(),
    }

    skipped = SourceStockCheckResult(status="skipped", error=None)
    markers = (
        *legacy_mirror_link_markers(),
        "1688.com",
        "detail.1688",
        "offer.1688",
        "taobao",
        "tmall",
        "vipomall.vn",
        "cssbuy.com",
        "pandamall.vn",
    )
    eligible = _link_eligible_for_source_stock_check(canon)
    if not eligible:
        note = (
            "Link không thuộc miền được worker PDP kiểm tra — cần chứa một trong: "
            + ", ".join(markers)
        )
        err_r = SourceStockCheckResult(status="error", error=note[:1000])
        return {
            "ok": True,
            "canonical_input": canon,
            "link_eligible": False,
            "coercion": coercion,
            "cssbuy": _bubble(skipped),
            "vipomall": _bubble(skipped),
            "pandamall": _bubble(skipped),
            "merged": _bubble(err_r),
        }

    vm = _evaluate_stock_via_vipomall(canon)
    if _vipomall_result_needs_pandamall_cross_check(vm):
        panda = _evaluate_stock_via_pandamall(canon)
        if _result_is_conclusive_stock(panda):
            return {
                "ok": True,
                "canonical_input": canon,
                "link_eligible": True,
                "coercion": coercion,
                "cssbuy": _bubble(skipped),
                "vipomall": _bubble(vm),
                "pandamall": _bubble(panda),
                "merged": _bubble(panda),
            }
        if _result_should_fallback_next_platform(panda):
            css = _evaluate_stock_via_cssbuy(canon)
            merged_cross = (
                css
                if _result_is_conclusive_stock(css)
                else SourceStockCheckResult(
                    status="error",
                    error=f"{vm.error} | PandaMall bị chặn, CSSBuy={css.status}: {css.error or ''}"[:1000],
                    checked_via="vipomall+pandamall+cssbuy",
                )
            )
            return {
                "ok": True,
                "canonical_input": canon,
                "link_eligible": True,
                "coercion": coercion,
                "cssbuy": _bubble(css),
                "vipomall": _bubble(vm),
                "pandamall": _bubble(panda),
                "merged": _bubble(merged_cross),
            }
        merged_cross = SourceStockCheckResult(
            status="error",
            error=f"{vm.error} | PandaMall: {panda.error or panda.status}"[:1000],
            checked_via="vipomall+pandamall",
        )
        return {
            "ok": True,
            "canonical_input": canon,
            "link_eligible": True,
            "coercion": coercion,
            "cssbuy": _bubble(skipped),
            "vipomall": _bubble(vm),
            "pandamall": _bubble(panda),
            "merged": _bubble(merged_cross),
        }
    if not _result_should_fallback_next_platform(vm):
        return {
            "ok": True,
            "canonical_input": canon,
            "link_eligible": True,
            "coercion": coercion,
            "cssbuy": _bubble(skipped),
            "vipomall": _bubble(vm),
            "pandamall": _bubble(skipped),
            "merged": _bubble(vm),
        }

    panda = _evaluate_stock_via_pandamall(canon)
    if not _result_should_fallback_next_platform(panda):
        return {
            "ok": True,
            "canonical_input": canon,
            "link_eligible": True,
            "coercion": coercion,
            "cssbuy": _bubble(skipped),
            "vipomall": _bubble(vm),
            "pandamall": _bubble(panda),
            "merged": _bubble(panda),
        }

    css = _evaluate_stock_via_cssbuy(canon)
    merged = css if not _result_should_fallback_next_platform(css) else _merge_all_platforms_blocked_or_error(css, vm, panda)
    return {
        "ok": True,
        "canonical_input": canon,
        "link_eligible": True,
        "coercion": coercion,
        "cssbuy": _bubble(css),
        "vipomall": _bubble(vm),
        "pandamall": _bubble(panda),
        "merged": _bubble(merged),
    }




def _datetime_is_recent(value: Optional[datetime], seconds: int) -> bool:
    if value is None:
        return False
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value > _utcnow() - timedelta(seconds=seconds)


def product_stock_cache_is_stale(product: Product) -> bool:
    checked_at = product.source_stock_checked_at
    if checked_at is None:
        return True
    if checked_at.tzinfo is None:
        checked_at = checked_at.replace(tzinfo=timezone.utc)
    return checked_at <= _utcnow() - timedelta(minutes=settings.SOURCE_STOCK_CHECK_STALE_MINUTES)


def enqueue_source_stock_check(product_id: int, *, reason: str = "manual", force: bool = False) -> bool:
    """Đưa sản phẩm vào queue in-process. Trả False nếu bị bỏ qua hoặc đã có trong queue."""
    if not getattr(settings, "SOURCE_STOCK_CHECK_ENABLED", True) and not force:
        return False

    with _queue_lock:
        if product_id in _queued_ids:
            return False
        _queued_ids.add(product_id)
        _queue.append(product_id)

    db = SessionLocal()
    try:
        product = db.query(Product).filter(Product.id == product_id).first()
        if not product or not _link_eligible_for_source_stock_check(product.link_default or ""):
            with _queue_lock:
                _queued_ids.discard(product_id)
                try:
                    _queue.remove(product_id)
                except ValueError:
                    pass
            return False
        product.source_stock_status = "queued"
        product.source_stock_error = None
        product.source_stock_next_check_at = _utcnow()
        product.source_stock_check_platform = None
        db.commit()
        logger.info("source stock check queued: product_id=%s reason=%s", product_id, reason)
        return True
    except Exception as exc:
        db.rollback()
        logger.warning("source stock enqueue failed: product_id=%s reason=%s error=%s", product_id, reason, exc)
        return False
    finally:
        db.close()


def enqueue_product_view_stock_check_if_needed(product: Product) -> bool:
    """Gọi khi khách mở PDP: chỉ enqueue nếu cache thiếu/cũ và không spam cùng một sản phẩm."""
    if not product or not _link_eligible_for_source_stock_check(product.link_default or ""):
        return False
    status = (product.source_stock_status or "").strip().lower()
    if status in {"queued", "checking"} and _datetime_is_recent(
        product.source_stock_next_check_at or product.source_stock_checked_at,
        settings.SOURCE_STOCK_CHECK_PAGEVIEW_MIN_INTERVAL_SECONDS,
    ):
        return False
    if not product_stock_cache_is_stale(product):
        return False
    return enqueue_source_stock_check(product.id, reason="product_view")


def _pop_queued_id() -> Optional[int]:
    with _queue_lock:
        if not _queue:
            return None
        product_id = _queue.popleft()
        _queued_ids.discard(product_id)
        return product_id


def _claim_due_product_id() -> Optional[int]:
    db = SessionLocal()
    try:
        now = _utcnow()
        product = (
            _eligible_due_products_query(db)
            .filter(
                or_(
                    Product.source_stock_status.is_(None),
                    Product.source_stock_status != "checking",
                )
            )
            .first()
        )
        if not product or not _link_eligible_for_source_stock_check(product.link_default or ""):
            return None
        product.source_stock_status = "queued"
        product.source_stock_next_check_at = now
        product.source_stock_check_platform = None
        db.commit()
        return product.id
    except Exception as exc:
        db.rollback()
        logger.warning("source stock claim due product failed: %s", exc)
        return None
    finally:
        db.close()


def check_product_source_stock(product_id: int) -> Optional[SourceStockCheckResult]:
    """Kiểm tra tồn kho nguồn — không giữ connection DB trong lúc Playwright scrape."""
    progressed = False
    final_st: Optional[str] = None
    products_commit_ok = False
    products_commit_detail = "Chưa xác nhận commit bảng products."
    link_default = ""
    fallback_product_id = None
    previous_status = ""

    db = SessionLocal()
    try:
        product = db.query(Product).filter(Product.id == product_id).first()
        if not product or not _link_eligible_for_source_stock_check(product.link_default or ""):
            return None

        previous_status = (product.source_stock_status or "").strip().lower()
        link_default = product.link_default or ""
        fallback_product_id = product.product_id or None
        product.source_stock_status = "checking"
        product.source_stock_error = None
        product.source_stock_next_check_at = _utcnow()
        product.source_stock_check_platform = None
        db.commit()

        _worker_progress_mark_started(product_id)
        progressed = True
    except Exception as exc:
        db.rollback()
        logger.exception("source stock check prepare failed: product_id=%s", product_id)
        return SourceStockCheckResult(status="error", error=str(exc)[:1000])
    finally:
        db.close()

    try:
        result = _evaluate_stock_primary_cssbuy_with_vipomall_fallback(
            link_default,
            fallback_product_id=fallback_product_id,
        )
    except Exception as exc:
        logger.exception("source stock scrape failed: product_id=%s", product_id)
        result = SourceStockCheckResult(status="error", error=str(exc)[:1000])

    db2 = SessionLocal()
    try:
        product = db2.query(Product).filter(Product.id == product_id).first()
        if not product:
            final_st = getattr(result, "status", None) or "error"
            products_commit_ok = False
            products_commit_detail = (
                "Không tìm thấy products sau khi scrape — không thể COMMIT kết quả lên dòng products."
            )
            return result

        now = _utcnow()
        product.source_stock_status = result.status
        product.source_stock_checked_at = now
        product.source_stock_error = result.error
        via = ((result.checked_via or "").strip()[:80] if result.checked_via else "") or None
        product.source_stock_check_platform = via
        retry_minutes = (
            settings.SOURCE_STOCK_CHECK_ERROR_RETRY_MINUTES
            if result.status in {"error", "unknown", "blocked"}
            else settings.SOURCE_STOCK_CHECK_STALE_MINUTES
        )
        product.source_stock_next_check_at = now + timedelta(minutes=retry_minutes)
        if getattr(product, "is_warehouse_clearance", False):
            pass
        elif result.status == "out_of_stock":
            product.available = 0
            apply_source_stock_variant_policy(db2, product, new_status="out_of_stock")
        elif result.status == "in_stock":
            if (product.available or 0) <= 0 and previous_status == "out_of_stock":
                product.available = 500
            apply_source_stock_variant_policy(db2, product, new_status="in_stock")
        db2.commit()
        if result.status == "blocked":
            from app.services.source_stock_block_alert import maybe_notify_admin_all_platforms_blocked

            set_source_stock_worker_paused(db2, True)
            clear_source_stock_in_memory_queue()
            logger.warning(
                "source stock worker paused: Vipomall, PandaMall và CSSBuy đều bị chặn product_id=%s",
                product_id,
            )
            maybe_notify_admin_all_platforms_blocked(
                product_id=product_id,
                product_name=product.name or "",
                link=product.link_default or link_default,
                detail=result.error or "",
            )
        if result.status in {"error", "unknown", "blocked"}:
            logger.warning(
                "source stock check issue: product_id=%s status=%s error=%s",
                product_id,
                result.status,
                result.error,
            )
        else:
            logger.info("source stock checked: product_id=%s status=%s", product_id, result.status)

        final_st = result.status
        products_commit_ok = True
        products_commit_detail = (
            f"Đã COMMIT products.id={product_id} status={result.status}; "
            "cập nhật source_stock_checked_at, next_check_at và (nếu có) available."
        )
        return result

    except Exception as exc:
        db2.rollback()
        logger.exception("source stock check commit failed: product_id=%s", product_id)
        committed_fallback = False
        try:
            product = db2.query(Product).filter(Product.id == product_id).first()
            if product:
                now = _utcnow()
                product.source_stock_status = "error"
                product.source_stock_checked_at = now
                product.source_stock_error = str(exc)[:1000]
                product.source_stock_check_platform = None
                product.source_stock_next_check_at = now + timedelta(
                    minutes=settings.SOURCE_STOCK_CHECK_ERROR_RETRY_MINUTES
                )
                db2.commit()
                committed_fallback = True
        except Exception:
            db2.rollback()
        final_st = final_st or "error"
        if committed_fallback:
            products_commit_ok = True
            products_commit_detail = (
                f"Đã COMMIT products.id={product_id} status=error sau exception (ghi source_stock_error)."
            )
        else:
            products_commit_ok = False
            products_commit_detail = f"Không COMMIT được bảng products sau lỗi: {(str(exc) or 'unknown')[:800]}"
        return SourceStockCheckResult(status="error", error=str(exc)[:1000])
    finally:
        if progressed:
            _worker_progress_mark_finished(
                product_id,
                final_st or "error",
                products_commit_ok=products_commit_ok,
                products_commit_detail=products_commit_detail,
            )
        db2.close()


def _maybe_reclaim_stale_in_progress() -> None:
    """Định kỳ gỡ checking/queued bỏ dở — không chặn vòng scrape nếu DB lỗi."""
    global _last_stale_reclaim_mono
    now_m = time.monotonic()
    if (now_m - _last_stale_reclaim_mono) < _STALE_RECLAIM_INTERVAL_SECONDS:
        return
    _last_stale_reclaim_mono = now_m
    db = SessionLocal()
    try:
        reclaim_stale_source_stock_in_progress(db)
    except Exception as exc:
        db.rollback()
        logger.warning("source stock reclaim stale in-progress failed: %s", exc)
    finally:
        db.close()


def _worker_loop() -> None:
    jitter_s = getattr(settings, "SOURCE_STOCK_CHECK_INTERVAL_JITTER_SECONDS", 5)
    logger.info(
        "source stock checker started: interval=%ss (±%ss) stale=%sm "
        "(vipomall → pandamall → cssbuy; nhường trình duyệt khi đang cào sản phẩm; "
        "cào xong chạy tiếp ngay)",
        settings.SOURCE_STOCK_CHECK_INTERVAL_SECONDS,
        jitter_s,
        settings.SOURCE_STOCK_CHECK_STALE_MINUTES,
    )
    idle_sleep = max(1, min(15, int(settings.SOURCE_STOCK_CHECK_INTERVAL_SECONDS)))
    from app.services.heavy_work_gate import poll_heavy_work

    while True:
        touch_source_stock_worker_heartbeat()
        try:
            paused, _ = worker_pause_db_snapshot(force_refresh=False)
        except Exception:
            paused = False
        if paused:
            time.sleep(idle_sleep)
            continue
        _maybe_reclaim_stale_in_progress()
        # Cào sản phẩm đang giữ trình duyệt thì chờ ngắn rồi thử lại — không hoãn sang tối.
        lease = poll_heavy_work("source_stock", camp=False)
        if lease is None:
            time.sleep(2)
            continue
        product_id = None
        try:
            product_id = _pop_queued_id() or _claim_due_product_id()
            if product_id is not None:
                check_product_source_stock(product_id)
        finally:
            release = getattr(lease, "release", None)
            if callable(release):
                release()
        if product_id is None:
            time.sleep(idle_sleep)
            continue
        time.sleep(
            _compute_worker_sleep_seconds(
                settings.SOURCE_STOCK_CHECK_INTERVAL_SECONDS,
                getattr(settings, "SOURCE_STOCK_CHECK_INTERVAL_JITTER_SECONDS", 5),
            )
        )


def run_source_stock_worker_forever() -> None:
    """Process riêng (PM2 188-stock-worker). Không gọi từ uvicorn."""
    try:
        os.nice(10)
    except (AttributeError, OSError):
        pass
    logger.info("source stock worker process starting (nice, pool riêng, không nằm trong API)")
    touch_source_stock_worker_heartbeat()
    _worker_loop()


def start_source_stock_checker_daemon_if_enabled() -> None:
    if not getattr(settings, "SOURCE_STOCK_CHECK_ENABLED", True):
        return
    if not getattr(settings, "SOURCE_STOCK_CHECK_RUN_DAEMON", True):
        logger.info(
            "source stock daemon không chạy trong process này "
            "(SOURCE_STOCK_CHECK_RUN_DAEMON=false — dùng 188-stock-worker)"
        )
        return
    global _worker_started, _worker_thread_ref
    with _worker_lock:
        if _worker_started:
            return
        _worker_started = True
        thread = threading.Thread(target=_worker_loop, name="source-stock-checker", daemon=True)
        _worker_thread_ref = thread
        thread.start()
