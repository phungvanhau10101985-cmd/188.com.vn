from decimal import Decimal
from datetime import datetime, timezone
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.models.order import Order, OrderItem, OrderStatus, PaymentStatus, DepositType
from app.models.order_shipment import EmsShippingRecord
from app.crud.order import get_order_stats, summarize_deposited_without_ems
from app.schemas.order import AdminOrderStats


def test_get_order_stats_deposited_metrics():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(
        engine,
        tables=[Order.__table__, OrderItem.__table__, EmsShippingRecord.__table__],
    )
    TestingSessionLocal = sessionmaker(bind=engine)
    db = TestingSessionLocal()

    try:
        now = datetime.now(timezone.utc)

        # 1. Normal COD order (không cọc)
        o1 = Order(
            order_code="DH101",
            customer_name="Khach 1",
            customer_phone="0901234567",
            customer_address="HN",
            total_amount=Decimal("500000"),
            requires_deposit=False,
            deposit_paid=Decimal("0"),
            status=OrderStatus.SHIPPING.value,
            payment_status=PaymentStatus.PENDING.value,
            created_at=now,
        )

        # 2. Đơn cần cọc nhưng đang chờ cọc
        o2 = Order(
            order_code="DH102",
            customer_name="Khach 2",
            customer_phone="0901234568",
            customer_address="HCM",
            total_amount=Decimal("1000000"),
            requires_deposit=True,
            deposit_amount=Decimal("300000"),
            deposit_paid=Decimal("0"),
            status=OrderStatus.WAITING_DEPOSIT.value,
            payment_status=PaymentStatus.PENDING.value,
            created_at=now,
        )

        # 3. Đơn đã cọc 30% (đang xử lý / processing)
        o3 = Order(
            order_code="DH103",
            customer_name="Khach 3",
            customer_phone="0901234569",
            customer_address="DN",
            total_amount=Decimal("2000000"),
            requires_deposit=True,
            deposit_type=DepositType.PERCENT_30.value,
            deposit_percentage=30,
            deposit_amount=Decimal("600000"),
            deposit_paid=Decimal("600000"),
            deposit_paid_at=now,
            status=OrderStatus.PROCESSING.value,
            payment_status=PaymentStatus.DEPOSIT_PAID.value,
            created_at=now,
        )

        # 4. Đơn đã cọc 100% (chờ gửi hàng / confirmed)
        o4 = Order(
            order_code="DH104",
            customer_name="Khach 4",
            customer_phone="0901234570",
            customer_address="HP",
            total_amount=Decimal("1500000"),
            requires_deposit=True,
            deposit_type=DepositType.PERCENT_100.value,
            deposit_percentage=100,
            deposit_amount=Decimal("1500000"),
            deposit_paid=Decimal("1500000"),
            deposit_paid_at=now,
            status=OrderStatus.CONFIRMED.value,
            payment_status=PaymentStatus.PAID.value,
            created_at=now,
        )

        # 5. Đơn có cọc nhưng đã bị hủy (cancelled) -> không tính vào đơn đã cọc
        o5 = Order(
            order_code="DH105",
            customer_name="Khach 5",
            customer_phone="0901234571",
            customer_address="CT",
            total_amount=Decimal("800000"),
            requires_deposit=True,
            deposit_amount=Decimal("240000"),
            deposit_paid=Decimal("240000"),
            status=OrderStatus.CANCELLED.value,
            payment_status=PaymentStatus.REFUNDED.value,
            created_at=now,
        )

        db.add_all([o1, o2, o3, o4, o5])
        db.commit()

        stats = get_order_stats(db, period="all")

        # Schema validation
        schema_stats = AdminOrderStats(**stats)
        # DH105 đã hủy: không tính vào doanh thu và tổng đơn
        assert schema_stats.total_orders == 4
        assert schema_stats.total_revenue == Decimal("5000000")
        assert schema_stats.orders_including_cancelled == 5

        # Deposited metrics: o3 (2tr, cọc 600k) + o4 (1.5tr, cọc 1.5tr) = 2 đơn, 3.5tr doanh thu, 2.1tr tiền cọc
        assert schema_stats.deposited_orders == 2
        assert schema_stats.deposited_revenue == Decimal("3500000")
        assert schema_stats.deposited_amount == Decimal("2100000")
        assert schema_stats.deposited_no_ems_orders == 2
        receivable = summarize_deposited_without_ems(db)
        assert receivable["order_count"] == 2
        assert receivable["order_total"] == Decimal("3500000")
        assert receivable["deposit_collected"] == Decimal("2100000")
        assert receivable["amount_due"] == Decimal("1400000")
        by_period = {row["key"]: row for row in receivable["periods"]}
        assert by_period["today"]["order_count"] == 2
        assert by_period["today"]["amount_due"] == Decimal("1400000")
        assert by_period["this_week"]["order_count"] == 2
        assert by_period["last_week"]["order_count"] == 0
        assert by_period["this_month"]["order_count"] == 2
        assert by_period["last_month"]["order_count"] == 0
        assert schema_stats.waiting_deposit_orders == 1
        assert schema_stats.cancelled_orders == 1
        by_percent = {row.percent: row for row in schema_stats.deposit_percent_breakdown}
        assert set(by_percent) == {30, 100}
        assert by_percent[30].orders == 1
        assert by_percent[30].revenue == Decimal("2000000")
        assert by_percent[30].amount == Decimal("600000")
        assert by_percent[100].orders == 1
        assert by_percent[100].revenue == Decimal("1500000")
        assert by_percent[100].amount == Decimal("1500000")

    finally:
        db.close()


def _item(order: Order, product_id: int, qty: int = 1, unit: str = "2160000") -> OrderItem:
    price = Decimal(unit)
    return OrderItem(
        order_id=order.id,
        product_id=product_id,
        product_name=f"SP {product_id}",
        unit_price=price,
        quantity=qty,
        total_price=price * qty,
        selected_size="M",
        selected_color="do",
    )


def test_get_order_stats_counts_duplicate_orders_once():
    """Cùng SĐT + cùng hàng + cùng tổng tiền chỉ tính 1 lần; ưu tiên đơn đã cọc."""
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(
        engine,
        tables=[Order.__table__, OrderItem.__table__, EmsShippingRecord.__table__],
    )
    db = sessionmaker(bind=engine)()

    try:
        now = datetime.now(timezone.utc)

        def waiting(code: str, phone: str, total: str) -> Order:
            return Order(
                order_code=code,
                customer_name="Le Sy Hung",
                customer_phone=phone,
                customer_address="HN",
                total_amount=Decimal(total),
                requires_deposit=True,
                deposit_amount=Decimal("648000"),
                deposit_paid=Decimal("0"),
                status=OrderStatus.WAITING_DEPOSIT.value,
                payment_status=PaymentStatus.PENDING.value,
                created_at=now,
            )

        # 3 đơn giống nhau, chưa cọc → tính 1
        unpaid = [
            waiting("DH201", "0961721777", "2160000"),
            waiting("DH202", "0961721777", "2160000"),
            waiting("DH203", "0961 721 777", "2160000"),
        ]
        # 2 đơn giống nhau chưa cọc + 1 đơn đã cọc → chỉ tính đơn đã cọc
        paid_group = [
            waiting("DH211", "0901111222", "2160000"),
            waiting("DH212", "0901111222", "2160000"),
            Order(
                order_code="DH213",
                customer_name="Le Sy Hung",
                customer_phone="0901111222",
                customer_address="HN",
                total_amount=Decimal("2160000"),
                requires_deposit=True,
                deposit_amount=Decimal("648000"),
                deposit_paid=Decimal("648000"),
                deposit_paid_at=now,
                status=OrderStatus.DEPOSIT_PAID.value,
                payment_status=PaymentStatus.DEPOSIT_PAID.value,
                created_at=now,
            ),
        ]
        # Cùng SĐT nhưng khác tổng tiền → đơn riêng
        other_total = waiting("DH221", "0961721777", "1030000")
        # Cùng tổng tiền nhưng khác sản phẩm → đơn riêng
        other_product = waiting("DH231", "0961721777", "2160000")

        db.add_all([*unpaid, *paid_group, other_total, other_product])
        db.commit()
        for order in unpaid:
            db.add(_item(order, product_id=10))
        for order in paid_group:
            db.add(_item(order, product_id=10))
        db.add(_item(other_total, product_id=10, unit="1030000"))
        db.add(_item(other_product, product_id=99))
        db.commit()

        stats = AdminOrderStats(**get_order_stats(db, period="all"))

        # unpaid×1 + paid group×1 + other total×1 + other product×1
        assert stats.total_orders == 4
        assert stats.total_revenue == Decimal("7510000")
        assert stats.deposited_orders == 1
        assert stats.deposited_revenue == Decimal("2160000")
        assert stats.deposited_amount == Decimal("648000")
        assert stats.waiting_deposit_orders == 3
        assert stats.deposit_paid_orders == 1
        assert len(stats.deposit_percent_breakdown) == 1
        assert stats.deposit_percent_breakdown[0].percent == 30
        assert stats.deposit_percent_breakdown[0].orders == 1
        assert stats.deposit_percent_breakdown[0].amount == Decimal("648000")

    finally:
        db.close()


def test_order_stats_matches_ad_spend_profit_sheet():
    """Hai trang Đơn hàng và Chi phí & lợi nhuận phải khớp nhau hoàn toàn về số đơn & doanh thu đã cọc."""
    from datetime import timedelta
    from app.models.ad_spend import AdSpendOrderCost, AdSpendSettings
    from app.models.category import Category
    from app.models.product import Product
    from app.services.ad_spend_profit import load_profit_sheet

    vn_tz = timezone(timedelta(hours=7))
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(
        engine,
        tables=[
            Category.__table__,
            Product.__table__,
            Order.__table__,
            OrderItem.__table__,
            EmsShippingRecord.__table__,
            AdSpendSettings.__table__,
            AdSpendOrderCost.__table__,
        ],
    )
    db = sessionmaker(bind=engine)()

    try:
        day = "2026-12-19"
        # 1. Đơn đặt tối 18/12 nhưng cọc sáng 19/12, có phí ship 30k → tính vào 19/12, doanh thu = 370.500 (trừ ship)
        o_cross = Order(
            order_code="DH301",
            customer_name="Khach A",
            customer_phone="0901000001",
            customer_address="HN",
            subtotal=Decimal("370500"),
            shipping_fee=Decimal("30000"),
            discount_amount=Decimal("0"),
            total_amount=Decimal("400500"),
            requires_deposit=True,
            deposit_percentage=30,
            deposit_amount=Decimal("111150"),
            deposit_paid=Decimal("111150"),
            created_at=datetime(2026, 12, 18, 22, 30, 0, tzinfo=vn_tz),
            deposit_paid_at=datetime(2026, 12, 19, 8, 5, 0, tzinfo=vn_tz),
            status=OrderStatus.PROCESSING.value,
            payment_status=PaymentStatus.DEPOSIT_PAID.value,
        )
        # 2. Hai đơn trùng đã cọc cùng ngày 19/12 → chỉ tính 1 lần ở CẢ HAI trang
        o_dup1 = Order(
            order_code="DH302",
            customer_name="Khach B",
            customer_phone="0901000002",
            customer_address="HN",
            subtotal=Decimal("2000000"),
            shipping_fee=Decimal("0"),
            total_amount=Decimal("2000000"),
            requires_deposit=True,
            deposit_percentage=30,
            deposit_amount=Decimal("600000"),
            deposit_paid=Decimal("600000"),
            created_at=datetime(2026, 12, 19, 9, 0, 0, tzinfo=vn_tz),
            deposit_paid_at=datetime(2026, 12, 19, 9, 5, 0, tzinfo=vn_tz),
            status=OrderStatus.PROCESSING.value,
            payment_status=PaymentStatus.DEPOSIT_PAID.value,
        )
        o_dup2 = Order(
            order_code="DH303",
            customer_name="Khach B",
            customer_phone="0901000002",
            customer_address="HN",
            subtotal=Decimal("2000000"),
            shipping_fee=Decimal("0"),
            total_amount=Decimal("2000000"),
            requires_deposit=True,
            deposit_percentage=30,
            deposit_amount=Decimal("600000"),
            deposit_paid=Decimal("600000"),
            created_at=datetime(2026, 12, 19, 9, 1, 0, tzinfo=vn_tz),
            deposit_paid_at=datetime(2026, 12, 19, 9, 6, 0, tzinfo=vn_tz),
            status=OrderStatus.PROCESSING.value,
            payment_status=PaymentStatus.DEPOSIT_PAID.value,
        )
        # 3. Đơn hoàn hàng đã cọc ngày 19/12 → vẫn đếm vào số đơn đã cọc, doanh thu = 0đ ở CẢ HAI trang
        o_ret = Order(
            order_code="DH304",
            customer_name="Khach C",
            customer_phone="0901000003",
            customer_address="HN",
            subtotal=Decimal("1000000"),
            shipping_fee=Decimal("0"),
            total_amount=Decimal("1000000"),
            requires_deposit=True,
            deposit_percentage=30,
            deposit_amount=Decimal("300000"),
            deposit_paid=Decimal("300000"),
            created_at=datetime(2026, 12, 19, 10, 0, 0, tzinfo=vn_tz),
            deposit_paid_at=datetime(2026, 12, 19, 10, 5, 0, tzinfo=vn_tz),
            status=OrderStatus.RETURNED.value,
            payment_status=PaymentStatus.DEPOSIT_PAID.value,
        )
        # 4. Hai đơn ngoài (product_id=None) cùng SĐT và tổng tiền nhưng KHÁC tên SP → không gộp nhầm
        o_ext1 = Order(
            order_code="DH305",
            customer_name="Khach D",
            customer_phone="0901000004",
            customer_address="HN",
            subtotal=Decimal("500000"),
            shipping_fee=Decimal("0"),
            total_amount=Decimal("500000"),
            requires_deposit=True,
            deposit_percentage=20,
            deposit_amount=Decimal("100000"),
            deposit_paid=Decimal("100000"),
            order_channel="nanoai",
            created_at=datetime(2026, 12, 19, 11, 0, 0, tzinfo=vn_tz),
            deposit_paid_at=datetime(2026, 12, 19, 11, 5, 0, tzinfo=vn_tz),
            status=OrderStatus.PROCESSING.value,
            payment_status=PaymentStatus.DEPOSIT_PAID.value,
        )
        o_ext2 = Order(
            order_code="DH306",
            customer_name="Khach D",
            customer_phone="0901000004",
            customer_address="HN",
            subtotal=Decimal("500000"),
            shipping_fee=Decimal("0"),
            total_amount=Decimal("500000"),
            requires_deposit=True,
            deposit_percentage=20,
            deposit_amount=Decimal("100000"),
            deposit_paid=Decimal("100000"),
            order_channel="nanoai",
            created_at=datetime(2026, 12, 19, 11, 10, 0, tzinfo=vn_tz),
            deposit_paid_at=datetime(2026, 12, 19, 11, 15, 0, tzinfo=vn_tz),
            status=OrderStatus.PROCESSING.value,
            payment_status=PaymentStatus.DEPOSIT_PAID.value,
        )
        # 5. Đơn chờ đặt cọc tạo ngày 19/12 → tính vào total_orders/total_revenue, không vào deposited
        o_wait = Order(
            order_code="DH307",
            customer_name="Khach E",
            customer_phone="0901000005",
            customer_address="HN",
            subtotal=Decimal("800000"),
            shipping_fee=Decimal("30000"),
            total_amount=Decimal("830000"),
            requires_deposit=True,
            deposit_amount=Decimal("240000"),
            deposit_paid=Decimal("0"),
            created_at=datetime(2026, 12, 19, 12, 0, 0, tzinfo=vn_tz),
            deposit_paid_at=None,
            status=OrderStatus.WAITING_DEPOSIT.value,
            payment_status=PaymentStatus.PENDING.value,
        )

        db.add_all([o_cross, o_dup1, o_dup2, o_ret, o_ext1, o_ext2, o_wait])
        db.commit()

        db.add_all(
            [
                _item(o_cross, product_id=101, unit="370500"),
                _item(o_dup1, product_id=102, unit="2000000"),
                _item(o_dup2, product_id=102, unit="2000000"),
                _item(o_ret, product_id=103, unit="1000000"),
                OrderItem(
                    order_id=o_ext1.id,
                    product_id=None,
                    product_name="Áo sơ mi trắng",
                    unit_price=Decimal("500000"),
                    quantity=1,
                    total_price=Decimal("500000"),
                ),
                OrderItem(
                    order_id=o_ext2.id,
                    product_id=None,
                    product_name="Quần tây đen",
                    unit_price=Decimal("500000"),
                    quantity=1,
                    total_price=Decimal("500000"),
                ),
                _item(o_wait, product_id=104, unit="800000"),
            ]
        )
        db.commit()

        stats = AdminOrderStats(**get_order_stats(db, on_date=day))
        sheet = load_profit_sheet(db, day, day)

        # Đơn đã cọc: o_cross + 1*(o_dup1/2) + o_ret + o_ext1 + o_ext2 = 5 đơn
        # Doanh thu đã cọc: 370.500 + 2.000.000 + 0 + 500.000 + 500.000 = 3.370.500 đ
        assert stats.deposited_orders == 5
        assert sheet["order_count"] == 5
        assert stats.deposited_revenue == Decimal("3370500")
        assert Decimal(str(sheet["revenue_vnd"])) == Decimal("3370500")
        assert sum(row.revenue for row in stats.deposit_percent_breakdown) == stats.deposited_revenue
        assert stats.total_orders == 6
        assert stats.total_revenue == Decimal("4170500")
        assert stats.returned_orders == 1

    finally:
        db.close()


def test_external_synced_partner_orders_only_in_purchase_management():
    """Đơn đồng bộ từ shop đối tác ngoài (Gudo.vn / NanoAI) không hiện ở mục Đơn hàng & Chi phí/lợi nhuận, chỉ hiện ở Quản lý đơn đặt và gửi."""
    from datetime import timedelta

    from app.crud.order import get_orders_admin_paginated
    from app.models.ad_spend import AdSpendOrderCost, AdSpendSettings
    from app.models.category import Category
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
            EmsShippingRecord.__table__,
            AdSpendSettings.__table__,
            AdSpendOrderCost.__table__,
        ],
    )
    TestingSessionLocal = sessionmaker(bind=engine)
    db = TestingSessionLocal()
    vn = timezone(timedelta(hours=7))
    day = "2026-12-19"
    at = datetime(2026, 12, 19, 10, 0, tzinfo=vn)

    try:
        own_web = Order(
            order_code="DH9001",
            order_channel="web",
            external_source_id=None,
            customer_name="Khách 188",
            customer_phone="0901111111",
            customer_address="HN",
            subtotal=Decimal("1000000"),
            total_amount=Decimal("1000000"),
            requires_deposit=True,
            deposit_percentage=30,
            deposit_amount=Decimal("300000"),
            deposit_paid=Decimal("300000"),
            deposit_paid_at=at,
            status=OrderStatus.PROCESSING.value,
            payment_status=PaymentStatus.DEPOSIT_PAID.value,
            fulfillment_source="china",
            created_at=at,
        )
        own_zalo = Order(
            order_code="DH9002",
            order_channel="zalo",
            external_source_id=None,
            customer_name="Khách Zalo 188",
            customer_phone="0902222222",
            customer_address="HN",
            subtotal=Decimal("600000"),
            total_amount=Decimal("600000"),
            requires_deposit=True,
            deposit_percentage=30,
            deposit_amount=Decimal("180000"),
            deposit_paid=Decimal("180000"),
            deposit_paid_at=at,
            status=OrderStatus.PROCESSING.value,
            payment_status=PaymentStatus.DEPOSIT_PAID.value,
            fulfillment_source="china",
            created_at=at,
        )
        gudo_synced = Order(
            order_code="DH9003",
            order_channel="nanoai",
            external_source_id=1,
            external_ref="gudo-ext-1",
            customer_name="Khách Gudo",
            customer_phone="0903333333",
            customer_address="HCM",
            subtotal=Decimal("3600000"),
            total_amount=Decimal("3600000"),
            requires_deposit=True,
            deposit_percentage=30,
            deposit_amount=Decimal("1080000"),
            deposit_paid=Decimal("1080000"),
            deposit_paid_at=at,
            status=OrderStatus.PROCESSING.value,
            payment_status=PaymentStatus.DEPOSIT_PAID.value,
            fulfillment_source="china",
            created_at=at,
        )
        db.add_all([own_web, own_zalo, gudo_synced])
        db.commit()

        # 1. Mục «Đơn hàng» (/admin/orders): KHÔNG có đơn Gudo
        items_all, total_all = get_orders_admin_paginated(db)
        assert {o.order_code for o in items_all} == {"DH9001", "DH9002"}
        assert total_all == 2

        items_dep, total_dep = get_orders_admin_paginated(db, preset="deposited_no_ems")
        assert {o.order_code for o in items_dep} == {"DH9001", "DH9002"}
        assert total_dep == 2

        stats = AdminOrderStats(**get_order_stats(db, on_date=day))
        assert stats.total_orders == 2
        assert stats.deposited_orders == 2
        assert stats.total_revenue == Decimal("1600000")
        assert stats.deposited_no_ems_orders == 2

        rec_orders = summarize_deposited_without_ems(db, "deposited_no_ems")
        assert rec_orders["order_count"] == 2
        assert rec_orders["order_total"] == Decimal("1600000")

        # 2. Mục «Chi phí và lợi nhuận»: KHÔNG cộng đơn Gudo
        sheet = load_profit_sheet(db, day, day)
        assert sheet["order_count"] == 2
        assert Decimal(str(sheet["revenue_vnd"])) == Decimal("1600000")

        # 3. Mục «Quản lý đơn đặt và gửi»: CÓ đủ đơn Gudo + đơn 188
        items_unshipped, total_unshipped = get_orders_admin_paginated(db, preset="awaiting_ship")
        assert {o.order_code for o in items_unshipped} == {"DH9001", "DH9002", "DH9003"}
        assert total_unshipped == 3

        items_flag, total_flag = get_orders_admin_paginated(db, include_external_synced=True)
        assert {o.order_code for o in items_flag} == {"DH9001", "DH9002", "DH9003"}
        assert total_flag == 3

        items_stage, total_stage = get_orders_admin_paginated(db, purchase_stage="all_orders")
        assert {o.order_code for o in items_stage} == {"DH9001", "DH9002", "DH9003"}
        assert total_stage == 3

        rec_unshipped = summarize_deposited_without_ems(db, "awaiting_ship")
        assert rec_unshipped["order_count"] == 3
        assert rec_unshipped["order_total"] == Decimal("5200000")
    finally:
        db.close()
