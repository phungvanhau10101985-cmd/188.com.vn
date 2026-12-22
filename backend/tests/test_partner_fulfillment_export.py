"""Test cổng đồng bộ ngược đơn đã gửi & trạng thái xử lý (188 → NanoAI)."""
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.models.category import Category
from app.models.external_order_source import ExternalOrderSource
from app.models.order import Order, OrderItem, OrderStatus
from app.models.order_shipment import EmsShippingRecord, OrderShipmentEvent
from app.models.product import Product
from app.services import external_order_sync as sync_svc
from app.services import partner_fulfillment_export as out_svc

SOURCE_URL = "https://nanoai.vn/api/shop-orders/export/ox_GAn3VlF7E9pdS7ITq47655zO3WJnhjb7"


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


def _seed_source_and_order(db):
    src = ExternalOrderSource(
        name="gudo.vn",
        kind="nanoai",
        url=SOURCE_URL,
        enabled=True,
        shop_name="gudo.vn",
    )
    out_svc.ensure_outbound_token(src)
    db.add(src)
    db.commit()

    row = {
        "id": "05fabe20-02b3-4a7f-8e28-5453a049a338",
        "order_code": "GUDOVN37",
        "status": "deposit_paid",
        "created_at": "2026-12-16T03:10:00Z",
        "updated_at": "2026-12-16T03:15:00Z",
        "deposit_paid_at": "2026-12-16T03:15:00Z",
        "customer": {"name": "Nguyễn Ngọc Kiều Anh", "phone": "0916281713", "address": "Hà Nội", "note": None},
        "currency": "VND",
        "subtotal": 646000,
        "shipping_fee": 0,
        "discount_amount": 0,
        "total_amount": 646000,
        "deposit_paid": 193800,
        "remaining_amount": 452200,
        "fulfillment_source": "china",
        "items": [
            {
                "id": "d530094a-46f3-4a55-8d27-da35034dd457",
                "sku": "Ci0870",
                "name": "Giày bóng đá trẻ em",
                "image": "https://img/ci0870.jpg",
                "color": "Trắng",
                "size": "33",
                "quantity": 1,
                "unit_price": 646000,
                "total_price": 646000,
                "source_url": "https://detail.1688.com/offer/883050966011.html",
            }
        ],
    }
    sync_svc.upsert_remote_order(db, src, row)
    db.commit()
    order = db.query(Order).filter(Order.external_source_id == src.id).one()
    return src, order


def test_build_push_url():
    assert (
        out_svc.build_push_url_from_source_url(SOURCE_URL + "?page=1")
        == "https://nanoai.vn/api/shop-orders/export/ox_GAn3VlF7E9pdS7ITq47655zO3WJnhjb7/fulfillment-sync"
    )
    assert out_svc.build_push_url_from_source_url("") is None


def test_fulfillment_stages_and_export_portal(db):
    src, order = _seed_source_and_order(db)
    it = order.items[0]

    assert out_svc.compute_fulfillment_stage(order) == "need_purchase"
    assert out_svc.extract_partner_order_code(order) == "GUDOVN37"

    it.tq_order_no = "TQ123"
    it.purchased_at = datetime.now(timezone.utc)
    assert out_svc.compute_fulfillment_stage(order) == "purchased"

    it.tq_tracking_no = "YT999"
    assert out_svc.compute_fulfillment_stage(order) == "in_transit_cn"

    it.received_at = datetime.now(timezone.utc)
    assert out_svc.compute_fulfillment_stage(order) == "arrived_vn"

    order.admin_tags = ",đang đóng hàng,"
    assert out_svc.compute_fulfillment_stage(order) == "packing"

    it.purchase_status = "out_of_stock"
    assert out_svc.compute_fulfillment_stage(order) == "out_of_stock"
    it.purchase_status = ""

    # Giả lập đã bấm gửi hàng EMS
    now = datetime.now(timezone.utc)
    order.status = OrderStatus.SHIPPING
    order.tracking_number = "H19122601"
    order.shipping_provider = "EMS"
    order.shipped_at = now
    order.shipping_weight_grams = 850
    ems = EmsShippingRecord(
        reference_code="H19122601",
        recipient_label="Nguyễn Ngọc Kiều Anh shop188 " + order.order_code,
        product_code="CI0870",
        order_code=order.order_code,
        order_id=order.id,
        order_status="shipping",
        tracking_number_saved="H19122601",
        ems_tracking_code="EB123456789VN",
        ems_reference_code="H19122601",
        ems_status="Đã nhận gửi",
        ems_phase="posted",
        cod_amount=452200,
        import_source_filename="HÀNG GỬI NGÀY 19-12-2026 - ĐỢT 1 (1 ĐƠN).xlsx",
    )
    db.add(ems)
    db.commit()

    page = out_svc.export_partner_fulfillment_page(db, src.outbound_token, only_shipped=True)
    assert page["success"] is True
    assert page["contract"] == out_svc.FULFILLMENT_SYNC_CONTRACT
    assert page["pagination"]["total_records"] == 1
    rec = page["data"][0]
    assert rec["external_order_id"] == "05fabe20-02b3-4a7f-8e28-5453a049a338"
    assert rec["partner_order_code"] == "GUDOVN37"
    assert rec["fulfillment_stage"] == "shipping"
    assert rec["cod_amount"] == 452200
    assert rec["ems"]["reference_code"] == "H19122601"
    assert rec["ems"]["ems_tracking_code"] == "EB123456789VN"
    assert rec["ems"]["weight_grams"] == 850
    assert rec["items"][0]["tq_order_no"] == "TQ123"
    assert rec["items"][0]["tq_tracking_no"] == "YT999"

    # Tắt cổng → 403
    src.outbound_enabled = False
    db.commit()
    with pytest.raises(out_svc.PartnerFulfillmentExportError) as ei:
        out_svc.export_partner_fulfillment_page(db, src.outbound_token)
    assert ei.value.status_code == 403

    # Token sai → 404
    with pytest.raises(out_svc.PartnerFulfillmentExportError) as ei2:
        out_svc.export_partner_fulfillment_page(db, "fs_invalid_token_12345678901234567890")
    assert ei2.value.status_code == 404


def test_push_orders_to_partner_sync(db):
    src, order = _seed_source_and_order(db)
    order.status = OrderStatus.SHIPPING
    order.tracking_number = "H19122602"
    order.shipped_at = datetime.now(timezone.utc)
    db.commit()

    sent = []

    def fake_post(url, payload):
        sent.append((url, payload))
        return 200, '{"success": true}'

    res = out_svc.push_orders_to_partner_sync(db, [order.id], post_fn=fake_post)
    assert res["pushed"] == 1 and res["sources"] == 1 and not res["errors"]
    assert len(sent) == 1
    assert sent[0][0].endswith("/fulfillment-sync")
    assert sent[0][1]["contract"] == out_svc.FULFILLMENT_SYNC_CONTRACT
    assert sent[0][1]["data"][0]["external_order_id"] == "05fabe20-02b3-4a7f-8e28-5453a049a338"
    assert sent[0][1]["data"][0]["fulfillment_stage"] == "shipping"
    db.refresh(src)
    assert src.last_push_ok is True and src.last_push_at is not None

    # Lỗi HTTP ghi nhận last_push_ok = False
    res_err = out_svc.push_orders_to_partner_sync(db, [order.id], post_fn=lambda u, p: (502, "bad gateway"))
    assert res_err["pushed"] == 0 and len(res_err["errors"]) == 1
    db.refresh(src)
    assert src.last_push_ok is False and "502" in (src.last_push_error or "")


def _remote_row(order, status):
    return {
        "id": order.external_ref,
        "order_code": "GUDOVN37",
        "status": status,
        "created_at": "2026-12-16T03:10:00Z",
        "updated_at": "2026-12-21T06:00:00Z",
        "deposit_paid_at": "2026-12-16T03:15:00Z",
        "customer": {"name": "Nguyễn Ngọc Kiều Anh", "phone": "0916281713", "address": "Hà Nội", "note": None},
        "deposit_paid": 193800,
        "fulfillment_source": "china",
        "items": [
            {
                "id": "d530094a-46f3-4a55-8d27-da35034dd457",
                "sku": "Ci0870",
                "name": "Giày bóng đá trẻ em",
                "color": "Trắng",
                "size": "33",
                "quantity": 1,
                "unit_price": 646000,
                "total_price": 646000,
            }
        ],
    }


def test_shop_self_shipped_order_is_flagged_once(db):
    """Shop tự gửi đơn (NanoAI shipping) trong khi 188 chưa gửi → gắn tag cảnh báo, không mua trùng."""
    src, order = _seed_source_and_order(db)
    assert sync_svc.upsert_remote_order(db, src, _remote_row(order, "shipping")) == "updated"
    db.commit()
    db.refresh(order)
    assert sync_svc.SHOP_SELF_SHIPPED_TAG in (order.admin_tags or "")
    assert "Shop báo đơn GUDOVN37 đã tự gửi" in (order.admin_notes or "")
    assert order.status != OrderStatus.CANCELLED
    # Gọi lại (pull/push lặp) không gắn/ghi chú trùng
    assert sync_svc.upsert_remote_order(db, src, _remote_row(order, "delivered")) == "unchanged"
    db.commit()
    db.refresh(order)
    assert (order.admin_notes or "").count("Shop báo đơn") == 1


def test_remote_shipping_after_188_dispatch_is_not_flagged(db):
    """188 đã gửi (chỉ có bản ghi EMS) → NanoAI phản chiếu shipping không bị coi là shop tự gửi."""
    src, order = _seed_source_and_order(db)
    db.add(
        EmsShippingRecord(
            reference_code="H22122601",
            recipient_label="Khách shop188",
            order_code=order.order_code,
            order_id=order.id,
            order_status="shipping",
            tracking_number_saved="H22122601",
            ems_phase="posted",
        )
    )
    db.commit()
    assert sync_svc.upsert_remote_order(db, src, _remote_row(order, "shipping")) == "unchanged"
    db.refresh(order)
    assert sync_svc.SHOP_SELF_SHIPPED_TAG not in (order.admin_tags or "")


def test_push_is_split_into_batches(db, monkeypatch):
    src, order = _seed_source_and_order(db)
    row2 = {**_remote_row(order, "deposit_paid"), "id": "uuid-order-2", "order_code": "GUDOVN38"}
    sync_svc.upsert_remote_order(db, src, row2)
    db.commit()
    ids = [o.id for o in db.query(Order).filter(Order.external_source_id == src.id).all()]
    assert len(ids) == 2
    monkeypatch.setattr(out_svc, "PUSH_BATCH_SIZE", 1)
    sent = []
    res = out_svc.push_orders_to_partner_sync(db, ids, post_fn=lambda u, p: (sent.append(p), (200, "{}"))[1])
    assert res["pushed"] == 2 and not res["errors"]
    assert [len(p["data"]) for p in sent] == [1, 1]

    # Một lô lỗi → ghi nhận lỗi, lô còn lại vẫn đẩy
    calls = iter([(200, "{}"), (500, "boom")])
    res2 = out_svc.push_orders_to_partner_sync(db, ids, post_fn=lambda u, p: next(calls))
    assert res2["pushed"] == 1 and len(res2["errors"]) == 1
    db.refresh(src)
    assert src.last_push_ok is False and "500" in (src.last_push_error or "")


def test_partner_order_notify_triggers_pull(db):
    src, _ = _seed_source_and_order(db)
    ran = []
    out = out_svc.handle_partner_order_notify(db, src.outbound_token, runner=ran.append, background=False)
    assert out["accepted"] is True and out["queued"] == "started"
    assert ran == [src.id]

    with pytest.raises(out_svc.PartnerFulfillmentExportError) as e404:
        out_svc.handle_partner_order_notify(db, "fs_wrong_token_000000000000000000000", runner=ran.append, background=False)
    assert e404.value.status_code == 404

    src.enabled = False
    db.commit()
    with pytest.raises(out_svc.PartnerFulfillmentExportError) as e403:
        out_svc.handle_partner_order_notify(db, src.outbound_token, runner=ran.append, background=False)
    assert e403.value.status_code == 403
    assert ran == [src.id]


def test_enqueue_source_sync_coalesces_bursts():
    runs = []

    def runner(sid):
        runs.append(sid)
        if len(runs) == 1:
            # Báo dồn trong lúc đang kéo → gộp thành đúng 1 lượt bù
            assert out_svc.enqueue_source_sync(sid, runner=runner, background=False) is False
            assert out_svc.enqueue_source_sync(sid, runner=runner, background=False) is False

    assert out_svc.enqueue_source_sync(987654, runner=runner, background=False) is True
    assert runs == [987654, 987654]
    assert out_svc._notify_state[987654] == {"running": False, "pending": False}


def test_merged_parcel_ems_match_and_enriched_item_snapshots(db):
    src = ExternalOrderSource(
        name="gudo.vn",
        kind="nanoai",
        url=SOURCE_URL,
        enabled=True,
        shop_name="gudo.vn",
    )
    out_svc.ensure_outbound_token(src)
    db.add(src)
    db.commit()

    base_row = {
        "status": "deposit_paid",
        "created_at": "2026-12-16T03:10:00Z",
        "updated_at": "2026-12-16T03:15:00Z",
        "deposit_paid_at": "2026-12-16T03:15:00Z",
        "customer": {"name": "Khách Ghép", "phone": "0916281713", "address": "Hà Nội", "note": None},
        "currency": "VND",
        "subtotal": 646000,
        "shipping_fee": 0,
        "discount_amount": 0,
        "total_amount": 646000,
        "deposit_paid": 100000,
        "remaining_amount": 546000,
        "fulfillment_source": "china",
        "items": [
            {
                "id": "line-1",
                "sku": "Ci0870",
                "name": "Giày bóng đá trẻ em rất dài — Đỏ, Xanh, Vàng",
                "image": "https://img/ci0870.jpg",
                "color": "Đỏ",
                "size": "33",
                "quantity": 1,
                "unit_price": 646000,
                "total_price": 646000,
                "source_url": "https://detail.1688.com/offer/883050966011.html",
                "shop_name_chinese": "广州体育用品厂",
                "weight": "0.95kg",
                "category_l3": "giày bóng đá trẻ em",
            }
        ],
    }
    sync_svc.upsert_remote_order(db, src, {**base_row, "id": "uuid-order-1", "order_code": "GUDOVN101"})
    sync_svc.upsert_remote_order(db, src, {**base_row, "id": "uuid-order-2", "order_code": "GUDOVN102"})
    db.commit()

    o1 = db.query(Order).filter(Order.external_ref == "uuid-order-1").one()
    o2 = db.query(Order).filter(Order.external_ref == "uuid-order-2").one()

    # Kiểm tra 3 snapshot trường làm giàu từ NanoAI
    assert o1.items[0].shop_name_chinese == "广州体育用品厂"
    assert o1.items[0].short_ems_name == "giày bóng đá trẻ em"
    assert o1.items[0].product_weight_grams == 950
    assert o1.auto_weight_grams == 950

    # Giả lập 2 đơn ghép chung 1 kiện EMS (EmsShippingRecord chỉ gắn order_id=o1.id)
    now = datetime.now(timezone.utc)
    for o in (o1, o2):
        o.status = OrderStatus.SHIPPING
        o.tracking_number = "H19122699"
        o.shipping_provider = "EMS"
        o.shipped_at = now
    db.add(
        EmsShippingRecord(
            reference_code="H19122699",
            recipient_label="Khách Ghép shop188",
            product_code="CI0870",
            order_code=o1.order_code,
            order_id=o1.id,
            order_status="shipping",
            tracking_number_saved="H19122699",
            ems_tracking_code="EB999888777VN",
            ems_reference_code="H19122699",
            ems_status="Đang vận chuyển",
            ems_phase="in_transit",
            cod_amount=1092000,
        )
    )
    db.commit()

    page = out_svc.export_partner_fulfillment_page(db, src.outbound_token, only_shipped=True)
    by_ext = {r["external_order_id"]: r for r in page["data"]}
    assert by_ext["uuid-order-1"]["ems"]["ems_tracking_code"] == "EB999888777VN"
    # Đơn thứ 2 trong kiện ghép cũng phải nhận đầy đủ mã EMS thật!
    assert by_ext["uuid-order-2"]["ems"]["ems_tracking_code"] == "EB999888777VN"
    assert by_ext["uuid-order-2"]["ems"]["ems_phase"] == "in_transit"
