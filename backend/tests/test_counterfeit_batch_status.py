"""Trạng thái batch hàng giả đọc file local, không gọi Gemini."""
import json

from app.services.counterfeit_gemini_batch import (
    _find_output_file,
    _release_screened,
    forget_queued_products,
    public_batch_status,
)


def test_public_batch_status_reads_queue_and_inflight(tmp_path, monkeypatch):
    path = tmp_path / "counterfeit_gemini_batch.json"
    path.write_text(
        json.dumps(
            {
                "pending": {
                    "status": "building",
                    "product_ids": ["p1", "p2"],
                    "started_at": "2026-11-30T01:00:00+00:00",
                },
                "queued_product_ids": ["q1"],
                "inflight": [
                    {
                        "name": "batches/abc",
                        "sent_ids": ["s1", "s2", "s3"],
                        "submitted_at": "2026-11-30T00:00:00+00:00",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr("app.services.counterfeit_gemini_batch._state_path", lambda: path)
    status = public_batch_status()
    assert status["queued"] == 1
    assert status["running"] is True
    assert status["building"]["product_count"] == 2
    assert status["inflight"][0]["product_count"] == 3
    assert status["inflight"][0]["name"] == "batches/abc"


def test_forget_queued_products_drops_queue_and_keeps_inflight(tmp_path, monkeypatch):
    path = tmp_path / "counterfeit_gemini_batch.json"
    path.write_text(
        json.dumps(
            {
                "pending": None,
                "queued_product_ids": ["keep", "drop"],
                "inflight": [{"name": "batches/abc", "sent_ids": ["drop"], "submitted_at": ""}],
                "waiting_by_job": {"job-1": ["drop", "keep"]},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr("app.services.counterfeit_gemini_batch._state_path", lambda: path)
    forget_queued_products(["drop"])
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["queued_product_ids"] == ["keep"]
    assert saved["inflight"][0]["sent_ids"] == ["drop"]
    assert saved["waiting_by_job"]["job-1"] == ["keep"]


def test_find_output_file_skips_uploaded_input():
    body = {
        "metadata": {
            "inputConfig": {"fileName": "files/uploaded-input"},
            "output": {"responsesFile": "files/batch-result"},
        },
        "response": {"responsesFile": "files/batch-result"},
    }
    assert _find_output_file(body) == "files/batch-result"


def test_release_screened_resumes_job_while_others_still_wait(tmp_path, monkeypatch):
    path = tmp_path / "counterfeit_gemini_batch.json"
    path.write_text(
        json.dumps(
            {
                "pending": None,
                "queued_product_ids": [],
                "waiting_by_job": {"job-1": ["clean-now", "still-waiting"]},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr("app.services.counterfeit_gemini_batch._state_path", lambda: path)
    assert _release_screened(["clean-now"]) == ["job-1"]
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["waiting_by_job"]["job-1"] == ["still-waiting"]


def test_find_output_file_falls_back_to_dest_file_name():
    body = {"metadata": {"output": {"fileName": "files/batch-result"}}}
    assert _find_output_file(body) == "files/batch-result"


def test_release_stuck_returns_old_build_and_keeps_fresh_batch(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone

    from app.services.counterfeit_gemini_batch import _release_stuck

    now = datetime.now(timezone.utc)
    path = tmp_path / "counterfeit_gemini_batch.json"
    path.write_text(
        json.dumps(
            {
                "pending": {
                    "status": "building",
                    "product_ids": ["stuck-build"],
                    "started_at": (now - timedelta(hours=2)).isoformat(),
                },
                "queued_product_ids": ["waiting"],
                "inflight": [
                    {
                        "name": "batches/fresh",
                        "sent_ids": ["fresh"],
                        "submitted_at": now.isoformat(),
                    },
                    {
                        "name": "batches/old",
                        "sent_ids": ["old"],
                        "submitted_at": (now - timedelta(hours=26)).isoformat(),
                    },
                    {
                        "name": "batches/unread",
                        "sent_ids": ["unread"],
                        "submitted_at": now.isoformat(),
                        "result_failed_at": (now - timedelta(hours=2)).isoformat(),
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr("app.services.counterfeit_gemini_batch._state_path", lambda: path)
    _release_stuck()
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["pending"] is None
    assert saved["queued_product_ids"] == ["old", "unread", "stuck-build", "waiting"]
    assert [job["name"] for job in saved["inflight"]] == ["batches/fresh"]


def test_admin_batch_sends_while_auto_run_is_paused(tmp_path, monkeypatch):
    path = tmp_path / "counterfeit_gemini_batch.json"
    path.write_text(
        json.dumps({"pending": None, "queued_product_ids": ["p1"], "inflight": []}),
        encoding="utf-8",
    )
    monkeypatch.setattr("app.services.counterfeit_gemini_batch._state_path", lambda: path)
    monkeypatch.setattr("app.services.counterfeit_gemini_batch.sweep_unchecked_products", lambda: None)
    monkeypatch.setattr("app.services.ai_run_alert.ai_is_paused", lambda name="": True)
    monkeypatch.setattr("app.services.ai_run_alert.ai_pause_retry_at", lambda name="": "")
    started = []

    def fake_submit(force=False):
        started.append(force)

    class ImmediateThread:
        def __init__(self, target=None, kwargs=None, daemon=None):
            self.target = target
            self.kwargs = kwargs or {}

        def start(self):
            self.target(**self.kwargs)

    monkeypatch.setattr("app.services.counterfeit_gemini_batch.submit_queued_batch", fake_submit)
    monkeypatch.setattr("app.services.counterfeit_gemini_batch.threading.Thread", ImmediateThread)
    from app.services.counterfeit_gemini_batch import request_admin_batch

    status = request_admin_batch()
    assert started == [True]
    assert status["accepted"] is True
    assert "tạm dừng" not in status["message"]
