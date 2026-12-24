"""Kiểm thử các tối ưu giảm tải pool DB, cache miss 404, chống crash multi-worker và chặn spam SMTP."""

from __future__ import annotations

import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import IntegrityError
from starlette.requests import Request

from app.api.endpoints import (
    analytics as analytics_ep,
    embed_codes as embed_ep,
    holiday_theme as holiday_ep,
    ladipage_public as ladipage_pub_ep,
    notifications as notifications_ep,
    product_reviews as reviews_ep,
    user_behavior as behavior_ep,
)
from app.crud.home_recommendation_snapshot import save_guest_home_snapshot, save_user_home_snapshot
from app.services.auth_failure_alert import is_crawler_user_agent, maybe_notify_auth_login_failure
from app.services.catalog_feed_snapshot import _write_lines
from app.services.pdp_outfit_suggestions import _snapshot_outfit_row
from app.utils.ttl_cache import cache as ttl_cache


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _build_mini_app() -> FastAPI:
    app = FastAPI()
    app.include_router(embed_ep.router, prefix="/api/v1/embed-codes")
    app.include_router(analytics_ep.router, prefix="/api/v1/analytics")
    app.include_router(notifications_ep.router, prefix="/api/v1/notifications")
    app.include_router(holiday_ep.router, prefix="/api/v1/holiday-theme")
    app.include_router(reviews_ep.router, prefix="/api/v1/product-reviews")
    app.include_router(behavior_ep.router, prefix="/api/v1/user-behavior")
    app.include_router(ladipage_pub_ep.router, prefix="/api/v1/ladipages")
    return app


@pytest.mark.anyio
async def test_facebook_capi_send_event_does_not_checkout_request_db(monkeypatch):
    monkeypatch.setattr(embed_ep.settings, "FACEBOOK_CAPI_INGEST_SECRET", "capi-test-secret-123456")
    app = _build_mini_app()

    def _forbid_get_db():
        raise AssertionError("get_db should not be called by facebook_capi_send_event")

    from app.db.session import get_db

    app.dependency_overrides[get_db] = _forbid_get_db
    with patch.object(embed_ep, "post_facebook_capi_events", return_value=(True, {"events_received": 1})) as m_post:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                "/api/v1/embed-codes/facebook/capi/send-event",
                headers={"Authorization": "Bearer capi-test-secret-123456"},
                json={"event_name": "PageView", "event_source_url": "https://188.com.vn/"},
            )
        assert resp.status_code == 200
        assert resp.json()["ok"] is True
        m_post.assert_called_once()
        assert m_post.call_args[0][0] is None


def test_ladipage_by_product_caches_404_negative_lookup():
    ttl_cache.invalidate("ladipage_public:by_product:v1:999888")
    load_calls = []

    class _DummySession:
        pass

    def _fake_load(_db, pid):
        load_calls.append(pid)
        return None

    with (
        patch("app.db.session.SessionLocal", return_value=_DummySession()),
        patch("app.db.session._dispose_session"),
        patch.object(ladipage_pub_ep, "_load_published_ladipage_for_product", side_effect=_fake_load),
    ):
        with pytest.raises(HTTPException) as exc1:
            ladipage_pub_ep.get_published_ladipage_for_product(999888, db=None)
        assert exc1.value.status_code == 404

        with pytest.raises(HTTPException) as exc2:
            ladipage_pub_ep.get_published_ladipage_for_product(999888, db=None)
        assert exc2.value.status_code == 404

    assert load_calls == [999888]
    ttl_cache.invalidate("ladipage_public:by_product:v1:999888")


@pytest.mark.anyio
async def test_analytics_events_skips_bots_without_opening_db():
    app = _build_mini_app()
    with patch.object(analytics_ep, "SessionLocal", side_effect=AssertionError("DB must not open for bot")):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                "/api/v1/analytics/events",
                headers={"User-Agent": "meta-externalads/1.1 (+https://developers.facebook.com)"},
                json={"event_name": "page_view", "page_url": "https://188.com.vn/products/abc"},
            )
        assert resp.status_code == 200
        assert resp.json()["id"] == 0


@pytest.mark.anyio
async def test_anonymous_endpoints_return_immediately_with_zero_db_sessions():
    app = _build_mini_app()
    with (
        patch.object(notifications_ep, "SessionLocal", side_effect=AssertionError("No DB for anon unread-count")),
        patch.object(holiday_ep, "SessionLocal", side_effect=AssertionError("No DB for anon holiday-theme/mine")),
        patch.object(reviews_ep, "SessionLocal", side_effect=AssertionError("No DB for anon can-review")),
        patch.object(behavior_ep, "SessionLocal", side_effect=AssertionError("No DB for anon behavior without sid")),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            assert (await client.get("/api/v1/notifications/unread-count")).json() == 0
            assert (await client.get("/api/v1/holiday-theme/mine")).json()["active_theme"] is None
            assert (await client.get("/api/v1/product-reviews/can-review?product_id=10")).json()["can_review"] is False
            assert (await client.get("/api/v1/user-behavior/products/favorites/count")).json() == {"count": 0}
            assert (await client.get("/api/v1/user-behavior/products/viewed/count")).json() == {"count": 0}
            assert (await client.get("/api/v1/user-behavior/products/favorites")).json() == []
            assert (await client.get("/api/v1/user-behavior/products/viewed")).json() == []
            assert (
                (await client.get("/api/v1/user-behavior/products/viewed-by-same-age-gender")).json()["cohort_mode"]
                == "requires_login"
            )
            assert (await client.get("/api/v1/user-behavior/categories/inferred-gender")).json()["gender_label"] is None


def test_catalog_feed_concurrent_writes_never_collide_tmp_file(tmp_path):
    target = tmp_path / "tiktok-catalog.tsv"
    errors: list[Exception] = []

    def _worker(idx: int) -> None:
        try:
            lines = (f"row-{idx}-{n}" for n in range(250))
            _write_lines(target, lines)
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert target.is_file()
    assert target.stat().st_size > 0
    leftover_tmps = [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]
    assert leftover_tmps == []


def test_home_snapshot_save_recovers_from_concurrent_integrity_error():
    existing_guest = SimpleNamespace(version_key="old", payload={})
    query_mock = MagicMock()
    query_mock.filter.return_value.first.side_effect = [None, existing_guest]

    db = MagicMock()
    db.query.return_value = query_mock
    db.commit.side_effect = [IntegrityError("INSERT", {}, Exception("duplicate key")), None]

    save_guest_home_snapshot(db, "guest-123", "guest:guest-123", {"ok": True})

    db.rollback.assert_called_once()
    assert db.commit.call_count == 2
    assert existing_guest.version_key == "guest:guest-123"
    assert existing_guest.payload == {"ok": True}

    existing_user = SimpleNamespace(version_key="old", payload={})
    u_query = MagicMock()
    u_query.filter.return_value.first.side_effect = [None, existing_user]
    db2 = MagicMock()
    db2.query.return_value = u_query
    db2.commit.side_effect = [IntegrityError("INSERT", {}, Exception("duplicate key")), None]

    save_user_home_snapshot(db2, 42, "42:Nam:", {"main_feed": []})
    db2.rollback.assert_called_once()
    assert existing_user.payload == {"main_feed": []}


def test_pdp_outfit_snapshot_row_detaches_scalar_attributes():
    class _FakeOrmRow:
        id = 77
        product_id = "A123"
        code = "HN77"
        category = "Giày dép Nam"
        subcategory = "Giày tây nam"
        sub_subcategory = "Giày Oxford nam"
        name = "Giày tây nam da bò đen công sở"
        style = "Công sở"
        occasion = "Đi làm"
        color = "Đen"
        colors = [{"name": "Đen"}]
        material = "Da bò"
        price = 890000
        purchases = 15
        main_image = "https://cdn.example.com/1.jpg"
        images = ["https://cdn.example.com/1.jpg"]
        gallery = ["https://cdn.example.com/g1.jpg"]

    orm_obj = _FakeOrmRow()
    snap = _snapshot_outfit_row(orm_obj, include_gallery=True)
    orm_obj.category = None
    assert snap.id == 77
    assert snap.category == "Giày dép Nam"
    assert snap.colors == [{"name": "Đen"}]
    assert snap.gallery == ["https://cdn.example.com/g1.jpg"]


def test_auth_failure_alert_ignores_meta_externalads_and_4xx_otp_typos():
    assert is_crawler_user_agent("meta-externalads/1.1 (+https://developers.facebook.com)") is True

    otp_req = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/auth/email/verify-otp",
            "query_string": b"",
            "headers": [(b"user-agent", b"Mozilla/5.0 Chrome/151.0.0.0")],
            "client": ("1.2.3.4", 54321),
        }
    )
    with patch("app.services.auth_failure_alert.threading.Thread") as thread_mock:
        maybe_notify_auth_login_failure(otp_req, status_code=400, detail="Mã OTP không đúng")
        maybe_notify_auth_login_failure(otp_req, status_code=429, detail="Thử lại sau 60s")
        thread_mock.assert_not_called()

        maybe_notify_auth_login_failure(otp_req, status_code=500, detail="SMTP connection error")
        thread_mock.assert_called_once()
