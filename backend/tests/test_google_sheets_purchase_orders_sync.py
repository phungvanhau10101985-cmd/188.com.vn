"""Kiểm thử đồng bộ thời gian thực bảng Quản lý đơn đặt và gửi lên Google Sheet."""
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.models.category import Category
from app.models.external_order_source import ExternalOrderSource
from app.models.order import Order, OrderItem
from app.models.order_shipment import EmsShippingRecord
from app.models.product import Product
from app.services import google_sheets_purchase_orders_sync as sheet_sync


@pytest.fixture()
def db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(
        engine,
        tables=[
            Category.__table__,
            Product.__table__,
            ExternalOrderSource.__table__,
            Order.__table__,
            OrderItem.__table__,
            EmsShippingRecord.__table__,
        ],
    )
    session = sessionmaker(bind=engine)()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture(autouse=True)
def reset_sync_state():
    sheet_sync._styled_sheet_key = None
    sheet_sync._last_payload_hash = None
    sheet_sync._status_state.update(
        {
            "syncing": False,
            "last_synced_at": None,
            "last_attempt_at": None,
            "last_row_count": 0,
            "last_order_count": 0,
            "last_duration_ms": None,
            "last_error": None,
            "last_reason": None,
            "sheet_title": None,
        }
    )
    yield


class _FakeExec:
    def __init__(self, payload):
        self._payload = payload

    def execute(self):
        return self._payload


class _FakeValuesApi:
    def __init__(self, log):
        self.log = log

    def update(self, *, spreadsheetId, range, valueInputOption, body):
        self.log["updates"].append(
            {
                "spreadsheetId": spreadsheetId,
                "range": range,
                "valueInputOption": valueInputOption,
                "values": body["values"],
            }
        )
        return _FakeExec({"updatedRows": len(body["values"])})

    def clear(self, *, spreadsheetId, range, body):
        self.log["clears"].append({"spreadsheetId": spreadsheetId, "range": range})
        return _FakeExec({})


class _FakeSpreadsheetsApi:
    def __init__(self, log, *, sheet_gid=1240407427, sheet_title="Đồng bộ từ web", row_count=500, col_count=26):
        self.log = log
        self.sheet_gid = sheet_gid
        self.sheet_title = sheet_title
        self.row_count = row_count
        self.col_count = col_count

    def get(self, *, spreadsheetId, fields=None):
        return _FakeExec(
            {
                "sheets": [
                    {
                        "properties": {
                            "sheetId": self.sheet_gid,
                            "title": self.sheet_title,
                            "gridProperties": {
                                "rowCount": self.row_count,
                                "columnCount": self.col_count,
                            },
                        }
                    }
                ]
            }
        )

    def batchUpdate(self, *, spreadsheetId, body):
        self.log["batch_updates"].append(body)
        return _FakeExec({})

    def values(self):
        return _FakeValuesApi(self.log)


class _FakeSheetsService:
    def __init__(self, log, **kwargs):
        self._sp = _FakeSpreadsheetsApi(log, **kwargs)

    def spreadsheets(self):
        return self._sp


def test_build_matrix_includes_full_dates_details_and_no_double_count(db):
    src = ExternalOrderSource(
        name="gudo.vn",
        shop_name="gudo.vn",
        url="https://gudo.vn/api/orders",
        kind="nanoai",
        enabled=True,
    )
    db.add(src)
    db.flush()

    created_utc = datetime(2026, 12, 18, 2, 15, tzinfo=timezone.utc)  # 09:15 VN
    deposit_utc = datetime(2026, 12, 18, 3, 30, tzinfo=timezone.utc)  # 10:30 VN
    shipped_utc = datetime(2026, 12, 19, 7, 5, tzinfo=timezone.utc)   # 14:05 VN

    # Đơn 1: 2 sản phẩm (1 đang đóng hàng, 1 hết hàng), COD đã chỉnh tay = 900.000
    o1 = Order(
        order_code="DH2501",
        order_channel="nanoai",
        external_source_id=src.id,
        external_ref="GD-101",
        customer_name="=Nguyễn Văn A",
        customer_phone="0983244396",
        customer_address="Vật Lại, Ba Vì, Hà Nội",
        customer_note="Giao giờ hành chính",
        admin_notes="Khách chốt gấp",
        admin_tags="Sửa COD, Đang đóng hàng",
        fulfillment_source="china",
        status="processing",
        payment_status="deposit_paid",
        total_amount=Decimal("1500000"),
        deposit_paid=Decimal("450000"),
        remaining_amount=Decimal("900000"),  # đã sửa COD khác (total - deposit)
        shipping_weight_grams=800,
        created_at=created_utc,
        deposit_paid_at=deposit_utc,
    )
    db.add(o1)
    db.flush()
    db.add_all(
        [
            OrderItem(
                order_id=o1.id,
                product_name="Áo khoác nam cao cấp",
                product_sku_snapshot="Z1295",
                selected_color_name="Xanh đen",
                selected_size="XL",
                quantity=1,
                unit_price=Decimal("1000000"),
                total_price=Decimal("1000000"),
                source_url="https://detail.1688.com/offer/123456.html",
                shop_name_chinese_snapshot="广州测试服饰",
                tq_order_no="2634567890123456789",
                tq_tracking_no="YT9876543210123",
                received_at=deposit_utc,
                packing_at=shipped_utc,
                fulfillment_source="china",
            ),
            OrderItem(
                order_id=o1.id,
                product_name="Quần jean nam",
                product_sku_snapshot="K2009",
                selected_color_name="Xám",
                selected_size="32",
                quantity=1,
                unit_price=Decimal("500000"),
                total_price=Decimal("500000"),
                purchase_status="out_of_stock",
                fulfillment_source="china",
            ),
        ]
    )

    # Đơn 2: đã gửi EMS
    o2 = Order(
        order_code="DH2500",
        order_channel="zalo",
        customer_name="Trần Thị B",
        customer_phone="0912345678",
        customer_address="Cầu Giấy, Hà Nội",
        fulfillment_source="vietnam",
        status="shipping",
        payment_status="deposit_paid",
        total_amount=Decimal("600000"),
        deposit_paid=Decimal("0"),
        remaining_amount=Decimal("600000"),
        tracking_number="H19122601",
        shipped_at=shipped_utc,
        created_at=datetime(2026, 12, 17, 1, 0, tzinfo=timezone.utc),
    )
    db.add(o2)
    db.flush()
    db.add(
        OrderItem(
            order_id=o2.id,
            product_name="Ví da nam",
            product_sku_snapshot="A4374",
            quantity=1,
            unit_price=Decimal("600000"),
            total_price=Decimal("600000"),
            fulfillment_source="vietnam",
        )
    )
    db.commit()

    matrix, order_count, item_count = sheet_sync.build_purchase_orders_sheet_matrix(db)
    assert order_count == 2
    assert item_count == 3
    assert matrix[0] == sheet_sync.PURCHASE_SHEET_HEADERS
    assert len(matrix[0]) == 33

    hdr = {name: i for i, name in enumerate(sheet_sync.PURCHASE_SHEET_HEADERS)}

    # Mới nhất lên trên → DH2501 ở dòng 1 & 2, DH2500 ở dòng 3
    r1, r2, r3 = matrix[1], matrix[2], matrix[3]
    assert r1[hdr["Mã đơn"]] == "DH2501"
    assert r1[hdr["Ngày đặt"]] == "'18/12/2026"
    assert r1[hdr["Giờ đặt"]] == "'18/12/2026 09:15"
    assert r1[hdr["Ngày cọc"]] == "'18/12/2026 10:30"
    assert r1[hdr["Kênh / Shop"]] == "gudo.vn"
    assert r1[hdr["Kho"]] == "TQ"
    assert r1[hdr["Tên khách hàng"]] == "'=Nguyễn Văn A"  # chặn formula injection
    assert r1[hdr["SĐT"]] == "'0983244396"
    assert r1[hdr["Mã SP"]] == "'Z1295"
    assert r1[hdr["Shop TQ"]] == "广州测试服饰"
    assert r1[hdr["Mã đơn TQ"]] == "'2634567890123456789"
    assert r1[hdr["Mã VC TQ"]] == "'YT9876543210123"
    assert r1[hdr["Trạng thái dòng"]] == "Đang đóng hàng"
    assert r1[hdr["KL (g)"]] == 800
    assert r1[hdr["Tổng tiền đơn"]] == 1500000
    assert r1[hdr["Đã cọc"]] == 450000
    assert r1[hdr["Cần thu (COD)"]] == 900000  # ưu tiên remaining_amount đã sửa COD

    # Dòng thứ 2 cùng đơn DH2501 KHÔNG lặp tiền cấp đơn để SUM không bị gấp đôi
    assert r2[hdr["Mã đơn"]] == "DH2501"
    assert r2[hdr["Trạng thái dòng"]] == "Hết hàng"
    assert r2[hdr["Tổng tiền đơn"]] == ""
    assert r2[hdr["Đã cọc"]] == ""
    assert r2[hdr["Cần thu (COD)"]] == ""

    # Đơn 2 đã gửi EMS → có mã EMS, ngày gửi EMS, số ngày chờ để trống
    assert r3[hdr["Mã đơn"]] == "DH2500"
    assert r3[hdr["Kênh / Shop"]] == "Zalo"
    assert r3[hdr["Kho"]] == "VN"
    assert r3[hdr["Mã EMS / Gửi"]] == "'H19122601"
    assert r3[hdr["Ngày gửi EMS"]] == "'19/12/2026 14:05"
    assert r3[hdr["Số ngày chờ"]] == ""
    assert r3[hdr["Trạng thái dòng"]] == "Đã gửi"


def test_sync_writes_skips_unchanged_and_resyncs_on_mutation(db):
    o = Order(
        order_code="DH2600",
        order_channel="web",
        customer_name="Khách Test",
        customer_phone="0909123456",
        customer_address="Hà Nội",
        fulfillment_source="china",
        status="processing",
        payment_status="deposit_paid",
        total_amount=Decimal("500000"),
        deposit_paid=Decimal("150000"),
        remaining_amount=Decimal("350000"),
        created_at=datetime(2026, 12, 19, 4, 0, tzinfo=timezone.utc),
    )
    db.add(o)
    db.flush()
    it = OrderItem(
        order_id=o.id,
        product_name="Giày da",
        product_sku_snapshot="A2901",
        quantity=1,
        unit_price=Decimal("500000"),
        total_price=Decimal("500000"),
        fulfillment_source="china",
    )
    db.add(it)
    db.commit()

    log = {"updates": [], "clears": [], "batch_updates": []}
    factory = lambda: _FakeSheetsService(log, row_count=300, col_count=26)

    # Lần 1: ghi dữ liệu + format header + xoá dòng thừa
    res1 = sheet_sync.sync_purchase_orders_to_google_sheet(db, force=False, reason="test1", service_factory=factory)
    assert res1["ok"] is True
    assert res1["synced"] is True
    assert res1["skipped_unchanged"] is False
    assert res1["orders_count"] == 1
    assert res1["rows_count"] == 1
    assert len(log["updates"]) == 1
    assert log["updates"][0]["range"] == "'Đồng bộ từ web'!A1:AG2"
    assert len(log["clears"]) == 1
    assert log["clears"][0]["range"] == "'Đồng bộ từ web'!A3:AG300"
    assert len(log["batch_updates"]) == 1

    # Lần 2 không đổi dữ liệu → bỏ qua, không gọi Google API
    res2 = sheet_sync.sync_purchase_orders_to_google_sheet(db, force=False, reason="test2", service_factory=factory)
    assert res2["ok"] is True
    assert res2["synced"] is False
    assert res2["skipped_unchanged"] is True
    assert len(log["updates"]) == 1

    # Lần 3 với force=True → luôn ghi lại
    res3 = sheet_sync.sync_purchase_orders_to_google_sheet(db, force=True, reason="manual", service_factory=factory)
    assert res3["synced"] is True
    assert len(log["updates"]) == 2

    # Lần 4 sau khi sửa dữ liệu (nhập mã đơn TQ) → hash thay đổi → tự ghi mới
    it.tq_order_no = "168899999999"
    db.commit()
    res4 = sheet_sync.sync_purchase_orders_to_google_sheet(db, force=False, reason="mutation", service_factory=factory)
    assert res4["synced"] is True
    assert res4["skipped_unchanged"] is False
    assert len(log["updates"]) == 3
    assert "'168899999999" in log["updates"][-1]["values"][1]
