"""Admin sửa đơn + lịch sử sửa (bản chụp đơn cũ)."""
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.base import Base
from app.models.category import Category
from app.models.order import DepositType, Order, OrderItem, OrderRevision, OrderStatus, PaymentStatus
from app.models.order_shipment import EmsShippingRecord, OrderShipmentEvent
from app.models.product import Product
from app.schemas.order import AdminOrderResponse, OrderRevisionOut
from app.services import external_order as ext_svc
from app.services import order_edit as svc

TABLES = [
    Category.__table__,
    Product.__table__,
    Order.__table__,
    OrderItem.__table__,
    OrderRevision.__table__,
    OrderShipmentEvent.__table__,
    EmsShippingRecord.__table__,
]


def _make_db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine, tables=TABLES)
    return sessionmaker(bind=engine)()


@pytest.fixture()
def db():
    session = _make_db()
    try:
        yield session
    finally:
        session.close()


def _external_order(db, **over):
    kw = dict(
        channel="zalo",
        customer_name="ANH HIẾU",
        customer_phone="0988674934",
        customer_address="Trại thỏ, Thôn 3, xã Tu Vũ, tỉnh Phú Thọ",
        customer_note=None,
        fulfillment_source="china",
        shipping_fee=0,
        paid_amount=2_000_000,
        items=[
            {
                "sku": "B5817/2XL/1",
                "product_name": "Áo khoác da cừu",
                "source_url": "https://detail.1688.com/offer/974689006006.html",
                "color": "NÂU",
                "size": "2XL",
                "quantity": 1,
                "unit_price": 6_787_000,
            }
        ],
        admin_note=None,
        admin_id=None,
        admin_name="hau",
    )
    kw.update(over)
    order = ext_svc.create_external_order(db, **kw)
    db.commit()
    db.refresh(order)
    return order


def _item_payload(item, **over):
    data = {
        "id": item.id,
        "sku": item.product_sku,
        "product_name": item.product_name,
        "product_image": item.product_image,
        "source_url": item.product_url,
        "shop_name_chinese": item.shop_name_chinese,
        "color": item.selected_color_name or item.selected_color,
        "size": item.selected_size,
        "quantity": item.quantity,
        "unit_price": float(item.unit_price),
    }
    data.update(over)
    return data


def test_edit_recipient_and_money_creates_revision(db):
    order = _external_order(db)
    item = order.items[0]

    edited, rev = svc.edit_order(
        db,
        order.id,
        {
            "customer_name": "Chị Lan",
            "customer_phone": "0912 345 678",
            "customer_address": "Số 5 Hà Nội",
            "shipping_fee": 30000,
            "items": [_item_payload(item, quantity=2, unit_price=6_000_000, size="XL")],
            "reason": "Khách đổi size và người nhận",
        },
        admin_id=None,
        admin_name="Hậu",
    )
    db.commit()

    assert edited.customer_name == "Chị Lan"
    assert edited.customer_phone == "0912345678"
    assert edited.shipping_address == "Số 5 Hà Nội"
    assert edited.subtotal == Decimal("12000000.00")
    assert edited.total_amount == Decimal("12030000.00")
    assert edited.deposit_paid == Decimal("2000000.00")
    assert edited.remaining_amount == Decimal("10030000.00")
    assert edited.items[0].selected_size == "XL"
    assert edited.items[0].total_price == Decimal("12000000.00")

    assert rev.revision_no == 1
    assert rev.admin_name == "Hậu"
    assert rev.reason == "Khách đổi size và người nhận"
    # Bản chụp đơn cũ còn nguyên thông tin trước khi sửa
    assert rev.snapshot_before["customer_name"] == "ANH HIẾU"
    assert rev.snapshot_before["total_amount"] == 6_787_000
    assert rev.snapshot_before["items"][0]["quantity"] == 1
    assert rev.snapshot_after["customer_name"] == "Chị Lan"
    fields = {(c["scope"], c.get("field")) for c in rev.changes}
    assert ("order", "customer_name") in fields
    assert ("order", "remaining_amount") in fields
    assert ("item", "quantity") in fields
    assert ("item", "selected_size") in fields

    out = OrderRevisionOut.model_validate(rev)
    assert out.snapshot_before["customer_phone"] == "0988674934"


def test_multiple_edits_add_and_remove_items(db):
    order = _external_order(db)
    first_item_id = order.items[0].id

    _, rev1 = svc.edit_order(
        db,
        order.id,
        {
            "items": [
                _item_payload(order.items[0]),
                {"product_name": "Túi da", "quantity": 1, "unit_price": 1_000_000, "color": "ĐEN"},
            ]
        },
        admin_id=None,
        admin_name="a",
    )
    db.commit()
    db.refresh(order)
    assert len(order.items) == 2
    assert order.total_amount == Decimal("7787000.00")
    assert any(c["action"] == "added" for c in rev1.changes)

    new_item = next(it for it in order.items if it.id != first_item_id)
    _, rev2 = svc.edit_order(
        db,
        order.id,
        {"items": [_item_payload(new_item)]},
        admin_id=None,
        admin_name="b",
    )
    db.commit()
    db.refresh(order)
    assert [it.id for it in order.items] == [new_item.id]
    assert order.total_amount == Decimal("1000000.00")
    assert order.remaining_amount == Decimal("0.00")  # đã cọc 2tr > tổng mới
    assert rev2.revision_no == 2
    removed = [c for c in rev2.changes if c["action"] == "removed"]
    assert removed and removed[0]["old"]["product_name"] == "Áo khoác da cừu"

    revs = svc.list_revisions(db, order.id)
    assert [r.revision_no for r in revs] == [2, 1]
    # Bản đơn gốc vẫn xem được ở lần sửa đầu tiên
    assert len(revs[-1].snapshot_before["items"]) == 1


def test_edit_sku_relinks_web_product(db):
    p = Product(product_id="188-C0156", code="C0156", name="Áo nam", price=610000)
    db.add(p)
    db.commit()
    order = _external_order(db)
    item = order.items[0]
    svc.edit_order(
        db,
        order.id,
        {"items": [_item_payload(item, sku="c0156/XL/1")]},
        admin_id=None,
        admin_name=None,
    )
    db.commit()
    db.refresh(order)
    assert order.items[0].product_id == p.id
    assert order.items[0].product_sku_snapshot == "C0156/XL/1"


def test_unpaid_partial_deposit_recomputed(db):
    order = _external_order(db, paid_amount=0)
    order.status = OrderStatus.WAITING_DEPOSIT
    order.requires_deposit = True
    order.deposit_type = DepositType.PERCENT_30
    order.deposit_percentage = 30
    order.deposit_amount = Decimal("2036100")
    order.remaining_amount = Decimal("4750900")
    db.commit()

    svc.edit_order(
        db,
        order.id,
        {"items": [_item_payload(order.items[0], unit_price=10_000_000)]},
        admin_id=None,
        admin_name=None,
    )
    db.commit()
    db.refresh(order)
    assert order.total_amount == Decimal("10000000.00")
    assert order.deposit_amount == Decimal("3000000.00")
    assert order.remaining_amount == Decimal("7000000.00")


def test_validation_errors(db):
    order = _external_order(db)
    with pytest.raises(svc.OrderEditError, match="Không có thay đổi"):
        svc.edit_order(db, order.id, {"customer_name": "ANH HIẾU"}, admin_id=None, admin_name=None)
    db.rollback()
    with pytest.raises(svc.OrderEditError, match="điện thoại"):
        svc.edit_order(db, order.id, {"customer_phone": "12"}, admin_id=None, admin_name=None)
    db.rollback()
    with pytest.raises(svc.OrderEditError, match="ít nhất 1"):
        svc.edit_order(db, order.id, {"items": []}, admin_id=None, admin_name=None)
    db.rollback()
    with pytest.raises(svc.OrderEditError, match="Duyệt hoàn cọc"):
        svc.edit_order(db, order.id, {"deposit_paid": 0}, admin_id=None, admin_name=None)
    db.rollback()
    with pytest.raises(svc.OrderEditError, match="không thuộc đơn"):
        svc.edit_order(
            db,
            order.id,
            {"items": [{"id": 99999, "product_name": "x", "quantity": 1, "unit_price": 1}]},
            admin_id=None,
            admin_name=None,
        )
    db.rollback()
    assert db.query(OrderRevision).count() == 0


def test_adjust_paid_deposit(db):
    order = _external_order(db)
    svc.edit_order(db, order.id, {"deposit_paid": 3_000_000}, admin_id=None, admin_name=None)
    db.commit()
    db.refresh(order)
    assert order.deposit_paid == Decimal("3000000.00")
    assert order.remaining_amount == Decimal("3787000.00")
    assert getattr(order.payment_status, "value", order.payment_status) == PaymentStatus.DEPOSIT_PAID.value


def test_http_edit_and_revisions(monkeypatch):
    from types import SimpleNamespace

    import anyio
    import httpx
    from fastapi import FastAPI

    import app.core.security as security
    from app.api.endpoints import orders as orders_ep
    from app.db.session import get_db

    db = _make_db()
    order = _external_order(db)
    item = order.items[0]

    api = FastAPI()
    api.include_router(orders_ep.router, prefix="/orders")
    api.dependency_overrides[get_db] = lambda: db
    api.dependency_overrides[security.get_current_admin] = lambda: SimpleNamespace(
        id=None, username="tester", full_name="Tester"
    )
    monkeypatch.setattr(security, "admin_allowed_operation", lambda *a, **k: True)
    monkeypatch.setattr(orders_ep, "schedule_purchase_orders_sheet_sync", lambda *a, **k: None)

    def call(method, url, **kw):
        async def go():
            transport = httpx.ASGITransport(app=api)
            async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
                return await c.request(method, url, **kw)

        return anyio.run(go)

    r = call(
        "PUT",
        f"/orders/admin/{order.id}/edit",
        json={
            "customer_address": "Địa chỉ mới",
            "items": [_item_payload(item, unit_price=5_000_000)],
            "reason": "Giảm giá cho khách",
        },
    )
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["customer_address"] == "Địa chỉ mới"
    assert float(out["total_amount"]) == 5_000_000
    assert float(out["remaining_amount"]) == 3_000_000

    r = call("PUT", f"/orders/admin/{order.id}/edit", json={"customer_address": "Địa chỉ mới"})
    assert r.status_code == 400 and "Không có thay đổi" in r.json()["detail"]

    r = call("GET", f"/orders/admin/{order.id}/revisions")
    assert r.status_code == 200
    revs = r.json()
    assert len(revs) == 1
    assert revs[0]["admin_name"] == "Tester"
    assert revs[0]["snapshot_before"]["customer_address"].startswith("Trại thỏ")
    assert revs[0]["snapshot_after"]["total_amount"] == 5_000_000

    r = call("GET", "/orders/admin/999999/revisions")
    assert r.status_code == 404
    AdminOrderResponse.model_validate(db.get(Order, order.id))


def test_edit_fulfillment_source_vietnam_to_china_and_guards(db):
    from datetime import datetime, timezone
    from app.services import purchase_flow as pf

    # Đơn Zalo tạo nhầm thành Kho VN dù có link 1688
    order = _external_order(db, fulfillment_source="vietnam")
    item = order.items[0]
    assert order.fulfillment_source == "vietnam"
    assert item.fulfillment_source == "vietnam"

    # Đang ở Kho VN -> không bấm Đã đặt được
    with pytest.raises(pf.PurchaseFlowError, match="Kho VN"):
        pf.update_items(db, [item.id], purchased=True)

    # Giả lập có giữ chỗ kho VN trên 1 SP kho để kiểm tra tự nhả tồn khi đổi sang Đặt TQ
    p = Product(product_id="188-VN1", code="VN1", name="SP kho", price=500000, available=5, warehouse_reserved=1)
    db.add(p)
    db.flush()
    item.product_id = p.id
    item.is_warehouse_item = True
    item.warehouse_stock_reserved_at = datetime.now(timezone.utc)
    db.commit()

    # Đổi sang Đặt TQ qua edit_order
    edited, rev = svc.edit_order(
        db,
        order.id,
        {"fulfillment_source": "china", "reason": "Tạo nhầm Kho VN"},
        admin_id=None,
        admin_name="Hậu",
    )
    db.commit()
    db.refresh(edited)
    db.refresh(p)

    assert edited.fulfillment_source == "china"
    assert edited.items[0].fulfillment_source == "china"
    assert edited.items[0].is_warehouse_item is False
    assert edited.items[0].warehouse_stock_reserved_at is None
    assert p.warehouse_reserved == 0
    assert any(
        c["scope"] == "order" and c.get("field") == "fulfillment_source" and c["old"] == "vietnam" and c["new"] == "china"
        for c in rev.changes
    )
    ev_keys = [
        e.step_key
        for e in db.query(OrderShipmentEvent)
        .filter(OrderShipmentEvent.order_id == edited.id)
        .order_by(OrderShipmentEvent.sort_order.asc())
        .all()
    ]
    assert "tq_preparing" in ev_keys and "vn_picking" not in ev_keys

    # Sau khi đổi sang Đặt TQ -> bấm Đã đặt thành công và xuất hiện trong tab Đã đặt
    pf.update_items(db, [edited.items[0].id], purchased=True)
    db.commit()
    assert [o.order_code for o in db.query(Order).filter(pf.purchase_stage_clause("purchased"))] == [edited.order_code]

    # Đã bấm Đã đặt rồi -> không cho đổi ngược sang Kho VN
    with pytest.raises(svc.OrderEditError, match="dữ liệu đặt hàng TQ"):
        svc.edit_order(db, edited.id, {"fulfillment_source": "vietnam"}, admin_id=None, admin_name="Hậu")
    db.rollback()

    # Xoá Đã đặt -> cho phép đổi ngược sang Kho VN, lịch trình về lại vn_picking
    pf.update_items(db, [edited.items[0].id], purchased=False)
    db.commit()
    edited2, rev2 = svc.edit_order(
        db, edited.id, {"fulfillment_source": "vietnam"}, admin_id=None, admin_name="Hậu"
    )
    db.commit()
    assert edited2.fulfillment_source == "vietnam"
    assert edited2.items[0].fulfillment_source == "vietnam"
    assert rev2.revision_no == 2
    ev_keys_vn = [
        e.step_key
        for e in db.query(OrderShipmentEvent)
        .filter(OrderShipmentEvent.order_id == edited2.id)
        .order_by(OrderShipmentEvent.sort_order.asc())
        .all()
    ]
    assert "vn_picking" in ev_keys_vn and "tq_preparing" not in ev_keys_vn

    # Đơn đã gửi -> khoá đổi nguồn kho
    edited2.status = OrderStatus.SHIPPING
    db.commit()
    with pytest.raises(svc.OrderEditError, match="không thể đổi nguồn kho"):
        svc.edit_order(db, edited2.id, {"fulfillment_source": "china"}, admin_id=None, admin_name="Hậu")
    db.rollback()

