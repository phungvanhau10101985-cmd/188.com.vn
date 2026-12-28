"""Các truy vấn viết lại để hết nghẽn phải cho đúng kết quả của cách viết cũ."""
import itertools
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import and_, case, create_engine, exists, func, or_
from sqlalchemy.orm import sessionmaker

import app.models  # noqa: F401
from app.crud import personalized_feed as feed
from app.db.base import Base
from app.models.order import Order
from app.models.order_shipment import EmsShippingRecord as Ems
from app.models.product import Product
from app.services import pdp_outfit_suggestions as outfit
from app.services import purchase_flow as pf
from app.utils.ttl_cache import cache as ttl_cache


@pytest.fixture()
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(
        engine, tables=[Base.metadata.tables[n] for n in ("categories", "products", "orders", "ems_shipping_records")]
    )
    ttl_cache.invalidate_all()
    s = sessionmaker(bind=engine)()
    yield s
    s.close()
    ttl_cache.invalidate_all()


def _old_ems_exists(*conditions):
    return exists().where(
        or_(
            Ems.order_id == Order.id,
            and_(
                func.length(func.trim(func.coalesce(Ems.order_code, ""))) > 0,
                func.upper(Ems.order_code) == func.upper(Order.order_code),
            ),
            and_(
                func.length(func.trim(func.coalesce(Order.tracking_number, ""))) > 0,
                func.upper(func.coalesce(Ems.reference_code, "")) == func.upper(func.coalesce(Order.tracking_number, "")),
            ),
        ),
        *conditions,
    )


def test_ems_match_equals_old_exists(db):
    now = datetime.now(timezone.utc)
    combos = itertools.product(("DH{n}", "dh{n}"), (None, "", "  ", "H{n}", "h{n}"))
    for n, (code, tracking) in enumerate(combos, 1):
        db.add(Order(id=n, order_code=code.format(n=n), tracking_number=tracking and tracking.format(n=n),
                     customer_name="K", customer_phone="09", customer_address="HN", total_amount=Decimal(1), status="shipping"))
    rows = [
        dict(order_id=1), dict(order_id=None, order_code="dh2"), dict(order_id=None, order_code="  "),
        dict(order_id=None, order_code="", reference_code="h4"), dict(order_id=None, reference_code="H5"),
        dict(order_id=None, order_code=None, reference_code="  "), dict(order_id=999, order_code="DH9"),
    ]
    for i, kw in enumerate(rows, 1):
        kw.setdefault("reference_code", f"REF{i}")
        db.add(Ems(id=i, shop_return_received_at=now if i != 2 else None, cod_edited_at=now, **kw))
    db.commit()
    ids = lambda clause: sorted(r[0] for r in db.query(Order.id).filter(clause))  # noqa: E731
    for cond in (Ems.cod_edited_at.isnot(None), Ems.shop_return_received_at.isnot(None)):
        new, old = pf._has_ems_record(cond), _old_ems_exists(cond)
        assert ids(new) == ids(old) != []
        assert ids(~new) == ids(~old) != []  # NULL không được làm mất đơn khi phủ định


def test_tiered_feed_equals_old_case_ordering(db):
    cats, subs, shops = ("Giày", "Áo", None), ("Boot", "Polo", None), ("S1", "S2", None)
    combos = itertools.product(cats, subs, shops, (None, 0, 5, 9))
    for n, (c, s, shop, bought) in enumerate(combos, 1):
        db.add(Product(id=n, product_id=f"P{n}", name="x", price=1, category=c, subcategory=s, shop_name=shop,
                       purchases=bought, is_active=True))
    db.commit()
    tiers = [
        or_(and_(Product.category == "Giày", Product.subcategory == "Boot")),
        or_(Product.category == "Giày"),
        or_(func.lower(Product.shop_name) == "s1"),
    ]
    base = db.query(Product).filter(Product.is_active == True)  # noqa: E712
    old = [
        p.id
        for p in base.order_by(
            case((tiers[0], 3), (tiers[1], 2), (tiers[2], 1), else_=0).desc(),
            Product.purchases.desc().nullslast(),
            Product.id,
        )
    ]
    assert feed._tiered_page_ids(base, tiers, 0, 500) == old
    for skip, limit in ((0, 5), (5, 10), (30, 20), (100, 50), (200, 5)):
        assert feed._tiered_page_ids(base, tiers, skip, limit) == old[skip : skip + limit]


def test_outfit_candidates_are_shared_between_products(monkeypatch):
    calls = []

    def fake(_db, **kw):
        calls.append(kw)
        return {"products": [Product(id=i, name=f"SP{i}", price=1) for i in range(1, kw["limit"] + 1)]}

    ttl_cache.invalidate_all()
    monkeypatch.setattr(outfit.crud.product, "get_products", fake)
    first = outfit._listing_rows(None, "Thời trang Nữ", 1, filter_style_tag="Váy", limit=40)
    second = outfit._listing_rows(None, "Thời trang Nữ", 2, filter_style_tag="Váy", limit=60)
    assert [r.id for r in first] == list(range(2, 41))
    assert [r.id for r in second] == [1, *range(3, 61)]
    assert len(calls) == 1
    outfit._listing_rows(None, "Thời trang Nữ", 1, style="Thanh lịch", limit=40)
    outfit._listing_rows(None, "Thời trang Nữ", 1, style="Thanh lịch", limit=40)
    assert len(calls) == 3  # tìm theo từng SP thì không cache
    ttl_cache.invalidate_all()


def test_outfit_db_error_is_not_cached(monkeypatch):
    def boom(_db, **_kw):
        raise RuntimeError("db")

    class Db:
        def rollback(self):
            pass

    ttl_cache.invalidate_all()
    monkeypatch.setattr(outfit.crud.product, "get_products", boom)
    assert outfit._listing_rows(Db(), "Áo", 1, filter_style_tag="Váy") == []
    monkeypatch.setattr(outfit.crud.product, "get_products", lambda *_a, **_k: {"products": [Product(id=7, name="x")]})
    assert [r.id for r in outfit._listing_rows(Db(), "Áo", 1, filter_style_tag="Váy")] == [7]
    ttl_cache.invalidate_all()


def test_pool_full_waits_briefly_before_503(monkeypatch):
    from app.db import pool_self_heal, session

    used = iter([25, 25, 10])
    monkeypatch.setattr(session, "_POOL_FULL_POLL_SECONDS", 0.001)
    monkeypatch.setattr(pool_self_heal, "get_pool_usage_snapshot", lambda: {"checked_out": next(used), "pool_max": 25})
    assert session._storefront_pool_has_room() is True
    monkeypatch.setattr(session, "_POOL_FULL_GRACE_SECONDS", 0.01)
    monkeypatch.setattr(pool_self_heal, "get_pool_usage_snapshot", lambda: {"checked_out": 25, "pool_max": 25})
    assert session._storefront_pool_has_room() is False


def test_deadline_columns_keep_time_zone_on_postgres(monkeypatch):
    from app.db import migrations

    monkeypatch.setattr(migrations, "IS_POSTGRESQL", True)
    mapper = migrations.MigrationManager.__new__(migrations.MigrationManager)
    col = Order.__table__.c.deposit_offer_expires_at
    assert mapper._dialect_type_for_column(col).startswith("TIMESTAMP WITH TIME ZONE")

    class Conn:
        sql = []

        def execute(self, stmt):
            self.sql.append(str(stmt))

        def commit(self):
            pass

    naive, aware = type("T", (), {"timezone": False})(), type("T", (), {"timezone": True})()
    mapper._orders_deadlines_with_time_zone(
        Conn(),
        [
            {"name": "stock_hold_expires_at", "type": naive},
            {"name": "deposit_offer_expires_at", "type": aware},
            {"name": "returned_at", "type": naive},
        ],
    )
    assert len(Conn.sql) == 1 and "stock_hold_expires_at" in Conn.sql[0]


def test_blocking_search_endpoints_stay_off_the_event_loop():
    import asyncio

    from app.api.endpoints import filters, nanoai_search

    for fn in (nanoai_search.image_search, nanoai_search.text_search, filters.get_all_filters):
        assert not asyncio.iscoroutinefunction(fn)
