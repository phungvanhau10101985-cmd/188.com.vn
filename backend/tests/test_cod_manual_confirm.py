from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

from app.services.ems_shipment_import import _delivered_date_from_ems_events
from app.services.shipping_operations import cod_manual_review_meta


def _record(**overrides):
    base = dict(
        cod_amount=561_000,
        cod_settlement_status=None,
        cod_unpaid_reason=None,
        cod_manual_confirmed_at=None,
        ems_delivered_at=None,
        ems_phase="delivered",
        ems_status="Đã phát thành công",
        shop_return_received_at=None,
        order_status=None,
        created_at=datetime.now(timezone.utc) - timedelta(days=40),
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def test_note_enabled_but_button_hidden_until_reason_saved():
    meta = cod_manual_review_meta(_record())
    assert meta["cod_unpaid_note_enabled"] is True
    assert meta["cod_manual_confirm_eligible"] is False
    assert "lưu lý do" in (meta["cod_manual_confirm_hint"] or "").lower()


def test_button_shows_after_one_month_and_saved_reason():
    meta = cod_manual_review_meta(
        _record(
            cod_unpaid_reason="EMS giữ sang kỳ sau",
            ems_delivered_at=date.today() - timedelta(days=31),
            created_at=datetime.now(timezone.utc) - timedelta(days=2),
        )
    )
    assert meta["cod_manual_confirm_eligible"] is True
    assert "Giao thành công" in (meta["cod_manual_confirm_hint"] or "")


def test_recent_delivery_waits_even_if_imported_long_ago():
    meta = cod_manual_review_meta(
        _record(
            cod_unpaid_reason="Chờ đối soát",
            ems_delivered_at=date.today() - timedelta(days=10),
            created_at=datetime.now(timezone.utc) - timedelta(days=80),
        )
    )
    assert meta["cod_unpaid_note_enabled"] is True
    assert meta["cod_manual_confirm_eligible"] is False
    assert "mở từ" in (meta["cod_manual_confirm_hint"] or "")


def test_paid_order_has_no_reason_box():
    meta = cod_manual_review_meta(_record(cod_settlement_status="matched"))
    assert meta["cod_unpaid_note_enabled"] is False
    assert meta["cod_manual_confirm_eligible"] is False


def test_delivered_date_from_events_ignores_return():
    found = _delivered_date_from_ems_events(
        [
            {"description": "Phát hoàn thành công", "traced_at": datetime(2026, 9, 1)},
            {"description": "Đã phát thành công", "traced_at": datetime(2026, 10, 5, 14, 0)},
            {"description": "Đang vận chuyển", "traced_at": datetime(2026, 10, 1)},
        ]
    )
    assert found == date(2026, 10, 5)
