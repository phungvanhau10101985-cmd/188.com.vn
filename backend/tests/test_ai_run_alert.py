"""Khóa gọi AI nghỉ 1 giờ. Email vẫn nhắc lại sau 24 giờ."""
import json
from datetime import datetime, timedelta, timezone

from app.services.ai_run_alert import alert_is_due, retry_is_due


def test_email_waits_a_day_and_retry_waits_an_hour():
    now = datetime(2026, 11, 27, tzinfo=timezone.utc)
    assert alert_is_due("", now) is True
    assert alert_is_due(now.isoformat(), now) is False
    assert alert_is_due((now - timedelta(hours=25)).isoformat(), now) is True
    assert retry_is_due(now.isoformat(), now) is False
    assert retry_is_due((now - timedelta(minutes=30)).isoformat(), now) is False
    assert retry_is_due((now - timedelta(hours=1, minutes=1)).isoformat(), now) is True


def test_ai_pause_lifts_after_one_hour_and_keeps_email_stamp(tmp_path, monkeypatch):
    from app.core.config import settings
    from app.services import ai_run_alert as mod

    monkeypatch.setattr(settings, "IMAGE_LOCALIZATION_RUNTIME_DIR", str(tmp_path))
    sent = []

    class SyncThread:
        def __init__(self, target=None, args=(), daemon=None):
            self.target = target
            self.args = args

        def start(self):
            self.target(*self.args)

    monkeypatch.setattr(mod, "_send", lambda model, detail: sent.append(model))
    monkeypatch.setattr(mod.threading, "Thread", SyncThread)
    mod.notify_ai_down("Gemini", "timeout")
    assert mod.ai_is_paused("gemini") is True
    assert mod.ai_pause_retry_at("gemini")
    mod.notify_ai_down("Gemini", "timeout again")
    assert sent == ["Gemini"]
    row = json.loads((tmp_path / "ai_run_alerts.json").read_text(encoding="utf-8"))["open"]["Gemini"]
    paused_at = datetime.fromisoformat(row["paused_at"])
    row["paused_at"] = (paused_at - timedelta(hours=2)).isoformat()
    (tmp_path / "ai_run_alerts.json").write_text(json.dumps({"open": {"Gemini": row}}), encoding="utf-8")
    assert mod.ai_is_paused("gemini") is False
    with mod.allow_paused_ai_write():
        assert mod.ai_write_bypasses_pause() is True
    assert mod.ai_write_bypasses_pause() is False
