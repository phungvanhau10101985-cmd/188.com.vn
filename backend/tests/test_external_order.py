"""Đơn ngoài (Zalo / Facebook) do admin nhập tay."""
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.models.order import Order, OrderItem
from app.models.order_shipment import EmsShippingRecord, OrderShipmentEvent
from app.models.category import Category
from app.models.product import Product
from app.schemas.order import AdminOrderResponse
from app.services import external_order as svc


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
    session = sessionmaker(bind=engine)()
    try:
        yield session
    finally:
        session.close()


def _base_kwargs(**over):
    kw = dict(
        channel="zalo",
        customer_name="Chị Hòa",
        customer_phone="0913 284 582",
        customer_address="Số 1 Hà Nội",
        customer_note=None,
        fulfillment_source="china",
        shipping_fee=0,
        paid_amount=100000,
        items=[
            {
                "sku": "",
                "product_name": "Váy nữ",
                "source_url": "https://detail.1688.com/offer/123.html",
                "color": "ĐEN",
                "size": "M",
                "quantity": 2,
                "unit_price": 450000,
            }
        ],
        admin_note="FB GUDO",
        admin_id=None,
        admin_name="hau",
    )
    kw.update(over)
    return kw


def test_sku_base_and_platform():
    assert svc.sku_base("C0156/XL/2") == "C0156"
    assert svc.sku_base("t1045675551284/L/2") == "T1045675551284"
    assert svc.detect_source_platform("https://detail.1688.com/offer/1") == "1688"
    assert svc.detect_source_platform("https://item.taobao.com/item.htm?id=1") == "taobao"
    assert svc.detect_source_platform("https://detail.tmall.com/item.htm?id=1") == "tmall"


def test_external_order_free_item_with_deposit(db):
    order = svc.create_external_order(db, **_base_kwargs())
    db.commit()
    db.refresh(order)

    assert order.order_code.startswith("DH")
    assert order.order_channel == "zalo"
    assert order.customer_phone == "0913284582"
    assert order.total_amount == Decimal("900000.00")
    assert order.deposit_paid == Decimal("100000.00")
    assert order.remaining_amount == Decimal("800000.00")
    assert getattr(order.status, "value", order.status) == "processing"  # timeline TQ đã bắt đầu
    assert getattr(order.payment_status, "value", order.payment_status) == "deposit_paid"
    assert "[Đơn ngoài Zalo]" in order.admin_notes and "FB GUDO" in order.admin_notes

    item = order.items[0]
    assert item.product_id is None
    assert item.source_platform == "1688"
    assert item.product_url == "https://detail.1688.com/offer/123.html"
    assert item.selected_size == "M" and item.quantity == 2

    # Timeline TQ được tạo như đơn web đã cọc
    assert db.query(OrderShipmentEvent).filter_by(order_id=order.id).count() > 0

    out = AdminOrderResponse.model_validate(order)
    assert out.order_channel == "zalo"
    assert out.items[0].product_id is None


def test_external_order_links_web_product_by_sku(db):
    p = Product(
        product_id="188-C0156",
        code="C0156",
        name="Áo nam",
        price=610000,
        main_image="https://img/x.jpg",
        link_default="https://detail.1688.com/offer/999.html",
    )
    db.add(p)
    db.flush()
    order = svc.create_external_order(
        db,
        **_base_kwargs(
            channel="facebook",
            paid_amount=0,
            shipping_fee=30000,
            items=[{"sku": "c0156/XL/1", "quantity": 1, "unit_price": 0}],
        ),
    )
    db.commit()
    item = order.items[0]
    assert item.product_id == p.id
    assert item.product_name == "Áo nam"
    assert item.unit_price == Decimal("610000.00")
    assert item.product_sku_snapshot == "C0156/XL/1"
    assert item.selected_size == "XL"
    assert item.source_url == "https://detail.1688.com/offer/999.html"
    assert order.total_amount == Decimal("640000.00")
    assert getattr(order.status, "value", order.status) == "processing"
    assert getattr(order.payment_status, "value", order.payment_status) == "pending"


def test_external_order_fully_paid(db):
    order = svc.create_external_order(db, **_base_kwargs(paid_amount=900000))
    assert getattr(order.payment_status, "value", order.payment_status) == "paid"
    assert order.remaining_amount == Decimal("0.00")


@pytest.mark.parametrize(
    "over,msg",
    [
        ({"channel": "web"}, "Kênh"),
        ({"customer_phone": "123"}, "điện thoại"),
        ({"items": []}, "ít nhất"),
        ({"paid_amount": 2_000_000}, "lớn hơn tổng"),
        ({"items": [{"sku": "", "product_name": "", "quantity": 1, "unit_price": 1}]}, "thiếu tên"),
    ],
)
def test_external_order_validation(db, over, msg):
    with pytest.raises(svc.ExternalOrderError, match=msg):
        svc.create_external_order(db, **_base_kwargs(**over))


def test_external_order_http_endpoints(monkeypatch):
    """Gọi qua HTTP: route, schema request/response, tra SKU."""
    from types import SimpleNamespace

    import anyio
    import httpx
    from fastapi import FastAPI
    from sqlalchemy.pool import StaticPool

    import app.core.security as security
    from app.api.endpoints.orders import router
    from app.db.session import get_db

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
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
    db = sessionmaker(bind=engine)()
    db.add(Product(product_id="188-V9401", code="V9401", name="Túi xách", price=2760000))
    db.commit()

    api = FastAPI()
    api.include_router(router, prefix="/orders")
    api.dependency_overrides[get_db] = lambda: db
    api.dependency_overrides[security.get_current_admin] = lambda: SimpleNamespace(
        id=None, username="tester", full_name="Tester"
    )
    monkeypatch.setattr(security, "admin_allowed_operation", lambda *a, **k: True)
    calls = []

    class _Client:
        def get(self, url, params=None):
            return self._run("GET", url, params=params)

        def post(self, url, json=None):
            return self._run("POST", url, json=json)

        def _run(self, method, url, **kw):
            async def go():
                transport = httpx.ASGITransport(app=api)
                async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
                    return await c.request(method, url, **kw)

            resp = anyio.run(go)
            calls.append(resp.status_code)
            return resp

    client = _Client()

    r = client.get("/orders/admin/external/product-lookup", params={"sku": "v9401/1"})
    assert r.status_code == 200 and r.json()["name"] == "Túi xách"
    r = client.get("/orders/admin/external/product-lookup", params={"sku": "Z0000/1"})
    assert r.status_code == 200 and r.json() is None

    body = {
        "channel": "facebook",
        "customer_name": "Khách FB",
        "customer_phone": "0913284582",
        "customer_address": "HN",
        "fulfillment_source": "china",
        "shipping_fee": 30000,
        "paid_amount": 500000,
        "items": [
            {"sku": "V9401/1", "quantity": 1, "unit_price": 0, "color": "ĐEN"},
            {"product_name": "Váy 1688", "source_url": "https://detail.1688.com/offer/1.html",
             "quantity": 2, "unit_price": 300000},
        ],
    }
    r = client.post("/orders/admin/external", json=body)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["order_channel"] == "facebook"
    assert float(out["total_amount"]) == 2760000 + 600000 + 30000
    assert float(out["remaining_amount"]) == 2760000 + 600000 + 30000 - 500000
    assert [it["product_id"] is None for it in out["items"]] == [False, True]
    assert out["items"][1]["product_url"] == "https://detail.1688.com/offer/1.html"

    r = client.post("/orders/admin/external", json={**body, "channel": "web"})
    assert r.status_code == 422
    r = client.post("/orders/admin/external", json={**body, "paid_amount": 99_000_000})
    assert r.status_code == 400 and "lớn hơn tổng" in r.json()["detail"]


def test_infer_platform_url_and_shop_lookup(db):
    assert svc.infer_source_url_from_sku("A690798493077/M/17") == "https://detail.1688.com/offer/690798493077.html"
    assert svc.infer_source_url_from_sku("T690798493077/M/17") == "https://item.taobao.com/item.htm?id=690798493077"
    assert svc.infer_source_url_from_sku("B9886/L/2") is None
    assert svc.infer_source_url_from_sku("A9465/40/1") is None

    p = Product(
        product_id="188-B9886",
        code="B9886",
        name="Áo khoác B9886",
        price=520000,
        link_default="https://detail.1688.com/offer/888888888.html",
        shop_name_chinese="深圳市龙岗区服饰厂",
    )
    db.add(p)
    db.commit()

    payload = svc.product_lookup_payload(svc.lookup_product_for_sku(db, "B9886/L/2"))
    assert payload["source_url"] == "https://detail.1688.com/offer/888888888.html"
    assert payload["shop_name_chinese"] == "深圳市龙岗区服饰厂"

    order = svc.create_external_order(
        db,
        **_base_kwargs(
            items=[
                {"sku": "A690798493077/M/17", "product_name": "Áo 1688", "quantity": 1, "unit_price": 300000},
                {"sku": "T690798493077/L/5", "product_name": "Váy Taobao", "quantity": 1, "unit_price": 400000},
                {"sku": "B9886/L/2", "quantity": 1, "unit_price": 0},
            ]
        ),
    )
    db.commit()
    i1, i2, i3 = order.items
    assert i1.product_url == "https://detail.1688.com/offer/690798493077.html"
    assert i1.source_platform == "1688"
    assert i1.selected_size == "M"
    assert i1.product_sku_snapshot == "A690798493077/M/17"

    assert i2.product_url == "https://item.taobao.com/item.htm?id=690798493077"
    assert i2.source_platform == "taobao"
    assert i2.selected_size == "L"
    assert i2.product_sku_snapshot == "T690798493077/L/5"

    assert i3.product_id == p.id
    assert i3.shop_name_chinese == "深圳市龙岗区服饰厂"
    assert i3.selected_size == "L"
    assert i3.product_sku_snapshot == "B9886/L/2"


def test_gudo_sku_lookup_exact_match_and_order_creation(db, monkeypatch):
    assert svc.is_gudo_sku_candidate("Cl3009") is True
    assert svc.is_gudo_sku_candidate("cl3009/38/1") is True
    assert svc.is_gudo_sku_candidate("Ci0870") is True
    assert svc.is_gudo_sku_candidate("C9234") is False
    assert svc.is_gudo_sku_candidate("B9886/L/2") is False
    assert svc.is_gudo_sku_candidate("A690798493077/M/17") is False
    assert svc.is_gudo_sku_candidate("T690798493077/L") is False

    svc.clear_gudo_lookup_cache()
    calls = []

    def fake_fetch(base_url, sku):
        calls.append((base_url, sku))
        if sku == "CL3009":
            return [
                # Fuzzy mismatch must be ignored
                {"sku": "Ck9999", "name": "Sai mã", "priceAmount": 100000},
                {
                    "sku": "Cl3009",
                    "name": "Giày sneaker nữ đế dày Cl3009",
                    "priceAmount": 1030000,
                    "siteSale": {"displayPrice": 1030000},
                    "imageUrl": "https://img.alicdn.com/cl3009.jpg",
                    "productUrl": "https://detail.1688.com/offer/999061313074.html",
                    "sourceShopNameChinese": None,
                },
            ]
        return [{"sku": "Cp7648", "name": "Khác mã", "priceAmount": 500000}]

    monkeypatch.setattr(svc, "_http_fetch_gudo_products", fake_fetch)

    found = svc.lookup_external_product(db, "Cl3009/38")
    assert found is not None
    assert found["product_id"] is None
    assert found["source_site"] == "gudo"
    assert found["code"] == "Cl3009"
    assert found["name"] == "Giày sneaker nữ đế dày Cl3009"
    assert found["price"] == 1030000.0
    assert found["image"] == "https://img.alicdn.com/cl3009.jpg"
    assert found["source_url"] == "https://detail.1688.com/offer/999061313074.html"

    # Non-matching Gudo SKU must return None (must not accept fuzzy Cp7648)
    assert svc.lookup_external_product(db, "Zz9999/") is None

    # 188-format SKU (1 letter + digits) must NOT hit Gudo HTTP lookup
    before = len(calls)
    assert svc.lookup_external_product(db, "C9234/") is None
    assert len(calls) == before

    # Creating external order with Gudo SKU fills name/price/url/image from Gudo fallback
    order = svc.create_external_order(
        db,
        **_base_kwargs(
            paid_amount=200000,
            items=[{"sku": "Cl3009/38", "quantity": 1, "unit_price": 0}],
        ),
    )
    db.commit()
    item = order.items[0]
    assert item.product_id is None
    assert item.product_name == "Giày sneaker nữ đế dày Cl3009"
    assert item.unit_price == Decimal("1030000.00")
    assert item.product_image == "https://img.alicdn.com/cl3009.jpg"
    assert item.source_url == "https://detail.1688.com/offer/999061313074.html"
    assert item.source_platform == "1688"
    assert item.selected_size == "38"
    assert item.product_sku_snapshot == "CL3009/38"
    assert order.total_amount == Decimal("1030000.00")
    assert order.remaining_amount == Decimal("830000.00")


def test_external_order_manual_shop_name_chinese_saved_and_displayed(db):
    from app.schemas.order import AdminOrderResponse

    order = svc.create_external_order(
        db,
        **_base_kwargs(
            paid_amount=100000,
            items=[
                {
                    "sku": "a634330770204/",
                    "product_name": "Áo khoác nam 1688",
                    "shop_name_chinese": "广州喵吗时装有限公司",
                    "quantity": 1,
                    "unit_price": 450000,
                }
            ],
        ),
    )
    db.commit()
    db.refresh(order)
    it = order.items[0]
    assert it.shop_name_chinese_snapshot == "广州喵吗时装有限公司"
    assert it.shop_name_chinese == "广州喵吗时装有限公司"
    dto = AdminOrderResponse.model_validate(order)
    assert dto.items[0].shop_name_chinese == "广州喵吗时装有限公司"
