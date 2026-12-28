"""Tìm đơn theo mô tả sản phẩm (tên, màu, size khách đặt) + lọc theo SP từ vector."""
from decimal import Decimal

import numpy as np
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.crud import order as crud_order
from app.db.base import Base
from app.models.category import Category
from app.models.order import Order, OrderItem
from app.models.order_image_vector import OrderImageVector
from app.models.order_shipment import EmsShippingRecord
from app.models.product import Product
from app.services import order_image_search as img
from app.services import order_item_search as ois


@pytest.fixture()
def db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(
        engine,
        tables=[m.__table__ for m in (Category, Product, Order, OrderItem, EmsShippingRecord, OrderImageVector)],
    )
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


def _order(db, code, *items):
    o = Order(
        order_code=code, customer_name="Khách", customer_phone="0900000000", customer_address="HN",
        fulfillment_source="china", status="processing", payment_status="deposit_paid",
    )
    for it in items:
        o.items.append(OrderItem(unit_price=Decimal(1), total_price=Decimal(1), **it))
    db.add(o)
    db.commit()
    return o


def _item(name, color=None, size=None, **kw):
    return dict(product_name=name, selected_color=color, selected_size=size, **kw)


def _find(db, q=None, **kw):
    info = {}
    items, total = crud_order.get_orders_admin_paginated(db, q=q, search_info=info, **kw)
    assert total == len(items)
    return [o.order_code for o in items], info


@pytest.fixture()
def shop(db):
    _order(db, "A1", _item("Áo Khoác Nữ Tay Dài Lót Lông Màu Đen, Trắng", "Màu đen [SH-609]", "XL【50-55kg】"))
    _order(db, "A2", _item("Áo Khoác Nữ Tay Dài Lót Lông Màu Đen, Trắng", "Màu trắng", "XL"))
    _order(db, "A3", _item("Áo khoác nữ dáng ngắn", "Đen", "XXL (60kg)"))
    _order(db, "A4", _item("Đồ bộ nam mặc nhà", "Xanh", "L"))
    _order(db, "A5", _item("Áo dạ nam", "Đỏ rượu", "M"), _item("Quần jean nam", "Đen", "31"))
    return db


def test_full_description_matches_ordered_color_and_size(shop):
    codes, info = _find(shop, "áo khoác nữ , size xl , màu đen, dài tay")
    assert codes == ["A1"]
    assert info["mode"] == "exact"
    assert len(info["matched_item_ids"]) == 1


@pytest.mark.parametrize("q,expected", [
    ("ao khoac nu mau den", {"A1", "A3"}),
    ("áo khoác 2xl", {"A3"}),
    ("áo khoác xxl", {"A3"}),
    ("ao l", set()),
    ("màu đỏ", {"A5"}),       # không lẫn «đồ bộ»
    ("áo da", set()),         # có dấu thì «da» không khớp «dạ»
    ("quần jeans size 31", {"A5"}),
    ("áo khoác nữ tr", {"A1", "A2"}),  # gõ dở: «trắng» có trong tên A1
    ("áo khoác nữ trắng", {"A2"}),
    ("áo nam đen", set()),    # đen là của quần, không phải áo
])
def test_queries(shop, q, expected):
    codes, info = _find(shop, q)
    if info["mode"] == "exact":
        assert set(codes) == expected
    else:
        assert not expected


def test_partial_when_nothing_matches_everything(shop):
    codes, info = _find(shop, "áo khoác nữ màu đen size xl cổ lông cừu")
    assert info["mode"] == "partial"
    assert codes[0] == "A1"
    assert "A4" not in codes


def test_unknown_code_is_not_guessed(shop):
    assert _find(shop, "SF999999")[0] == []
    assert _find(shop, "758 9988 123")[0] == []


def test_color_from_name_when_customer_has_no_real_color(db):
    _order(db, "B1", _item("Giày tây nam màu nâu", "Như ảnh", "42"))
    assert _find(db, "giày tây màu nâu size 42")[0] == ["B1"]


def test_product_attributes_and_refresh_on_edit(db):
    p = Product(
        product_id="P1", name="Áo sơ mi nữ", material="Cotton", colors=["Tím", "Đen"],
        product_info={"specifications": {"form": "Tay áo dài"}, "variants": {"colors": "Tím, Đen"}},
    )
    db.add(p)
    db.commit()
    o = _order(db, "C1", _item("Áo sơ mi nữ", "Tím", "S", product_id=p.id))
    assert _find(db, "áo sơ mi cotton dài tay tím")[0] == ["C1"]
    assert _find(db, "sơ mi đen")[1]["mode"] == "partial"
    o.items[0].selected_color = "Đen"
    db.commit()
    codes, info = _find(db, "sơ mi đen")
    assert codes == ["C1"] and info["mode"] == "exact"


def _vec(*xs):
    v = np.zeros(img.DIM, dtype=np.float32)
    v[: len(xs)] = xs
    return v / np.linalg.norm(v)


def test_images_are_embedded_once_then_ranked(db, monkeypatch):
    vectors = {"https://x/a.jpg": _vec(1, 0), "https://x/b.jpg": _vec(0.9, 0.3)}

    def fake(url):
        return (vectors[url], None) if url in vectors else (None, "hỏng")

    monkeypatch.setattr(img, "_vector_for_url", fake)
    _order(db, "D0", _item("Áo", "Đen", "L", product_image="https://x/b.jpg"))
    _order(db, "D1", _item("Áo", "Trắng", "L", product_image="https://x/a.jpg"))
    _order(db, "D2", _item("Áo", "Đen", "L", product_image="https://x/a.jpg"))
    _order(db, "D3", _item("Áo", "Đen", "L", product_image="https://x/hong.jpg"))
    factory = sessionmaker(bind=db.get_bind())
    assert img.embed_pending_images(factory) == 3
    assert img.embed_pending_images(factory) == 0  # ảnh hỏng chờ 1 giờ mới thử lại

    ids = img.rank_order_items(db, _vec(1, 0), margin=0.2)
    assert _find(db, match_item_ids=ids)[0] == ["D2", "D1", "D0"]
    assert _find(db, match_item_ids=img.rank_order_items(db, _vec(0, 1), margin=0.2))[0][0] == "D0"
    assert _find(db, "trắng", match_item_ids=ids)[0] == ["D1"]
    assert img.vector_progress(db) == (3, 3)


def test_gemini_outage_does_not_mark_images_as_broken(db, monkeypatch):
    def down(url):
        raise img.EmbeddingError("HTTP 429")

    monkeypatch.setattr(img, "_vector_for_url", down)
    _order(db, "E0", _item("Áo", product_image="https://x/a.jpg"))
    factory = sessionmaker(bind=db.get_bind())
    with pytest.raises(img.EmbeddingError):
        img.embed_pending_images(factory)
    monkeypatch.setattr(img, "_vector_for_url", lambda url: (_vec(1), None))
    assert img.embed_pending_images(factory) == 1


def test_embed_image_rejects_non_image():
    with pytest.raises(ValueError):
        img.embed_image(b"khong phai anh")


def test_backfill_old_rows(shop):
    shop.execute(text("update order_items set search_text = null"))
    shop.commit()
    with shop.get_bind().connect() as conn:
        assert ois.backfill_search_text(conn, batch_size=2) == 6
        assert ois.backfill_search_text(conn) == 0
    shop.expire_all()
    assert _find(shop, "áo khoác nữ size xl màu đen")[0] == ["A1"]


def test_type_color_size(db):
    _order(db, "T1", _item("Túi clutch nam dập nổi", "Màu đen", None))
    _order(db, "T2", _item("Quần cargo túi hộp", "Đen", "L"))
    _order(db, "T3", _item("Giày sneaker nam", "Trắng", "39"))
    _order(db, "T4", _item("Dép quai ngang", "Trắng", "39"))
    _order(db, "T5", _item("Đầm ren nữ", "Hồng", "M"))
    _order(db, "T6", _item("Bộ áo quần thể thao", "Đen", "L"))

    def codes(q):
        found, info = _find(db, q)
        assert info["mode"] == "exact", q
        return set(found)

    assert codes("túi xách đen") == {"T1"}
    assert codes("tui xach den") == {"T1"}
    assert codes("quần túi hộp đen l") == {"T2"}
    assert codes("giày dép trắng 39") == {"T3", "T4"}
    assert codes("giay trang size 39") == {"T3"}
    assert codes("váy hồng m") == codes("đầm hồng m") == {"T5"}
    assert codes("quần đen l") == {"T2", "T6"}


def test_one_broken_download_keeps_the_other_vectors(db, monkeypatch):
    import requests

    def fetch(url, **_kw):
        if "hong" in url:
            raise requests.exceptions.ChunkedEncodingError("đứt giữa chừng")
        return b"x", "image/jpeg"

    monkeypatch.setattr(img, "fetch_public_image_bytes", fetch)
    monkeypatch.setattr(img, "embed_image", lambda _raw: _vec(1))
    _order(db, "F0", _item("Áo", product_image="https://x/ok.jpg"), _item("Áo", product_image="https://x/hong.jpg"))
    factory = sessionmaker(bind=db.get_bind())
    assert img.embed_pending_images(factory) == 2
    assert img.embed_pending_images(factory) == 0  # không trả tiền lại cho ảnh đã xong
