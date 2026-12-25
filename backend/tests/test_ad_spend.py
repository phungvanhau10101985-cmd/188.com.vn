"""Chi phí quảng cáo — gộp số liệu và che khóa bí mật."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.services import ad_spend_service as svc


def test_normalize_ids_strip_punctuation():
    assert svc.normalize_customer_id("123-456-7890") == "1234567890"
    assert svc.normalize_ad_account_id("act_998877") == "998877"


def test_micros_to_amount():
    assert svc.micros_to_amount("2500000") == 2.5
    assert svc.micros_to_amount(None) == 0


def test_parse_date_range_rejects_inverted_and_long_span():
    with pytest.raises(ValueError):
        svc.parse_date_range("2026-09-10", "2026-09-01")
    with pytest.raises(ValueError):
        svc.parse_date_range("2024-01-01", "2026-09-01")


def test_flatten_and_aggregate_google_cost():
    rows = svc.flatten_google_results(
        [
            {
                "campaign": {"id": "11", "name": "Brand"},
                "metrics": {
                    "costMicros": "1500000",
                    "impressions": "10",
                    "clicks": "2",
                    "conversions": "1.5",
                    "conversionsValue": "40000",
                },
                "segments": {"date": "2026-09-02"},
                "customer": {"currencyCode": "VND"},
            },
            {
                "campaign": {"id": "11", "name": "Brand"},
                "metrics": {
                    "costMicros": "500000",
                    "impressions": "4",
                    "clicks": "1",
                    "conversions": 1,
                    "conversions_value": "10000",
                },
                "segments": {"date": "2026-09-01"},
                "customer": {"currencyCode": "VND"},
            },
        ]
    )
    out = svc.aggregate_metric_rows(
        rows,
        date_key="date",
        spend_key="spend_micros",
        impressions_key="impressions",
        clicks_key="clicks",
        campaign_id_key="campaign_id",
        campaign_name_key="campaign_name",
        currency_key="currency",
        spend_is_micros=True,
    )
    assert out["currency"] == "VND"
    assert out["spend"] == 2.0
    assert out["clicks"] == 3
    assert out["conversions"] == 2.5
    assert out["conversion_value"] == 50000
    assert out["daily"][0]["date"] == "2026-09-02"
    assert out["daily"][0]["conversions"] == 1.5
    assert out["campaigns"][0]["name"] == "Brand"
    assert out["campaigns"][0]["spend"] == 2.0
    assert out["campaigns"][0]["conversion_value"] == 50000


def test_meta_purchase_prefers_omni_and_does_not_double_count():
    actions = [
        {"action_type": "link_click", "value": "80"},
        {"action_type": "omni_purchase", "value": "4"},
        {"action_type": "purchase", "value": "4"},
        {"action_type": "offsite_conversion.fb_pixel_purchase", "value": "3"},
    ]
    values = [
        {"action_type": "omni_purchase", "value": "900000"},
        {"action_type": "purchase", "value": "900000"},
        {"action_type": "offsite_conversion.fb_pixel_purchase", "value": "700000"},
    ]
    assert svc.meta_action_amount(actions, svc._META_PURCHASE_TYPES) == 4
    assert svc.meta_action_amount(values, svc._META_PURCHASE_TYPES) == 900000
    assert svc.meta_action_amount(
        [{"action_type": "offsite_conversion.fb_pixel_purchase", "value": "2"}],
        svc._META_PURCHASE_TYPES,
    ) == 2
    assert svc.meta_action_amount(None, svc._META_PURCHASE_TYPES) == 0


def test_google_oauth_error_message():
    msg = svc.google_error_message(
        {"error": "invalid_grant", "error_description": "Token has been expired or revoked."}
    )
    assert msg == "Không lấy được token Google: Token has been expired or revoked."


def test_settings_view_hides_secrets():
    row = SimpleNamespace(
        google_developer_token="dev-secret",
        google_client_id="client",
        google_client_secret="secret",
        google_refresh_token="refresh-secret",
        google_customer_id="123-456-7890",
        google_login_customer_id="",
        meta_access_token="meta-secret",
        meta_ad_account_id="act_42",
    )
    with patch.object(svc, "_env_map", return_value={key: "" for key in (
        "google_developer_token",
        "google_client_id",
        "google_client_secret",
        "google_refresh_token",
        "google_customer_id",
        "google_login_customer_id",
        "meta_access_token",
        "meta_ad_account_id",
    )}):
        view = svc.settings_to_view(row)
    blob = str(view)
    assert "dev-secret" not in blob
    assert "refresh-secret" not in blob
    assert "meta-secret" not in blob
    assert view["google_configured"] is True
    assert view["facebook_configured"] is True
    assert view["google_customer_id"] == "1234567890"
    assert view["meta_ad_account_id"] == "42"
    assert view["google_credential_source"] == "database"


def test_total_skips_mixed_currency():
    creds = {
        "google_configured": True,
        "facebook_configured": True,
        "google": {},
        "google_login_customer_id": "",
        "meta_access_token": "t",
        "meta_ad_account_id": "1",
    }
    google_rows = [
        {
            "date": "2026-09-01",
            "spend_micros": 1_000_000,
            "impressions": 1,
            "clicks": 1,
            "campaign_id": "g",
            "campaign_name": "G",
            "currency": "USD",
        }
    ]
    meta_rows = [
        {
            "date": "2026-09-01",
            "spend": "1000",
            "impressions": "3",
            "clicks": "1",
            "campaign_id": "f",
            "campaign_name": "F",
            "currency": "VND",
        }
    ]
    with patch.object(svc, "fetch_google_rows", return_value=(google_rows, False)), patch.object(
        svc, "fetch_meta_rows", return_value=(meta_rows, False)
    ):
        svc.clear_report_cache()
        report = svc.build_report(creds, svc.parse_date_range("2026-09-01", "2026-09-01")[0], svc.parse_date_range("2026-09-01", "2026-09-01")[1])
    assert report["total_status"] == "mixed_currency"
    assert report["total_spend"] is None
    assert report["google"]["spend"] == 1.0
    assert report["facebook"]["spend"] == 1000.0


def test_one_platform_error_keeps_the_other():
    creds = {
        "google_configured": True,
        "facebook_configured": True,
        "google": {},
        "google_login_customer_id": "",
        "meta_access_token": "t",
        "meta_ad_account_id": "1",
    }
    meta_rows = [
        {
            "date": "2026-09-01",
            "spend": "10",
            "impressions": "1",
            "clicks": "1",
            "campaign_id": "f",
            "campaign_name": "F",
            "currency": "VND",
        }
    ]
    with patch.object(svc, "fetch_google_rows", side_effect=svc.AdSpendApiError("developer token bị từ chối")), patch.object(
        svc, "fetch_meta_rows", return_value=(meta_rows, False)
    ):
        svc.clear_report_cache()
        start, end = svc.parse_date_range("2026-09-01", "2026-09-02")
        report = svc.build_report(creds, start, end)
    assert report["google"]["ok"] is False
    assert "developer token" in report["google"]["error"]
    assert report["facebook"]["ok"] is True
    assert report["facebook"]["spend"] == 10.0
    assert report["total_status"] == "incomplete"


def test_profit_uses_cny_rate_shipping_and_ads():
    from decimal import Decimal

    from app.services.ad_spend_profit import (
        goods_cny_from_lines,
        goods_cny_matching_listing,
        import_cost_parts,
        order_cost_vnd,
        period_profit,
        stored_cny_price,
    )
    from app.services.listing_cny_grid import (
        cny_exchange_multiplier_from_grid,
        estimate_listing_vnd_rounded,
        listing_vnd_to_cny,
    )

    goods = goods_cny_from_lines([(2, "50"), (1, "20¥")])
    assert goods == Decimal("120")
    assert goods_cny_from_lines([(1, "")]) is None
    assert goods_cny_from_lines([]) is None

    rate = Decimal("3580")
    for crawled in (50, 80, 95, 110, 150, 290, 300, 310, 400):
        selling = estimate_listing_vnd_rounded(crawled, cny_exchange_multiplier_from_grid(crawled), float(rate))
        assert selling is not None
        restored = listing_vnd_to_cny(selling, float(rate))
        assert restored is not None
        assert abs(restored - crawled) < 1.5
        back = estimate_listing_vnd_rounded(restored, cny_exchange_multiplier_from_grid(restored), float(rate))
        assert back == selling

    # Bậc >280 dùng hệ số 2.5. Gộp nhầm với 2.6 sẽ đảo 2.880.000 thành ~285 ¥ rồi quy xuôi ra 2.770.000.
    selling_288 = listing_vnd_to_cny(2_880_000, 3880)
    assert selling_288 is not None and selling_288 > 290
    assert (
        estimate_listing_vnd_rounded(selling_288, cny_exchange_multiplier_from_grid(selling_288), 3880)
        == 2_880_000
    )
    assert stored_cny_price("giày tây nam g05") is None
    assert stored_cny_price("146,00") == 146
    inverted_label = goods_cny_matching_listing([(1, 3_410_000, "giày tây nam g05")], Decimal("3880"))
    assert inverted_label is not None and float(inverted_label) > 100

    assert goods_cny_matching_listing([(1, 860000, "80")], rate) == Decimal("80")
    # Đơn có giá bán nhưng dòng không có giá tệ số và không có đơn giá — đảo từ tiền hàng của đơn.
    from_order = goods_cny_matching_listing([(1, 0, "giày tây nam g05", 0)], Decimal("3880"), 1_200_000)
    assert from_order is not None and float(from_order) > 0
    mixed = goods_cny_matching_listing(
        [(1, 860000, "80"), (1, 0, None, 0)],
        rate,
        2_000_000,
    )
    assert mixed is not None and float(mixed) != 80
    inverted_only = goods_cny_matching_listing([(1, selling, None)], rate)
    assert inverted_only is not None
    assert abs(float(inverted_only) - 400) < 1.5

    rate = Decimal("3700")
    cost = order_cost_vnd(
        goods_cny=Decimal("100"),
        ship_china_cny=Decimal("10"),
        ship_border_cny=Decimal("20"),
        ship_hanoi_vnd=Decimal("30000"),
        vnd_per_cny=rate,
    )
    assert cost == Decimal("511000")
    parts = import_cost_parts(
        goods_cny=Decimal("100"),
        goods_vnd=Decimal("0"),
        uses_china_ship=True,
        ship_china_cny=Decimal("10"),
        ship_border_cny=Decimal("20"),
        ship_hanoi_vnd=Decimal("30000"),
        vnd_per_cny=rate,
    )
    assert parts == (Decimal("370000"), Decimal("141000"))
    revenue = Decimal("1000000")
    assert period_profit(revenue_vnd=revenue, cost_vnd=cost, ad_spend_vnd=Decimal("200000")) == Decimal("289000")
    assert period_profit(revenue_vnd=revenue, cost_vnd=None, ad_spend_vnd=Decimal("1")) is None
    assert order_cost_vnd(
        goods_cny=None,
        ship_china_cny=Decimal("0"),
        ship_border_cny=Decimal("0"),
        ship_hanoi_vnd=Decimal("0"),
        vnd_per_cny=rate,
    ) is None


def test_returned_order_drops_refunded_deposit_and_uncollected_goods():
    from decimal import Decimal

    from app.services.ad_spend_profit import recognized_goods_vnd

    goods = Decimal("1000000")
    assert recognized_goods_vnd(goods, Decimal("300000"), returned=False) == goods
    assert recognized_goods_vnd(goods, Decimal("300000"), returned=True) == Decimal("0")
    assert recognized_goods_vnd(goods, Decimal("1000000"), returned=True) == Decimal("0")
    assert recognized_goods_vnd(goods, Decimal("1200000"), returned=True) == Decimal("0")
    assert recognized_goods_vnd(goods, 0, returned=True) == Decimal("0")


def test_profit_uses_stored_import_and_collected_sale_price():
    from decimal import Decimal

    from app.services.ad_spend_profit import (
        collected_goods_vnd,
        line_stored_import,
        order_cost_from_import,
        summarize_stored_import,
    )

    # Phí ship khách trả và ví không nằm trong giá thu. Giảm giá sale/khuyến mãi thì có.
    assert collected_goods_vnd(1_000_000, 100_000, 880_000, 30_000, 50_000) == Decimal("900000")
    assert collected_goods_vnd(0, 0, 500_000, 30_000, 20_000) == Decimal("490000")

    assert line_stored_import(2, 80, None) == ("cny", Decimal("160"))
    assert line_stored_import(3, None, 0, is_warehouse=True) == ("vnd", Decimal("0"))
    assert line_stored_import(1, None, 150_000) == ("vnd", Decimal("150000"))
    assert line_stored_import(1, None, None, is_warehouse=True) == ("vnd", Decimal("0"))
    assert line_stored_import(1, None, None) is None

    stored = summarize_stored_import(
        [
            (1, 100, None, False),
            (2, None, 0, True),
        ]
    )
    assert stored is not None
    assert stored["goods_cny"] == Decimal("100")
    assert stored["goods_vnd"] == Decimal("0")
    assert stored["uses_china_ship"] is True
    rate = Decimal("3700")
    mixed = order_cost_from_import(
        goods_cny=stored["goods_cny"],
        goods_vnd=stored["goods_vnd"],
        uses_china_ship=True,
        ship_china_cny=Decimal("10"),
        ship_border_cny=Decimal("20"),
        ship_hanoi_vnd=Decimal("30000"),
        vnd_per_cny=rate,
    )
    assert mixed == Decimal("100") * rate + Decimal("30") * rate + Decimal("30000")

    sale_only = summarize_stored_import([(1, None, 0, True), (2, None, 0, True)])
    assert sale_only is not None and sale_only["uses_china_ship"] is False
    sale_cost = order_cost_from_import(
        goods_cny=sale_only["goods_cny"],
        goods_vnd=sale_only["goods_vnd"],
        uses_china_ship=False,
        ship_china_cny=Decimal("10"),
        ship_border_cny=Decimal("20"),
        ship_hanoi_vnd=Decimal("30000"),
        vnd_per_cny=rate,
    )
    assert sale_cost == Decimal("30000")

    vietnam = order_cost_from_import(
        goods_cny=Decimal("0"),
        goods_vnd=Decimal("200000"),
        uses_china_ship=False,
        ship_china_cny=Decimal("10"),
        ship_border_cny=Decimal("20"),
        ship_hanoi_vnd=Decimal("0"),
        vnd_per_cny=rate,
    )
    assert vietnam == Decimal("200000")
    assert summarize_stored_import([(1, None, None, False)]) is None


def test_meta_error_message_explains_business_mismatch():
    msg = svc.meta_error_message(
        {
            "error": {
                "message": "Error validating access token: The application does not belong to system user's business or its aggregators's business",
                "code": 190,
                "error_subcode": 465,
            }
        }
    )
    assert "System User" in msg and "ads_read" in msg


def test_load_profit_sheet_excludes_out_of_stock_items_from_cost():
    from datetime import datetime, timedelta, timezone
    from decimal import Decimal
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.db.base import Base
    from app.models.ad_spend import AdSpendOrderCost, AdSpendSettings
    from app.models.category import Category
    from app.models.order import Order, OrderItem
    from app.models.product import Product
    from app.services.ad_spend_profit import load_profit_sheet

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(
        engine,
        tables=[
            Category.__table__,
            Product.__table__,
            Order.__table__,
            OrderItem.__table__,
            AdSpendSettings.__table__,
            AdSpendOrderCost.__table__,
        ],
    )
    db = sessionmaker(bind=engine)()
    try:
        db.add(
            AdSpendSettings(
                id=1,
                vnd_per_cny=Decimal("3880"),
                ship_china_domestic_cny=Decimal("8"),
                ship_border_to_hanoi_cny=Decimal("8"),
                ship_hanoi_to_customer_vnd=Decimal("30000"),
            )
        )
        p = Product(
            product_id="A1a188W8059",
            code="W8059",
            name="Áo măng tô",
            slug="ao-mang-to-test-adspend",
            price=1_665_000,
            cost_cny=180,
        )
        db.add(p)
        db.flush()
        vn_tz = timezone(timedelta(hours=7))
        dep_at = datetime(2026, 12, 19, 10, 0, tzinfo=vn_tz)

        # Đơn toàn bộ sản phẩm hết hàng → giá thu 0đ, giá vốn & lãi gộp đều phải = 0đ (không âm)
        o_oos = Order(
            order_code="DH2463",
            customer_name="Khách A",
            customer_phone="0900000001",
            customer_address="HN",
            subtotal=Decimal("0"),
            total_amount=Decimal("0"),
            deposit_paid=Decimal("1575000"),
            deposit_paid_at=dep_at,
            created_at=dep_at,
            status="processing",
            payment_status="deposit_paid",
            fulfillment_source="china",
        )
        db.add(o_oos)
        db.flush()
        db.add(
            OrderItem(
                order_id=o_oos.id,
                product_id=p.id,
                product_name=p.name,
                unit_price=Decimal("1665000"),
                quantity=3,
                total_price=Decimal("4995000"),
                purchase_status="out_of_stock",
                fulfillment_source="china",
            )
        )
        db.commit()

        sheet = load_profit_sheet(db, "2026-12-19", "2026-12-19")
        assert sheet["order_count"] == 1
        row = sheet["orders"][0]
        assert row["order_code"] == "DH2463"
        assert row["all_items_inactive"] is True
        assert row["revenue_vnd"] == 0
        assert row["cost_vnd"] == 0
        assert row["gross_profit_vnd"] == 0
    finally:
        db.close()


def test_load_profit_sheet_fallback_uses_deposit_plus_cod_div_3():
    from datetime import datetime, timedelta, timezone
    from decimal import Decimal
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.db.base import Base
    from app.models.ad_spend import AdSpendOrderCost, AdSpendSettings
    from app.models.category import Category
    from app.models.order import Order, OrderItem
    from app.models.product import Product
    from app.services.ad_spend_profit import (
        fallback_goods_cny_from_sale,
        fallback_goods_vnd_from_sale,
        fallback_order_sale_vnd,
        load_profit_sheet,
    )

    # Pure helper checks
    assert fallback_order_sale_vnd(300_000, 600_000, 900_000, 900_000) == Decimal("900000")
    assert fallback_order_sale_vnd(300_000, 600_000, 0, 0) == Decimal("900000")
    assert fallback_order_sale_vnd(300_000, 0, 1_000_000, 1_000_000) == Decimal("1000000")
    assert fallback_order_sale_vnd(1_000_000, 0, 1_000_000, 1_000_000) == Decimal("1000000")
    assert fallback_order_sale_vnd(0, 0, 0, 0) == Decimal("0")
    assert fallback_goods_vnd_from_sale(Decimal("900000")) == Decimal("300000.00")
    assert fallback_goods_cny_from_sale(Decimal("900000"), Decimal("3000")) == Decimal("100.00")
    assert fallback_goods_cny_from_sale(Decimal("0"), Decimal("3000")) == Decimal("0")

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(
        engine,
        tables=[
            Category.__table__,
            Product.__table__,
            Order.__table__,
            OrderItem.__table__,
            AdSpendSettings.__table__,
            AdSpendOrderCost.__table__,
        ],
    )
    db = sessionmaker(bind=engine)()
    try:
        db.add(
            AdSpendSettings(
                id=1,
                vnd_per_cny=Decimal("3000"),
                ship_china_domestic_cny=Decimal("10"),
                ship_border_to_hanoi_cny=Decimal("10"),
                ship_hanoi_to_customer_vnd=Decimal("30000"),
            )
        )
        p_no_cost = Product(
            product_id="A1a188NOCOST1",
            code="NC01",
            name="Áo chưa có giá nhập",
            slug="ao-chua-co-gia-nhap",
            price=1_500_000,
            cost_cny=None,
            cost_vnd=None,
            pro_lower_price=None,
        )
        p_with_cost = Product(
            product_id="A1a188HASCOST1",
            code="HC01",
            name="Áo có giá nhập",
            slug="ao-co-gia-nhap",
            price=1_500_000,
            cost_cny=120,
        )
        db.add_all([p_no_cost, p_with_cost])
        db.flush()
        vn_tz = timezone(timedelta(hours=7))
        dep_at = datetime(2026, 12, 20, 10, 0, tzinfo=vn_tz)

        # 1. Đơn có SP chưa nhập giá nhập: cọc 450k + COD 1.050k = 1.500k → giá gốc = 500k (166.67 ¥ ở tỷ giá 3000)
        o_missing = Order(
            order_code="DH5001",
            customer_name="Khách 1",
            customer_phone="0900000101",
            customer_address="HN",
            subtotal=Decimal("1500000"),
            total_amount=Decimal("1500000"),
            deposit_paid=Decimal("450000"),
            remaining_amount=Decimal("1050000"),
            deposit_paid_at=dep_at,
            created_at=dep_at,
            status="processing",
            payment_status="deposit_paid",
            fulfillment_source="china",
        )
        # 2. Đơn ngoài/lỗi giá: subtotal=0, total_amount=0, không có dòng hàng, nhưng cọc 300k + COD 600k = 900k → giá gốc = 300k (100 ¥)
        o_zero_merch = Order(
            order_code="DH5002",
            customer_name="Khách 2",
            customer_phone="0900000102",
            customer_address="HN",
            subtotal=Decimal("0"),
            total_amount=Decimal("0"),
            deposit_paid=Decimal("300000"),
            remaining_amount=Decimal("600000"),
            deposit_paid_at=dep_at,
            created_at=dep_at,
            status="processing",
            payment_status="deposit_paid",
            fulfillment_source="china",
        )
        # 3. Đơn đã cọc nhưng mọi số tiền = 0 → vẫn không chặn tổng lợi nhuận (giá gốc = 0 ¥)
        o_all_zero = Order(
            order_code="DH5003",
            customer_name="Khách 3",
            customer_phone="0900000103",
            customer_address="HN",
            subtotal=Decimal("0"),
            total_amount=Decimal("0"),
            deposit_paid=Decimal("0"),
            remaining_amount=Decimal("0"),
            deposit_paid_at=dep_at,
            created_at=dep_at,
            status="deposit_paid",
            payment_status="deposit_paid",
            fulfillment_source="china",
        )
        # 4. Đơn đã có giá nhập (cost_cny = 120) → giữ nguyên 120 ¥, không dùng (cọc+COD)/3
        o_has_cost = Order(
            order_code="DH5004",
            customer_name="Khách 4",
            customer_phone="0900000104",
            customer_address="HN",
            subtotal=Decimal("1500000"),
            total_amount=Decimal("1500000"),
            deposit_paid=Decimal("450000"),
            remaining_amount=Decimal("1050000"),
            deposit_paid_at=dep_at,
            created_at=dep_at,
            status="processing",
            payment_status="deposit_paid",
            fulfillment_source="china",
        )
        db.add_all([o_missing, o_zero_merch, o_all_zero, o_has_cost])
        db.flush()
        db.add_all(
            [
                OrderItem(
                    order_id=o_missing.id,
                    product_id=p_no_cost.id,
                    product_name=p_no_cost.name,
                    unit_price=Decimal("1500000"),
                    quantity=1,
                    total_price=Decimal("1500000"),
                    fulfillment_source="china",
                ),
                OrderItem(
                    order_id=o_has_cost.id,
                    product_id=p_with_cost.id,
                    product_name=p_with_cost.name,
                    unit_price=Decimal("1500000"),
                    quantity=1,
                    total_price=Decimal("1500000"),
                    fulfillment_source="china",
                ),
            ]
        )
        db.commit()

        sheet = load_profit_sheet(db, "2026-12-20", "2026-12-20")
        assert sheet["order_count"] == 4
        assert sheet["missing_goods_count"] == 0
        assert sheet["cost_vnd"] is not None

        by_code = {row["order_code"]: row for row in sheet["orders"]}
        assert by_code["DH5001"]["cost_estimated_from_sale"] is True
        assert by_code["DH5001"]["fallback_sale_vnd"] == 1_500_000
        assert by_code["DH5001"]["catalog_goods_cny"] == 166.67
        # 166.67 * 3000 + (10 + 10) * 3000 + 30000 = 500010 + 60000 + 30000 = 590010
        assert by_code["DH5001"]["cost_vnd"] == 590_010

        assert by_code["DH5002"]["cost_estimated_from_sale"] is True
        assert by_code["DH5002"]["fallback_sale_vnd"] == 900_000
        assert by_code["DH5002"]["catalog_goods_cny"] == 100
        # 100 * 3000 + 60000 + 30000 = 390000
        assert by_code["DH5002"]["cost_vnd"] == 390_000

        assert by_code["DH5003"]["cost_estimated_from_sale"] is True
        assert by_code["DH5003"]["catalog_goods_cny"] == 0
        assert by_code["DH5003"]["cost_vnd"] == 90_000

        assert by_code["DH5004"]["cost_estimated_from_sale"] is False
        assert by_code["DH5004"]["catalog_goods_cny"] == 120
        # 120 * 3000 + 60000 + 30000 = 450000
        assert by_code["DH5004"]["cost_vnd"] == 450_000
    finally:
        db.close()

