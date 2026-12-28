# backend/app/db/session.py
"""
Database session management - PostgreSQL / SQLite
"""

import time

from sqlalchemy import create_engine
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker
from app.core.admin_request_context import is_admin_db_priority_request
from app.core.config import settings
from app.db.pool_relief import ADMIN_APPLICATION_NAME, apply_postgres_connect_timeouts

SQLALCHEMY_DATABASE_URL = settings.DATABASE_URL or "sqlite:///./app.db"
is_sqlite = SQLALCHEMY_DATABASE_URL.startswith("sqlite")

# Create engine
engine_kwargs = {}
if is_sqlite:
    engine_kwargs["connect_args"] = {"check_same_thread": False}
else:
    # PostgreSQL: connection pool, pre-ping
    engine_kwargs["pool_pre_ping"] = True
    engine_kwargs["pool_size"] = settings.DATABASE_POOL_SIZE
    engine_kwargs["max_overflow"] = settings.DATABASE_MAX_OVERFLOW
    engine_kwargs["pool_recycle"] = settings.DATABASE_POOL_RECYCLE
    engine_kwargs["pool_timeout"] = settings.DATABASE_POOL_TIMEOUT
    # Trả connection về pool sạch sau mỗi request — giảm «idle in transaction» tích tụ.
    engine_kwargs["pool_reset_on_return"] = "rollback"
    # executemany gộp thành INSERT nhiều dòng (cùng kiểu lô của NanoAI).
    # SQLAlchemy 2.0.23 nhận insertmanyvalues_page_size, không có executemany_values_page_size.
    engine_kwargs["executemany_mode"] = "values_plus_batch"
    engine_kwargs["insertmanyvalues_page_size"] = 200
    # Giữ TCP sống để giảm lỗi "SSL connection has been closed unexpectedly"
    # khi kết nối idle lâu qua proxy/LB.
    engine_kwargs["connect_args"] = apply_postgres_connect_timeouts(
        {
            "keepalives": 1,
            "keepalives_idle": 30,
            "keepalives_interval": 10,
            "keepalives_count": 5,
        }
    )

engine = create_engine(SQLALCHEMY_DATABASE_URL, **engine_kwargs)

# Create SessionLocal
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

# Pool PostgreSQL RIÊNG cho phiên quản trị (admin) — tránh bị 503 khi pool storefront đầy vì bot/khách.
if is_sqlite:
    admin_engine = engine
    AdminSessionLocal = SessionLocal
else:
    admin_engine = create_engine(
        SQLALCHEMY_DATABASE_URL,
        pool_pre_ping=True,
        pool_size=max(1, int(getattr(settings, "DATABASE_ADMIN_POOL_SIZE", 3) or 3)),
        max_overflow=max(1, int(getattr(settings, "DATABASE_ADMIN_MAX_OVERFLOW", 5) or 5)),
        pool_recycle=settings.DATABASE_POOL_RECYCLE,
        pool_timeout=max(5, int(getattr(settings, "DATABASE_ADMIN_POOL_TIMEOUT", 15) or 15)),
        pool_reset_on_return="rollback",
        executemany_mode="values_plus_batch",
        insertmanyvalues_page_size=200,
        connect_args=apply_postgres_connect_timeouts(
            {
                "application_name": ADMIN_APPLICATION_NAME,
                "keepalives": 1,
                "keepalives_idle": 30,
                "keepalives_interval": 10,
                "keepalives_count": 5,
            },
            idle_in_transaction_seconds=60,
        ),
    )
    AdminSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=admin_engine)

# Base class for models
Base = declarative_base()

def apply_read_statement_timeout(db, seconds: int = 8) -> None:
    """Cắt query đọc storefront nếu chạy quá lâu, để connection không bị giữ 20s+."""
    if db is None or is_sqlite:
        return
    try:
        from sqlalchemy import text

        db.execute(text(f"SET LOCAL statement_timeout = '{int(seconds)}s'"))
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass


def release_read_transaction(db) -> None:
    """Kết thúc transaction đọc trước khi gọi mạng ngoài.

    Connection vẫn thuộc session đến khi close, nhưng Postgres không còn
    thấy «idle in transaction» trong lúc DeepSeek, Gemini hoặc Bunny chạy.
    """
    if db is None:
        return
    try:
        if db.in_transaction():
            db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass


def release_db_connection_for_slow_work(db) -> None:
    """Trả connection về pool trước Playwright hoặc HTTP dài.

    Session vẫn dùng được sau đó: query tiếp theo checkout connection mới.
    Không ``close()`` — close() sẽ expunge ORM object đang giữ để ghi kết quả.
    """
    try:
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass


def _dispose_session(db) -> None:
    """Đóng session. Connection đã bị Postgres cắt thì invalidate, không biến cleanup thành 500."""
    try:
        db.rollback()
    except Exception:
        try:
            db.invalidate()
        except Exception:
            pass
        return
    try:
        db.close()
    except Exception:
        try:
            db.invalidate()
        except Exception:
            pass


# Pool đầy trong chốc lát là bình thường khi khách dồn về; chỉ báo 503 khi đầy suốt khoảng này.
_POOL_FULL_GRACE_SECONDS = 2.0
_POOL_FULL_POLL_SECONDS = 0.05


def _storefront_pool_has_room() -> bool:
    from app.db.pool_self_heal import get_pool_usage_snapshot

    deadline = time.monotonic() + _POOL_FULL_GRACE_SECONDS
    while True:
        snap = get_pool_usage_snapshot()
        pool_max = int(snap.get("pool_max") or 0)
        if pool_max <= 0 or int(snap.get("checked_out") or 0) < pool_max:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(_POOL_FULL_POLL_SECONDS)


# Dependency for FastAPI
def get_db():
    """
    Database dependency for FastAPI endpoints
    Usage: db: Session = Depends(get_db)

    Phiên quản trị (admin JWT hợp lệ hoặc đăng nhập admin) luôn dùng pool riêng
    `AdminSessionLocal` và KHÔNG bao giờ bị chặn nhanh 503 khi pool storefront đầy.
    """
    use_admin_pool = is_admin_db_priority_request()
    if not is_sqlite and not use_admin_pool:
        try:
            if not _storefront_pool_has_room():
                from fastapi import HTTPException

                raise HTTPException(
                    status_code=503,
                    detail="Cơ sở dữ liệu tạm thời không phản hồi — vui lòng thử lại sau vài giây",
                    headers={"Retry-After": "3"},
                )
        except Exception as exc:
            from fastapi import HTTPException

            if isinstance(exc, HTTPException):
                raise
    db = AdminSessionLocal() if (not is_sqlite and use_admin_pool) else SessionLocal()
    closed = False
    try:
        yield db
    except Exception:
        _dispose_session(db)
        closed = True
        raise
    finally:
        if not closed:
            _dispose_session(db)