"""Luồng mua hàng TQ → hàng về → đủ hàng chờ gửi (theo dòng hàng)."""
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.models.category import Category
from app.models.order import Order, OrderItem
from app.models.order_shipment import EmsShippingRecord, OrderShipmentEvent
from app.models.product import Product
from app.services import purchase_flow as pf


@pytest.fixture()
def db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(
        engine,
        tables=[
            Category.__table__,
            Product.__table__,
            Order.__table__,
            OrderItem.__table__,
            OrderShipmentEvent.__table__,
            EmsShippingRecord.__table__,
        ],
    )
    s = sessionmaker(bind=engine)()
    try:
        yield s
    finally:
        s.close()


def _order(db, code, phone="0913284582", n_items=2, status="processing", source="china"):
    o = Order(
        order_code=code,
        customer_name=f"Khách {code}",
        customer_phone=phone,
        customer_address="HN",
        total_amount=Decimal("1000000"),
        fulfillment_source=source,
        status=status,
        payment_status="deposit_paid",
    )
    db.add(o)
    db.flush()
    for i in range(n_items):
        db.add(
            OrderItem(
                order_id=o.id,
                product_id=None,
                product_name=f"SP {code}-{i}",
                unit_price=Decimal("500000"),
                quantity=1,
                total_price=Decimal("500000"),
                fulfillment_source=source,
            )
        )
    db.flush()
    db.refresh(o)
    return o


def _codes(db, stage):
    return sorted(o.order_code for o in db.query(Order).filter(pf.purchase_stage_clause(stage)))


def test_stage_transitions(db):
    a = _order(db, "DH1")
    _order(db, "DH2", status="waiting_deposit")  # chưa cọc → không vào luồng
    _order(db, "DH3", source="vietnam")  # hàng VN → không vào luồng
    db.commit()
    assert _codes(db, "need_purchase") == ["DH1"]

    i1, i2 = a.items
    pf.update_items(db, [i1.id], tq_order_no=" 3316 374446036073468 ")
    assert i1.tq_order_no == "3316374446036073468" and i1.purchased_at is not None
    assert _codes(db, "need_purchase") == ["DH1"]  # còn dòng 2 chưa đặt

    pf.update_items(db, [i2.id], purchase_status="out_of_stock")  # dòng 2 hết hàng → bỏ qua
    assert _codes(db, "need_purchase") == []
    assert _codes(db, "waiting_arrival") == ["DH1"]

    pf.update_items(db, [i1.id], received=True)
    assert _codes(db, "waiting_arrival") == []
    assert _codes(db, "ready_to_ship") == ["DH1"]
    assert pf.purchase_stage_counts(db) == {
        "need_purchase": 0,
        "waiting_arrival": 0,
        "ready_to_ship": 1,
    }

    # Có mã EMS → đã gửi, rời luồng
    db.add(EmsShippingRecord(reference_code="R1", order_id=a.id, ems_tracking_code="EB123VN"))
    db.flush()
    assert _codes(db, "ready_to_ship") == []


def test_all_items_out_of_stock_is_not_ready(db):
    a = _order(db, "DH1", n_items=1)
    pf.update_items(db, [a.items[0].id], purchase_status="out_of_stock")
    assert _codes(db, "ready_to_ship") == []


def test_tracking_bulk_scan_and_receive(db):
    a = _order(db, "DH1", n_items=2)
    b = _order(db, "DH2", phone="+84 913 284 582", n_items=1)
    c = _order(db, "DH3", phone="0988000111", n_items=1)
    # Một đơn 1688 chứa hàng của 2 khách (DH1 dòng 1 + DH3), DH1 dòng 2 ở đơn 1688 khác
    pf.update_items(db, [a.items[0].id, c.items[0].id], tq_order_no="TQ-A")
    pf.update_items(db, [a.items[1].id], tq_order_no="TQ-B")
    pf.update_items(db, [b.items[0].id], tq_order_no="TQ-C", tq_tracking_no="yt999")

    pairs = pf.parse_tracking_pairs("TQ-A\tYT111\nTQ-B, YT222\n\nTQ-X YT000\nrác")
    assert [p["tq_order_no"] for p in pairs] == ["TQ-A", "TQ-B", "TQ-X"]
    out = pf.set_tracking_for_tq_orders(db, pairs)
    assert out == {"updated_items": 3, "not_found": ["TQ-X"]}

    scan = pf.scan_tracking(db, " yt111 ")
    assert sorted(i["order_code"] for i in scan["items"]) == ["DH1", "DH3"]
    prog = {p["order_code"]: p for p in scan["orders"]}
    assert prog["DH1"]["received_items"] == 0 and prog["DH1"]["active_items"] == 2

    res = pf.receive_items(db, [i["item_id"] for i in scan["items"]])
    prog = {p["order_code"]: p for p in res["orders"]}
    assert prog["DH3"]["complete"] is True
    assert prog["DH1"]["complete"] is False
    assert [m["tq_tracking_no"] for m in prog["DH1"]["missing"]] == ["YT222"]

    # DH2 cùng SĐT với DH1 đã đủ hàng → gợi ý gửi chung khi quét kiện của DH1
    pf.receive_items(db, [b.items[0].id])
    res = pf.receive_items(db, [a.items[1].id])
    assert {p["order_code"]: p["complete"] for p in res["orders"]} == {"DH1": True}
    assert [x["order_code"] for x in res["same_phone_ready"]] == ["DH2"]

    # Quét theo mã đơn TQ cũng được
    assert len(pf.scan_tracking(db, "tq-a")["items"]) == 2


def test_update_items_validation(db):
    with pytest.raises(pf.PurchaseFlowError):
        pf.update_items(db, [])
    with pytest.raises(pf.PurchaseFlowError):
        pf.update_items(db, [999])
    a = _order(db, "DH1", n_items=1)
    with pytest.raises(pf.PurchaseFlowError):
        pf.update_items(db, [a.items[0].id], purchase_status="weird")
    # Xoá mã đơn TQ → xoá luôn ngày đặt
    pf.update_items(db, [a.items[0].id], tq_order_no="X1")
    pf.update_items(db, [a.items[0].id], tq_order_no="")
    assert a.items[0].tq_order_no is None and a.items[0].purchased_at is None
