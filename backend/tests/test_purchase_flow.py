"""Luồng mua hàng TQ → hàng về → đủ hàng chờ gửi (theo dòng hàng)."""
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.models.category import Category
from app.models.order import Order, OrderItem
from app.models.order_shipment import EmsShippingImportBatchRow, EmsShippingRecord, OrderShipmentEvent
from app.models.order_tag_option import OrderTagOption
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
            EmsShippingImportBatchRow.__table__,
            OrderTagOption.__table__,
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
        "all_orders": 2,
        "need_purchase": 0,
        "purchased": 1,
        "has_tq_order": 1,
        "no_tq_order": 0,
        "no_tracking": 0,
        "has_tracking": 0,
        "waiting_arrival": 0,
        "ready_to_ship": 1,
        "shipped": 0,
        "out_of_stock": 1,
        "returned": 0,
        "awaiting_ship": 2,
    }

    # Có mã EMS → đã gửi, rời luồng
    db.add(EmsShippingRecord(reference_code="R1", order_id=a.id, ems_tracking_code="EB123VN"))
    db.flush()
    assert _codes(db, "ready_to_ship") == []
    assert _codes(db, "shipped") == ["DH1"]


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
    assert out == {
        "updated_items": 3,
        "not_found": ["TQ-X"],
        "affected_order_ids": sorted([a.id, c.id]),
    }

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


def test_mark_purchased_without_code_and_tracking_stages(db):
    a = _order(db, "DH10")
    db.commit()
    i1, i2 = a.items
    assert _codes(db, "need_purchase") == ["DH10"] and _codes(db, "purchased") == []

    # Đánh dấu đã mua (chưa có mã đơn TQ) vẫn tính là đã mua
    pf.update_items(db, [i1.id, i2.id], purchased=True)
    assert i1.purchased_at is not None
    assert _codes(db, "need_purchase") == []
    assert _codes(db, "purchased") == ["DH10"]
    assert _codes(db, "no_tracking") == ["DH10"]
    assert _codes(db, "waiting_arrival") == ["DH10"]

    pf.update_items(db, [i1.id], tq_tracking_no="YT1")
    assert _codes(db, "no_tracking") == ["DH10"]  # i2 vẫn chưa có mã VC
    pf.update_items(db, [i2.id], received=True)  # đã về kho → không cần mã VC nữa
    assert _codes(db, "no_tracking") == []

    # Bỏ «đã mua» bị chặn khi dòng đã có mã đơn TQ
    pf.update_items(db, [i1.id], tq_order_no="ABC")
    with pytest.raises(pf.PurchaseFlowError):
        pf.update_items(db, [i1.id], purchased=False)
    pf.update_items(db, [i2.id], purchased=False)
    assert i2.purchased_at is None
    assert _codes(db, "need_purchase") == ["DH10"]


def test_shipped_stage(db):
    a = _order(db, "DH20")
    b = _order(db, "DH21", source="vietnam")
    c = _order(db, "DH22", status="cancelled")
    a.tracking_number = "EB123VN"
    b.status = "delivered"
    c.tracking_number = "EB999VN"
    db.commit()
    assert _codes(db, "shipped") == ["DH20", "DH21"]
    assert "DH20" not in _codes(db, "need_purchase")


def test_order_tags(db):
    a = _order(db, "DH30")
    b = _order(db, "DH31")
    db.commit()
    pf.set_order_tags(db, a.id, [" Gấp ", "gấp", "Khách VIP", "a,b"])
    assert a.admin_tags == ",Gấp,Khách VIP,a b,"
    assert pf.tags_from_db(a.admin_tags) == ["Gấp", "Khách VIP", "a b"]
    pf.set_order_tags(db, b.id, ["gấp_1"])
    db.commit()

    def tagged(tag):
        return sorted(o.order_code for o in db.query(Order).filter(pf.tag_filter_clause(tag)))

    assert tagged("khách vip") == ["DH30"]
    assert tagged("Gấp") == ["DH30"]  # không khớp nhầm «gấp_1»
    assert tagged("gấp_1") == ["DH31"]
    assert tagged("%") == []

    # Bộ tag mặc định được tạo tự động; đếm số đơn đang gắn
    opts = pf.list_tag_options(db)
    assert [o["tag"] for o in opts] == ["Sửa COD", "Đã xác nhận", "Đang đóng hàng", "Chưa đủ thông tin"]
    pf.add_tag_option(db, "Gấp")
    with pytest.raises(pf.PurchaseFlowError):
        pf.add_tag_option(db, "gấp")
    db.commit()
    assert {o["tag"]: o["count"] for o in pf.list_tag_options(db)}["Gấp"] == 1

    # Gỡ tag khỏi đơn không làm mất tag trong danh sách
    pf.set_order_tags(db, a.id, ["Khách VIP", "a b"])
    db.commit()
    assert {o["tag"]: o["count"] for o in pf.list_tag_options(db)}["Gấp"] == 0

    # Tag đã xoá từ trước (is_deleted) thêm lại được
    from app.models.order_tag_option import OrderTagOption

    db.add(OrderTagOption(name="Cũ", sort_order=99, is_deleted=True))
    db.commit()
    assert "Cũ" not in [o["tag"] for o in pf.list_tag_options(db)]
    assert pf.add_tag_option(db, "cũ")["tag"] == "cũ"

    pf.set_order_tags(db, a.id, [])
    assert a.admin_tags is None
    with pytest.raises(pf.PurchaseFlowError):
        pf.set_order_tags(db, a.id, ["x" * 31])
    with pytest.raises(pf.PurchaseFlowError):
        pf.set_order_tags(db, a.id, [f"t{i}" for i in range(11)])


def test_out_of_stock_stage(db):
    a = _order(db, "DH40")
    b = _order(db, "DH41", source="vietnam")
    c = _order(db, "DH42", status="cancelled")
    db.commit()
    pf.update_items(db, [a.items[0].id], purchase_status="out_of_stock")
    pf.update_items(db, [b.items[1].id], purchase_status="out_of_stock")
    pf.update_items(db, [c.items[0].id], purchase_status="out_of_stock")
    assert _codes(db, "out_of_stock") == ["DH40", "DH41"]


def test_returned_stage(db):
    a = _order(db, "DH50", status="returned")
    b = _order(db, "DH51", status="shipping")
    c = _order(db, "DH52", status="shipping")
    d = _order(db, "DH53", status="shipping")
    db.add(EmsShippingRecord(reference_code="R51", order_id=b.id, ems_tracking_code="E51", ems_status="Phát hoàn cho người gửi"))
    # Báo hoàn nhưng EMS đã trả COD → không tính
    db.add(EmsShippingRecord(reference_code="R52", order_id=c.id, ems_tracking_code="E52", ems_status="Chuyển hoàn", cod_settlement_status="matched"))
    db.add(EmsShippingRecord(reference_code="R53", order_id=d.id, ems_tracking_code="E53", ems_status="Phát thành công"))
    db.commit()
    assert _codes(db, "returned") == ["DH50", "DH51"]


def test_order_item_shop_name_chinese(db):
    from app.schemas.order import AdminOrderItemResponse

    p = Product(
        product_id="P-SHOP-1",
        code="S001",
        name="Áo khoác",
        price=250000,
        shop_name_chinese="  义乌市兴旺服饰有限公司  ",
    )
    db.add(p)
    db.flush()
    o = _order(db, "DH60", n_items=1)
    it = o.items[0]
    it.product_id = p.id
    db.commit()
    db.refresh(it)

    assert it.shop_name_chinese == "义乌市兴旺服饰有限公司"
    dto = AdminOrderItemResponse.model_validate(it)
    assert dto.shop_name_chinese == "义乌市兴旺服饰有限公司"


def test_update_item_product_sku_does_not_touch_product_code(db):
    p = Product(product_id="P-SKU-1", code="Q0140", name="Giày", price=300000)
    db.add(p)
    db.flush()
    o = _order(db, "DH61", n_items=1)
    it = o.items[0]
    it.product_id = p.id
    db.commit()
    db.refresh(it)

    assert it.product_sku == "Q0140"
    pf.update_items(db, [it.id], product_sku="  Q0140/37/1  ")
    db.commit()
    db.refresh(it)
    db.refresh(p)

    assert it.product_sku_snapshot == "Q0140/37/1"
    assert it.product_sku == "Q0140/37/1"
    assert p.code == "Q0140"  # mã gốc trên sản phẩm giữ nguyên

    # Xoá mã sửa → quay lại dùng mã gốc của sản phẩm
    pf.update_items(db, [it.id], product_sku="")
    db.commit()
    db.refresh(it)
    assert it.product_sku_snapshot is None
    assert it.product_sku == "Q0140"


def test_multi_stage_and_multi_tag_filtering(db):
    from app.crud.order import get_orders_admin_paginated

    a = _order(db, "DH70", n_items=1)
    b = _order(db, "DH71", n_items=1)
    c = _order(db, "DH72", n_items=1)
    pf.update_items(db, [a.items[0].id], purchased=True)  # đã đặt, chưa mã VC
    pf.update_items(db, [b.items[0].id], purchased=True, tq_tracking_no="YT777")  # đã đặt, có mã VC
    pf.update_items(db, [c.items[0].id], purchased=True)  # đã đặt, chưa mã VC
    pf.set_order_tags(db, a.id, ["Sửa COD", "Gấp"])
    pf.set_order_tags(db, b.id, ["Sửa COD", "Gấp"])
    pf.set_order_tags(db, c.id, ["Sửa COD"])
    db.commit()

    # Kết hợp nhiều giai đoạn: đã đặt + chưa có mã VC
    rows, total = get_orders_admin_paginated(db, purchase_stage="purchased,no_tracking")
    assert total == 2
    assert sorted(o.order_code for o in rows) == ["DH70", "DH72"]

    # Kết hợp nhiều tag: Sửa COD + Gấp
    rows, total = get_orders_admin_paginated(db, tag="Sửa COD,Gấp")
    assert total == 2
    assert sorted(o.order_code for o in rows) == ["DH70", "DH71"]

    # Kết hợp nhiều giai đoạn + nhiều tag cùng lúc
    rows, total = get_orders_admin_paginated(db, purchase_stage="purchased,no_tracking", tag="Sửa COD,Gấp")
    assert total == 1
    assert [o.order_code for o in rows] == ["DH70"]


def test_filter_orders_by_shop_name_chinese(db):
    from app.crud.order import get_orders_admin_paginated

    p1 = Product(product_id="P-CN-1", code="CN1", name="SP 1", price=100000, shop_name_chinese="深圳市龙岗区服饰厂")
    p2 = Product(product_id="P-CN-2", code="CN2", name="SP 2", price=100000, shop_name_chinese="石狮市布梵鞋服")
    db.add_all([p1, p2])
    db.flush()

    o1 = _order(db, "DH80", n_items=1)
    o2 = _order(db, "DH81", n_items=1)
    o3 = _order(db, "DH82", n_items=1)
    o1.items[0].product_id = p1.id
    o2.items[0].product_id = p1.id
    o3.items[0].product_id = p2.id
    db.commit()

    rows, total = get_orders_admin_paginated(db, shop_name_chinese="  深圳市龙岗区服饰厂  ")
    assert total == 2
    assert sorted(o.order_code for o in rows) == ["DH80", "DH81"]


def test_tq_order_and_tracking_presence_stages(db):
    a = _order(db, "DH90", n_items=1)  # đã đặt, chưa mã đơn TQ, chưa mã VC
    b = _order(db, "DH91", n_items=1)  # đã có mã đơn TQ, chưa mã VC
    c = _order(db, "DH92", n_items=1)  # đã có mã đơn TQ + đã có mã VC
    pf.update_items(db, [a.items[0].id], purchased=True)
    pf.update_items(db, [b.items[0].id], tq_order_no="TQ91")
    pf.update_items(db, [c.items[0].id], tq_order_no="TQ92", tq_tracking_no="YT92")
    db.commit()

    assert _codes(db, "has_tq_order") == ["DH91", "DH92"]
    assert _codes(db, "no_tq_order") == ["DH90"]
    assert _codes(db, "has_tracking") == ["DH92"]
    assert _codes(db, "no_tracking") == ["DH90", "DH91"]


def test_all_orders_stage_includes_unshipped_and_shipped(db):
    a = _order(db, "DH95", n_items=1)  # chưa gửi
    b = _order(db, "DH96", n_items=1)  # đã gửi
    c = _order(db, "DH97", status="cancelled", n_items=1)  # đã huỷ -> loại
    b.tracking_number = "EB996VN"
    db.commit()

    assert _codes(db, "all_orders") == ["DH95", "DH96"]
    assert c.order_code not in _codes(db, "all_orders")


def test_export_purchase_orders_excel(db):
    from io import BytesIO
    import openpyxl

    p = Product(
        product_id="P-EXP-1",
        code="EXP1",
        name="Giày xuất Excel",
        price=450000,
        link_default="https://detail.1688.com/offer/123456789.html",
        shop_name_chinese="深圳市龙岗区鞋业",
    )
    db.add(p)
    db.flush()
    o = _order(db, "DH99", phone="0913284582", n_items=1)
    o.deposit_paid = Decimal("150000")
    o.admin_tags = ",Sửa COD,Gấp,"
    o.items[0].product_id = p.id
    o.items[0].product_sku_snapshot = "EXP1/39/1"
    o.items[0].tq_order_no = "16880001"
    o.items[0].tq_tracking_no = "YT999999"
    db.commit()
    db.refresh(o)

    raw = pf.export_purchase_orders_excel([o])
    assert raw[:2] == b"PK"  # file .xlsx hợp lệ

    wb = openpyxl.load_workbook(BytesIO(raw))
    ws = wb.active
    assert ws.max_row == 2
    row2 = [ws.cell(row=2, column=c).value for c in range(1, 25)]
    assert row2[1] == "DH99"
    assert row2[6] == "0913284582"
    assert row2[8] == "EXP1/39/1"
    assert row2[14] == "深圳市龙岗区鞋业"
    assert row2[15] == "16880001"
    assert row2[16] == "YT999999"
    assert row2[17] == "Đã đặt"
    assert row2[18] == "Sửa COD, Gấp"
    assert row2[21] == 850000  # 1,000,000 - 150,000


def test_per_item_packing_does_not_unset_sibling_items(db):
    o = _order(db, "DH101", n_items=3)
    i1, i2, i3 = o.items

    pf.update_items(db, [i1.id], packing=True)
    db.commit()
    db.refresh(o)
    assert i1.packing_at is not None and i2.packing_at is None and i3.packing_at is None
    assert "Đang đóng hàng" in pf.tags_from_db(o.admin_tags)

    # Đánh dấu sản phẩm thứ 2 → sản phẩm 1 vẫn giữ nguyên, tag đơn không bị gỡ.
    pf.update_items(db, [i2.id], packing=True)
    db.commit()
    db.refresh(o)
    assert i1.packing_at is not None and i2.packing_at is not None and i3.packing_at is None
    assert "Đang đóng hàng" in pf.tags_from_db(o.admin_tags)

    # Đánh dấu sản phẩm thứ 3 → cả 3 đều đang đóng.
    pf.update_items(db, [i3.id], packing=True)
    db.commit()
    db.refresh(o)
    assert all(it.packing_at is not None for it in o.items)
    assert "Đang đóng hàng" in pf.tags_from_db(o.admin_tags)

    # Gỡ sản phẩm 2 → sản phẩm 1 & 3 vẫn giữ nguyên, đơn vẫn còn tag «Đang đóng hàng».
    pf.update_items(db, [i2.id], packing=False)
    db.commit()
    db.refresh(o)
    assert i1.packing_at is not None and i2.packing_at is None and i3.packing_at is not None
    assert "Đang đóng hàng" in pf.tags_from_db(o.admin_tags)

    # Gỡ nốt 1 & 3 → không còn SP nào đang đóng → tự gỡ tag khỏi đơn.
    pf.update_items(db, [i1.id, i3.id], packing=False)
    db.commit()
    db.refresh(o)
    assert all(it.packing_at is None for it in o.items)
    assert "Đang đóng hàng" not in pf.tags_from_db(o.admin_tags)


def test_order_item_sku_uses_product_short_code_not_1688_numeric_skuid(db):
    """Mã SP phải là mã chuẩn (vd W8059), không lấy dãy số skuId 1688 (6130592272410) hay tên màu."""
    from app.services.checkout_fulfillment import _checkout_sku_snapshot

    p = Product(
        product_id="A1077249215034a188W8059",
        code="W8059",
        name="Áo măng tô nam",
        slug="ao-mang-to-nam-w8059",
        price=1_200_000,
        product_info={
            "variants": [
                {"color": "màu đen", "size": "L", "price": 1_200_000, "sku_code": "6130592272410"},
            ]
        },
    )
    db.add(p)
    db.flush()

    # Checkout không được lưu skuId số 1688 vào product_sku_snapshot
    assert _checkout_sku_snapshot(p, "màu đen", "L") == "W8059"

    # Dữ liệu cũ bị lưu nhầm skuId 1688 hoặc tên màu → tự hiển thị đúng W8059
    o = _order(db, "DH2463", n_items=3)
    it_num, it_color, it_manual = o.items
    for it in (it_num, it_color, it_manual):
        it.product_id = p.id
    it_num.product_sku_snapshot = "6130592272410"
    it_color.product_sku_snapshot = "màu đen"
    it_manual.product_sku_snapshot = "Q0140/37/1"
    db.commit()
    for it in (it_num, it_color, it_manual):
        db.refresh(it)

    assert it_num.product_sku == "W8059"
    assert it_color.product_sku == "W8059"
    # Mã hợp lệ admin sửa tay vẫn giữ nguyên
    assert it_manual.product_sku == "Q0140/37/1"


def test_partial_purchased_multi_item_order_appears_in_purchased_and_need_purchase(db):
    """Đơn ghép 3 SP mới đặt 1 SP, 2 SP chưa đặt → xuất hiện ở cả «Đã đặt» lẫn «Chưa đặt hàng»."""
    o = _order(db, "DH2463", n_items=3)
    i1, i2, i3 = o.items
    db.commit()

    assert _codes(db, "purchased") == []
    assert _codes(db, "need_purchase") == ["DH2463"]

    # Chỉ đặt 1 trong 3 sản phẩm
    pf.update_items(db, [i1.id], purchased=True)
    db.commit()

    assert _codes(db, "purchased") == ["DH2463"]
    assert _codes(db, "need_purchase") == ["DH2463"]
    assert _codes(db, "waiting_arrival") == ["DH2463"]
    assert _codes(db, "ready_to_ship") == []

    # Nếu 2 SP kia đánh dấu hết hàng → rời «Chưa đặt hàng», vẫn ở «Đã đặt»
    pf.update_items(db, [i2.id, i3.id], purchase_status="out_of_stock")
    db.commit()
    assert _codes(db, "purchased") == ["DH2463"]
    assert _codes(db, "need_purchase") == []
    assert _codes(db, "out_of_stock") == ["DH2463"]

    # Xuất Excel theo bộ lọc «purchased» chỉ xuất đúng 1 dòng SP đã đặt (ẩn 2 dòng hết hàng)
    from io import BytesIO
    import openpyxl

    db.refresh(o)
    raw = pf.export_purchase_orders_excel([o], purchase_stage="purchased")
    ws = openpyxl.load_workbook(BytesIO(raw)).active
    assert ws.max_row == 2  # 1 header + 1 dòng SP đã đặt
    assert ws.cell(row=2, column=18).value == "Đã đặt"


def test_vietnam_order_blocks_china_purchase_actions(db):
    """Đơn Kho VN không bấm «Đã đặt» / nhập mã đơn TQ / mã VC TQ / về kho được; vẫn sửa SKU, hết hàng, đóng gói được."""
    vn = _order(db, "DH900", n_items=2, source="vietnam")
    db.commit()
    i1, i2 = vn.items

    with pytest.raises(pf.PurchaseFlowError, match="Kho VN"):
        pf.update_items(db, [i1.id], purchased=True)
    with pytest.raises(pf.PurchaseFlowError, match="Kho VN"):
        pf.update_items(db, [i1.id], tq_order_no="1688123456")
    with pytest.raises(pf.PurchaseFlowError, match="Kho VN"):
        pf.update_items(db, [i1.id], tq_tracking_no="YT998877")
    with pytest.raises(pf.PurchaseFlowError, match="Kho VN"):
        pf.update_items(db, [i1.id], received=True)

    # Thao tác không thuộc luồng mua TQ vẫn bình thường
    pf.update_items(db, [i1.id], product_sku="VN001/M")
    pf.update_items(db, [i2.id], purchase_status="out_of_stock")
    pf.update_items(db, [i1.id], packing=True)
    db.commit()
    db.refresh(i1)
    db.refresh(i2)
    assert i1.product_sku_snapshot == "VN001/M"
    assert i1.purchased_at is None
    assert i1.packing_at is not None
    assert i2.purchase_status == "out_of_stock"
    assert _codes(db, "purchased") == []
    assert _codes(db, "out_of_stock") == ["DH900"]




