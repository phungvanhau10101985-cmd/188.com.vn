from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal

from sqlalchemy import func
from sqlalchemy.orm import Session

from app import crud
from app.models.order import Order, OrderStatus
from app.models.order_shipment import EmsShippingRecord
from app.services import affiliate_wallet as affiliate_svc
from app.services.ems_cod_status import is_cod_settlement_paid
from app.services.ems_shipment_import import (
    extract_warehouse_sku_from_ems_label,
    looks_like_recipient_not_sku,
)

_VN_TZ = timezone(timedelta(hours=7))
TimelineGranularity = Literal["year", "month", "week", "day"]
_TIMELINE_GRANULARITIES = frozenset({"year", "month", "week", "day"})
_TIMELINE_DEFAULT_LIMITS: dict[str, int] = {
    "year": 20,
    "month": 36,
    "week": 52,
    "day": 90,
}

_EMS_DELIVERED_PHASES = frozenset({"delivered", "cod_collected", "cod_settled"})
_EMS_IN_TRANSIT_PHASES = frozenset({"posted", "in_transit", "out_for_delivery"})

DeliveryBucket = Literal["return_pending_shop", "return_shop_received", "delivered", "in_transit", "pending"]
CodBucket = Literal["paid", "returned_unpaid", "delivered_unpaid", "in_transit_unpaid", "pending_unpaid"]

RETURN_PENDING_SHOP_LABEL = "Đơn hoàn chưa trả shop"
RETURN_SHOP_RECEIVED_LABEL = "Đơn hoàn đã trả shop"


def _is_shop_return_received(*, order_status: str | None) -> bool:
    return (order_status or "").strip().lower() == OrderStatus.RETURNED.value


def shipment_qualifies_as_shop_return(
    *,
    ems_status: str | None,
    ems_phase: str | None = None,
    cod_settlement_status: str | None = None,
) -> bool:
    """EMS đang báo hoàn trên đúng vận đơn — không phải giao thành công, chưa trả COD cho shop."""
    if is_cod_settlement_paid(cod_settlement_status):
        return False
    if _is_delivered(ems_phase=ems_phase, ems_status=ems_status):
        return False
    return _is_ems_return_pending_shop(ems_status=ems_status)


def is_ems_record_shop_return_received(record: EmsShippingRecord) -> bool:
    """Admin đã xác nhận nhận hoàn đúng vận đơn này.

    Không lấy theo order_status của đơn shop (một đơn có nhiều mã EMS).
    Bỏ vận đơn đã giao thành công và vận đơn EMS đã trả COD.
    """
    if getattr(record, "shop_return_received_at", None) is None:
        return False
    return shipment_qualifies_as_shop_return(
        ems_status=record.ems_status,
        ems_phase=record.ems_phase,
        cod_settlement_status=record.cod_settlement_status,
    )


def clear_inherited_shop_return_stamp(record: EmsShippingRecord) -> bool:
    """Gỡ cờ hoàn gắn nhầm từ trạng thái đơn shop sang vận đơn đã giao / đã trả COD."""
    if getattr(record, "shop_return_received_at", None) is None:
        return False
    if is_ems_record_shop_return_received(record):
        return False
    record.shop_return_received_at = None
    if (record.sync_message or "").strip() == RETURN_SHOP_RECEIVED_LABEL:
        record.sync_message = None
    return True


def _is_ems_return_pending_shop(*, ems_status: str | None) -> bool:
    """EMS đã duyệt / báo hoàn — hàng chưa về shop (đơn shop chưa RETURNED)."""
    text = (ems_status or "").lower()
    if not text:
        return False
    markers = (
        "phát hoàn",
        "chuyển hoàn",
        "hoàn cho người gửi",
        "từ chối nhận hàng",
        "return to sender",
        "returned",
    )
    return any(m in text for m in markers)


def return_to_shop_label(
    *,
    order_status: str | None,
    ems_status: str | None,
    shop_return_received_at: Any = None,
    ems_phase: str | None = None,
    cod_settlement_status: str | None = None,
) -> str | None:
    """Nhãn hoàn theo từng vận đơn. Trạng thái đơn shop không kéo các mã EMS khác."""
    del order_status
    qualifies = shipment_qualifies_as_shop_return(
        ems_status=ems_status,
        ems_phase=ems_phase,
        cod_settlement_status=cod_settlement_status,
    )
    if not qualifies:
        return None
    if shop_return_received_at is not None:
        return RETURN_SHOP_RECEIVED_LABEL
    return RETURN_PENDING_SHOP_LABEL


def _is_delivered(*, ems_phase: str | None, ems_status: str | None) -> bool:
    phase = (ems_phase or "").strip().lower()
    if phase in _EMS_DELIVERED_PHASES:
        return True
    text = (ems_status or "").lower()
    compact = text.replace(" ", "")
    if "[cod]đãthutiền" in compact or "đãthutiềnbưutá" in compact:
        return True
    if "[cod]trảtiền" in compact or "trảtiềnchongườigửi" in compact:
        return True
    return "phát thành công" in text and "phát hoàn" not in text


def _is_in_transit(*, ems_phase: str | None, ems_status: str | None) -> bool:
    phase = (ems_phase or "").strip().lower()
    if phase in _EMS_IN_TRANSIT_PHASES:
        return True
    text = (ems_status or "").lower()
    markers = ("vận chuyển", "giao bưu tá", "đến bưu cục", "chấp nhận gửi", "out for delivery")
    return any(m in text for m in markers)


def _delivery_bucket(record: EmsShippingRecord) -> DeliveryBucket:
    if is_ems_record_shop_return_received(record):
        return "return_shop_received"
    if _is_ems_return_pending_shop(ems_status=record.ems_status):
        return "return_pending_shop"
    if _is_delivered(ems_phase=record.ems_phase, ems_status=record.ems_status):
        return "delivered"
    if is_cod_settlement_paid(record.cod_settlement_status):
        return "delivered"
    if _is_in_transit(ems_phase=record.ems_phase, ems_status=record.ems_status):
        return "in_transit"
    return "pending"


def _has_cod(record: EmsShippingRecord) -> bool:
    try:
        return record.cod_amount is not None and int(record.cod_amount) > 0
    except (TypeError, ValueError):
        return False


def _record_cod_amount(record: EmsShippingRecord) -> int:
    try:
        return max(0, int(record.cod_amount or 0))
    except (TypeError, ValueError):
        return 0


def _is_cod_paid(record: EmsShippingRecord) -> bool:
    """EMS đã trả tiền thu hộ về shop — file đối soát, xác nhận trả đủ, hoặc duyệt thủ công."""
    return is_cod_settlement_paid(record.cod_settlement_status)


MANUAL_COD_CONFIRM_WAIT_DAYS = 30


def _as_vn_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        local = _to_vn_datetime(value)
        return local.date() if local else None
    if isinstance(value, date):
        return value
    return None


def _cod_manual_anchor_date(record: EmsShippingRecord) -> tuple[date | None, str | None]:
    """Ngày tính 1 tháng: ngày phát EMS nếu có, không thì ngày nhập vận đơn."""
    delivered = _as_vn_date(getattr(record, "ems_delivered_at", None))
    if delivered is not None:
        return delivered, "delivered"
    if _delivery_bucket(record) == "delivered":
        imported = _as_vn_date(getattr(record, "created_at", None))
        if imported is not None:
            return imported, "imported"
    return None, None


def cod_manual_review_meta(record: EmsShippingRecord) -> dict[str, Any]:
    """Cờ ô lý do / nút duyệt thủ công cho đơn giao OK mà EMS chưa trả COD."""
    reason = (getattr(record, "cod_unpaid_reason", None) or "").strip()
    confirmed_at = getattr(record, "cod_manual_confirmed_at", None)
    stored_delivered = _as_vn_date(getattr(record, "ems_delivered_at", None))
    anchor, basis = _cod_manual_anchor_date(record)
    note_enabled = (
        confirmed_at is None
        and _has_cod(record)
        and not _is_cod_paid(record)
        and _delivery_bucket(record) == "delivered"
    )
    eligible = False
    hint: str | None = None
    if note_enabled and anchor is not None:
        eligible_on = anchor + timedelta(days=MANUAL_COD_CONFIRM_WAIT_DAYS)
        when = anchor.strftime("%d/%m/%Y")
        open_on = eligible_on.strftime("%d/%m/%Y")
        if basis == "imported":
            age_line = f"Chưa có ngày phát từ EMS. Tính 1 tháng từ ngày nhập vận đơn {when}."
        else:
            age_line = f"Giao thành công ngày {when}."
        if _vn_today() < eligible_on:
            hint = f"{age_line} Nút xác nhận thủ công mở từ {open_on}."
        elif not reason:
            hint = f"{age_line} Đã đủ 1 tháng chưa trả COD — lưu lý do để hiện nút xác nhận thủ công."
        else:
            eligible = True
            hint = f"{age_line} Đã đủ 1 tháng chưa trả COD. Có thể xác nhận thủ công đã trả COD."
    elif note_enabled:
        hint = "Chưa xác định ngày giao. Lưu lý do; nút xác nhận thủ công mở khi đủ 1 tháng."
    confirmed_iso = None
    if confirmed_at is not None and hasattr(confirmed_at, "isoformat"):
        confirmed_iso = confirmed_at.isoformat()
    return {
        "cod_unpaid_reason": reason or None,
        "cod_manual_confirmed_at": confirmed_iso,
        "ems_delivered_at": stored_delivered.isoformat() if stored_delivered else None,
        "cod_unpaid_note_enabled": note_enabled,
        "cod_manual_confirm_eligible": eligible,
        "cod_manual_confirm_hint": hint,
    }


def _record_cod_paid_date(record: EmsShippingRecord) -> date | None:
    """Ngày EMS trả COD về shop (từ file đối soát)."""
    paid = record.cod_paid_date
    if paid is None:
        return None
    if isinstance(paid, datetime):
        local = _to_vn_datetime(paid)
        return local.date() if local else None
    if isinstance(paid, date):
        return paid
    return None


def _record_cod_paid_amount(record: EmsShippingRecord) -> int:
    """Số tiền EMS đã trả shop (ưu tiên cod_paid_amount)."""
    try:
        return max(0, int(record.cod_paid_amount or record.cod_amount or 0))
    except (TypeError, ValueError):
        return 0


def _cod_paid_period_key(paid_date: date, granularity: TimelineGranularity) -> str:
    local_dt = datetime(paid_date.year, paid_date.month, paid_date.day, tzinfo=_VN_TZ)
    return _timeline_period_key(local_dt, granularity)


def _record_shop_return_received_date(record: EmsShippingRecord) -> date | None:
    """Ngày admin xác nhận shop đã nhận hoàn — không dùng ngày import EMS."""
    if not is_ems_record_shop_return_received(record):
        return None
    at = getattr(record, "shop_return_received_at", None)
    if at is not None:
        if isinstance(at, datetime):
            local = _to_vn_datetime(at)
            return local.date() if local else None
        if isinstance(at, date):
            return at
    # Chỉ có order_status=returned, chưa có mốc thời gian riêng → dùng updated_at
    local = _to_vn_datetime(record.updated_at)
    return local.date() if local else None


def _cod_bucket(record: EmsShippingRecord, delivery: DeliveryBucket) -> CodBucket | None:
    if not _has_cod(record):
        return None
    if _is_cod_paid(record):
        return "paid"
    if delivery in ("return_pending_shop", "return_shop_received"):
        return "returned_unpaid"
    if delivery == "delivered":
        return "delivered_unpaid"
    if delivery == "in_transit":
        return "in_transit_unpaid"
    return "pending_unpaid"


def get_shipping_operations_stats(db: Session) -> dict[str, Any]:
    """Thống kê theo bảng EMS — các nhóm loại trừ lẫn nhau, cộng đúng tổng dòng."""
    records = db.query(EmsShippingRecord).all()

    delivery_counts: dict[DeliveryBucket, int] = {
        "return_pending_shop": 0,
        "return_shop_received": 0,
        "delivered": 0,
        "in_transit": 0,
        "pending": 0,
    }
    cod_counts: dict[CodBucket, int] = {
        "paid": 0,
        "returned_unpaid": 0,
        "delivered_unpaid": 0,
        "in_transit_unpaid": 0,
        "pending_unpaid": 0,
    }
    cod_delivered_unpaid_total = 0
    cod_in_transit_unpaid_total = 0
    cod_paid_total = 0
    cod_returned_unpaid_total = 0
    cod_pending_unpaid_total = 0
    cod_manual_confirmed_count = 0
    cod_manual_confirmed_total = 0
    cod_edited_count = 0
    cod_edited_total = 0
    total_cod_sum = 0
    total_cod_amount = 0
    delivery_cod_totals: dict[DeliveryBucket, int] = {
        "return_pending_shop": 0,
        "return_shop_received": 0,
        "delivered": 0,
        "in_transit": 0,
        "pending": 0,
    }
    shop_linked_count = 0
    shop_return_received_count = 0
    freight_unsettled_count = 0

    for record in records:
        delivery = _delivery_bucket(record)
        delivery_counts[delivery] += 1
        cod_amt = _record_cod_amount(record)
        total_cod_sum += cod_amt
        delivery_cod_totals[delivery] += cod_amt
        if _has_cod(record):
            total_cod_amount += cod_amt

        if getattr(record, "cod_edited_at", None) is not None:
            cod_edited_count += 1
            cod_edited_total += cod_amt

        if record.order_id is not None:
            shop_linked_count += 1
        if is_ems_record_shop_return_received(record):
            shop_return_received_count += 1

        if (
            record.freight_settled_at is None
            and (record.ems_tracking_code or "").strip()
            and delivery not in ("return_pending_shop", "return_shop_received")
        ):
            freight_unsettled_count += 1

        cod_bucket = _cod_bucket(record, delivery)
        if cod_bucket is None:
            continue
        cod_counts[cod_bucket] += 1
        if cod_bucket == "delivered_unpaid":
            cod_delivered_unpaid_total += cod_amt
        elif cod_bucket == "in_transit_unpaid":
            cod_in_transit_unpaid_total += cod_amt
        elif cod_bucket == "returned_unpaid":
            cod_returned_unpaid_total += cod_amt
        elif cod_bucket == "pending_unpaid":
            cod_pending_unpaid_total += cod_amt
        elif cod_bucket == "paid":
            cod_paid_total += int(record.cod_paid_amount or cod_amt)

        if getattr(record, "cod_manual_confirmed_at", None) is not None:
            cod_manual_confirmed_count += 1
            cod_manual_confirmed_total += _record_cod_paid_amount(record)

    total_ems_records = len(records)
    total_with_cod = sum(cod_counts.values())

    shop_shipping_orders = int(
        db.query(func.count(Order.id)).filter(Order.status == OrderStatus.SHIPPING.value).scalar() or 0
    )
    shop_delivered_orders = int(
        db.query(func.count(Order.id))
        .filter(Order.status.in_((OrderStatus.DELIVERED.value, OrderStatus.COMPLETED.value)))
        .scalar()
        or 0
    )
    shop_returned_orders = int(
        db.query(func.count(Order.id)).filter(Order.status == OrderStatus.RETURNED.value).scalar() or 0
    )

    return {
        "total_ems_records": total_ems_records,
        "total_with_cod": total_with_cod,
        "in_transit_count": delivery_counts["in_transit"],
        "delivered_count": delivery_counts["delivered"],
        "returned_count": delivery_counts["return_pending_shop"],
        "return_shop_received_count": delivery_counts["return_shop_received"],
        "pending_status_count": delivery_counts["pending"],
        "cod_in_transit_unpaid_count": cod_counts["in_transit_unpaid"],
        "cod_delivered_unpaid_count": cod_counts["delivered_unpaid"],
        "cod_paid_count": cod_counts["paid"],
        "cod_manual_confirmed_count": cod_manual_confirmed_count,
        "cod_manual_confirmed_total": cod_manual_confirmed_total,
        "cod_edited_count": cod_edited_count,
        "cod_edited_total": cod_edited_total,
        "cod_returned_unpaid_count": cod_counts["returned_unpaid"],
        "cod_pending_unpaid_count": cod_counts["pending_unpaid"],
        "cod_in_transit_unpaid_total": cod_in_transit_unpaid_total,
        "cod_delivered_unpaid_total": cod_delivered_unpaid_total,
        "cod_paid_total": cod_paid_total,
        "cod_returned_unpaid_total": cod_returned_unpaid_total,
        "cod_pending_unpaid_total": cod_pending_unpaid_total,
        "total_cod_sum": total_cod_sum,
        "total_cod_amount": total_cod_amount,
        "in_transit_cod_total": delivery_cod_totals["in_transit"],
        "delivered_cod_total": delivery_cod_totals["delivered"],
        "returned_cod_total": delivery_cod_totals["return_pending_shop"],
        "return_shop_received_cod_total": delivery_cod_totals["return_shop_received"],
        "pending_cod_total": delivery_cod_totals["pending"],
        "shop_linked_count": shop_linked_count,
        "shop_return_received_count": shop_return_received_count,
        "freight_unsettled_count": freight_unsettled_count,
        "shop_shipping_orders": shop_shipping_orders,
        "shop_delivered_orders": shop_delivered_orders,
        "shop_returned_orders": shop_returned_orders,
        # Legacy aliases
        "shipping_orders": delivery_counts["in_transit"],
        "delivered_success_orders": delivery_counts["delivered"],
        "returned_orders": shop_return_received_count,
        # returned_count = EMS hoàn, chưa shop xác nhận; shop_return_received_count = shop đã nhận hoàn
        "cod_success_unpaid_count": cod_counts["delivered_unpaid"],
        "cod_success_unpaid_total": cod_delivered_unpaid_total,
        "cod_success_paid_count": cod_counts["paid"],
        "cod_success_paid_total": cod_paid_total,
        "shipping_cod_unpaid_count": cod_counts["in_transit_unpaid"],
    }


def _to_vn_datetime(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(_VN_TZ)


def _vn_today() -> date:
    return datetime.now(_VN_TZ).date()


def _parse_iso_date(value: str | None) -> date | None:
    text = (value or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError as exc:
        raise ValueError(f"Ngày không hợp lệ: {value}") from exc


def _month_bounds(year: int, month: int) -> tuple[date, date]:
    start = date(year, month, 1)
    if month == 12:
        end = date(year, 12, 31)
    else:
        end = date(year, month + 1, 1) - timedelta(days=1)
    return start, end


_TIMELINE_PRESETS = frozenset({"this_week", "last_week", "this_month", "last_month"})


def _resolve_timeline_filter(
    *,
    preset: str | None = None,
    year: int | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
) -> tuple[date | None, date | None, str | None]:
    key = (preset or "").strip().lower()
    if key:
        if key not in _TIMELINE_PRESETS:
            raise ValueError("preset phải là this_week, last_week, this_month hoặc last_month.")
        today = _vn_today()
        if key == "this_week":
            start = today - timedelta(days=today.weekday())
            end = start + timedelta(days=6)
            return start, end, f"Tuần này ({start.strftime('%d/%m')} – {end.strftime('%d/%m/%Y')})"
        if key == "last_week":
            this_monday = today - timedelta(days=today.weekday())
            start = this_monday - timedelta(days=7)
            end = start + timedelta(days=6)
            return start, end, f"Tuần trước ({start.strftime('%d/%m')} – {end.strftime('%d/%m/%Y')})"
        if key == "this_month":
            start, end = _month_bounds(today.year, today.month)
            return start, end, f"Tháng này ({today.month:02d}/{today.year})"
        prev_year = today.year - 1 if today.month == 1 else today.year
        prev_month = 12 if today.month == 1 else today.month - 1
        start, end = _month_bounds(prev_year, prev_month)
        return start, end, f"Tháng trước ({prev_month:02d}/{prev_year})"

    if year is not None:
        y = int(year)
        if y < 1970 or y > 2100:
            raise ValueError("Năm không hợp lệ.")
        start = date(y, 1, 1)
        end = date(y, 12, 31)
        return start, end, str(y)

    parsed_from = _parse_iso_date(date_from) if date_from else None
    parsed_to = _parse_iso_date(date_to) if date_to else None
    if parsed_from or parsed_to:
        start = parsed_from or parsed_to
        end = parsed_to or parsed_from
        assert start is not None and end is not None
        if start > end:
            start, end = end, start
        if start == end:
            return start, end, start.strftime("%d/%m/%Y")
        return start, end, f"{start.strftime('%d/%m/%Y')} – {end.strftime('%d/%m/%Y')}"

    return None, None, None


def _record_import_date(record: EmsShippingRecord) -> date | None:
    local_dt = _to_vn_datetime(record.created_at or record.updated_at)
    return local_dt.date() if local_dt else None


def _record_timeline_period_key(record: EmsShippingRecord, granularity: TimelineGranularity) -> str | None:
    local_dt = _to_vn_datetime(record.created_at or record.updated_at)
    if local_dt is None:
        return None
    return _timeline_period_key(local_dt, granularity)


def _timeline_period_key(local_dt: datetime, granularity: TimelineGranularity) -> str:
    if granularity == "year":
        return f"{local_dt.year:04d}"
    if granularity == "month":
        return f"{local_dt.year:04d}-{local_dt.month:02d}"
    if granularity == "week":
        iso = local_dt.isocalendar()
        return f"{iso.year:04d}-W{iso.week:02d}"
    return local_dt.date().isoformat()


def _timeline_period_bounds(
    period_key: str,
    granularity: TimelineGranularity,
) -> tuple[date, date, str]:
    if granularity == "year":
        year = int(period_key)
        start = date(year, 1, 1)
        end = date(year, 12, 31)
        return start, end, str(year)

    if granularity == "month":
        year_s, month_s = period_key.split("-", 1)
        year = int(year_s)
        month = int(month_s)
        start = date(year, month, 1)
        if month == 12:
            end = date(year, 12, 31)
        else:
            end = date(year, month + 1, 1) - timedelta(days=1)
        return start, end, f"{month:02d}/{year}"

    if granularity == "week":
        year_s, week_s = period_key.split("-W", 1)
        year = int(year_s)
        week = int(week_s)
        start = date.fromisocalendar(year, week, 1)
        end = date.fromisocalendar(year, week, 7)
        return start, end, f"Tuần {week:02d}/{year}"

    day = date.fromisoformat(period_key)
    return day, day, day.strftime("%d/%m/%Y")


def _empty_timeline_bucket() -> dict[str, Any]:
    return {
        "total": 0,
        "in_transit_count": 0,
        "delivered_count": 0,
        "returned_count": 0,
        "return_shop_received_count": 0,
        "pending_status_count": 0,
        "total_cod_sum": 0,
        "in_transit_cod_total": 0,
        "delivered_cod_total": 0,
        "returned_cod_total": 0,
        "return_shop_received_cod_total": 0,
        "pending_cod_total": 0,
        "total_with_cod": 0,
        "cod_in_transit_unpaid_count": 0,
        "cod_in_transit_unpaid_total": 0,
        "cod_delivered_unpaid_count": 0,
        "cod_delivered_unpaid_total": 0,
        "cod_returned_unpaid_count": 0,
        "cod_returned_unpaid_total": 0,
        "cod_paid_count": 0,
        "total_cod_amount": 0,
        "cod_paid_total": 0,
    }


def _accumulate_timeline_bucket(bucket: dict[str, Any], record: EmsShippingRecord) -> None:
    delivery = _delivery_bucket(record)
    bucket["total"] += 1
    cod_amt = _record_cod_amount(record)
    bucket["total_cod_sum"] += cod_amt
    delivery_cod_field = {
        "return_pending_shop": "returned_cod_total",
        "return_shop_received": "return_shop_received_cod_total",
        "delivered": "delivered_cod_total",
        "in_transit": "in_transit_cod_total",
        "pending": "pending_cod_total",
    }[delivery]
    bucket[delivery_cod_field] += cod_amt

    delivery_field = {
        "return_pending_shop": "returned_count",
        "return_shop_received": "return_shop_received_count",
        "delivered": "delivered_count",
        "in_transit": "in_transit_count",
        "pending": "pending_status_count",
    }[delivery]
    bucket[delivery_field] += 1

    cod_bucket = _cod_bucket(record, delivery)
    if cod_bucket is None:
        return
    bucket["total_with_cod"] += 1
    bucket["total_cod_amount"] += cod_amt
    if cod_bucket == "paid":
        bucket["cod_paid_count"] += 1
        try:
            bucket["cod_paid_total"] += int(record.cod_paid_amount or cod_amt)
        except (TypeError, ValueError):
            bucket["cod_paid_total"] += cod_amt
    elif cod_bucket == "delivered_unpaid":
        bucket["cod_delivered_unpaid_count"] += 1
        bucket["cod_delivered_unpaid_total"] += cod_amt
    elif cod_bucket == "in_transit_unpaid":
        bucket["cod_in_transit_unpaid_count"] += 1
        bucket["cod_in_transit_unpaid_total"] += cod_amt
    elif cod_bucket == "returned_unpaid":
        bucket["cod_returned_unpaid_count"] += 1
        bucket["cod_returned_unpaid_total"] += cod_amt


def get_shipping_timeline_stats(
    db: Session,
    *,
    granularity: str = "month",
    limit: int | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    preset: str | None = None,
    year: int | None = None,
) -> dict[str, Any]:
    """Thống kê vận đơn EMS theo thời gian import (created_at, múi giờ VN)."""
    key = (granularity or "month").strip().lower()
    if key not in _TIMELINE_GRANULARITIES:
        raise ValueError("granularity phải là year, month, week hoặc day.")

    filter_start, filter_end, filter_label = _resolve_timeline_filter(
        preset=preset,
        year=year,
        date_from=date_from,
        date_to=date_to,
    )

    max_items = limit if limit is not None else _TIMELINE_DEFAULT_LIMITS[key]
    max_items = max(1, min(int(max_items), 200))

    records = db.query(EmsShippingRecord).order_by(EmsShippingRecord.created_at.desc()).all()
    available_years: set[int] = set()
    grouped: dict[str, dict[str, Any]] = {}

    for record in records:
        rec_date = _record_import_date(record)
        if rec_date is None:
            continue
        available_years.add(rec_date.year)
        if filter_start and rec_date < filter_start:
            continue
        if filter_end and rec_date > filter_end:
            continue

        local_dt = _to_vn_datetime(record.created_at or record.updated_at)
        if local_dt is None:
            continue
        period_key = _timeline_period_key(local_dt, key)  # type: ignore[arg-type]
        if period_key not in grouped:
            grouped[period_key] = _empty_timeline_bucket()
        _accumulate_timeline_bucket(grouped[period_key], record)

    sorted_keys = sorted(grouped.keys(), reverse=True)[:max_items]
    items: list[dict[str, Any]] = []
    totals = _empty_timeline_bucket()

    for period_key in sorted_keys:
        bucket = grouped[period_key]
        start, end, label = _timeline_period_bounds(period_key, key)  # type: ignore[arg-type]
        item = {
            "period_key": period_key,
            "period_label": label,
            "period_start": start.isoformat(),
            "period_end": end.isoformat(),
            **bucket,
        }
        items.append(item)
        for field in totals:
            totals[field] += int(bucket.get(field) or 0)

    return {
        "granularity": key,
        "timezone": "Asia/Ho_Chi_Minh",
        "date_field": "created_at",
        "limit": max_items,
        "filter_from": filter_start.isoformat() if filter_start else None,
        "filter_to": filter_end.isoformat() if filter_end else None,
        "filter_label": filter_label,
        "preset": (preset or "").strip().lower() or None,
        "year": int(year) if year is not None else None,
        "available_years": sorted(available_years, reverse=True),
        "items": items,
        "totals": totals,
    }


def _empty_received_timeline_bucket() -> dict[str, Any]:
    return {
        "cod_received_count": 0,
        "cod_received_total": 0,
        "return_received_count": 0,
        "return_received_cod_total": 0,
    }


def get_shipping_received_timeline_stats(
    db: Session,
    *,
    granularity: str = "month",
    limit: int | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    preset: str | None = None,
    year: int | None = None,
) -> dict[str, Any]:
    """Thống kê thực nhận theo từng vận đơn (mã tham chiếu shop hoặc mã EMS).

    COD theo ngày EMS trả, hoàn theo ngày admin nhận. Không gộp theo mã đơn shop.
    """
    key = (granularity or "month").strip().lower()
    if key not in _TIMELINE_GRANULARITIES:
        raise ValueError("granularity phải là year, month, week hoặc day.")

    filter_start, filter_end, filter_label = _resolve_timeline_filter(
        preset=preset,
        year=year,
        date_from=date_from,
        date_to=date_to,
    )

    max_items = limit if limit is not None else _TIMELINE_DEFAULT_LIMITS[key]
    max_items = max(1, min(int(max_items), 200))

    records = db.query(EmsShippingRecord).all()
    available_years: set[int] = set()
    grouped: dict[str, dict[str, Any]] = {}

    for record in records:
        if _is_cod_paid(record):
            paid_date = _record_cod_paid_date(record)
            if paid_date is not None:
                available_years.add(paid_date.year)
                if not (filter_start and paid_date < filter_start) and not (
                    filter_end and paid_date > filter_end
                ):
                    period_key = _cod_paid_period_key(paid_date, key)  # type: ignore[arg-type]
                    if period_key not in grouped:
                        grouped[period_key] = _empty_received_timeline_bucket()
                    bucket = grouped[period_key]
                    bucket["cod_received_count"] += 1
                    bucket["cod_received_total"] += _record_cod_paid_amount(record)

        recv_date = _record_shop_return_received_date(record)
        if recv_date is not None:
            available_years.add(recv_date.year)
            if not (filter_start and recv_date < filter_start) and not (
                filter_end and recv_date > filter_end
            ):
                period_key = _cod_paid_period_key(recv_date, key)  # type: ignore[arg-type]
                if period_key not in grouped:
                    grouped[period_key] = _empty_received_timeline_bucket()
                bucket = grouped[period_key]
                bucket["return_received_count"] += 1
                bucket["return_received_cod_total"] += _record_cod_amount(record)

    sorted_keys = sorted(grouped.keys(), reverse=True)[:max_items]
    items: list[dict[str, Any]] = []
    totals = _empty_received_timeline_bucket()

    for period_key in sorted_keys:
        bucket = grouped[period_key]
        start, end, label = _timeline_period_bounds(period_key, key)  # type: ignore[arg-type]
        item = {
            "period_key": period_key,
            "period_label": label,
            "period_start": start.isoformat(),
            "period_end": end.isoformat(),
            **bucket,
        }
        items.append(item)
        for field in totals:
            totals[field] += int(bucket.get(field) or 0)

    return {
        "granularity": key,
        "timezone": "Asia/Ho_Chi_Minh",
        "date_field": "received",
        "limit": max_items,
        "filter_from": filter_start.isoformat() if filter_start else None,
        "filter_to": filter_end.isoformat() if filter_end else None,
        "filter_label": filter_label,
        "preset": (preset or "").strip().lower() or None,
        "year": int(year) if year is not None else None,
        "available_years": sorted(available_years, reverse=True),
        "items": items,
        "totals": totals,
    }


_OPS_BUCKET_LABELS: dict[str, str] = {
    "total": "Tổng vận đơn",
    "in_transit": "Đang giao",
    "delivered": "Giao thành công",
    "returned": "Đơn hoàn chưa trả shop",
    "return_pending_shop": "Đơn hoàn chưa trả shop",
    "return_shop_received": "Đơn hoàn đã trả shop",
    "pending": "Chưa rõ EMS",
    "has_cod": "Có COD",
    "cod_in_transit_unpaid": "COD đang giao · chưa trả",
    "cod_delivered_unpaid": "Giao OK · EMS chưa trả COD cho shop",
    "cod_paid": "COD EMS đã trả shop",
    "cod_manual_confirmed": "Đơn duyệt thủ công đã trả COD",
    "cod_edited": "Đơn sửa COD",
    "cod_received_in_period": "COD nhận trong kỳ",
    "cod_returned_unpaid": "COD hoàn · chưa trả",
    "cod_pending_unpaid": "COD chưa rõ trạng thái",
    "freight_unsettled": "Chưa đối soát cước",
    "shop_linked": "Ghép đơn shop",
    "shop_return_received": "Đơn hoàn đã trả shop",
    "shop_shipping": "Đơn shop đang giao",
}

_VALID_OPS_BUCKETS = frozenset(_OPS_BUCKET_LABELS.keys())


def _matches_ops_bucket(record: EmsShippingRecord, bucket: str) -> bool:
    delivery = _delivery_bucket(record)
    cod_bucket = _cod_bucket(record, delivery)

    if bucket == "total":
        return True
    if bucket == "in_transit":
        return delivery == "in_transit"
    if bucket == "delivered":
        return delivery == "delivered"
    if bucket == "returned" or bucket == "return_pending_shop":
        return delivery == "return_pending_shop"
    if bucket == "return_shop_received" or bucket == "shop_return_received":
        return is_ems_record_shop_return_received(record)
    if bucket == "pending":
        return delivery == "pending"
    if bucket == "has_cod":
        return cod_bucket is not None
    if bucket == "cod_in_transit_unpaid":
        return cod_bucket == "in_transit_unpaid"
    if bucket == "cod_delivered_unpaid":
        return cod_bucket == "delivered_unpaid"
    if bucket == "cod_paid":
        return cod_bucket == "paid"
    if bucket == "cod_manual_confirmed":
        return getattr(record, "cod_manual_confirmed_at", None) is not None
    if bucket == "cod_edited":
        return getattr(record, "cod_edited_at", None) is not None
    if bucket == "cod_received_in_period":
        return _is_cod_paid(record) and _record_cod_paid_date(record) is not None
    if bucket == "cod_returned_unpaid":
        return cod_bucket == "returned_unpaid"
    if bucket == "cod_pending_unpaid":
        return cod_bucket == "pending_unpaid"
    if bucket == "freight_unsettled":
        return (
            record.freight_settled_at is None
            and bool((record.ems_tracking_code or "").strip())
            and delivery not in ("return_pending_shop", "return_shop_received")
        )
    if bucket == "shop_linked":
        return record.order_id is not None
    if bucket == "shop_shipping":
        return (record.order_status or "").strip().lower() == OrderStatus.SHIPPING.value
    return False


def _sort_ops_bucket_records(records: list[EmsShippingRecord], bucket: str) -> list[EmsShippingRecord]:
    if bucket != "cod_manual_confirmed":
        return records

    def _stamp(record: EmsShippingRecord) -> float:
        at = getattr(record, "cod_manual_confirmed_at", None)
        if not isinstance(at, datetime):
            return 0.0
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        return at.timestamp()

    return sorted(records, key=lambda record: (_stamp(record), record.id or 0), reverse=True)


def list_timeline_bucket_records(
    db: Session,
    bucket: str,
    *,
    granularity: str = "week",
    period_key: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    preset: str | None = None,
    year: int | None = None,
    skip: int = 0,
    limit: int = 25,
) -> dict[str, Any]:
    from app.services.ems_shipment_import import _enrich_row_from_live_order, _record_to_dict

    key = (bucket or "").strip().lower()
    if key not in _VALID_OPS_BUCKETS:
        raise ValueError(f"Nhóm thống kê không hợp lệ: {bucket}")

    gran = (granularity or "week").strip().lower()
    if gran not in _TIMELINE_GRANULARITIES:
        raise ValueError("granularity phải là year, month, week hoặc day.")

    period = (period_key or "").strip() or None
    filter_start, filter_end, filter_label = _resolve_timeline_filter(
        preset=preset,
        year=year,
        date_from=date_from,
        date_to=date_to,
    )

    skip = max(0, int(skip or 0))
    limit = max(1, min(int(limit or 25), 100))

    records = (
        db.query(EmsShippingRecord)
        .order_by(EmsShippingRecord.updated_at.desc(), EmsShippingRecord.id.desc())
        .all()
    )
    matched: list[EmsShippingRecord] = []

    for record in records:
        rec_date = _record_import_date(record)
        if rec_date is None:
            continue
        if filter_start and rec_date < filter_start:
            continue
        if filter_end and rec_date > filter_end:
            continue
        if period:
            record_period = _record_timeline_period_key(record, gran)  # type: ignore[arg-type]
            if record_period != period:
                continue
        if _matches_ops_bucket(record, key):
            matched.append(record)

    matched = _sort_ops_bucket_records(matched, key)
    total = len(matched)
    page_records = matched[skip : skip + limit]
    rows = [_enrich_row_from_live_order(db, _record_to_dict(record)) for record in page_records]

    bucket_label = _OPS_BUCKET_LABELS[key]
    if period:
        _, _, period_label = _timeline_period_bounds(period, gran)  # type: ignore[arg-type]
        bucket_label = f"{bucket_label} — {period_label}"
    elif filter_label:
        bucket_label = f"{bucket_label} — {filter_label}"

    return {
        "ok": True,
        "bucket": key,
        "bucket_label": bucket_label,
        "period_key": period,
        "granularity": gran,
        "pagination": {
            "skip": skip,
            "limit": limit,
            "total": total,
            "filtered_total": total,
        },
        "rows": rows,
    }


def list_received_timeline_bucket_records(
    db: Session,
    bucket: str,
    *,
    granularity: str = "month",
    period_key: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    preset: str | None = None,
    year: int | None = None,
    skip: int = 0,
    limit: int = 25,
) -> dict[str, Any]:
    """Danh sách theo trục thực nhận (ngày EMS trả COD / ngày admin nhận hoàn)."""
    from app.services.ems_shipment_import import _enrich_row_from_live_order, _record_to_dict

    key = (bucket or "").strip().lower()
    if key not in ("cod_received_in_period", "shop_return_received", "return_shop_received"):
        raise ValueError(f"Nhóm thống kê thực nhận không hợp lệ: {bucket}")

    gran = (granularity or "month").strip().lower()
    if gran not in _TIMELINE_GRANULARITIES:
        raise ValueError("granularity phải là year, month, week hoặc day.")

    period = (period_key or "").strip() or None
    filter_start, filter_end, filter_label = _resolve_timeline_filter(
        preset=preset,
        year=year,
        date_from=date_from,
        date_to=date_to,
    )

    skip = max(0, int(skip or 0))
    limit = max(1, min(int(limit or 25), 100))

    records = (
        db.query(EmsShippingRecord)
        .order_by(EmsShippingRecord.updated_at.desc(), EmsShippingRecord.id.desc())
        .all()
    )
    matched: list[EmsShippingRecord] = []
    by_cod = key == "cod_received_in_period"

    for record in records:
        if by_cod:
            event_date = _record_cod_paid_date(record)
            if event_date is None or not _is_cod_paid(record):
                continue
        else:
            event_date = _record_shop_return_received_date(record)
            if event_date is None:
                continue
        if filter_start and event_date < filter_start:
            continue
        if filter_end and event_date > filter_end:
            continue
        if period and _cod_paid_period_key(event_date, gran) != period:  # type: ignore[arg-type]
            continue
        matched.append(record)

    total = len(matched)
    page_records = matched[skip : skip + limit]
    rows = [_enrich_row_from_live_order(db, _record_to_dict(record)) for record in page_records]

    labels = {
        "cod_received_in_period": "COD nhận trong kỳ",
        "shop_return_received": "Hoàn admin nhận trong kỳ",
        "return_shop_received": "Hoàn admin nhận trong kỳ",
    }
    bucket_label = labels[key]
    if period:
        _, _, period_label = _timeline_period_bounds(period, gran)  # type: ignore[arg-type]
        bucket_label = f"{bucket_label} — {period_label}"
    elif filter_label:
        bucket_label = f"{bucket_label} — {filter_label}"

    return {
        "ok": True,
        "bucket": key,
        "bucket_label": bucket_label,
        "period_key": period,
        "granularity": gran,
        "pagination": {
            "skip": skip,
            "limit": limit,
            "total": total,
            "filtered_total": total,
        },
        "rows": rows,
    }


def list_operations_bucket_records(
    db: Session,
    bucket: str,
    *,
    skip: int = 0,
    limit: int = 25,
) -> dict[str, Any]:
    from app.services.ems_shipment_import import _enrich_row_from_live_order, _record_to_dict

    key = (bucket or "").strip().lower()
    if key not in _VALID_OPS_BUCKETS:
        raise ValueError(f"Nhóm thống kê không hợp lệ: {bucket}")

    skip = max(0, int(skip or 0))
    limit = max(1, min(int(limit or 25), 100))

    records = (
        db.query(EmsShippingRecord)
        .order_by(EmsShippingRecord.updated_at.desc(), EmsShippingRecord.id.desc())
        .all()
    )
    matched = [record for record in records if _matches_ops_bucket(record, key)]
    matched = _sort_ops_bucket_records(matched, key)
    total = len(matched)
    page_records = matched[skip : skip + limit]
    rows = [_enrich_row_from_live_order(db, _record_to_dict(record)) for record in page_records]

    return {
        "ok": True,
        "bucket": key,
        "bucket_label": _OPS_BUCKET_LABELS[key],
        "pagination": {
            "skip": skip,
            "limit": limit,
            "total": total,
            "filtered_total": total,
        },
        "rows": rows,
    }


def edit_ems_record_cod(
    db: Session,
    record_id: int,
    *,
    cod_amount: int,
    note: str = "",
    admin_id: int | None = None,
) -> dict[str, Any]:
    """Sửa số tiền COD sau khi đơn đã ấn gửi EMS, đồng bộ ngược sang đơn shop & gắn tag «Sửa COD»."""
    from decimal import Decimal
    from sqlalchemy import or_ as sa_or
    from app.services.ems_shipment_import import _enrich_row_from_live_order, _record_to_dict
    from app.services.purchase_flow import COD_EDITED_TAG_KEY, COD_EDITED_TAG_NAME, tags_from_db, tags_to_db

    record = db.query(EmsShippingRecord).filter(EmsShippingRecord.id == int(record_id)).first()
    if record is None:
        raise ValueError("Không tìm thấy vận đơn EMS")
    new_cod = int(cod_amount)
    if new_cod < 0:
        raise ValueError("Số tiền COD phải >= 0")

    old_cod = int(record.cod_amount or 0)
    if getattr(record, "cod_original_amount", None) is None:
        record.cod_original_amount = old_cod
    now = datetime.now(timezone.utc)
    clean_note = (note or "").strip()[:500] or None
    record.cod_amount = new_cod
    record.cod_edited_at = now
    record.cod_edited_by_admin_id = admin_id
    record.cod_edit_note = clean_note

    # Tìm toàn bộ đơn shop gắn với vận đơn này (đơn lẻ hoặc đơn ghép chung mã H...)
    match_clauses = []
    if record.order_id is not None:
        match_clauses.append(Order.id == record.order_id)
    if (record.order_code or "").strip():
        match_clauses.append(func.upper(Order.order_code) == record.order_code.strip().upper())
    if (record.reference_code or "").strip():
        match_clauses.append(func.upper(func.coalesce(Order.tracking_number, "")) == record.reference_code.strip().upper())

    linked_orders: list[Order] = []
    if match_clauses:
        linked_orders = db.query(Order).filter(sa_or(*match_clauses)).all()

    partner_push_ids: list[int] = []
    note_line = f"[Sửa COD vận chuyển EMS] {old_cod:,} → {new_cod:,} đ".replace(",", ".")
    if clean_note:
        note_line += f" ({clean_note})"

    for idx, order in enumerate(linked_orders):
        cur_tags = tags_from_db(order.admin_tags)
        if not any(t.strip().lower() == COD_EDITED_TAG_KEY for t in cur_tags):
            cur_tags.append(COD_EDITED_TAG_NAME)
            order.admin_tags = tags_to_db(cur_tags)
        if len(linked_orders) == 1:
            dep = Decimal(str(order.deposit_paid or 0))
            dec_cod = Decimal(str(new_cod)).quantize(Decimal("0.01"))
            order.remaining_amount = dec_cod
            order.total_amount = (dep + dec_cod).quantize(Decimal("0.01"))
        order.admin_notes = "\n".join(p for p in [order.admin_notes, note_line] if p)
        order.updated_at = now
        if order.external_source_id and order.external_ref:
            partner_push_ids.append(order.id)

    db.commit()
    db.refresh(record)
    if partner_push_ids:
        try:
            from app.services import partner_fulfillment_export as partner_sync_svc

            partner_sync_svc.enqueue_partner_fulfillment_push(partner_push_ids)
        except Exception:
            pass
    return _enrich_row_from_live_order(db, _record_to_dict(record))


def find_ems_record_by_token(db: Session, token: str) -> EmsShippingRecord | None:
    """Tra cứu xem: mã EMS, mã tham chiếu hoặc mã đơn shop trên dòng EMS."""
    t = (token or "").strip().upper()
    if not t or len(t) < 3:
        return None
    for column in (
        EmsShippingRecord.ems_tracking_code,
        EmsShippingRecord.reference_code,
        EmsShippingRecord.ems_reference_code,
        EmsShippingRecord.order_code,
    ):
        record = db.query(EmsShippingRecord).filter(column.ilike(t)).first()
        if record:
            return record
    return None


def find_ems_record_by_ems_or_reference(db: Session, token: str) -> EmsShippingRecord | None:
    """Khớp vận đơn để tính hoàn / COD — chỉ mã EMS hoặc mã tham chiếu, không theo mã đơn."""
    t = (token or "").strip().upper()
    if not t or len(t) < 3:
        return None
    for column in (
        EmsShippingRecord.ems_tracking_code,
        EmsShippingRecord.reference_code,
        EmsShippingRecord.ems_reference_code,
    ):
        record = db.query(EmsShippingRecord).filter(column.ilike(t)).first()
        if record:
            return record
    return None


def _warehouse_sku_from_ems_record(record: EmsShippingRecord | None) -> str | None:
    """SKU từ cột H (product_code) — không dùng nhãn người nhận."""
    if record is None:
        return None
    raw = (getattr(record, "product_code", None) or "").strip()
    if not raw or looks_like_recipient_not_sku(raw):
        return None
    return extract_warehouse_sku_from_ems_label(raw)


def _ems_snapshot(record: EmsShippingRecord | None) -> dict[str, Any]:
    if record is None:
        return {"ems_status": None, "ems_phase": None, "ems_tracking_code": None}
    tracking = (record.ems_tracking_code or record.reference_code or "").strip() or None
    return {
        "ems_status": (record.ems_status or "").strip() or None,
        "ems_phase": (record.ems_phase or "").strip() or None,
        "ems_tracking_code": tracking,
    }


def _order_status_value(order: Order | None, *, record: EmsShippingRecord | None = None) -> str | None:
    if record is not None and is_ems_record_shop_return_received(record):
        return OrderStatus.RETURNED.value
    if order is not None:
        val = getattr(order.status, "value", order.status)
        if _is_shop_return_received(order_status=val):
            return OrderStatus.RETURNED.value
        if record is not None and record.order_status:
            return str(record.order_status).strip() or None
        return str(val).strip() if val else None
    if record is not None and record.order_status:
        return str(record.order_status).strip() or None
    return None


def _resolve_shop_return_context(
    db: Session,
    *,
    raw: str,
    code: Optional[str],
) -> tuple[Optional[EmsShippingRecord], Optional[Order], str]:
    """Ghép đúng một vận đơn từ mã EMS hoặc mã tham chiếu. Mã đơn chỉ để hiển thị."""
    del code
    token = (raw or "").strip()
    record = find_ems_record_by_ems_or_reference(db, token) if token else None
    order: Order | None = None
    display_code: str | None = None

    if record:
        display_code = (record.order_code or "").strip().upper() or None
        if record.order_id:
            order = db.query(Order).filter(Order.id == record.order_id).first()
        if not order and display_code:
            order = crud.order.get_order_by_code(db, display_code)

    return record, order, display_code or ""


def _shop_already_received_return(*, order: Order | None, record: EmsShippingRecord | None) -> bool:
    """Đã xác nhận trên đúng vận đơn này. Trạng thái đơn shop không thay cho vận đơn khác."""
    del order
    if record is not None and is_ems_record_shop_return_received(record):
        return True
    return False


def evaluate_shop_return_entry(
    db: Session,
    entry: dict[str, Any],
    seen_codes: dict[str, int],
) -> dict[str, Any]:
    """
    Đánh giá một dòng nhập — không ghi DB.
    Hai trạng thái chính: ready_to_confirm (EMS hoàn, shop chưa xác nhận) và already_returned.
    """
    row_number = int(entry.get("row_number") or 0)
    raw = str(entry.get("raw") or "").strip()
    code = (entry.get("order_code") or "").strip().upper() or None
    resolve_error = str(entry.get("resolve_error") or "").strip() or None

    def _row(**kwargs: Any) -> dict[str, Any]:
        base: dict[str, Any] = {
            "row_number": row_number,
            "raw": raw,
            "order_code": code,
            "order_id": None,
            "ems_status": None,
            "ems_phase": None,
            "ems_tracking_code": None,
            "order_status": None,
            "can_confirm": False,
            "can_show_warehouse": False,
            "warehouse_sku": None,
            "ems_record_id": None,
        }
        base.update(kwargs)
        return base

    if not raw:
        return _row(
            status="not_ready",
            message="Mã trống — nhập mã EMS hoặc mã tham chiếu.",
        )

    if resolve_error:
        return _row(
            status="not_found",
            message=resolve_error,
        )

    record, order, display_code = _resolve_shop_return_context(db, raw=raw, code=code)
    code = display_code or None
    dedupe_key = f"ems:{record.id}" if record is not None else raw.strip().upper()
    if dedupe_key in seen_codes:
        return _row(
            order_code=code or None,
            status="duplicate",
            message=f"Mã trùng trong danh sách (đã có ở dòng {seen_codes[dedupe_key]}).",
        )
    if dedupe_key:
        seen_codes[dedupe_key] = row_number
    snap = _ems_snapshot(record)
    order_status = _order_status_value(order, record=record)

    if _shop_already_received_return(order=order, record=record):
        return _row(
            order_code=code or None,
            order_id=order.id if order else None,
            order_status=order_status,
            status="already_returned",
            message="Shop đã xác nhận đã nhận hàng hoàn.",
            **snap,
        )

    if not record:
        return _row(
            order_code=code or None,
            status="not_ready",
            message="Không tìm thấy vận đơn — nhập mã EMS hoặc mã tham chiếu. Mã đơn shop chỉ để xem.",
        )

    if not _is_ems_return_pending_shop(ems_status=record.ems_status):
        ems_label = (record.ems_status or "").strip() or "—"
        return _row(
            order_code=code or None,
            order_id=order.id if order else record.order_id,
            order_status=order_status,
            status="not_ready",
            message=(
                f"EMS chưa báo đơn hoàn (hiện tại: «{ems_label}»). "
                "Chỉ xác nhận khi EMS đã phát hoàn / chuyển hoàn."
            ),
            **snap,
        )

    if order:
        err = validate_shop_return_confirm(order)
        # Đơn đã hoàn không chặn vận đơn khác cùng đơn — mỗi mã EMS / tham chiếu tính riêng.
        if err and err[0] != "already_returned":
            return _row(
                order_code=code,
                order_id=order.id,
                order_status=order_status,
                ems_record_id=record.id,
                status=err[0],
                message=err[1],
                **snap,
            )

    wh_sku = _warehouse_sku_from_ems_record(record)
    order_already = False
    if order is not None:
        status_val = getattr(order.status, "value", order.status)
        order_already = _is_shop_return_received(order_status=status_val)
    if order_already:
        msg = (
            "Vận đơn này chưa ghi nhận hoàn. Đơn shop đã hoàn từ mã khác — "
            "xác nhận chỉ tính mã EMS / mã tham chiếu này."
        )
    else:
        msg = "EMS đã báo đơn hoàn — shop chưa xác nhận, có thể xác nhận đã nhận hàng."
        if not order:
            msg += " (Chưa có đơn shop trên web — chỉ ghi nhận trên vận đơn EMS.)"
    return _row(
        order_code=code or None,
        order_id=order.id if order else record.order_id,
        order_status=order_status,
        ems_record_id=record.id,
        status="ready_to_confirm",
        message=msg,
        can_confirm=True,
        can_show_warehouse=True,
        warehouse_sku=wh_sku,
        **snap,
    )


def preview_shop_returns(
    db: Session,
    entries: list[dict[str, Any]],
    *,
    source: str = "preview",
) -> dict[str, Any]:
    """Tra cứu trạng thái — không xác nhận, không commit."""
    seen_codes: dict[str, int] = {}
    rows_out = [evaluate_shop_return_entry(db, entry, seen_codes) for entry in entries]
    rows_out.sort(key=lambda r: (int(r.get("row_number") or 0), str(r.get("order_code") or "")))
    confirmable = sum(1 for r in rows_out if r.get("can_confirm"))
    warehouse_eligible = sum(1 for r in rows_out if r.get("can_show_warehouse"))
    already_returned_count = sum(1 for r in rows_out if r["status"] == "already_returned")
    error_count = len(rows_out) - confirmable - already_returned_count
    return {
        "ok": True,
        "preview": True,
        "source": source,
        "total_rows": len(entries),
        "confirmed_count": 0,
        "confirmable_count": confirmable,
        "warehouse_eligible_count": warehouse_eligible,
        "error_count": error_count,
        "not_found_count": sum(1 for r in rows_out if r["status"] == "not_found"),
        "invalid_code_count": sum(1 for r in rows_out if r["status"] == "invalid_code"),
        "already_returned_count": sum(1 for r in rows_out if r["status"] == "already_returned"),
        "invalid_status_count": sum(1 for r in rows_out if r["status"] == "invalid_status"),
        "duplicate_count": sum(1 for r in rows_out if r["status"] == "duplicate"),
        "ems_not_return_count": sum(1 for r in rows_out if r["status"] == "ems_not_return"),
        "ems_not_linked_count": sum(1 for r in rows_out if r["status"] == "ems_not_linked"),
        "rows": rows_out,
        "warnings": [],
    }


def order_has_ems_return_marker(db: Session, order_id: int) -> bool:
    """Đơn có ít nhất một vận đơn EMS với trạng thái hoàn (EMS hoặc shop đã xác nhận)."""
    records = (
        db.query(EmsShippingRecord)
        .filter(EmsShippingRecord.order_id == order_id)
        .all()
    )
    if not records:
        return False
    return any(
        _is_ems_return_pending_shop(ems_status=r.ems_status)
        or is_ems_record_shop_return_received(r)
        for r in records
    )


def validate_shop_return_confirm(order: Order) -> tuple[str, str] | None:
    """Trả (mã lỗi, thông báo) hoặc None nếu được phép xác nhận."""
    status_val = getattr(order.status, "value", order.status)
    if status_val == OrderStatus.RETURNED.value:
        return "already_returned", "Shop đã xác nhận đã nhận hàng hoàn."
    if status_val == OrderStatus.CANCELLED.value:
        return "not_ready", "Đơn đã hủy — không thể xác nhận hoàn."
    return None


def _apply_order_return_fields(
    db: Session,
    order: Order,
    *,
    admin_id: int,
    note: str | None,
    now: datetime,
) -> None:
    """Cập nhật trạng thái đơn shop (affiliate, tồn). Không đụng vận đơn khác."""
    old_status = getattr(order.status, "value", order.status)
    order.status = OrderStatus.RETURNED.value
    order.returned_at = now
    if note:
        prefix = f"\n[Nhận hàng hoàn {now.strftime('%d/%m/%Y %H:%M')}] "
        order.admin_notes = ((order.admin_notes or "") + prefix + note.strip()).strip()
    order.processed_by = admin_id
    order.updated_at = now

    from app.services.warehouse_stock import sync_warehouse_stock_on_status_change

    sync_warehouse_stock_on_status_change(db, order, old_status, OrderStatus.RETURNED.value)
    affiliate_svc.handle_order_status_change(db, order, old_status, OrderStatus.RETURNED.value)


def _stamp_ems_shop_return(record: EmsShippingRecord, *, now: datetime) -> None:
    record.shop_return_received_at = now
    record.order_status = OrderStatus.RETURNED.value
    record.sync_message = RETURN_SHOP_RECEIVED_LABEL


def apply_shop_return_received_on_ems_record(
    db: Session,
    record: EmsShippingRecord,
    *,
    admin_id: int,
    note: str | None = None,
) -> None:
    """Ghi nhận đúng vận đơn đã khớp mã EMS / tham chiếu. Không kéo các vận đơn cùng mã đơn."""
    now = datetime.now()
    _stamp_ems_shop_return(record, now=now)
    if not record.order_id:
        return
    order = db.query(Order).filter(Order.id == record.order_id).first()
    if order is None or validate_shop_return_confirm(order) is not None:
        return
    _apply_order_return_fields(db, order, admin_id=admin_id, note=note, now=now)


def apply_shop_return_received_on_order(
    db: Session,
    order: Order,
    *,
    admin_id: int,
    note: str | None = None,
) -> None:
    """Xác nhận từ trang đơn — cập nhật đơn và mọi vận đơn đã gắn đơn đó."""
    now = datetime.now()
    _apply_order_return_fields(db, order, admin_id=admin_id, note=note, now=now)

    ems_records = (
        db.query(EmsShippingRecord)
        .filter(EmsShippingRecord.order_id == order.id)
        .all()
    )
    for record in ems_records:
        if not shipment_qualifies_as_shop_return(
            ems_status=record.ems_status,
            ems_phase=record.ems_phase,
            cod_settlement_status=record.cod_settlement_status,
        ):
            continue
        _stamp_ems_shop_return(record, now=now)


def bulk_confirm_shop_returns(
    db: Session,
    entries: list[dict[str, Any]],
    *,
    admin_id: int,
    note: str | None = None,
    source: str = "manual",
) -> dict[str, Any]:
    """
    entries: { row_number, raw, order_code? }
    Chỉ xác nhận dòng can_confirm (EMS đã báo hoàn).
    """
    rows_out: list[dict[str, Any]] = []
    seen_codes: dict[str, int] = {}
    to_confirm: list[tuple[dict[str, Any], dict[str, Any]]] = []

    for entry in entries:
        row = evaluate_shop_return_entry(db, entry, seen_codes)
        if row.get("can_confirm") and row.get("ems_record_id"):
            to_confirm.append((entry, row))
            continue
        rows_out.append(row)

    confirmed = 0
    for entry, row in to_confirm:
        record = (
            db.query(EmsShippingRecord)
            .filter(EmsShippingRecord.id == int(row["ems_record_id"]))
            .first()
        )
        if not record:
            rows_out.append({**row, "status": "not_ready", "can_confirm": False, "message": "Không tìm thấy vận đơn EMS."})
            continue
        apply_shop_return_received_on_ems_record(db, record, admin_id=admin_id, note=note)
        confirmed += 1
        code = (row.get("order_code") or record.order_code or "").strip().upper() or None
        snap = _ems_snapshot(record)
        rows_out.append(
            {
                "row_number": int(entry.get("row_number") or 0),
                "raw": str(entry.get("raw") or code or "").strip(),
                "order_code": code,
                "order_id": record.order_id,
                "ems_record_id": record.id,
                "order_status": OrderStatus.RETURNED.value,
                "status": "confirmed",
                "message": RETURN_SHOP_RECEIVED_LABEL,
                "can_confirm": False,
                **snap,
            }
        )

    if confirmed:
        db.commit()
        try:
            from app.services import partner_fulfillment_export as partner_sync_svc

            ret_order_ids = [
                int(r["order_id"])
                for r in rows_out
                if r.get("status") == "confirmed" and r.get("order_id") is not None
            ]
            if ret_order_ids:
                partner_sync_svc.enqueue_partner_fulfillment_push(ret_order_ids)
        except Exception:
            pass
    else:
        db.rollback()

    rows_out.sort(key=lambda r: (int(r.get("row_number") or 0), str(r.get("order_code") or "")))

    error_count = sum(1 for r in rows_out if r["status"] != "confirmed")
    confirmable_count = sum(1 for r in rows_out if r.get("can_confirm"))
    return {
        "ok": True,
        "preview": False,
        "source": source,
        "total_rows": len(entries),
        "confirmed_count": confirmed,
        "confirmable_count": confirmable_count,
        "error_count": error_count,
        "not_found_count": sum(1 for r in rows_out if r["status"] == "not_found"),
        "invalid_code_count": sum(1 for r in rows_out if r["status"] == "invalid_code"),
        "already_returned_count": sum(1 for r in rows_out if r["status"] == "already_returned"),
        "invalid_status_count": sum(1 for r in rows_out if r["status"] == "invalid_status"),
        "duplicate_count": sum(1 for r in rows_out if r["status"] == "duplicate"),
        "ems_not_return_count": sum(1 for r in rows_out if r["status"] == "ems_not_return"),
        "ems_not_linked_count": sum(1 for r in rows_out if r["status"] == "ems_not_linked"),
        "rows": rows_out,
        "warnings": [],
    }


def admin_approve_return_received(
    db: Session,
    order_id: int,
    *,
    admin_id: int,
    note: str | None = None,
) -> Order:
    order = db.query(Order).filter(Order.id == order_id).first()
    if not order:
        raise ValueError("Không tìm thấy đơn hàng.")

    err = validate_shop_return_confirm(order)
    if err:
        raise ValueError(err[1])

    apply_shop_return_received_on_order(db, order, admin_id=admin_id, note=note)
    db.commit()
    db.refresh(order)
    if order.external_source_id and order.external_ref:
        try:
            from app.services import partner_fulfillment_export as partner_sync_svc

            partner_sync_svc.enqueue_partner_fulfillment_push([order.id])
        except Exception:
            pass
    return order
