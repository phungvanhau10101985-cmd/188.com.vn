"""Đồng bộ đơn đã cọc từ cổng xuất NanoAI (contracts/deposited-orders-export-v1.md)."""
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.models.category import Category
from app.models.external_order_source import ExternalOrderSource
from app.models.order import Order, OrderItem, OrderStatus, PaymentStatus
from app.models.order_shipment import EmsShippingRecord, OrderShipmentEvent
from app.models.product import Product
from app.services import external_order_sync as sync

URL = "https://nanoai.vn/api/shop-orders/export/abcdefghijklmnopqrstuvwxyz0123456789"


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
            ExternalOrderSource.__table__,
        ],
    )
    s = sessionmaker(bind=engine)()
    try:
        yield s
    finally:
        s.close()


def _row(oid="u-1", status="deposit_paid", paid=300000, items=None, **extra):
    row = {
        "id": oid,
        "order_code": f"188COMVN{oid[-2:]}",
        "status": status,
        "created_at": "2026-12-16T03:10:00Z",
        "updated_at": "2026-12-16T03:15:00Z",
        "deposit_paid_at": "2026-12-16T03:15:00Z",
        "customer": {"name": "Chị Hòa", "phone": "0913284582", "address": "Số 1, Hà Nội", "note": None},
        "currency": "VND",
        "subtotal": 1180000,
        "shipping_fee": 30000,
        "discount_amount": 0,
        "total_amount": 1210000,
        "deposit_paid": paid,
        "remaining_amount": 1210000 - paid,
        "fulfillment_source": "china",
        "items": items
        or [
            {
                "id": "l-1",
                "sku": "C0156",
                "name": "Áo nam",
                "image": "https://img/x.jpg",
                "color": "Đen",
                "size": "XL",
                "quantity": 1,
                "unit_price": 1180000,
                "total_price": 1180000,
                "source_url": "https://detail.1688.com/offer/1.html",
            }
        ],
    }
    row.update(extra)
    return row


class FakePortal:
    def __init__(self, pages, server_time="2026-12-17T09:00:00Z", shop_name="Shop Test"):
        self.pages = pages
        self.server_time = server_time
        self.shop_name = shop_name
        self.calls = []

    def __call__(self, url):
        q = parse_qs(urlsplit(url).query)
        self.calls.append(q)
        page = int(q["page"][0])
        return {
            "success": True,
            "contract": "deposited-orders-export",
            "version": 1,
            "server_time": self.server_time,
            "shop": {"id": "p1", "name": self.shop_name},
            "pagination": {"page": page, "limit": 100, "total_records": 0, "total_pages": len(self.pages)},
            "data": self.pages[page - 1],
        }


def _source(db):
    src = ExternalOrderSource(name="Shop Test", kind="nanoai", url=URL, enabled=True)
    db.add(src)
    db.commit()
    return src


def test_creates_order_once_and_moves_cursor(db):
    src = _source(db)
    portal = FakePortal([[_row("u-1")], [_row("u-2", paid=1210000)]])
    stats = sync.sync_source(db, src, fetch=portal)
    assert stats["created"] == 2 and stats["pages"] == 2 and not stats["errors"]
    assert src.cursor == "2026-12-17T09:00:00Z" and src.last_ok is True
    assert "updated_since" not in portal.calls[0]

    o = db.query(Order).filter(Order.external_ref == "u-1").one()
    assert o.order_channel == "nanoai" and o.external_source_id == src.id
    assert o.created_at is not None and o.created_at.strftime("%Y-%m-%dT%H:%M:%S") == "2026-12-16T03:10:00"
    assert o.total_amount == Decimal("1210000.00") and o.deposit_paid == Decimal("300000")
    assert o.remaining_amount == Decimal("910000.00")
    assert o.payment_status == PaymentStatus.DEPOSIT_PAID
    assert "188COMVN-1" in o.admin_notes or "Mã bên shop" in o.admin_notes
    it = o.items[0]
    assert it.source_url.startswith("https://detail.1688.com") and it.product_image == "https://img/x.jpg"
    assert it.selected_color == "Đen" and it.selected_size == "XL"

    paid_full = db.query(Order).filter(Order.external_ref == "u-2").one()
    assert paid_full.payment_status == PaymentStatus.PAID

    # Lần 2: gửi mốc cũ, không tạo trùng.
    portal2 = FakePortal([[_row("u-1")]], server_time="2026-12-17T09:10:00Z")
    stats2 = sync.sync_source(db, src, fetch=portal2)
    assert portal2.calls[0]["updated_since"] == ["2026-12-17T09:00:00Z"]
    assert stats2["unchanged"] == 1 and stats2["created"] == 0
    assert db.query(Order).count() == 2


def test_update_paid_and_items_until_purchase_started(db):
    src = _source(db)
    sync.sync_source(db, src, fetch=FakePortal([[_row("u-1")]]))
    o = db.query(Order).filter(Order.external_ref == "u-1").one()

    two = [
        {"name": "Áo nam", "color": "Đen", "size": "XL", "quantity": 2, "unit_price": 590000},
        {"name": "Quần", "quantity": 1, "unit_price": 200000, "source_url": "https://item.taobao.com/x"},
    ]
    stats = sync.sync_source(db, src, fetch=FakePortal([[_row("u-1", paid=500000, items=two)]]))
    assert stats["updated"] == 1
    db.refresh(o)
    assert len(o.items) == 2 and o.subtotal == Decimal("1380000.00")
    assert o.total_amount == Decimal("1410000.00") and o.remaining_amount == Decimal("910000.00")

    # 188 đã nhập mã đơn TQ → không thay dòng hàng nữa.
    o.items[0].tq_order_no = "TQ1"
    db.commit()
    sync.sync_source(db, src, fetch=FakePortal([[_row("u-1", paid=500000)]]))
    db.refresh(o)
    assert len(o.items) == 2


def test_cancel_flow_and_skip(db):
    src = _source(db)
    # Đơn huỷ chưa từng về 188 → bỏ qua.
    stats = sync.sync_source(db, src, fetch=FakePortal([[_row("u-9", status="cancelled")]]))
    assert stats["skipped"] == 1 and db.query(Order).count() == 0

    sync.sync_source(db, src, fetch=FakePortal([[_row("u-1")]]))
    stats = sync.sync_source(db, src, fetch=FakePortal([[_row("u-1", status="cancelled")]]))
    assert stats["cancelled"] == 1
    o = db.query(Order).filter(Order.external_ref == "u-1").one()
    assert o.status == OrderStatus.CANCELLED

    # Đã gửi EMS rồi mà shop báo huỷ → báo lỗi, không huỷ.
    sync.sync_source(db, src, fetch=FakePortal([[_row("u-2")]]))
    o2 = db.query(Order).filter(Order.external_ref == "u-2").one()
    o2.tracking_number = "EB123VN"
    db.commit()
    stats = sync.sync_source(db, src, fetch=FakePortal([[_row("u-2", status="cancelled")]]))
    assert stats["errors"] and o2.status != OrderStatus.CANCELLED


def test_bad_row_reported_and_portal_error_keeps_cursor(db):
    src = _source(db)
    bad = _row("u-3")
    bad["customer"]["phone"] = "12"
    stats = sync.sync_source(db, src, fetch=FakePortal([[bad, _row("u-4")]]))
    assert stats["created"] == 1 and len(stats["errors"]) == 1
    cursor = src.cursor

    def broken(url):
        raise sync.OrderSourceError("Link không đúng hoặc shop đã tạo link mới (404)")

    with pytest.raises(sync.OrderSourceError):
        sync.sync_source(db, src, fetch=broken)
    assert src.cursor == cursor and src.last_ok is False and "404" in src.last_error


def test_url_rules(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.delenv("EXTERNAL_ORDER_SYNC_ALLOW_LOCAL", raising=False)
    assert sync.validate_source_url(" " + URL + " ") == URL
    with pytest.raises(sync.OrderSourceError):
        sync.validate_source_url("ftp://x.vn/a")
    with pytest.raises(sync.OrderSourceError):
        sync.validate_source_url("http://nanoai.vn/x")
    assert sync.validate_source_url("http://localhost:3000/api/shop-orders/export/t")
    masked = sync.mask_url(URL)
    assert "abcdefghij" not in masked and masked.endswith("abcd…6789")
    u = sync.build_page_url(URL + "?x=1&page=9", updated_since="2026-01-01T00:00:00Z", page=2)
    q = parse_qs(urlsplit(u).query)
    assert q["x"] == ["1"] and q["page"] == ["2"] and q["limit"] == ["100"]


def test_url_rules_production(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.delenv("EXTERNAL_ORDER_SYNC_ALLOW_LOCAL", raising=False)
    with pytest.raises(sync.OrderSourceError):
        sync.validate_source_url("http://localhost:3000/api/shop-orders/export/t")
    with pytest.raises(sync.OrderSourceError):
        sync.validate_source_url("https://127.0.0.1/x")


def test_no_deposit_order_lands_in_awaiting_ship(db):
    from app.crud.order import awaiting_ship_clause, deposited_without_ems_clause

    src = _source(db)
    stats = sync.sync_source(db, src, fetch=FakePortal([[_row("u-7", status="confirmed", paid=0)]]))
    assert stats["created"] == 1
    o = db.query(Order).filter(Order.external_ref == "u-7").one()
    assert o.requires_deposit is False and o.deposit_paid == Decimal("0")
    assert o.payment_status == PaymentStatus.PENDING
    assert o.remaining_amount == o.total_amount
    assert db.query(Order).filter(awaiting_ship_clause()).count() == 1
    # Bộ lọc cũ «đã cọc chưa gửi» (trang Đơn hàng, thống kê) giữ nguyên nghĩa.
    assert db.query(Order).filter(deposited_without_ems_clause()).count() == 0


def test_awaiting_ship_excludes_unpaid_deposit_orders(db):
    from app.crud.order import awaiting_ship_clause

    need = Order(order_code="DH900", customer_name="A", customer_phone="0911111111", customer_address="HN",
                 total_amount=Decimal("100"), requires_deposit=True, status=OrderStatus.WAITING_DEPOSIT,
                 payment_status=PaymentStatus.PENDING, fulfillment_source="china")
    confirmed_unpaid = Order(order_code="DH901", customer_name="B", customer_phone="0911111112", customer_address="HN",
                 total_amount=Decimal("100"), requires_deposit=True, status=OrderStatus.CONFIRMED,
                 payment_status=PaymentStatus.PENDING, fulfillment_source="china")
    cod = Order(order_code="DH902", customer_name="C", customer_phone="0911111113", customer_address="HN",
                total_amount=Decimal("100"), requires_deposit=False, status=OrderStatus.CONFIRMED,
                payment_status=PaymentStatus.PENDING, fulfillment_source="vietnam")
    db.add_all([need, confirmed_unpaid, cod])
    db.commit()
    codes = sorted(o.order_code for o in db.query(Order).filter(awaiting_ship_clause()))
    assert codes == ["DH902"]


def test_resync_repairs_legacy_created_at_stamped_after_deposit(db):
    from datetime import datetime, timezone

    src = _source(db)
    sync.sync_source(db, src, fetch=FakePortal([[_row("u-1")]]))
    o = db.query(Order).filter(Order.external_ref == "u-1").one()
    # Giả lập lỗi đồng bộ cũ: created_at bị gắn theo ngày sync (sau cả deposit_paid_at).
    o.created_at = datetime(2026, 12, 19, 0, 34, 31, tzinfo=timezone.utc)
    db.commit()

    stats = sync.sync_source(db, src, full=True, fetch=FakePortal([[_row("u-1")]]))
    assert stats["updated"] == 1
    db.refresh(o)
    assert o.created_at.strftime("%Y-%m-%dT%H:%M:%S") == "2026-12-16T03:10:00"


def test_resync_backfills_missing_shop_name_chinese_without_touching_tq_order(db, monkeypatch):
    from app.services import external_order as ext_svc

    monkeypatch.setattr(ext_svc, "lookup_gudo_product_for_sku", lambda sku: None)
    src = _source(db)
    initial_item = {
        "id": "l-1",
        "sku": "Cz6776",
        "name": "Giày cao cổ nam da bò",
        "image": "",
        "color": "Màu trắng",
        "size": "40",
        "quantity": 1,
        "unit_price": 1280000,
        "total_price": 1280000,
        "source_url": "https://detail.1688.com/offer/1.html",
        "shop_name_chinese": "",
    }
    sync.sync_source(db, src, fetch=FakePortal([[_row("u-g1", items=[initial_item])]]))
    o = db.query(Order).filter(Order.external_ref == "u-g1").one()
    assert o.items[0].shop_name_chinese_snapshot is None
    assert o.items[0].product_image is None

    # Đã bắt đầu đặt hàng TQ (có mã đơn TQ) — resync vẫn phải bổ sung Shop TQ & ảnh còn trống mà không xoá mã đơn TQ.
    o.items[0].tq_order_no = "TQ-888"
    db.commit()

    enriched_item = {
        **initial_item,
        "image": "https://gudo-vn-3f93.b-cdn.net/localized-images/Cz6776.jpg?width=640&quality=68",
        "shop_name_chinese": "广州喵吗时装有限公司",
    }
    stats = sync.sync_source(db, src, full=True, fetch=FakePortal([[_row("u-g1", items=[enriched_item])]]))
    assert stats["updated"] == 1
    db.refresh(o)
    it = o.items[0]
    assert it.shop_name_chinese_snapshot == "广州喵吗时装有限公司"
    assert it.shop_name_chinese == "广州喵吗时装有限公司"
    assert it.product_image == "https://gudo-vn-3f93.b-cdn.net/localized-images/Cz6776.jpg?width=640&quality=68"
    assert it.tq_order_no == "TQ-888"


def test_external_source_name_enriched_for_admin_and_excel_export(db):
    from io import BytesIO
    import openpyxl

    from app.schemas.order import AdminOrderResponse
    from app.services.order_sla import enrich_admin_orders_sla
    from app.services.purchase_flow import export_purchase_orders_excel

    src = ExternalOrderSource(
        name="Gudo.vn",
        shop_name="gudo.vn",
        kind="nanoai",
        url=URL,
        enabled=True,
    )
    db.add(src)
    db.commit()

    sync.sync_source(db, src, fetch=FakePortal([[_row("u-g2")]], shop_name="gudo.vn"))
    o = db.query(Order).filter(Order.external_ref == "u-g2").one()
    enrich_admin_orders_sla(db, [o])

    assert getattr(o, "external_source_name", None) == "gudo.vn"
    dto = AdminOrderResponse.model_validate(o)
    assert dto.external_source_id == src.id
    assert dto.external_source_name == "gudo.vn"

    xlsx_bytes = export_purchase_orders_excel([o])
    wb = openpyxl.load_workbook(BytesIO(xlsx_bytes))
    ws = wb.active
    # Cột 3 là «Kênh»
    assert ws.cell(row=2, column=3).value == "gudo.vn"
