"""Quản lý đơn đặt & gửi: lọc ngày theo dữ liệu admin nhập (không theo ngày khách đặt)."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.crud import order as crud_order
from app.db.base import Base
from app.models.category import Category
from app.models.order import Order, OrderItem
from app.models.order_shipment import EmsShippingRecord, OrderShipmentEvent
from app.models.order_tag_option import OrderTagOption
from app.models.product import Product
from app.services import external_order as ext_svc
from app.services import purchase_flow as pf

VN = timezone(timedelta(hours=7))


@pytest.fixture()
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(
        engine,
        tables=[
            Category.__table__,
            Product.__table__,
            Order.__table__,
            OrderItem.__table__,
            OrderShipmentEvent.__table__,
            EmsShippingRecord.__table__,
            OrderTagOption.__table__,
        ],
    )
    session = sessionmaker(bind=engine)()
    try:
        yield session
    finally:
        session.close()


def _day(offset: int = 0):
    d = datetime.now(VN).date() + timedelta(days=offset)
    start = datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=VN)
    return start, start + timedelta(hours=23, minutes=59, seconds=59)


def _order(db, n_items: int = 1):
    order = ext_svc.create_external_order(
        db,
        channel="zalo",
        customer_name="Khách",
        customer_phone="0988674934",
        customer_address="Phú Thọ",
        customer_note=None,
        fulfillment_source="china",
        shipping_fee=0,
        paid_amount=100000,
        items=[
            {"product_name": f"SP {i}", "quantity": 1, "unit_price": 500000}
            for i in range(n_items)
        ],
        admin_note=None,
        admin_id=None,
    )
    db.commit()
    db.refresh(order)
    return order


def _ids(db, **kw):
    items, total = crud_order.get_orders_admin_paginated(db, include_external_synced=True, **kw)
    return {o.id for o in items}, total


def test_admin_entry_dates_are_stamped(db):
    order = _order(db)
    item = order.items[0]
    assert item.tq_order_at is None and item.tq_tracking_at is None

    pf.update_items(db, [item.id], tq_order_no="ABC123", tq_tracking_no="YT999")
    db.commit()
    db.refresh(item)
    assert item.tq_order_at is not None and item.tq_tracking_at is not None
    assert item.purchased_at is not None

    pf.update_items(db, [item.id], tq_tracking_no="")
    pf.update_items(db, [item.id], purchase_status="out_of_stock")
    db.commit()
    db.refresh(item)
    assert item.tq_tracking_at is None
    assert item.out_of_stock_at is not None

    pf.set_order_tags(db, order.id, ["Đã xác nhận"])
    db.commit()
    db.refresh(order)
    assert "đã xác nhận" in (order.admin_tag_stamps or {})
    pf.set_order_tags(db, order.id, [])
    db.commit()
    db.refresh(order)
    assert not order.admin_tag_stamps


def test_purchased_filter_uses_purchase_date_not_order_date(db):
    order = _order(db)
    item = order.items[0]
    pf.update_items(db, [item.id], purchased=True)
    db.commit()
    # Admin bấm «Đã đặt» hôm qua, đơn khách tạo hôm nay
    item.purchased_at = _day(-1)[0] + timedelta(hours=10)
    db.commit()

    today, yesterday = _day(0), _day(-1)
    ids, _ = _ids(db, purchase_stage="purchased", date_basis="purchased", date_from=today[0], date_to=today[1])
    assert order.id not in ids
    ids, _ = _ids(db, purchase_stage="purchased", date_basis="purchased", date_from=yesterday[0], date_to=yesterday[1])
    assert order.id in ids
    # Không có date_basis → vẫn lọc theo ngày khách đặt (trang Đơn hàng)
    ids, _ = _ids(db, purchase_stage="purchased", date_from=today[0], date_to=today[1])
    assert order.id in ids

    counts_today = pf.purchase_stage_counts(db, *today)
    counts_yday = pf.purchase_stage_counts(db, *yesterday)
    assert counts_today["purchased"] == 0 and counts_yday["purchased"] == 1
    # Đã đặt nhưng chưa có mã đơn TQ → đếm theo ngày bấm «Đã đặt», khớp tab «Đã đặt»
    assert counts_today["no_tq_order"] == 0 and counts_yday["no_tq_order"] == 1
    assert counts_today["awaiting_ship"] == 1  # vào hàng chờ (đã cọc) hôm nay


def test_tracking_and_tag_basis(db):
    a = _order(db)
    b = _order(db)
    pf.update_items(db, [a.items[0].id], tq_tracking_no="YT1")
    pf.update_items(db, [b.items[0].id], tq_tracking_no="YT2")
    db.commit()
    b.items[0].tq_tracking_at = _day(-3)[0]
    db.commit()

    today = _day(0)
    ids, total = _ids(db, purchase_stage="has_tracking", date_basis="tq_tracking", date_from=today[0], date_to=today[1])
    assert ids == {a.id} and total == 1

    pf.set_order_tags(db, a.id, ["Sửa COD"])
    db.commit()
    ids, _ = _ids(db, tag="Sửa COD", date_basis="tag:Sửa COD", date_from=today[0], date_to=today[1])
    assert ids == {a.id}
    yday = _day(-1)
    ids, _ = _ids(db, tag="Sửa COD", date_basis="tag:sửa cod", date_from=yday[0], date_to=yday[1])
    assert ids == set()

    tags = {t["tag"]: t["count"] for t in pf.list_tag_options(db, *today)}
    assert tags["Sửa COD"] == 1 and tags["Đã xác nhận"] == 0
    tags_yday = {t["tag"]: t["count"] for t in pf.list_tag_options(db, *yday)}
    assert tags_yday["Sửa COD"] == 0


def test_item_level_export_filter_by_date(db):
    order = _order(db, n_items=2)
    first, second = order.items
    pf.update_items(db, [first.id, second.id], purchased=True)
    db.commit()
    second.purchased_at = _day(-2)[0]
    db.commit()
    today = _day(0)
    items = pf._filter_export_items_for_order(
        order, purchase_stage="purchased", date_basis="purchased", date_from=today[0], date_to=today[1]
    )
    assert [it.id for it in items] == [first.id]


def test_invalid_basis_rejected(db):
    with pytest.raises(pf.PurchaseFlowError):
        pf.validate_date_basis("created_at; drop")
