from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from app.crud.deposit_settings import apply_partial_deposit, round_deposit_thousand
from app.models.order import DepositType, Order, OrderStatus, Payment, PaymentStatus
from app.services.checkout_fulfillment import build_group_financial_plan
from app.services import sepay


@pytest.mark.parametrize(
    ("goods", "percent", "min_amount", "expected"),
    [
        (Decimal("828000"), 20, 100_000, Decimal("166000.00")),
        (Decimal("595840"), 20, 100_000, Decimal("120000.00")),
        (Decimal("400000"), 30, 100_000, Decimal("120000.00")),
        (Decimal("200000"), 30, 100_000, Decimal("100000.00")),
        (Decimal("80500"), 30, 100_000, Decimal("80500.00")),
        (Decimal("0"), 30, 100_000, Decimal("0.00")),
        (Decimal("2999999"), 10, 100_000, Decimal("300000.00")),
    ],
)
def test_apply_partial_deposit_rounds_up_to_thousand(goods, percent, min_amount, expected):
    assert apply_partial_deposit(goods, percent, min_amount) == expected


def test_round_deposit_thousand_handles_edge_values():
    assert round_deposit_thousand(Decimal("0")) == Decimal("0.00")
    assert round_deposit_thousand(Decimal("-500")) == Decimal("0.00")
    assert round_deposit_thousand(Decimal("165000.00")) == Decimal("165000.00")
    assert round_deposit_thousand(Decimal("165000.01")) == Decimal("166000.00")
    assert round_deposit_thousand(Decimal("165600")) == Decimal("166000.00")


def test_build_group_financial_plan_rounds_partial_but_keeps_full_exact():
    partial = build_group_financial_plan(
        [{"fulfillment_source": "china", "total_price": Decimal("828000"), "requires_deposit": True}],
        discount=Decimal("0"),
        shipping_fee=Decimal("0"),
        requested_deposit_type="percent_30",
        partial_percent=20,
        min_amount=100_000,
    )
    assert partial["deposit_amount"] == Decimal("166000.00")
    assert partial["remaining_amount"] == Decimal("662000.00")

    full = build_group_financial_plan(
        [{"fulfillment_source": "china", "total_price": Decimal("828500"), "requires_deposit": True}],
        discount=Decimal("0"),
        shipping_fee=Decimal("0"),
        requested_deposit_type="percent_100",
        partial_percent=20,
        min_amount=100_000,
    )
    assert full["deposit_amount"] == Decimal("828500")
    assert full["remaining_amount"] == Decimal("0")


def _make_order(
    *,
    order_id: int = 3172,
    order_code: str = "DH3172",
    total_amount: str = "828000",
    deposit_amount: str = "165600",
    deposit_type: DepositType = DepositType.PERCENT_30,
) -> Order:
    return Order(
        id=order_id,
        order_code=order_code,
        customer_name="Khach test",
        customer_phone="0900000000",
        customer_address="Ha Noi",
        total_amount=Decimal(total_amount),
        deposit_amount=Decimal(deposit_amount),
        deposit_type=deposit_type,
        status=OrderStatus.WAITING_DEPOSIT,
        payment_status=PaymentStatus.PENDING,
        requires_deposit=True,
    )


def _make_pending_payment(order: Order, amount: str | None = None) -> Payment:
    return Payment(
        id=3796,
        order_id=order.id,
        amount=Decimal(amount if amount is not None else str(order.deposit_amount)),
        payment_method="bank_transfer",
        payment_type="deposit_sepay",
        payment_status=PaymentStatus.PENDING,
        transaction_code=None,
        transfer_content=f"SEVQR {order.order_code}",
    )


def _stub_sepay_runtime(monkeypatch, order: Order, pending: Payment | None = None):
    monkeypatch.setattr(sepay.settings, "SEPAY_QR_ACCOUNT_NUMBER", "107000958284")
    monkeypatch.setattr(sepay.crud_payment, "find_payment_by_sepay_id", lambda *_args: None)
    monkeypatch.setattr(sepay, "resolve_order_from_sepay_payload", lambda *_args: order)
    monkeypatch.setattr(sepay, "_latest_pending_sepay_deposit_for_order", lambda *_args: pending)
    monkeypatch.setattr(sepay, "_find_matching_pending_sepay_deposit", lambda *_args: pending)
    monkeypatch.setattr(sepay.crud_order, "get_order", lambda _db, oid: order if oid == order.id else None)
    monkeypatch.setattr(sepay.crud_payment, "create_payment", lambda **_kwargs: MagicMock())
    monkeypatch.setattr(sepay.affiliate_svc, "grant_deposit_commission_for_order", lambda *_args: None)
    monkeypatch.setattr("app.services.order_shipment_timeline.ensure_shipment_timeline", lambda *_args: None)
    monkeypatch.setattr("app.services.warehouse_stock.reload_order_with_items", lambda *_args: order)
    monkeypatch.setattr("app.services.warehouse_stock.reserve_warehouse_stock_for_order", lambda *_args: None)


def _payload(order: Order, amount: int, sepay_id: int = 110879424) -> dict:
    return {
        "id": sepay_id,
        "gateway": "VietinBank",
        "accountNumber": "107000958284",
        "code": order.order_code,
        "content": f"CT DEN:REF123 Vietinbank;107000958284;SEVQR {order.order_code}",
        "transferType": "in",
        "transferAmount": amount,
        "referenceCode": "REF123",
    }


@pytest.mark.parametrize(
    ("transferred", "expected_remaining", "expected_status", "expected_pay_status"),
    [
        (165_000, Decimal("663000.00"), OrderStatus.DEPOSIT_PAID, PaymentStatus.DEPOSIT_PAID),
        (164_600, Decimal("663400.00"), OrderStatus.DEPOSIT_PAID, PaymentStatus.DEPOSIT_PAID),
        (170_000, Decimal("658000.00"), OrderStatus.DEPOSIT_PAID, PaymentStatus.DEPOSIT_PAID),
        (828_000, Decimal("0.00"), OrderStatus.CONFIRMED, PaymentStatus.PAID),
    ],
)
def test_sepay_partial_deposit_accepts_tolerance_and_overpayment(
    monkeypatch, transferred, expected_remaining, expected_status, expected_pay_status
):
    order = _make_order()
    pending = _make_pending_payment(order)
    _stub_sepay_runtime(monkeypatch, order, pending)
    db = MagicMock()

    result = sepay.apply_sepay_incoming_transfer(db, _payload(order, transferred))

    assert result == (True, "ok", order.id)
    assert order.deposit_paid == Decimal(str(transferred))
    assert order.remaining_amount == expected_remaining
    assert order.status == expected_status
    assert order.payment_status == expected_pay_status
    assert pending.amount == Decimal(str(transferred))
    assert pending.payment_status == PaymentStatus.PAID
    db.commit.assert_called_once()


@pytest.mark.parametrize("transferred", [164_500, 900_000])
def test_sepay_partial_deposit_rejects_out_of_range_amounts(monkeypatch, transferred):
    order = _make_order()
    pending = _make_pending_payment(order)
    _stub_sepay_runtime(monkeypatch, order, pending)
    monkeypatch.setattr(sepay, "_find_matching_pending_sepay_deposit", lambda *_args: None)
    db = MagicMock()

    result = sepay.apply_sepay_incoming_transfer(db, _payload(order, transferred))

    assert result == (False, "amount_mismatch", None)
    assert order.status == OrderStatus.WAITING_DEPOSIT
    assert pending.payment_status == PaymentStatus.PENDING
    db.commit.assert_not_called()


def test_sepay_full_payment_order_stays_strict(monkeypatch):
    order_ok = _make_order(
        order_id=3170,
        order_code="DH3170",
        total_amount="846000",
        deposit_amount="846000",
        deposit_type=DepositType.PERCENT_100,
    )
    pending_ok = _make_pending_payment(order_ok)
    _stub_sepay_runtime(monkeypatch, order_ok, pending_ok)
    db = MagicMock()
    assert sepay.apply_sepay_incoming_transfer(db, _payload(order_ok, 846_000)) == (True, "ok", order_ok.id)
    assert order_ok.status == OrderStatus.CONFIRMED
    assert order_ok.payment_status == PaymentStatus.PAID

    for short_amount in (845_400, 845_000):
        order_bad = _make_order(
            order_id=3170,
            order_code="DH3170",
            total_amount="846000",
            deposit_amount="846000",
            deposit_type=DepositType.PERCENT_100,
        )
        pending_bad = _make_pending_payment(order_bad)
        _stub_sepay_runtime(monkeypatch, order_bad, pending_bad)
        monkeypatch.setattr(sepay, "_find_matching_pending_sepay_deposit", lambda *_args: None)
        db_bad = MagicMock()
        assert sepay.apply_sepay_incoming_transfer(db_bad, _payload(order_bad, short_amount)) == (
            False,
            "amount_mismatch",
            None,
        )
        assert order_bad.status == OrderStatus.WAITING_DEPOSIT
        db_bad.commit.assert_not_called()
