"""Đồng bộ gửi hàng sang Vận chuyển EMS + xuất file Excel 16 cột mẫu."""
from datetime import date
from decimal import Decimal
from io import BytesIO

import openpyxl
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.models.category import Category
from app.models.order import Order, OrderItem
from app.models.order_shipment import (
    EmsShippingImportBatch,
    EmsShippingImportBatchRow,
    EmsShippingRecord,
    OrderShipmentEvent,
)
from app.models.product import Product
from app.services import ems_shipment_import as ems_imp
from app.services import purchase_ems_dispatch as svc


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
            EmsShippingImportBatch.__table__,
            EmsShippingImportBatchRow.__table__,
        ],
    )
    session = sessionmaker(bind=engine)()
    try:
        yield session
    finally:
        session.close()


def _mk_order(
    db,
    code: str,
    *,
    name: str = "MINH NGUYỆT",
    phone: str = "0905107570",
    address: str = "40CL Cát Lái, TP HCM",
    total: int = 1_000_000,
    deposit: int = 300_000,
    product: Product | None = None,
    item_name: str = "Áo đặt Zalo",
    qty: int = 1,
    sku: str = "A9465",
    weight_override: int | None = None,
):
    o = Order(
        order_code=code,
        customer_name=name,
        customer_phone=phone,
        customer_address=address,
        total_amount=Decimal(str(total)),
        deposit_paid=Decimal(str(deposit)),
        remaining_amount=Decimal(str(max(0, total - deposit))),
        fulfillment_source="china",
        status="processing",
        payment_status="deposit_paid" if deposit > 0 else "pending",
        shipping_weight_grams=weight_override,
    )
    db.add(o)
    db.flush()
    db.add(
        OrderItem(
            order_id=o.id,
            product_id=product.id if product else None,
            product_name=product.name if product else item_name,
            product_sku_snapshot=sku,
            unit_price=Decimal(str(total // max(1, qty))),
            quantity=qty,
            total_price=Decimal(str(total)),
            fulfillment_source="china",
        )
    )
    db.flush()
    db.refresh(o)
    return o


def test_weight_and_phone_helpers():
    assert svc.parse_weight_to_grams("0.8kg") == 800
    assert svc.parse_weight_to_grams("0,55 kg") == 550
    assert svc.parse_weight_to_grams("500g") == 500
    assert svc.parse_weight_to_grams("500-650g") == 650
    assert svc.parse_weight_to_grams("1.2") == 1200
    assert svc.parse_weight_to_grams("750") == 750
    assert svc.parse_weight_to_grams("") is None

    assert svc.format_ems_phone("0905107570") == "905107570"
    assert svc.format_ems_phone("+84 989 136 896") == "989136896"
    assert svc.format_ems_phone("0375-073-069") == "375073069"

    assert svc.build_ems_recipient_name("MINH NGUYỆT", ["DH2106"]) == "MINH NGUYỆT shop188 DH2106"
    assert (
        svc.build_ems_recipient_name("MINH NGUYỆT", ["DH2106", "DH2107"])
        == "MINH NGUYỆT shop188 DH2106 DH2107"
    )
    assert svc.build_ems_recipient_name("MINH NGUYỆT shop188 DH2106", ["DH2106"]) == "MINH NGUYỆT shop188 DH2106"


def test_update_order_packing_weight_and_cod(db):
    p = Product(product_id="P-W1", code="W01", name="Giày Nam Cao Cấp", price=1_000_000, weight="0.8kg")
    db.add(p)
    db.flush()
    o = _mk_order(db, "DH100", product=p, total=1_000_000, deposit=300_000, qty=2)
    db.commit()

    assert o.auto_weight_grams == 1600
    assert svc.order_effective_weight_grams(o) == 1600

    # Người đóng đơn nhập trọng lượng và sửa COD
    svc.update_order_packing(db, o.id, shipping_weight_grams=1450, cod_amount=650_000)
    db.commit()
    db.refresh(o)

    assert o.shipping_weight_grams == 1450
    assert svc.order_effective_weight_grams(o) == 1450  # ưu tiên người đóng nhập
    assert o.remaining_amount == Decimal("650000.00")
    assert o.total_amount == Decimal("950000.00")
    assert "[Sửa COD đóng hàng]" in (o.admin_notes or "")

    # Xoá trọng lượng tự nhập → quay lại dùng Product.weight trong DB
    svc.update_order_packing(db, o.id, clear_weight=True)
    db.commit()
    db.refresh(o)
    assert o.shipping_weight_grams is None
    assert svc.order_effective_weight_grams(o) == 1600


def test_update_order_packing_purchase_note_isolated_from_customer_and_audit_notes(db):
    o = _mk_order(db, "DH101", total=500_000, deposit=100_000)
    o.customer_note = "Khách dặn giao giờ hành chính"
    o.admin_notes = "[Đơn ngoài Zalo] Tạo tay"
    db.commit()

    # Lưu ghi chú chú ý của admin cho đơn — không đụng customer_note và admin_notes
    svc.update_order_packing(db, o.id, purchase_note="  Kiểm kỹ khoá kéo trước khi gửi  ")
    db.commit()
    db.refresh(o)
    assert o.purchase_note == "Kiểm kỹ khoá kéo trước khi gửi"
    assert o.customer_note == "Khách dặn giao giờ hành chính"
    assert o.admin_notes == "[Đơn ngoài Zalo] Tạo tay"

    # Cập nhật trọng lượng không gửi purchase_note → giữ nguyên ghi chú cũ
    svc.update_order_packing(db, o.id, shipping_weight_grams=700)
    db.commit()
    db.refresh(o)
    assert o.shipping_weight_grams == 700
    assert o.purchase_note == "Kiểm kỹ khoá kéo trước khi gửi"

    # Xoá ghi chú bằng chuỗi rỗng → về None, vẫn giữ nguyên admin_notes
    svc.update_order_packing(db, o.id, purchase_note="   ")
    db.commit()
    db.refresh(o)
    assert o.purchase_note is None
    assert o.admin_notes == "[Đơn ngoài Zalo] Tạo tay"


def test_dispatch_multiple_batches_merged_parcel_and_16_col_excel(db, monkeypatch):
    # Tránh gọi job nền trong unit test
    import app.services.ems_tracking_refresh as refresh_mod

    monkeypatch.setattr(refresh_mod, "enqueue_tracking_refresh", lambda *a, **k: "job-test")

    p_web = Product(
        product_id="P-WEB1",
        code="B9886",
        name="Váy Nữ Dự Tiệc Dáng Dài Cao Cấp",
        sub_subcategory="Váy Nữ",
        price=1_820_000,
        weight="500g",
    )
    p_shoe = Product(
        product_id="P-SHOE1",
        code="G01",
        name="Giày Nam Da Bò",
        sub_subcategory="Giày Nam",
        price=800_000,
        weight="0.9kg",
    )
    db.add_all([p_web, p_shoe])
    db.flush()

    # Đợt 1 ngày 17/12/2026:
    # - Gói 1: đơn web có cọc (ưu tiên trọng lượng đóng gói 501g)
    # - Gói 2: đơn ghép 2 đơn (1 đơn web + 1 đơn Zalo ngoài không có SP trong DB), không cọc
    o1 = _mk_order(
        db,
        "DH2106",
        name="MINH NGUYỆT",
        phone="0905107570",
        address="Đường số 40CL, Phường Cát Lái, TP HCM",
        total=1_820_000,
        deposit=546_000,
        product=p_web,
        qty=1,
        sku="B9886/L/2",
        weight_override=501,
    )
    o2 = _mk_order(
        db,
        "DH2107",
        name="ANH HẢI",
        phone="0983851991",
        address="287 Quang Trung, Đồng Hới",
        total=800_000,
        deposit=0,
        product=p_shoe,
        qty=1,
        sku="G01/41/1",
    )
    o3 = _mk_order(
        db,
        "DH2108",
        name="ANH HẢI",
        phone="0983851991",
        address="287 Quang Trung, Đồng Hới",
        total=400_000,
        deposit=0,
        product=None,
        item_name="Áo Polo Zalo",
        qty=2,
        sku="A690798493077/M/17",
    )
    # Đợt 2 cùng ngày 17/12/2026: 1 đơn nữa → phải nối mã H17122603 không trùng!
    o4 = _mk_order(
        db,
        "DH2109",
        name="CHỊ OANH",
        phone="0937998499",
        address="Gia Hoà, Bình Hưng, TP HCM",
        total=1_000_000,
        deposit=300_000,
        product=p_shoe,
        qty=1,
        sku="G01/38/1",
    )
    o1.admin_tags = ",Đã xác nhận,Đang đóng hàng,"
    o2.admin_tags = ",Đang đóng hàng,"
    db.commit()

    d = date(2026, 12, 17)
    res1 = svc.dispatch_orders_to_ems(
        db,
        dispatch_date=d,
        parcels=[
            {"order_ids": [o1.id]},
            {"order_ids": [o2.id, o3.id], "cod_amount": 1_150_000},  # đơn ghép sửa COD lúc đóng hàng
        ],
    )
    assert res1["dispatch_seq"] == 1
    assert res1["reference_codes"] == ["H17122601", "H17122602"]
    assert res1["parcel_count"] == 2
    assert res1["order_count"] == 3

    # Gửi tiếp đợt 2 trong cùng ngày (thử kèm o1 đã gửi → phải tự bỏ qua o1, chỉ cấp H17122603 cho o4)
    res2 = svc.dispatch_orders_to_ems(
        db,
        dispatch_date=d,
        parcels=[
            {"order_ids": [o1.id]},
            {"order_ids": [o4.id]},
        ],
    )
    assert res2["dispatch_seq"] == 2
    assert res2["reference_codes"] == ["H17122603"]
    assert res2["skipped_already_sent"] == [{"order_code": "DH2106", "reference_code": "H17122601"}]

    # Cả 4 đơn đều đã chuyển sang trạng thái Đã gửi + có tracking_number H... và tự gỡ tag «Đang đóng hàng»
    for o, expected_ref in ((o1, "H17122601"), (o2, "H17122602"), (o3, "H17122602"), (o4, "H17122603")):
        db.refresh(o)
        assert o.tracking_number == expected_ref
        assert o.shipped_at is not None
        assert "đang đóng hàng" not in (o.admin_tags or "").lower()
    assert o1.admin_tags == ",Đã xác nhận,"
    assert o2.admin_tags is None

    # Bên Vận chuyển EMS nhận đầy đủ báo cáo giống upload file Excel!
    ems_batches = ems_imp.list_ems_import_batches(db)["batches"]
    assert len(ems_batches) == 2
    assert ems_batches[0]["order_count"] == 1  # Đợt 2 mới nhất
    assert ems_batches[1]["order_count"] == 2  # Đợt 1
    assert ems_batches[1]["total_cod_amount"] == 1_274_000 + 1_150_000

    # Danh sách ngày & đợt để chọn xuất Excel gửi EMS
    listed = svc.list_ems_dispatch_batches(db)
    assert len(listed["dates"]) == 1
    assert listed["dates"][0]["dispatch_date"] == "2026-12-17"
    assert listed["dates"][0]["parcel_count"] == 3
    assert [b["dispatch_seq"] for b in listed["dates"][0]["batches"]] == [1, 2]

    # Xuất file Excel ĐỢT 1 → kiểm tra đúng 16 cột mẫu (A–P)
    xlsx1, fname1 = svc.export_ems_dispatch_excel(db, batch_id=res1["batch_id"])
    assert fname1 == "HANG_GUI_EMS_17-12-2026_DOT_1.xlsx"
    wb = openpyxl.load_workbook(BytesIO(xlsx1))
    ws = wb["Sheet1"]
    assert [ws.cell(1, c).value for c in range(1, 17)] == svc.EMS_EXPORT_HEADERS
    assert ws.max_row == 3

    r1 = [ws.cell(2, c).value for c in range(1, 17)]
    assert r1 == [
        1,
        "DVT-Dịch vụ thường",
        None,
        "H17122601",
        "Váy Nữ (Đồng Kiểm)",
        501,
        1,
        1_820_000,
        "Cho khách xem hàng khách đã cọc 30% đơn hàng",
        "MINH NGUYỆT shop188 DH2106",
        905107570,
        None,
        None,
        None,
        "Đường số 40CL, Phường Cát Lái, TP HCM",
        1_274_000,
    ]

    r2 = [ws.cell(3, c).value for c in range(1, 17)]
    assert r2 == [
        2,
        "DVT-Dịch vụ thường",
        None,
        "H17122602",
        "Giày Nam, Áo Polo Zalo (Đồng Kiểm)",
        1900,  # 900g (o2 DB weight) + 2*500g (o3 default)
        3,     # 1 + 2 (đơn ghép!)
        1_200_000,
        "Cho kiểm hàng. Khách chưa cọc thu phí vận chuyển 30k",
        "ANH HẢI shop188 DH2107 DH2108",
        983851991,
        None,
        None,
        None,
        "287 Quang Trung, Đồng Hới",
        1_150_000,
    ]

    # Xuất file Excel CẢ NGÀY 17/12/2026 → gồm đủ cả 3 gói (H17122601, H17122602, H17122603)
    xlsx_all, fname_all = svc.export_ems_dispatch_excel(db, dispatch_date=d)
    assert fname_all == "HANG_GUI_EMS_17-12-2026_CA_NGAY.xlsx"
    ws_all = openpyxl.load_workbook(BytesIO(xlsx_all))["Sheet1"]
    assert ws_all.max_row == 4
    assert [ws_all.cell(r, 4).value for r in range(2, 5)] == ["H17122601", "H17122602", "H17122603"]

    # Xuất file IMPORT VẬN CHUYỂN (9 cột mẫu Gui EMS) riêng ĐỢT 1, riêng ĐỢT 2 và CẢ NGÀY + kiểm tra import ngược lại
    imp1, imp_fname1 = svc.export_ems_shipping_import_excel(db, batch_id=res1["batch_id"])
    assert imp_fname1 == "IMPORT_VAN_CHUYEN_17-12-2026_DOT_1.xlsx"
    wb_imp1 = openpyxl.load_workbook(BytesIO(imp1))
    assert wb_imp1.sheetnames == ["Gui EMS"]
    ws_imp1 = wb_imp1["Gui EMS"]
    assert [ws_imp1.cell(1, c).value for c in range(1, 10)] == svc.SHIPPING_IMPORT_HEADERS
    assert ws_imp1.max_row == 3
    assert [ws_imp1.cell(2, c).value for c in range(1, 10)] == [
        "H17122601",
        "Váy Nữ",
        0.501,
        "MINH NGUYỆT",
        "Đường số 40CL, Phường Cát Lái, TP HCM",
        "0905107570",
        1_274_000,
        "B9886/L/2",
        "DH2106",
    ]
    assert [ws_imp1.cell(3, c).value for c in range(1, 10)] == [
        "H17122602",
        "Giày Nam, Áo Polo Zalo",
        1.9,
        "ANH HẢI",
        "287 Quang Trung, Đồng Hới",
        "0983851991",
        1_150_000,
        "G01/41/1",
        "DH2107, DH2108",
    ]
    # Round-trip: đưa thẳng file xuất này vào parser import của trang Vận chuyển EMS phải đọc khớp 100%!
    parsed_back, _ = ems_imp.parse_ems_export_rows(imp1)
    assert len(parsed_back) == 2
    assert parsed_back[0]["reference_code"] == "H17122601"
    assert parsed_back[0]["order_code"] == "DH2106"
    assert parsed_back[0]["cod_amount"] == 1_274_000
    assert parsed_back[1]["reference_code"] == "H17122602"
    assert parsed_back[1]["order_code"] == "DH2107"
    assert parsed_back[1]["cod_amount"] == 1_150_000

    imp2, imp_fname2 = svc.export_ems_shipping_import_excel(db, batch_id=res2["batch_id"])
    assert imp_fname2 == "IMPORT_VAN_CHUYEN_17-12-2026_DOT_2.xlsx"
    ws_imp2 = openpyxl.load_workbook(BytesIO(imp2))["Gui EMS"]
    assert ws_imp2.max_row == 2
    assert ws_imp2.cell(2, 1).value == "H17122603"
    assert ws_imp2.cell(2, 9).value == "DH2109"

    imp_all, imp_fname_all = svc.export_ems_shipping_import_excel(db, dispatch_date=d)
    assert imp_fname_all == "IMPORT_VAN_CHUYEN_17-12-2026_CA_NGAY.xlsx"
    ws_imp_all = openpyxl.load_workbook(BytesIO(imp_all))["Gui EMS"]
    assert ws_imp_all.max_row == 4
    assert [ws_imp_all.cell(r, 1).value for r in range(2, 5)] == ["H17122601", "H17122602", "H17122603"]


def test_search_orders_by_tracking_numbers(db):
    """Gõ mã vận chuyển TQ / mã đơn TQ / mã EMS vào ô tìm kiếm tự động lọc đúng đơn."""
    from app.crud import order as crud_order
    from app.models.order_shipment import EmsShippingRecord

    o1 = _mk_order(
        db,
        "DH3001",
        name="Khách Một",
        phone="0911111111",
        address="Hà Nội",
        total=500_000,
        deposit=150_000,
    )
    o1.items[0].tq_order_no = "1688-44556677"
    o1.items[0].tq_tracking_no = "YT75849201122"

    o2 = _mk_order(
        db,
        "DH3002",
        name="Khách Hai",
        phone="0922222222",
        address="Đà Nẵng",
        total=600_000,
        deposit=0,
    )
    o2.items[0].tq_tracking_no = "SF1020304050"
    db.add(
        EmsShippingRecord(
            reference_code="H17122699",
            order_id=o2.id,
            order_code=o2.order_code,
            ems_tracking_code="EH998877665VN",
        )
    )
    db.commit()

    # Tra mã VC TQ (một phần + chữ thường)
    items, total = crud_order.get_orders_admin_paginated(db, q="yt758492")
    assert total == 1
    assert [o.order_code for o in items] == ["DH3001"]

    # Tra mã đơn TQ
    items, total = crud_order.get_orders_admin_paginated(db, q="44556677")
    assert total == 1
    assert [o.order_code for o in items] == ["DH3001"]

    # Tra mã VC TQ của đơn 2
    items, total = crud_order.get_orders_admin_paginated(db, q="SF102030")
    assert total == 1
    assert [o.order_code for o in items] == ["DH3002"]

    # Tra mã vận đơn EMS & mã gửi H...
    items, total = crud_order.get_orders_admin_paginated(db, q="EH998877665VN")
    assert total == 1
    assert [o.order_code for o in items] == ["DH3002"]

    items, total = crud_order.get_orders_admin_paginated(db, q="H17122699")
    assert total == 1
    assert [o.order_code for o in items] == ["DH3002"]

    # Gõ thêm từng số / cụm số → kết quả thu hẹp dần (3 → 2 → 1)
    o3 = _mk_order(
        db,
        "DH3003",
        name="Khách Ba",
        phone="0933333333",
        address="HCM",
        total=400_000,
        deposit=0,
    )
    o3.items[0].tq_tracking_no = "YT75849209988"
    o4 = _mk_order(
        db,
        "DH3004",
        name="Khách Bốn",
        phone="0944444444",
        address="Cần Thơ",
        total=450_000,
        deposit=0,
    )
    o4.items[0].tq_tracking_no = "ZT75810000001"
    db.commit()

    items, total = crud_order.get_orders_admin_paginated(db, q="758")
    assert total == 3
    assert set(o.order_code for o in items) == {"DH3001", "DH3003", "DH3004"}

    items, total = crud_order.get_orders_admin_paginated(db, q="7584")
    assert total == 2
    assert set(o.order_code for o in items) == {"DH3001", "DH3003"}

    items, total = crud_order.get_orders_admin_paginated(db, q="75849209")
    assert total == 1
    assert [o.order_code for o in items] == ["DH3003"]

    # Gõ 2 cụm số cách nhau dấu cách cũng thu hẹp đúng 1 đơn
    items, total = crud_order.get_orders_admin_paginated(db, q="758 9988")
    assert total == 1
    assert [o.order_code for o in items] == ["DH3003"]


def test_search_orders_by_product_id_and_source_codes(db):
    """Ô tìm đơn khớp mã SP, ID SP, mã/link 1688-Taobao và mã đơn TQ."""
    from app.crud import order as crud_order

    product = Product(
        product_id="A847893495601a188X2941",
        code="X2941",
        name="Áo khoác 1688",
        price=350_000,
        link_default="https://detail.1688.com/offer/847893495601.html",
    )
    db.add(product)
    db.flush()

    order = _mk_order(
        db,
        "DH3101",
        name="Khách Năm",
        phone="0955555555",
        product=product,
        sku="X2941",
        total=350_000,
        deposit=100_000,
    )
    order.items[0].source_url = product.link_default
    order.items[0].tq_order_no = "1688-998877665544"
    db.commit()

    other = Product(
        product_id="T712345678901a188B1111",
        code="B1111",
        name="Áo Taobao",
        price=220_000,
        link_default="https://item.taobao.com/item.htm?id=712345678901",
    )
    db.add(other)
    db.flush()
    other_order = _mk_order(
        db,
        "DH3102",
        name="Khách Sáu",
        phone="0966666666",
        product=other,
        sku="B1111",
        total=220_000,
        deposit=80_000,
    )
    other_order.items[0].source_url = other.link_default
    other_order.items[0].tq_order_no = "TB-5566778899"
    db.commit()

    def _codes(q: str) -> list[str]:
        items, total = crud_order.get_orders_admin_paginated(db, q=q)
        assert total == 1
        return [o.order_code for o in items]

    assert _codes("X2941") == ["DH3101"]
    assert _codes("A847893495601a188X2941") == ["DH3101"]
    items, total = crud_order.get_orders_admin_paginated(db, q=str(product.id))
    assert total >= 1
    assert "DH3101" in [o.order_code for o in items]
    assert _codes("847893495601") == ["DH3101"]
    assert _codes("893495601") == ["DH3101"]
    assert _codes("04/893495601") == ["DH3101"]
    assert _codes("detail.1688.com/offer/847893495601") == ["DH3101"]
    assert _codes("1688-998877665544") == ["DH3101"]
    assert _codes("998877665544") == ["DH3101"]

    assert _codes("B1111") == ["DH3102"]
    assert _codes("712345678901") == ["DH3102"]
    assert _codes("T712345678901a188B1111") == ["DH3102"]
    assert _codes("TB-5566778899") == ["DH3102"]


def test_partial_packing_blocked_and_out_of_stock_reduces_total_then_dispatches(db, monkeypatch):
    """Đơn 3 SP: mới đóng 2/3 không gửi được; đánh dấu SP thứ 3 Hết hàng → giảm tiền đơn và gửi được 2 SP còn lại."""
    import app.services.ems_tracking_refresh as refresh_mod
    from app.services import purchase_flow as pf

    monkeypatch.setattr(refresh_mod, "enqueue_tracking_refresh", lambda *a, **k: "job-test")

    o = Order(
        order_code="DH500",
        customer_name="Nguyễn Văn Test",
        customer_phone="0988654321",
        customer_address="25 Xuân Thủy, Cầu Giấy, Hà Nội",
        subtotal=Decimal("2300000.00"),
        total_amount=Decimal("2300000.00"),
        deposit_paid=Decimal("690000.00"),
        remaining_amount=Decimal("1610000.00"),
        fulfillment_source="china",
        status="processing",
        payment_status="deposit_paid",
    )
    db.add(o)
    db.flush()
    i1 = OrderItem(
        order_id=o.id,
        product_name="Áo khoác phao",
        unit_price=Decimal("650000"),
        quantity=1,
        total_price=Decimal("650000"),
        fulfillment_source="china",
    )
    i2 = OrderItem(
        order_id=o.id,
        product_name="Quần jean nam",
        unit_price=Decimal("400000"),
        quantity=2,
        total_price=Decimal("800000"),
        fulfillment_source="china",
    )
    i3 = OrderItem(
        order_id=o.id,
        product_name="Giày da cổ cao",
        unit_price=Decimal("850000"),
        quantity=1,
        total_price=Decimal("850000"),
        fulfillment_source="china",
    )
    db.add_all([i1, i2, i3])
    db.commit()

    # 1) Mới đánh dấu 2/3 sản phẩm Đang đóng hàng → ấn gửi EMS phải bị chặn!
    pf.update_items(db, [i1.id], packing=True)
    pf.update_items(db, [i2.id], packing=True)
    db.commit()

    with pytest.raises(svc.EmsDispatchError) as exc_info:
        svc.dispatch_orders_to_ems(db, dispatch_date=date(2026, 12, 19), parcels=[{"order_ids": [o.id]}])
    assert "mới đóng 2/3 sản phẩm" in str(exc_info.value)
    assert "Giày da cổ cao" in str(exc_info.value)

    # 2) Đánh dấu SP thứ 3 «Hết hàng» → tổng tiền & COD tự giảm theo 2 SP còn lại!
    pf.update_items(db, [i3.id], purchase_status="out_of_stock", received=False, packing=False)
    db.commit()
    db.refresh(o)
    assert o.subtotal == Decimal("1450000.00")
    assert o.total_amount == Decimal("1450000.00")
    assert o.remaining_amount == Decimal("760000.00")  # 1.450.000 - 690.000

    # Thử hoàn tác Hết hàng → tổng tiền khôi phục lại 2.300.000, rồi đánh dấu Hết hàng lại để gửi
    pf.update_items(db, [i3.id], purchase_status="")
    db.commit()
    db.refresh(o)
    assert o.total_amount == Decimal("2300000.00")
    assert o.remaining_amount == Decimal("1610000.00")

    pf.update_items(db, [i3.id], purchase_status="out_of_stock")
    db.commit()
    db.refresh(o)
    assert o.total_amount == Decimal("1450000.00")
    assert o.remaining_amount == Decimal("760000.00")

    # 3) Giờ 2/2 SP còn hiệu lực đều đã đóng hàng → gửi EMS thành công với đúng 2 SP & tiền mới!
    res = svc.dispatch_orders_to_ems(db, dispatch_date=date(2026, 12, 19), parcels=[{"order_ids": [o.id]}])
    assert res["parcel_count"] == 1
    assert res["total_cod_amount"] == 760_000

    xlsx_bytes, _ = svc.export_ems_dispatch_excel(db, batch_id=res["batch_id"])
    ws = openpyxl.load_workbook(BytesIO(xlsx_bytes))["Sheet1"]
    row = [ws.cell(2, c).value for c in range(1, 17)]
    assert "Áo khoác phao" in row[4] and "Quần jean nam" in row[4]
    assert "Giày da cổ cao" not in row[4]
    assert row[6] == 3  # SL: 1 + 2 (không tính SP hết hàng)
    assert row[7] == 1_450_000  # Tổng tiền hàng sau khi trừ SP hết hàng
    assert row[15] == 760_000   # COD cần thu sau khi trừ cọc 690k

    # Dòng hết hàng vẫn phải báo «Hết hàng» (không được hiển thị «Đã gửi») sau khi đơn đã gửi 2 SP còn lại
    db.refresh(o)
    db.refresh(i1)
    db.refresh(i3)
    assert pf._export_item_status_label(o, i1) == "Đã gửi"
    assert pf._export_item_status_label(o, i3) == "Hết hàng"


def test_ems_cod_edit_and_return_sync_between_shipping_and_unshipped(db, monkeypatch):
    """Sửa COD & Đơn hoàn bên Vận chuyển EMS tự đồng bộ sang mục [6] Sửa COD và [5] Đơn hoàn bên Quản lý đơn đặt và gửi."""
    import app.services.ems_tracking_refresh as refresh_mod
    from app.crud import order as crud_order
    from app.models.order_tag_option import OrderTagOption
    from app.services import purchase_flow as pf
    from app.services import shipping_operations as ship_ops

    OrderTagOption.__table__.create(bind=db.get_bind(), checkfirst=True)
    monkeypatch.setattr(refresh_mod, "enqueue_tracking_refresh", lambda *a, **k: "job-test")

    o1 = _mk_order(db, "DH601", name="Khách Sửa COD", phone="0912345678", total=1_200_000, deposit=300_000)
    o2 = _mk_order(db, "DH602", name="Khách Hoàn", phone="0987654321", total=800_000, deposit=200_000)
    db.commit()

    # Đẩy 2 đơn sang Vận chuyển EMS
    svc.dispatch_orders_to_ems(
        db,
        dispatch_date=date(2026, 12, 19),
        parcels=[{"order_ids": [o1.id]}, {"order_ids": [o2.id]}],
    )
    rec1 = db.query(EmsShippingRecord).filter(EmsShippingRecord.order_id == o1.id).one()
    rec2 = db.query(EmsShippingRecord).filter(EmsShippingRecord.order_id == o2.id).one()
    assert int(rec1.cod_amount) == 900_000

    # 1) Sửa COD sau khi đã gửi bên trang Vận chuyển EMS (900k → 750k)
    edited_row = ship_ops.edit_ems_record_cod(
        db, rec1.id, cod_amount=750_000, note="Khách chuyển khoản thêm 150k"
    )
    assert edited_row["cod_amount"] == 750_000
    assert edited_row["cod_original_amount"] == 900_000
    assert edited_row["cod_edited_at"] is not None
    assert edited_row["cod_edit_note"] == "Khách chuyển khoản thêm 150k"

    # Thống kê & nhóm «Sửa COD» bên Vận chuyển EMS có ngay 1 đơn
    ops_stats = ship_ops.get_shipping_operations_stats(db)
    assert ops_stats["cod_edited_count"] == 1
    assert ops_stats["cod_edited_total"] == 750_000
    bucket_res = ship_ops.list_operations_bucket_records(db, "cod_edited")
    assert bucket_res["pagination"]["total"] == 1
    assert bucket_res["rows"][0]["order_code"] == "DH601"

    # Bên Quản lý đơn đặt và gửi tự đồng bộ tiền mới + hiện ở mục [6] Sửa COD
    db.refresh(o1)
    assert o1.remaining_amount == Decimal("750000.00")
    assert o1.total_amount == Decimal("1050000.00")
    assert "Sửa COD" in pf.tags_from_db(o1.admin_tags)
    cod_orders, cod_total = crud_order.get_orders_admin_paginated(db, tag="Sửa COD", include_external_synced=True)
    assert cod_total == 1 and [o.order_code for o in cod_orders] == ["DH601"]
    tag_opts = {t["tag"]: t["count"] for t in pf.list_tag_options(db)}
    assert tag_opts["Sửa COD"] == 1

    # 2) Đơn hoàn bên Vận chuyển EMS (kể cả chỉ khớp qua order_code / tracking_number) tự đồng bộ sang [5] Đơn hoàn
    rec2.order_id = None
    rec2.ems_status = "Phát hoàn thành công"
    db.commit()
    ret_orders, ret_total = crud_order.get_orders_admin_paginated(
        db, purchase_stage="returned", include_external_synced=True
    )
    assert ret_total == 1 and [o.order_code for o in ret_orders] == ["DH602"]
    assert pf.purchase_stage_counts(db)["returned"] == 1


def _pack(db, order):
    from app.services import purchase_flow as pf

    pf.update_items(db, [order.items[0].id], packing=True)
    db.commit()
    db.refresh(order)
    return order.packing_seq


def _set_today(monkeypatch, day):
    monkeypatch.setattr(svc, "vn_today", lambda: day)


def test_package_number_continues_within_day_and_matches_ems_code(db, monkeypatch):
    import app.services.ems_tracking_refresh as refresh_mod

    monkeypatch.setattr(refresh_mod, "enqueue_tracking_refresh", lambda *a, **k: "job-test")
    day = date(2026, 12, 23)
    _set_today(monkeypatch, day)
    a, b, c, d, e = [_mk_order(db, f"DH30{i}") for i in range(1, 6)]
    db.commit()

    assert [_pack(db, a), _pack(db, b)] == [1, 2]
    # Danh sách gửi đảo ngược → mã EMS vẫn theo đúng số gói đã đánh
    res1 = svc.dispatch_orders_to_ems(db, parcels=[{"order_ids": [b.id]}, {"order_ids": [a.id]}])
    assert res1["reference_codes"] == ["H23122601", "H23122602"]
    for o, ref in ((a, "H23122601"), (b, "H23122602")):
        db.refresh(o)
        assert (o.tracking_number, o.packing_seq, o.packing_seq_date) == (ref, None, None)

    # Đợt 2 cùng ngày: nối tiếp 3, 4; đơn chưa gõ 8 lấy số sau cùng
    assert [_pack(db, c), _pack(db, d)] == [3, 4]
    res2 = svc.dispatch_orders_to_ems(
        db, parcels=[{"order_ids": [e.id]}, {"order_ids": [d.id]}, {"order_ids": [c.id]}]
    )
    assert res2["reference_codes"] == ["H23122603", "H23122604", "H23122605"]

    ws = openpyxl.load_workbook(BytesIO(svc.export_ems_dispatch_excel(db, batch_id=res2["batch_id"])[0])).active
    assert [(ws.cell(r, 1).value, ws.cell(r, 4).value) for r in range(2, ws.max_row + 1)] == [
        (3, "H23122603"), (4, "H23122604"), (5, "H23122605"),
    ]
    imp = openpyxl.load_workbook(BytesIO(svc.export_ems_shipping_import_excel(db, batch_id=res2["batch_id"])[0])).active
    assert [imp.cell(r, 9).value for r in range(2, imp.max_row + 1)] == ["DH303", "DH304", "DH305"]
    # COD vẫn là số, hiển thị liền không dấu phẩy
    for r in range(2, imp.max_row + 1):
        assert isinstance(imp.cell(r, 7).value, int) and imp.cell(r, 7).number_format == "0"


def test_late_batch_with_lower_number_is_exported_in_number_order(db, monkeypatch):
    import app.services.ems_tracking_refresh as refresh_mod

    monkeypatch.setattr(refresh_mod, "enqueue_tracking_refresh", lambda *a, **k: "job-test")
    day = date(2026, 12, 23)
    _set_today(monkeypatch, day)
    a, b, c = [_mk_order(db, f"DH31{i}") for i in range(1, 4)]
    db.commit()
    assert [_pack(db, o) for o in (a, b, c)] == [1, 2, 3]

    # Gói 1 để lại gửi sau; đơn ghép 2+3 giữ số nhỏ nhất
    r1 = svc.dispatch_orders_to_ems(db, parcels=[{"order_ids": [c.id, b.id]}])
    assert r1["reference_codes"] == ["H23122602"]
    r2 = svc.dispatch_orders_to_ems(db, parcels=[{"order_ids": [a.id]}])
    assert r2["reference_codes"] == ["H23122601"]
    ws = openpyxl.load_workbook(BytesIO(svc.export_ems_dispatch_excel(db, dispatch_date=day)[0])).active
    assert [ws.cell(r, 1).value for r in range(2, ws.max_row + 1)] == [1, 2]
    assert [ws.cell(r, 4).value for r in range(2, ws.max_row + 1)] == ["H23122601", "H23122602"]


def test_unsent_packages_keep_number_overnight_and_restart_only_when_empty(db, monkeypatch):
    import app.services.ems_tracking_refresh as refresh_mod

    monkeypatch.setattr(refresh_mod, "enqueue_tracking_refresh", lambda *a, **k: "job-test")
    _set_today(monkeypatch, date(2026, 12, 23))
    a, b, c, d, e, f, g = [_mk_order(db, f"DH32{i}") for i in range(1, 8)]
    db.commit()
    assert [_pack(db, o) for o in (a, b, c)] == [1, 2, 3]
    assert svc.dispatch_orders_to_ems(db, parcels=[{"order_ids": [a.id]}])["reference_codes"] == ["H23122601"]

    # Hôm sau: kiện 2, 3 còn trong kho giữ số cũ, đơn mới đếm tiếp 4 (không có hai kiện trùng số)
    _set_today(monkeypatch, date(2026, 12, 24))
    assert _pack(db, d) == 4
    db.refresh(b), db.refresh(c)
    assert [b.packing_seq, c.packing_seq] == [2, 3]

    # Mã EMS theo ngày gửi + đúng số ghi trên kiện; đơn chưa gõ 8 không lấy số của kiện còn trong kho
    res = svc.dispatch_orders_to_ems(db, parcels=[{"order_ids": [d.id]}, {"order_ids": [e.id]}, {"order_ids": [b.id]}])
    assert res["reference_codes"] == ["H24122602", "H24122604", "H24122605"]
    assert _pack(db, f) == 6

    # Kho hết kiện dở nhưng vẫn trong ngày → đếm tiếp; sang ngày mới → về 1
    svc.dispatch_orders_to_ems(db, parcels=[{"order_ids": [c.id]}, {"order_ids": [f.id]}])
    assert _pack(db, g) == 7
    svc.dispatch_orders_to_ems(db, parcels=[{"order_ids": [g.id]}])
    _set_today(monkeypatch, date(2026, 12, 25))
    h = _mk_order(db, "DH328")
    db.commit()
    assert _pack(db, h) == 1


@pytest.mark.parametrize("field,value", [
    ("status", "shipping"), ("status", "returned"), ("status", "cancelled"), ("tracking_number", "EE1VN"),
])
def test_cannot_mark_packing_when_already_sent_or_closed(db, field, value):
    from app.services import purchase_flow as pf

    o = _mk_order(db, "DH330")
    setattr(o, field, value)
    db.commit()
    with pytest.raises(pf.PurchaseFlowError):
        pf.update_items(db, [o.items[0].id], packing=True)
    db.rollback()
    with pytest.raises(pf.PurchaseFlowError):
        pf.set_order_tags(db, o.id, ["Đang đóng hàng"])
    db.rollback()
    # Tag khác vẫn gắn được
    pf.set_order_tags(db, o.id, ["Đã xác nhận"])
    assert o.packing_seq is None


def test_cannot_pack_out_of_stock_line_or_order_with_ems_code(db):
    from app.services import purchase_flow as pf

    o, p = _mk_order(db, "DH340"), _mk_order(db, "DH341")
    o.items[0].purchase_status = "out_of_stock"
    db.add(EmsShippingRecord(reference_code="X1", order_id=p.id, ems_tracking_code="EE2VN"))
    db.commit()
    for order in (o, p):
        with pytest.raises(pf.PurchaseFlowError):
            pf.update_items(db, [order.items[0].id], packing=True)
        db.rollback()
