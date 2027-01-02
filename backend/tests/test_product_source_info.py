"""Lưu đủ thông số lúc cào, đủ chữ ảnh lúc bản địa hóa, và gửi NanoAI qua cổng đồng bộ."""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.endpoints.products import _read_products_incremental_sync
from app.db.base import Base
from app.models.product import Product
from app.models.product_source_info import ProductSourceInfo
from app.services import product_source_info as psi

OFFER = "692229348549"
LINK = f"https://detail.1688.com/offer/{OFFER}.html"


@pytest.fixture()
def sessions(monkeypatch):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(psi, "SessionLocal", factory)
    return factory


def stored(sessions, key=f"A{OFFER}"):
    db = sessions()
    try:
        return db.query(ProductSourceInfo).filter(ProductSourceInfo.source_key == key).first()
    finally:
        db.close()


def scraped(attributes=None, **detail):
    raw = {
        "source": "vipomall_api",
        "page_url": f"https://vipomall.vn/san-pham/{OFFER}?platform_type=10",
        psi.RAW_DETAIL_KEY: {
            "product_name": "Quần thể thao Xưởng May Zhongshan lót nỉ",
            "original_product_name": "2026冬季运动裤",
            "shop_name": "Xưởng May Zhongshan",
            "original_shop_name": "中山市众智纺织服饰有限公司",
            "price_ranges": [{"price": 139.09}],
            "product_attribute_list": attributes
            if attributes is not None
            else [
                {"attribute_name": "Chất liệu", "attribute_value_list": ["Cotton", "Spandex"]},
                {"attribute_name": "Giá bán sỉ", "attribute_value_list": ["39.9"]},
            ],
            "product_sku_info_list": [
                {
                    "price": 139.09,
                    "stock": 5,
                    "weight": 0.66,
                    "length": 30,
                    "width": 20,
                    "height": 4.5,
                    "sku_prop_list": [
                        {"value_name": "Đen", "original_value_name": "黑色"},
                        {"value_name": "M (80-100 kg)", "original_value_name": "M【80-100斤】"},
                    ],
                }
            ],
            "description": "<table><tr><td>尺码</td><td>腰围</td></tr><tr><td>M</td><td>72</td></tr></table>",
            **detail,
        },
    }
    return raw, {"product_id": f"A{OFFER}", "link_default": LINK, "sizes": ["M", "L"]}


def block(text, x=0, y=0):
    return {"text": text, "bbox": [x, y, x + 50, y + 20]}


@pytest.mark.parametrize(
    "product_id,link,key",
    [
        ("A1", LINK, f"A{OFFER}"),
        ("X", "https://item.taobao.com/item.htm?id=801751959231", "T801751959231"),
        ("X", "https://vipomall.vn/san-pham/801751959231?platform_type=21", "T801751959231"),
        ("X", f"https://pandamall.vn/1688/detail/{OFFER}", f"A{OFFER}"),
        (f"A{OFFER}a188B0266", None, f"A{OFFER}"),
        ("T801751959231", "", "T801751959231"),
        ("KHE3400", "https://example.com/p/1", "KHE3400"),
        ("A123", None, "A123"),
    ],
)
def test_source_key(product_id, link, key):
    assert psi.product_source_key(product_id, link) == key


def test_scrape_keeps_specs_and_weight_without_price_or_supplier(sessions):
    raw, data = scraped()
    assert psi.save_scraped_source_info(raw, data) is True
    assert psi.RAW_DETAIL_KEY not in raw

    row = stored(sessions)
    assert row.platform == "vipomall" and row.specs_done_at and not row.ocr_done_at
    assert row.sizes == ["M", "L"]
    assert row.raw["product_attribute_list"] == [
        {"attribute_name": "Chất liệu", "attribute_value_list": ["Cotton", "Spandex"]}
    ]
    sku = row.raw["product_sku_info_list"][0]
    assert sku["weight"] == 0.66 and "price" not in sku
    assert sku["sku_prop_list"] == [
        {"value_name": "Đen"},
        {"value_name": "M (80-100 kg)", "original_value_name": "M【80-100斤】"},
    ]
    assert row.raw["product_name"] == "Quần thể thao  lót nỉ"
    assert row.raw["description"] == "尺码 | 腰围\nM | 72"


def test_poorer_scrape_never_replaces_complete_one(sessions):
    psi.save_scraped_source_info(*scraped())
    psi.save_scraped_source_info(*scraped(attributes=[]))
    row = stored(sessions)
    assert row.specs_done_at and row.raw["product_attribute_list"]


def test_scrape_without_attributes_is_not_marked_done(sessions):
    psi.save_scraped_source_info(*scraped(attributes=[]))
    row = stored(sessions)
    assert row.raw["product_sku_info_list"] and row.specs_done_at is None


def pandamall(**raw):
    return raw, {
        "product_id": "T801751959231",
        "link_default": "https://detail.tmall.com/item.htm?id=801751959231",
        "sizes": [],
        "product_info": {"variants": {"source": "pandamall"}},
    }


def test_pandamall_page_and_login_page(sessions):
    assert not psi.save_scraped_source_info(
        *pandamall(page_url="https://pandamall.vn/login?next=/", description_text="PandaMall là nền tảng mua hàng")
    )
    assert stored(sessions, "T801751959231") is None

    assert psi.save_scraped_source_info(
        *pandamall(
            page_url="https://pandamall.vn/taobao/detail/801751959231",
            title="Túi da",
            info_texts=["Chất liệu: Da bò"],
            body_text_sample="Xin chào khach01\nSố dư: 100.000đ\nThông số sản phẩm\nKích thước:\n20x15cm\n"
            "重量: 1斤\n店铺: 某某旗舰店\nĐóng\nGiá: ¥99",
        )
    )
    row = stored(sessions, "T801751959231")
    assert row.raw["info_texts"] == ["Chất liệu: Da bò", "Kích thước: 20x15cm", "重量: 1斤"]
    assert row.specs_done_at


class FakeSplitter:
    def load_merged_info(self, positions_file):
        return {"positions": positions_file}

    def map_ocr_to_original_coordinates(self, blocks, info):
        return [b for b in blocks if b["url"] == info["original_url"]]


def read(url, *blocks):
    return url, [{**b, "url": url} for b in blocks]


def save_batch(product, urls, mapping, results):
    return psi.save_batch_ocr_source_text(
        product,
        urls,
        {
            "batches": [{"batch_index": 0, "positions_file": {url: {"original_url": url} for url, _ in results}}],
            "column_mapping": mapping,
        },
        {0: [b for _, blocks in results for b in blocks]},
        FakeSplitter(),
        lambda url: "cdn.shop" in url,
    )


def test_ocr_complete_only_when_every_image_was_read(sessions):
    product = Product(product_id=f"A{OFFER}", link_default=LINK, name="x")
    a, b, gone, small, own = (f"https://{h}.jpg" for h in ("ali/a", "ali/b", "ali/gone", "ali/small", "cdn.shop/c"))
    settled = {gone: {"status": "DOWNLOAD_FAILED", "gone": True}, small: {"status": "TOO_SMALL"}}

    save_batch(product, [a, b], {b: {"status": "DOWNLOAD_FAILED", "gone": False}}, [read(a, block("面料 棉"))])
    assert stored(sessions).ocr_done_at is None
    save_batch(product, [a, own], {own: {"status": "SKIPPED_188"}}, [read(a, block("面料 棉"))])
    assert stored(sessions).ocr_done_at is None

    # Ảnh không có chữ vẫn là đã đọc; ảnh 404 và ảnh quá nhỏ không chặn.
    save_batch(product, [a, b, gone, small], settled, [read(a, block("面料 棉", 5, 7)), read(b)])
    row = stored(sessions)
    assert row.ocr_done_at
    assert row.images == [[a, [["面料 棉", 5, 7, 55, 27]]]]


def test_translated_image_on_shop_cdn_is_never_saved_as_source_text(sessions):
    product = Product(product_id=f"A{OFFER}", link_default=LINK, name="x")
    own = "https://cdn.shop/c.jpg"
    save_batch(product, [own], {}, [read(own, block("Chất liệu cotton"))])
    assert stored(sessions) is None


def test_sync_feed_sends_source_info_without_price_contact_or_supplier(sessions):
    psi.save_scraped_source_info(*scraped())
    psi.save_ocr_source_text(
        product_id=f"A{OFFER}",
        link_default=LINK,
        images={
            "https://ali/a.jpg": [
                block("批发价 ¥39.9"),
                block("微信: abc12345"),
                block("中山市众智纺织服饰有限公司"),
                block("腰围 72"),
            ]
        },
        complete=True,
    )
    db = sessions()
    stamp = datetime(2026, 8, 4, tzinfo=timezone.utc)
    for pid, link in ((f"A{OFFER}a188B1", LINK), ("KHE1", None)):
        db.add(Product(product_id=pid, name=pid, link_default=link, created_at=stamp, updated_at=stamp, is_active=True))
    db.commit()
    page = _read_products_incremental_sync(db, updated_since=datetime(2026, 8, 1, tzinfo=timezone.utc), page=1, limit=50)
    by_id = {row["id"]: row for row in page["data"]}
    assert psi.SOURCE_INFO_FIELD not in by_id["KHE1"]

    info = by_id[f"A{OFFER}a188B1"][psi.SOURCE_INFO_FIELD]
    assert info["v"] == 1 and info["platform"] == "vipomall"
    assert info["specs_done"] is True and info["ocr_done"] is True
    assert datetime.fromisoformat(info["captured_at"]).tzinfo
    assert info["source_url"].startswith("https://vipomall.vn/")
    assert [b[0] for b in info["images"][0][1]] == ["批发价 ¥0", "", "", "腰围 72"]
    text = str(info)
    for secret in ("39.9", "139.09", "abc12345", "众智", "Zhongshan"):
        assert secret not in text
    db.close()


def test_sync_feed_survives_missing_table(sessions):
    db = sessions()
    db.add(Product(product_id="KHE1", name="x", updated_at=datetime(2026, 8, 4, tzinfo=timezone.utc), is_active=True))
    db.commit()
    ProductSourceInfo.__table__.drop(db.get_bind())
    page = _read_products_incremental_sync(db, updated_since=datetime(2026, 8, 1, tzinfo=timezone.utc), page=1, limit=50)
    assert [row["id"] for row in page["data"]] == ["KHE1"]
    db.close()


def test_oversized_image_text_is_cut_and_no_longer_called_complete():
    now = datetime(2026, 8, 4, tzinfo=timezone.utc)
    row = ProductSourceInfo(
        source_key="A1",
        captured_at=now,
        ocr_done_at=now,
        images=[[f"https://ali/{i}.jpg", [["字" * 500, 0, 0, 1, 1]] * 10] for i in range(10)],
    )
    info = psi.build_source_info_payload(row)
    assert 0 < len(info["images"]) < 10
    assert info["ocr_done"] is False
    assert psi._json_bytes(info) <= psi.MAX_FEED_BYTES


def test_heavy_page_drops_source_info_but_keeps_products(sessions, monkeypatch):
    psi.save_scraped_source_info(*scraped())
    monkeypatch.setattr(psi, "MAX_FEED_PAGE_BYTES", 100)
    db = sessions()
    db.add(Product(product_id=f"A{OFFER}", name="x", link_default=LINK, updated_at=datetime(2026, 8, 4, tzinfo=timezone.utc), is_active=True))
    db.commit()
    page = _read_products_incremental_sync(db, updated_since=datetime(2026, 8, 1, tzinfo=timezone.utc), page=1, limit=50)
    assert [row["id"] for row in page["data"]] == [f"A{OFFER}"]
    assert psi.SOURCE_INFO_FIELD not in page["data"][0]
    db.close()


def test_draft_never_stores_the_api_response(sessions, monkeypatch):
    from app.api.endpoints import import_1688

    saved = {}
    monkeypatch.setattr(import_1688, "SessionLocal", sessions)
    monkeypatch.setattr(import_1688.draft_crud, "get_by_job_id", lambda db, job_id: object())
    for name in (
        "_merge_excel_overlay_for_job",
        "_prefer_excel_chinese_name_for_import_ai",
        "_apply_deepseek_taxonomy_after_scrape",
        "_assign_internal_sku_to_import_product_data",
        "_reapply_excel_locale_overlay_for_job",
        "_finalize_product_data_for_db",
    ):
        monkeypatch.setattr(import_1688, name, lambda *a, **k: None)
    monkeypatch.setattr(import_1688.draft_crud, "mark_done", lambda db, draft, **kw: saved.update(kw))
    raw, data = scraped()
    import_1688._finish_import_job_after_scrape("job", 1, raw, data, [], "ok")
    assert psi.RAW_DETAIL_KEY not in saved["raw_payload"]
    assert stored(sessions).specs_done_at


def word(text, x0, y0, x1, y1):
    points = [SimpleNamespace(x=x0, y=y0), SimpleNamespace(x=x1, y=y1)]
    return SimpleNamespace(
        symbols=[SimpleNamespace(text=c) for c in text], bounding_box=SimpleNamespace(vertices=points)
    )


def test_numbers_of_a_size_table_column_are_not_glued_together():
    """Vision gom cả cột 29/30/31 hoặc cả hàng thành một đoạn: lưu từng dòng, số cách nhau."""
    from app.services.image_localization_service import LegacyImageLocalizationPipeline

    pipe = LegacyImageLocalizationPipeline("vi", None, allows_ai_image_models=False)
    ocr = pipe.OCRProcessor()
    column = [word("29", 457, 64, 483, 81), word("30", 460, 118, 481, 135), word("31", 458, 172, 482, 187)]
    assert ocr._source_lines(column) == [
        ("29", (457, 64, 483, 81)),
        ("30", (460, 118, 481, 135)),
        ("31", (458, 172, 482, 187)),
    ]
    row = [word("3XL", 94, 283, 131, 299), word("89.5", 176, 283, 212, 300), word("117", 263, 283, 299, 300)]
    assert ocr._source_lines(row) == [("3XL 89.5 117", (94, 283, 299, 300))]
    label = [word("面料", 0, 0, 40, 20), word("棉", 41, 0, 60, 20), word("95", 62, 0, 80, 20), word("%", 81, 0, 90, 20)]
    assert ocr._source_lines(label) == [("面料棉 95%", (0, 0, 90, 20))]
