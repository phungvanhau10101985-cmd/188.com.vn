"""Admin tạo đơn khi khách chưa cho SĐT / địa chỉ → vẫn tạo, tự gắn tag «Chưa đủ thông tin»."""
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.base import Base
from app.models.category import Category
from app.models.order import Order, OrderItem, OrderRevision
from app.models.order_shipment import EmsShippingRecord, OrderShipmentEvent
from app.models.product import Product
from app.services import external_order as ext_svc
from app.services import order_edit as edit_svc
from app.services import purchase_flow as pf

TAG = pf.INCOMPLETE_INFO_TAG_NAME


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
            OrderRevision.__table__,
            OrderShipmentEvent.__table__,
            EmsShippingRecord.__table__,
        ],
    )
    session = sessionmaker(bind=engine)()
    try:
        yield session
    finally:
        session.close()


def _create(db, **over):
    kw = dict(
        channel="facebook",
        customer_name="Chị Mai (FB)",
        customer_phone="",
        customer_address="",
        customer_note=None,
        fulfillment_source="china",
        shipping_fee=0,
        paid_amount=0,
        items=[{"product_name": "Áo", "quantity": 1, "unit_price": 300000}],
        admin_note=None,
        admin_id=None,
    )
    kw.update(over)
    order = ext_svc.create_external_order(db, **kw)
    db.commit()
    db.refresh(order)
    return order


def _tags(order):
    return pf.tags_from_db(order.admin_tags)


def test_create_without_phone_and_address_tags_order(db):
    order = _create(db)
    assert order.customer_phone == "" and order.customer_address == ""
    assert TAG in _tags(order)
    assert db.query(Order).filter(pf.tag_filter_clause(TAG)).count() == 1


def test_complete_order_is_not_tagged(db):
    order = _create(db, customer_phone="0912345678", customer_address="Hà Nội")
    assert TAG not in _tags(order)


def test_invalid_non_empty_phone_still_rejected(db):
    with pytest.raises(ext_svc.ExternalOrderError, match="điện thoại"):
        _create(db, customer_phone="123")


def test_edit_fills_info_removes_tag_and_keeps_other_tags(db):
    order = _create(db, customer_phone="0912345678")
    pf.set_order_tags(db, order.id, [*_tags(order), "Gấp"])
    db.commit()

    # Sửa thứ khác, vẫn thiếu địa chỉ → giữ tag
    edit_svc.edit_order(db, order.id, {"customer_note": "Gọi sau 18h", "customer_address": ""}, admin_id=None, admin_name=None)
    db.commit()
    db.refresh(order)
    assert TAG in _tags(order)

    edit_svc.edit_order(db, order.id, {"customer_address": "Số 5 Hà Nội"}, admin_id=None, admin_name=None)
    db.commit()
    db.refresh(order)
    assert TAG not in _tags(order) and "Gấp" in _tags(order)

    # Xoá SĐT → gắn lại tag
    edit_svc.edit_order(db, order.id, {"customer_phone": ""}, admin_id=None, admin_name=None)
    db.commit()
    db.refresh(order)
    assert TAG in _tags(order)


def test_ems_dispatch_blocked_when_info_missing(db):
    from app.services import purchase_ems_dispatch as dispatch_svc

    order = _create(db)
    with pytest.raises(dispatch_svc.EmsDispatchError, match="chưa đủ thông tin"):
        dispatch_svc.dispatch_orders_to_ems(db, parcels=[{"order_ids": [order.id]}])
