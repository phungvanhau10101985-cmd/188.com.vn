"""Cổng đồng bộ NanoAI trả sản phẩm ngay khi 188 có hàng (không chờ bản địa hóa hay kiểm hàng giả)."""
from datetime import datetime, timezone

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api.endpoints.products import _read_products_incremental_sync
from app.crud.product import get_products_for_incremental_sync
from app.db.base import Base
from app.models.product import Product
from app.models.product_deletion import ProductDeletion
from app.services import nanoai_catalog_notify


def test_incremental_sync_upserts_immediately_without_waiting_for_localization_or_counterfeit():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    since = datetime(2026, 8, 1, tzinfo=timezone.utc)
    recent = datetime(2026, 8, 4, 10, 0, tzinfo=timezone.utc)
    old = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def row(product_id: str, status: str | None, stamp: datetime) -> Product:
        return Product(
            product_id=product_id,
            name=product_id,
            image_localization_status=status,
            created_at=stamp,
            updated_at=stamp,
            is_active=True,
        )

    db.add_all(
        [
            row("LOC", "localized", recent),
            row("PEND", "pending", recent),
            row("FAIL", "failed", recent),
            row("SKIP", "skipped", recent),
            row("NONE", None, recent),
            row("PROC", "processing", recent),
            row("OLD", "localized", old),
            row("OLD_PEND", "pending", old),
        ]
    )
    db.add(ProductDeletion(product_id="GONE", deleted_at=recent))
    db.commit()

    total, items = get_products_for_incremental_sync(
        db, updated_since=since, page=1, limit=50
    )
    kinds: dict[str, set[str]] = {}
    for kind, item in items:
        kinds.setdefault(kind, set()).add(item.product_id)

    assert total == 7
    assert kinds["product"] == {"LOC", "PEND", "FAIL", "SKIP", "NONE", "PROC"}
    assert "excluded" not in kinds
    assert kinds["deleted"] == {"GONE"}
    assert "OLD" not in {pid for group in kinds.values() for pid in group}
    assert "OLD_PEND" not in {pid for group in kinds.values() for pid in group}

    payload = _read_products_incremental_sync(db, updated_since=since, page=1, limit=50)
    by_id = {row["id"]: row for row in payload["data"]}
    for pid in ("LOC", "PEND", "FAIL", "SKIP", "NONE", "PROC"):
        assert by_id[pid]["is_deleted"] is False
        assert by_id[pid]["product_id"] == pid
        assert by_id[pid]["name"] == pid
    assert by_id["GONE"]["is_deleted"] is True
    assert "name" not in by_id["GONE"]
    assert payload["pagination"]["total_records"] == 7
    db.close()


def test_nanoai_catalog_notify_sends_bearer_and_url(monkeypatch):
    monkeypatch.setattr(nanoai_catalog_notify.settings, "NANOAI_API_BASE", "https://nanoai.vn")
    monkeypatch.setattr(
        nanoai_catalog_notify.settings,
        "NANOAI_PARTNER_ID",
        "11111111-2222-3333-4444-555555555555",
    )
    monkeypatch.setattr(nanoai_catalog_notify.settings, "NANOAI_BEARER_TOKEN", "secret-tok")

    captured: list[tuple[str, dict, dict]] = []

    def fake_post(url: str, headers: dict, payload: dict):
        captured.append((url, headers, payload))
        return 202, '{"ok":true}'

    ok = nanoai_catalog_notify.send_nanoai_catalog_sync_notify_now(
        reason="product_created",
        source_origin="https://188.com.vn",
        post_fn=fake_post,
    )
    assert ok is True
    assert len(captured) == 1
    url, headers, body = captured[0]
    assert (
        url
        == "https://nanoai.vn/api/messaging/partners/11111111-2222-3333-4444-555555555555/inventory/external-sync-notify"
    )
    assert headers["Authorization"] == "Bearer secret-tok"
    assert body == {"source": "https://188.com.vn", "reason": "product_created"}
