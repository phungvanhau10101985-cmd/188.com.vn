"""
Giải phóng connection Postgres kẹt (idle in transaction) khi pool gần đầy.

- Mỗi connection mới: idle_in_transaction_session_timeout (statement_timeout chỉ khi bật).
- Daemon nền chỉ cắt session đã hỏng hoặc đã bỏ quên. Không cắt query đang chạy.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Optional

from sqlalchemy import text

from app.core.config import settings

_logger = logging.getLogger(__name__)

_daemon_started = False
_daemon_lock = threading.Lock()


def _pg_connect_options() -> str:
    """Gắn timeout Postgres lên mỗi connection từ pool SQLAlchemy."""
    parts = []
    idle_sec = max(5, int(getattr(settings, "DATABASE_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS", 12) or 12))
    parts.append(f"-c idle_in_transaction_session_timeout={idle_sec}s")
    # statement_timeout toàn cục dễ cắt import/export admin — chỉ bật khi set > 0 (giây).
    stmt_sec = int(getattr(settings, "DATABASE_STATEMENT_TIMEOUT_SECONDS", 0) or 0)
    if stmt_sec > 0:
        parts.append(f"-c statement_timeout={max(10, stmt_sec)}s")
    # JIT Postgres biên dịch ~1.3s mỗi query listing có cost ước lượng cao (home-feed, facets)
    # trong khi thực thi chỉ vài giây — với tải storefront JIT làm chậm hơn. Tắt mặc định.
    if not bool(getattr(settings, "DATABASE_ENABLE_JIT", False)):
        parts.append("-c jit=off")
    return " ".join(parts)


# Feed/export giữ cursor lâu — không áp idle-in-transaction 12s và không bị pool relief cắt.
EXPORT_APPLICATION_NAME = "188_export"
# Pool riêng cho quản trị — tách khỏi storefront và có ngưỡng idle riêng (60s trên kết nối).
ADMIN_APPLICATION_NAME = "188_admin"


def apply_postgres_connect_timeouts(
    connect_args: dict,
    *,
    idle_in_transaction_seconds: Optional[int] = None,
) -> dict:
    """Bổ sung options vào connect_args (PostgreSQL / psycopg2).

    ``idle_in_transaction_seconds=0`` tắt timeout trên connection này
    (ghi đè ALTER DATABASE), dùng cho session export/stream.
    """
    if not getattr(settings, "IS_POSTGRESQL", False):
        return connect_args
    merged = dict(connect_args or {})
    if idle_in_transaction_seconds is None:
        opts = _pg_connect_options()
    else:
        idle_sec = int(idle_in_transaction_seconds)
        parts = [f"-c idle_in_transaction_session_timeout={max(0, idle_sec)}s"]
        stmt_sec = int(getattr(settings, "DATABASE_STATEMENT_TIMEOUT_SECONDS", 0) or 0)
        if stmt_sec > 0 and idle_sec > 0:
            parts.append(f"-c statement_timeout={max(10, stmt_sec)}s")
        if not bool(getattr(settings, "DATABASE_ENABLE_JIT", False)):
            parts.append("-c jit=off")
        opts = " ".join(parts)
    existing = (merged.get("options") or "").strip()
    merged["options"] = f"{existing} {opts}".strip() if existing else opts
    return merged


def _database_name_from_url() -> Optional[str]:
    url = (settings.DATABASE_URL or "").strip()
    if not url or not getattr(settings, "IS_POSTGRESQL", False):
        return None
    try:
        from sqlalchemy.engine.url import make_url

        return make_url(url).database
    except Exception:
        return None


def apply_database_session_guardrails() -> None:
    """
    ALTER DATABASE — áp timeout idle-in-transaction cho mọi session (kể cả app khác cùng DB).
    Bỏ qua lỗi nếu user DB không đủ quyền.
    """
    if not getattr(settings, "IS_POSTGRESQL", False):
        return
    if not getattr(settings, "DATABASE_APPLY_PG_IDLE_TIMEOUT_ON_STARTUP", True):
        return

    db_name = _database_name_from_url()
    if not db_name:
        return

    idle_sec = max(5, int(getattr(settings, "DATABASE_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS", 12) or 12))
    stmt_sec = int(getattr(settings, "DATABASE_STATEMENT_TIMEOUT_SECONDS", 0) or 0)

    from app.db.session import engine

    try:
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.execute(
                text(
                    f'ALTER DATABASE "{db_name.replace(chr(34), "")}" '
                    f"SET idle_in_transaction_session_timeout = '{idle_sec}s'"
                )
            )
            if stmt_sec > 0:
                conn.execute(
                    text(
                        f'ALTER DATABASE "{db_name.replace(chr(34), "")}" '
                        f"SET statement_timeout = '{max(10, stmt_sec)}s'"
                    )
                )
            else:
                conn.execute(
                    text(
                        f'ALTER DATABASE "{db_name.replace(chr(34), "")}" '
                        "RESET statement_timeout"
                    )
                )
        _logger.info(
            "Đã áp DB guardrails: idle_in_transaction=%ss statement=%s",
            idle_sec,
            f"{stmt_sec}s" if stmt_sec > 0 else "off",
        )
    except Exception as exc:
        _logger.warning("Không áp được ALTER DATABASE guardrails (bỏ qua): %s", exc)


# Gồm cả «aborted»: transaction lỗi chưa ROLLBACK, vẫn chiếm RAM.
_OPEN_IDLE_STATES_SQL = "'idle in transaction', 'idle in transaction (aborted)'"

# Request đang chạy thường nghỉ «idle in transaction» vài giây giữa các query.
# Timeout Postgres (~12s) đóng session quên commit. Chỉ terminate khi lâu hơn mức đó
# mà timeout không áp được — tránh pg_terminate làm «SSL connection has been closed unexpectedly».
_LEAKED_OPEN_IDLE_SECONDS = 60


def count_idle_in_transaction() -> int:
    from app.db.session import engine

    try:
        with engine.connect() as conn:
            return int(
                conn.execute(
                    text(
                        f"""
                        SELECT count(*)::int
                        FROM pg_stat_activity
                        WHERE datname = current_database()
                          AND state IN ({_OPEN_IDLE_STATES_SQL})
                          AND pid <> pg_backend_pid()
                        """
                    )
                ).scalar()
                or 0
            )
    except Exception as exc:
        _logger.debug("count_idle_in_transaction failed: %s", exc)
        return 0


def _terminate_matching_backends(conn, sql: str, params: dict) -> int:
    rows = conn.execute(text(sql), params).fetchall()
    terminated = 0
    for (pid,) in rows:
        ok = conn.execute(
            text("SELECT pg_terminate_backend(:pid)"),
            {"pid": int(pid)},
        ).scalar()
        if ok:
            terminated += 1
    return terminated


def release_stale_idle_in_transaction_connections(*, force: bool = False) -> int:
    """
    Cắt session không còn phục vụ request.

    - ``idle in transaction (aborted)``: transaction lỗi, request không dùng tiếp được.
    - ``idle in transaction`` chỉ khi đã idle ≥ 60s (session quên đóng). Request đang chạy
      nghỉ vài giây giữa query thì không bị ``pg_terminate_backend``.
    ``force`` giữ chữ ký cho self-heal; không hạ ngưỡng xuống vài giây.
    """
    del force  # ngưỡng leak cố định — không giết request đang chạy khi pool probe fail
    if not getattr(settings, "IS_POSTGRESQL", False):
        return 0
    if not getattr(settings, "DATABASE_POOL_RELIEF_ENABLED", True):
        return 0

    idle_count = count_idle_in_transaction()
    aborted_min = max(
        5,
        int(getattr(settings, "DATABASE_POOL_RELIEF_ABORTED_MIN_IDLE_SECONDS", 8) or 8),
    )

    from app.db.session import engine

    try:
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            aborted = _terminate_matching_backends(
                conn,
                """
                SELECT pid
                FROM pg_stat_activity
                WHERE datname = current_database()
                  AND state = 'idle in transaction (aborted)'
                  AND pid <> pg_backend_pid()
                  AND COALESCE(application_name, '') <> :export_app
                  AND now() - state_change > make_interval(secs => :min_idle)
                """,
                {"min_idle": aborted_min, "export_app": EXPORT_APPLICATION_NAME},
            )
            opened = _terminate_matching_backends(
                conn,
                """
                SELECT pid
                FROM pg_stat_activity
                WHERE datname = current_database()
                  AND state = 'idle in transaction'
                  AND pid <> pg_backend_pid()
                  AND COALESCE(application_name, '') NOT IN (:export_app, :admin_app)
                  AND now() - state_change > make_interval(secs => :min_idle)
                """,
                {
                    "min_idle": _LEAKED_OPEN_IDLE_SECONDS,
                    "export_app": EXPORT_APPLICATION_NAME,
                    "admin_app": ADMIN_APPLICATION_NAME,
                },
            )
            terminated = aborted + opened
            if terminated:
                _logger.warning(
                    "Pool relief: terminated %s idle-in-transaction (aborted=%s leaked_open=%s idle_count=%s)",
                    terminated,
                    aborted,
                    opened,
                    idle_count,
                )
            return terminated
    except Exception as exc:
        _logger.warning("release_stale_idle_in_transaction_connections failed: %s", exc)
        return 0


def release_long_active_queries_when_pool_stressed(
    *,
    checked_out: int,
    pool_max: int,
    force: bool = False,
) -> int:
    """Không cắt query ``active``. Đó là request đang phục vụ; terminate gây lỗi SSL trên API khác."""
    del checked_out, pool_max, force
    return 0


def relieve_pool_pressure(*, force: bool = False) -> dict:
    """Cắt session idle đã hỏng hoặc bỏ quên. Không cắt query đang chạy."""
    from app.db.pool_self_heal import get_pool_usage_snapshot

    snap = get_pool_usage_snapshot()
    checked_out = int(snap.get("checked_out") or 0)
    pool_max = int(snap.get("pool_max") or 0)
    idle_killed = release_stale_idle_in_transaction_connections(force=force)
    active_killed = release_long_active_queries_when_pool_stressed(
        checked_out=checked_out,
        pool_max=pool_max,
        force=force,
    )
    return {
        "idle_terminated": idle_killed,
        "active_terminated": active_killed,
        "pool": snap,
    }


def _pool_relief_loop() -> None:
    interval = max(10, int(getattr(settings, "DATABASE_POOL_RELIEF_INTERVAL_SECONDS", 15) or 15))
    while True:
        try:
            release_stale_idle_in_transaction_connections()
        except Exception as exc:
            _logger.debug("pool relief loop: %s", exc)
        time.sleep(interval)


def start_pool_relief_daemon_if_enabled() -> None:
    global _daemon_started
    if not getattr(settings, "IS_POSTGRESQL", False):
        return
    if not getattr(settings, "DATABASE_POOL_RELIEF_ENABLED", True):
        return

    with _daemon_lock:
        if _daemon_started:
            return
        _daemon_started = True

    apply_database_session_guardrails()
    t = threading.Thread(target=_pool_relief_loop, name="db-pool-relief", daemon=True)
    t.start()
    _logger.info(
        "DB pool relief daemon started (interval=%ss aborted>=%ss leaked_open>=%ss)",
        settings.DATABASE_POOL_RELIEF_INTERVAL_SECONDS,
        settings.DATABASE_POOL_RELIEF_ABORTED_MIN_IDLE_SECONDS,
        _LEAKED_OPEN_IDLE_SECONDS,
    )
