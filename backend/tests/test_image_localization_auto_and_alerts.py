"""Tests for automatic image localization job creation and admin Gmail error alerts."""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.models.admin import AdminRole, AdminUser
from app.models.category import Category
from app.models.image_localization_job import ImageLocalizationJob
from app.models.product import Product
from app.models.user import User
from app.services import (
    auth_failure_alert,
    image_localization_auto_scheduler as auto_mod,
    image_localization_error_alert as alert_mod,
    image_localization_runtime_prefs as prefs_mod,
)
from app.services.image_localization_service import products_pending_localization


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(
        bind=engine,
        tables=[
            Category.__table__,
            Product.__table__,
            ImageLocalizationJob.__table__,
            AdminUser.__table__,
            User.__table__,
        ],
    )
    TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    monkeypatch.setattr(prefs_mod.settings, "IMAGE_LOCALIZATION_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr(alert_mod.settings, "IMAGE_LOCALIZATION_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr(auto_mod.settings, "IMAGE_LOCALIZATION_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr(auto_mod, "SessionLocal", TestingSession)
    monkeypatch.setattr(auto_mod.settings, "IMAGE_LOCALIZATION_ENABLED", True)
    monkeypatch.setattr(auto_mod.settings, "IMAGE_LOCALIZATION_AUTO_RUN_ENABLED", True)
    monkeypatch.setattr(auto_mod.settings, "IMAGE_LOCALIZATION_AUTO_SCAN_INTERVAL_SECONDS", 30)
    monkeypatch.setattr(auto_mod.settings, "IMAGE_LOCALIZATION_AUTO_ERROR_COOLDOWN_SECONDS", 1800)
    monkeypatch.setattr(auto_mod.settings, "IMAGE_LOCALIZATION_AUTO_CANCEL_COOLDOWN_SECONDS", 1800)
    monkeypatch.setattr(auto_mod.settings, "IMAGE_LOCALIZATION_AUTO_MAX_CONSECUTIVE_ERRORS", 2)
    monkeypatch.setattr("app.services.ai_run_alert.ai_is_paused", lambda _name="": False)

    prefs_mod._prefs_cache = None
    prefs_mod._prefs_cache_path = None
    prefs_mod._prefs_cache_mtime_ns = None
    auto_mod.reset_auto_scan_throttle()

    yield TestingSession, tmp_path

    prefs_mod._prefs_cache = None
    prefs_mod._prefs_cache_path = None
    prefs_mod._prefs_cache_mtime_ns = None
    auto_mod.reset_auto_scan_throttle()


def _add_product(db, product_id: str, status: str | None = "pending") -> Product:
    p = Product(
        product_id=product_id,
        name=f"SP {product_id}",
        price=100000,
        image_localization_status=status,
    )
    db.add(p)
    db.commit()
    db.refresh(p)
    return p


def test_runtime_prefs_reload_on_external_file_update(isolated_env):
    _, tmp_path = isolated_env
    assert prefs_mod.set_auto_run_enabled(True) is True
    assert prefs_mod.auto_run_effective() is True

    # Simulate another process (188-api) modifying admin_prefs.json on disk.
    path = tmp_path / "admin_prefs.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["auto_run_enabled"] = False
    path.write_text(json.dumps(data), encoding="utf-8")
    # Bump mtime explicitly so fast filesystems still register a new mtime_ns.
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000))

    assert prefs_mod.auto_run_effective() is False


def test_auto_scheduler_creates_job_when_pending_and_ignores_failed_only(isolated_env):
    TestingSession, _ = isolated_env
    db = TestingSession()
    try:
        _add_product(db, "P-FAILED-1", status="failed")
        assert auto_mod.maybe_enqueue_auto_localization_job(force_scan=True) is None

        _add_product(db, "P-PENDING-1", status="pending")
        _add_product(db, "P-NULL-2", status=None)

        # include_failed=False selects only pending/null, skipping failed.
        only_pending = products_pending_localization(db, None, False, 0, include_failed=False)
        assert [p.product_id for p in only_pending] == ["P-PENDING-1", "P-NULL-2"]

        with_failed = products_pending_localization(db, None, False, 0, include_failed=True)
        assert [p.product_id for p in with_failed] == ["P-FAILED-1", "P-PENDING-1", "P-NULL-2"]
    finally:
        db.close()

    job_id = auto_mod.maybe_enqueue_auto_localization_job(force_scan=True)
    assert job_id is not None

    # Active job already exists -> must NOT create a duplicate.
    assert auto_mod.maybe_enqueue_auto_localization_job(force_scan=True) is None

    db = TestingSession()
    try:
        row = db.query(ImageLocalizationJob).filter_by(job_id=job_id).first()
        assert row is not None
        assert row.status == "queued"
        assert row.local_image_only is True
        assert row.payload["auto_triggered"] is True
        assert row.payload["include_failed"] is False
        assert row.payload["allow_ai_image_models"] is False
    finally:
        db.close()


def test_auto_scheduler_respects_disabled_flag(isolated_env):
    TestingSession, _ = isolated_env
    db = TestingSession()
    try:
        _add_product(db, "P-1", status="pending")
    finally:
        db.close()

    prefs_mod.set_auto_run_enabled(False)
    assert auto_mod.maybe_enqueue_auto_localization_job(force_scan=True) is None


def test_auto_scheduler_respects_cancel_and_error_guardrails(isolated_env):
    TestingSession, _ = isolated_env
    now = datetime.now(timezone.utc)
    db = TestingSession()
    try:
        _add_product(db, "P-1", status="pending")

        # 1) Recent cancelled job -> blocked during cancel cooldown.
        db.add(
            ImageLocalizationJob(
                job_id="job-cancel-1",
                status="cancelled",
                phase="cancelled",
                finished_at=now - timedelta(minutes=5),
                created_at=now - timedelta(minutes=10),
            )
        )
        db.commit()
        assert auto_mod.maybe_enqueue_auto_localization_job(force_scan=True) is None
        assert "hủy" in (auto_mod.evaluate_auto_run_block_reason(db, now=now) or "")

        # 2) Two consecutive error jobs -> paused until resolved.
        db.query(ImageLocalizationJob).delete()
        db.add_all(
            [
                ImageLocalizationJob(
                    job_id="job-err-1",
                    status="error",
                    phase="error",
                    finished_at=now - timedelta(hours=3),
                    created_at=now - timedelta(hours=3),
                ),
                ImageLocalizationJob(
                    job_id="job-err-2",
                    status="error",
                    phase="error",
                    finished_at=now - timedelta(hours=2),
                    created_at=now - timedelta(hours=2),
                ),
            ]
        )
        db.commit()
        reason = auto_mod.evaluate_auto_run_block_reason(db, now=now)
        assert reason and "2 job gần nhất liên tiếp lỗi" in reason
        assert auto_mod.maybe_enqueue_auto_localization_job(force_scan=True) is None
    finally:
        db.close()

    # 3) Toggling auto-run ON explicitly acknowledges old errors and creates a job right away.
    prefs_mod.set_auto_run_enabled(True)
    new_job = auto_mod.maybe_enqueue_auto_localization_job(force_scan=True)
    assert new_job is not None


def test_error_alert_sends_email_with_redaction_and_cooldown(isolated_env, monkeypatch):
    sent_messages = []

    monkeypatch.setattr(alert_mod.settings, "IMAGE_LOCALIZATION_ERROR_ALERT_ENABLED", True)
    monkeypatch.setattr(alert_mod.settings, "IMAGE_LOCALIZATION_ERROR_ALERT_COOLDOWN_SECONDS", 1800)
    monkeypatch.setattr(alert_mod.settings, "is_smtp_configured", lambda: True)
    monkeypatch.setattr(
        alert_mod,
        "get_admin_localization_alert_recipients",
        lambda: ["boss.admin@gmail.com"],
    )
    monkeypatch.setattr(
        "app.services.email_service.send_email",
        lambda to_email, subject, text_body, html_body=None, **kw: (
            sent_messages.append((to_email, subject, text_body, html_body)) or True
        ),
    )

    ok1 = alert_mod.notify_image_localization_error(
        "consecutive_failures",
        "Dừng job: 3 sản phẩm lỗi liên tiếp",
        detail="Key leak test sk-secret1234567890 failed",
        job_id="abc123",
        auto_triggered=True,
        done=5,
        failed=3,
        skipped=0,
        total=20,
        failed_products=[{"product_id": "SP01", "message": "HTTP 500"}],
    )
    alert_mod.flush_pending_localization_error_alerts(timeout=5)
    assert ok1 is True
    assert len(sent_messages) == 1
    to_addr, subject, text_body, html_body = sent_messages[0]
    assert to_addr == "boss.admin@gmail.com"
    assert "Lỗi bản địa hóa ảnh" in subject
    assert "sk-secret1234567890" not in text_body
    assert "[key]" in text_body
    assert "Tự động tạo job" in text_body
    assert "SP01" in text_body
    assert "abc123" in html_body

    # Same error within cooldown -> suppressed.
    ok2 = alert_mod.notify_image_localization_error(
        "consecutive_failures",
        "Dừng job: 3 sản phẩm lỗi liên tiếp",
        detail="Key leak test sk-secret1234567890 failed",
        job_id="abc123",
    )
    alert_mod.flush_pending_localization_error_alerts(timeout=5)
    assert ok2 is False
    assert len(sent_messages) == 1

    # force=True bypasses cooldown.
    ok3 = alert_mod.notify_image_localization_error(
        "consecutive_failures",
        "Dừng job: 3 sản phẩm lỗi liên tiếp",
        detail="Key leak test sk-secret1234567890 failed",
        job_id="abc123",
        force=True,
    )
    alert_mod.flush_pending_localization_error_alerts(timeout=5)
    assert ok3 is True
    assert len(sent_messages) == 2


def test_admin_recipient_emails_resolve_linked_user_gmail(isolated_env, monkeypatch):
    TestingSession, _ = isolated_env
    db = TestingSession()
    try:
        shop_user = User(
            email="my.real.admin@gmail.com",
            full_name="Boss Admin",
            is_active=True,
        )
        db.add(shop_user)
        db.commit()
        db.refresh(shop_user)

        admin = AdminUser(
            username="linked_admin",
            email="linked-user-1@188.com.vn",
            password_hash="x",
            role=AdminRole.ADMIN,
            is_active=True,
            linked_user_id=shop_user.id,
        )
        db.add(admin)
        db.commit()
    finally:
        db.close()

    monkeypatch.setattr("app.db.session.SessionLocal", TestingSession)
    monkeypatch.setattr("app.db.session._dispose_session", lambda s: s.close())

    emails = auth_failure_alert._get_admin_recipient_emails()
    assert emails == ["my.real.admin@gmail.com"]
