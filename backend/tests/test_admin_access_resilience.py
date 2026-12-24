"""Kiểm thử khả năng chống gián đoạn truy cập cho quản trị (admin):
1. Miễn rate limit (429) cho phiên admin JWT hợp lệ (Authorization Bearer / X-Admin-Token);
   token giả / hết hạn / token khách vẫn bị giới hạn.
2. Tách bucket đăng nhập admin khỏi lưu lượng storefront cùng IP văn phòng.
3. Pool DB riêng cho quản trị (`AdminSessionLocal`) — không bị 503 ngay cả khi pool storefront đầy 100%.
4. `LastResortJsonMiddleware` giữ đúng HTTP 503 + Retry-After cho lỗi DB tạm thời (không che thành 500).
5. Đồng bộ Google Sheet nền mở/đóng DB trước khi gọi mạng Google API.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient
from jose import jwt
from sqlalchemy.exc import OperationalError, TimeoutError as SATimeoutError

from app.core.admin_request_context import (
    is_admin_authenticated_request,
    is_admin_db_priority_request,
    is_valid_admin_jwt,
)
from app.core.config import settings
from app.db import session as db_session
from app.db.retry import TransientDbError, is_transient_db_error
from app.middleware.http_safe import LastResortJsonMiddleware
from app.middleware.rate_limit import RateLimitMiddleware
from app.services import google_sheets_purchase_orders_sync as sheet_sync

_TEST_SECRET = "test-super-secret-key-for-admin-resilience-1234567890"


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _make_jwt(payload: dict, secret: str = _TEST_SECRET) -> str:
    return jwt.encode(payload, secret, algorithm="HS256")


def _valid_admin_jwt(admin_id: int = 1) -> str:
    return _make_jwt(
        {
            "sub": str(admin_id),
            "type": "admin",
            "exp": datetime.now(timezone.utc) + timedelta(minutes=30),
        }
    )


def _expired_admin_jwt(admin_id: int = 1) -> str:
    return _make_jwt(
        {
            "sub": str(admin_id),
            "type": "admin",
            "exp": datetime.now(timezone.utc) - timedelta(minutes=5),
        }
    )


def _valid_user_jwt(user_id: int = 7) -> str:
    return _make_jwt(
        {
            "sub": "0912345678",
            "user_id": user_id,
            "type": "user",
            "exp": datetime.now(timezone.utc) + timedelta(minutes=30),
        }
    )


def test_is_valid_admin_jwt_checks_type_signature_expiry_and_secret():
    with patch.object(settings, "SECRET_KEY", _TEST_SECRET), patch.object(settings, "ALGORITHM", "HS256"):
        assert is_valid_admin_jwt(_valid_admin_jwt(1)) is True
        assert is_valid_admin_jwt(_expired_admin_jwt(1)) is False
        assert is_valid_admin_jwt(_valid_user_jwt(7)) is False
        assert is_valid_admin_jwt(_make_jwt({"sub": "1", "type": "admin"}, secret="wrong-secret")) is False
        assert is_valid_admin_jwt(_make_jwt({"sub": "not-an-int", "type": "admin"})) is False
        assert is_valid_admin_jwt("not-a-jwt") is False
        assert is_valid_admin_jwt("") is False

    # Không bao giờ chấp nhận placeholder secret key
    with patch.object(settings, "SECRET_KEY", "your-secret-key-change-in-production"), patch.object(
        settings, "ALGORITHM", "HS256"
    ):
        tok = _make_jwt(
            {"sub": "1", "type": "admin", "exp": datetime.now(timezone.utc) + timedelta(minutes=5)},
            secret="your-secret-key-change-in-production",
        )
        assert is_valid_admin_jwt(tok) is False


@pytest.mark.anyio
async def test_rate_limit_exempts_valid_admin_jwt_and_isolates_admin_login():
    app = FastAPI()
    app.add_middleware(RateLimitMiddleware)

    @app.get("/api/v1/orders/admin/all")
    def admin_orders():
        return {"admin": is_admin_authenticated_request(), "priority": is_admin_db_priority_request()}

    @app.get("/api/v1/products/")
    def storefront_products():
        return {"admin": is_admin_authenticated_request(), "priority": is_admin_db_priority_request()}

    @app.get("/api/v1/admin/check-setup")
    def admin_check_setup():
        return {"ok": True, "priority": is_admin_db_priority_request()}

    @app.post("/api/v1/admin/login")
    def admin_login():
        return {"ok": True, "priority": is_admin_db_priority_request()}

    transport = ASGITransport(app=app)
    with patch.object(settings, "SECRET_KEY", _TEST_SECRET), patch.object(
        settings, "ALGORITHM", "HS256"
    ), patch.object(settings, "RATE_LIMIT_ENABLED", True), patch.object(
        settings, "RATE_LIMIT_REQUESTS_PER_MINUTE", 3
    ):
        admin_tok = _valid_admin_jwt(1)
        user_tok = _valid_user_jwt(9)
        expired_tok = _expired_admin_jwt(1)
        ip_hdr = {"cf-connecting-ip": "203.0.113.55"}

        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. Admin gửi 15 request liên tục (vượt xa limit=3) — luôn 200 và không ăn vào bucket IP
            for _ in range(15):
                res = await client.get(
                    "/api/v1/orders/admin/all",
                    headers={**ip_hdr, "Authorization": f"Bearer {admin_tok}"},
                )
                assert res.status_code == 200
                assert res.json() == {"admin": True, "priority": True}

            # 2. Admin dùng X-Admin-Token (vd xem sản phẩm từ trang quản trị) cũng được miễn hoàn toàn
            for _ in range(10):
                res = await client.get(
                    "/api/v1/products/",
                    headers={**ip_hdr, "X-Admin-Token": admin_tok},
                )
                assert res.status_code == 200
                assert res.json() == {"admin": True, "priority": True}

            # 3. Khách thường cùng IP vẫn còn nguyên 3 lượt vì admin không tiêu tốn bucket IP
            for _ in range(3):
                res = await client.get(
                    "/api/v1/products/",
                    headers={**ip_hdr, "Authorization": f"Bearer {user_tok}"},
                )
                assert res.status_code == 200
                assert res.json() == {"admin": False, "priority": False}

            # Lượt thứ 4 của khách / token giả / token hết hạn bị 429
            res_user_429 = await client.get(
                "/api/v1/products/",
                headers={**ip_hdr, "Authorization": f"Bearer {user_tok}"},
            )
            assert res_user_429.status_code == 429

            res_expired_429 = await client.get(
                "/api/v1/orders/admin/all",
                headers={**ip_hdr, "Authorization": f"Bearer {expired_tok}"},
            )
            assert res_expired_429.status_code == 429

            res_forged_429 = await client.get(
                "/api/v1/orders/admin/all",
                headers={**ip_hdr, "Authorization": "Bearer forged.jwt.token"},
            )
            assert res_forged_429.status_code == 429

            # 4. Ngay cả khi IP văn phòng đã bị 429 ở storefront, admin vẫn gọi check-setup & login bình thường
            res_setup = await client.get("/api/v1/admin/check-setup", headers=ip_hdr)
            assert res_setup.status_code == 200
            assert res_setup.json()["priority"] is True

            res_login = await client.post("/api/v1/admin/login", headers=ip_hdr)
            assert res_login.status_code == 200
            assert res_login.json()["priority"] is True

            # 5. Và admin đã có token vẫn tiếp tục thao tác 100% không bị ảnh hưởng
            res_admin_still_ok = await client.get(
                "/api/v1/orders/admin/all",
                headers={**ip_hdr, "Authorization": f"Bearer {admin_tok}"},
            )
            assert res_admin_still_ok.status_code == 200

        # ContextVar phải reset sạch sau mỗi request
        assert is_admin_authenticated_request() is False
        assert is_admin_db_priority_request() is False


@pytest.mark.anyio
async def test_admin_uses_dedicated_pool_and_bypasses_storefront_503_when_pool_full():
    app = FastAPI()
    app.add_middleware(RateLimitMiddleware)

    @app.get("/api/v1/public-read")
    def public_read(db=Depends(db_session.get_db)):
        return {"pool": getattr(db, "pool_name", "unknown")}

    @app.get("/api/v1/orders/admin/all")
    def admin_read(db=Depends(db_session.get_db)):
        return {"pool": getattr(db, "pool_name", "unknown")}

    @app.post("/api/v1/admin/login")
    def admin_login(db=Depends(db_session.get_db)):
        return {"pool": getattr(db, "pool_name", "unknown")}

    def _fake_storefront_session():
        s = MagicMock()
        s.pool_name = "storefront"
        return s

    def _fake_admin_session():
        s = MagicMock()
        s.pool_name = "admin"
        return s

    full_snapshot = {"checked_out": 18, "checked_in": 0, "overflow": 8, "pool_max": 18, "near_full": True}

    transport = ASGITransport(app=app)
    with patch.object(settings, "SECRET_KEY", _TEST_SECRET), patch.object(
        settings, "ALGORITHM", "HS256"
    ), patch.object(db_session, "is_sqlite", False), patch.object(
        db_session, "SessionLocal", _fake_storefront_session
    ), patch.object(
        db_session, "AdminSessionLocal", _fake_admin_session
    ), patch(
        "app.db.pool_self_heal.get_pool_usage_snapshot", return_value=full_snapshot
    ):
        admin_tok = _valid_admin_jwt(1)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            # Storefront bị chặn nhanh 503 khi pool chính đầy 18/18
            res_pub = await client.get("/api/v1/public-read", headers={"cf-connecting-ip": "198.51.100.10"})
            assert res_pub.status_code == 503
            assert res_pub.headers.get("retry-after") == "3"

            # Admin vẫn qua mượt và đi vào pool riêng `admin`
            res_adm = await client.get(
                "/api/v1/orders/admin/all",
                headers={"cf-connecting-ip": "198.51.100.10", "Authorization": f"Bearer {admin_tok}"},
            )
            assert res_adm.status_code == 200
            assert res_adm.json() == {"pool": "admin"}

            # Đăng nhập admin cũng dùng pool riêng và không bị 503
            res_login = await client.post(
                "/api/v1/admin/login",
                headers={"cf-connecting-ip": "198.51.100.10"},
            )
            assert res_login.status_code == 200
            assert res_login.json() == {"pool": "admin"}


@pytest.mark.anyio
async def test_last_resort_middleware_returns_503_for_transient_db_errors_not_500():
    app = FastAPI()
    app.add_middleware(LastResortJsonMiddleware)

    @app.get("/pool-timeout")
    def pool_timeout():
        raise SATimeoutError("QueuePool limit of size 10 overflow 8 reached, connection timed out")

    @app.get("/too-many-clients")
    def too_many_clients():
        raise OperationalError("SELECT 1", {}, Exception("FATAL: sorry, too many clients already"))

    @app.get("/transient-explicit")
    def transient_explicit():
        raise TransientDbError("transient")

    @app.get("/real-bug")
    def real_bug():
        raise RuntimeError("unexpected app failure")

    assert is_transient_db_error(
        OperationalError("SELECT 1", {}, Exception("FATAL: sorry, too many clients already"))
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        for path in ("/pool-timeout", "/too-many-clients", "/transient-explicit"):
            res = await client.get(path)
            assert res.status_code == 503, f"{path} returned {res.status_code}: {res.text}"
            assert res.headers.get("retry-after") == "3"
            assert "Cơ sở dữ liệu tạm thời không phản hồi" in res.json()["detail"]

        res_bug = await client.get("/real-bug")
        assert res_bug.status_code == 500
        assert res_bug.json()["detail"] == "unexpected app failure"


def test_google_sheet_background_sync_closes_db_before_network_call(monkeypatch):
    events: list[str] = []

    class _FakeDb:
        def close(self):
            events.append("db_closed")

    def _factory():
        events.append("db_opened")
        return _FakeDb()

    def _closer(db):
        db.close()

    def _fake_matrix(db):
        events.append("db_read")
        return [["STT"], [1]], 1, 1

    class _FakeExec:
        def __init__(self, payload):
            self._payload = payload

        def execute(self):
            return self._payload

    class _FakeValues:
        def update(self, **kwargs):
            events.append("sheets_update")
            return _FakeExec({})

        def clear(self, **kwargs):
            return _FakeExec({})

    class _FakeSpreadsheets:
        def get(self, **kwargs):
            events.append("sheets_get")
            return _FakeExec(
                {
                    "sheets": [
                        {
                            "properties": {
                                "sheetId": 1240407427,
                                "title": "Đồng bộ từ web",
                                "gridProperties": {"rowCount": 200, "columnCount": 40},
                            }
                        }
                    ]
                }
            )

        def batchUpdate(self, **kwargs):
            return _FakeExec({})

        def values(self):
            return _FakeValues()

    class _FakeService:
        def spreadsheets(self):
            return _FakeSpreadsheets()

    monkeypatch.setattr(sheet_sync, "get_purchase_orders_sheet_config", lambda: ("sheet-123", 1240407427))
    monkeypatch.setattr(sheet_sync, "build_purchase_orders_sheet_matrix", _fake_matrix)
    sheet_sync._last_payload_hash = None
    sheet_sync._styled_sheet_key = ("sheet-123", 1240407427)

    res = sheet_sync.sync_purchase_orders_to_google_sheet(
        None,
        force=True,
        reason="test_lazy",
        service_factory=lambda: _FakeService(),
        db_factory=_factory,
        db_closer=_closer,
    )
    assert res["ok"] is True
    assert res["synced"] is True
    assert events.index("db_opened") < events.index("db_read") < events.index("db_closed") < events.index("sheets_get")
