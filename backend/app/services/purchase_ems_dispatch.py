"""
Đồng bộ gửi hàng từ trang «Quản lý đơn đặt và gửi» sang «Vận chuyển EMS»
và xuất file Excel gửi EMS đúng 16 cột mẫu (A–P).

- Sinh mã MA_DON_HANG dạng H<DDMMYY><STT tăng dần 2+ chữ số> không trùng trong ngày.
- Hỗ trợ gửi đơn lẻ và đơn ghép (gộp nhiều đơn vào 1 gói hàng).
- Tạo EmsShippingRecord + EmsShippingImportBatch + EmsShippingImportBatchRow y hệt
  luồng upload file Excel bên Vận chuyển EMS, kèm báo cáo đầy đủ & đẩy đơn sang «Đã gửi».
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from io import BytesIO
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import func
from sqlalchemy.orm import Session, selectinload

from app.models.order import Order, OrderItem, OrderStatus
from app.models.order_shipment import (
    EmsShippingImportBatch,
    EmsShippingImportBatchRow,
    EmsShippingRecord,
)
from app.services import ems_shipment_import as ems_imp
from app.services import order_shipment_timeline as shipment_svc
from app.services.purchase_flow import (
    INACTIVE_PURCHASE_STATUSES,
    clear_order_packing,
    lock_package_numbers,
    max_reserved_packing_seq,
    roll_over_packing_seq,
    tags_from_db,
    tags_to_db,
)

VN_TZ = timezone(timedelta(hours=7))
DEFAULT_SERVICE_NAME = "DVT-Dịch vụ thường"
DEFAULT_WEIGHT_PER_ITEM_GRAMS = 500
NOTE_HAS_DEPOSIT = "Cho khách xem hàng khách đã cọc 30% đơn hàng"
NOTE_NO_DEPOSIT = "Cho kiểm hàng. Khách chưa cọc thu phí vận chuyển 30k"
EMS_EXPORT_HEADERS = [
    "STT",
    "DICH_VU",
    "DICH_VU_CONG_THEM",
    "MA_DON_HANG",
    "TEN_SAN_PHAM",
    "KHOI_LUONG",
    "SO_LUONG",
    "TONG_TIEN_HANG",
    "GHI_CHU",
    "TEN_NGUOI_NHAN",
    "DIEN_THOAI",
    "TINH_THANH",
    "QUAN_HUYEN",
    "BUU_CHINH",
    "SO_NHA_TEN_DUONG",
    "TONG_TIEN_THU_HO",
]

# Mẫu 9 cột (sheet «Gui EMS») chuẩn import vào trang Vận chuyển EMS (file gui ems.xlsx)
SHIPPING_IMPORT_HEADERS = [
    "MA_VAN_DON",
    "TEN_SP",
    "TRONG_LUONG",
    "TEN_KH",
    "DIA_CHI_KH",
    "SDT_KH",
    "COD",
    "MA_SP",
    "DON_HANG",
]

_WEIGHT_NUM_RE = re.compile(r"(\d+(?:[.,]\d+)?)")
_KG_UNIT_RE = re.compile(r"(?:kg|ki[\s\-]*lo|kilogram|千克|公斤)", re.IGNORECASE)
_G_UNIT_RE = re.compile(r"(?:\bg\b|\bgr\b|gram|gam|克)", re.IGNORECASE)


class EmsDispatchError(ValueError):
    pass


def vn_now() -> datetime:
    return datetime.now(VN_TZ)


def vn_today() -> date:
    return vn_now().date()


def parse_weight_to_grams(raw: Optional[str]) -> Optional[int]:
    """Đổi chuỗi trọng lượng trong DB sản phẩm (vd '0.8kg', '500g', '500-600g', '0.6') sang gram."""
    text = str(raw or "").strip()
    if not text:
        return None
    nums = [float(m.replace(",", ".")) for m in _WEIGHT_NUM_RE.findall(text)]
    if not nums:
        return None
    val = max(nums)
    if val <= 0:
        return None
    if _KG_UNIT_RE.search(text):
        return max(1, int(round(val * 1000)))
    if _G_UNIT_RE.search(text):
        return max(1, int(round(val)))
    # Không ghi đơn vị: < 20 coi là kg (vd 0.8, 1.2), >= 20 coi là gram (vd 500, 800)
    if val < 20:
        return max(1, int(round(val * 1000)))
    return max(1, int(round(val)))


_DISPATCH_SKIP_STATUSES = ("out_of_stock", "defect", "cancelled")


def _active_items(order: Order) -> List[OrderItem]:
    return [
        it
        for it in (order.items or [])
        if (it.purchase_status or "") not in _DISPATCH_SKIP_STATUSES
    ]


def order_auto_weight_grams(order: Order) -> Optional[int]:
    """Tổng gram ước tính từ Product.weight (hoặc weight_grams_snapshot) của các dòng còn hiệu lực."""
    total = 0
    found_any = False
    for it in _active_items(order):
        w = it.product_weight_grams
        if w:
            found_any = True
            total += w * max(1, int(it.quantity or 1))
    return total if found_any and total > 0 else None


def order_effective_weight_grams(order: Order) -> int:
    """Ưu tiên trọng lượng người đóng đơn nhập → Product.weight → mặc định 500g/SP."""
    if order.shipping_weight_grams and int(order.shipping_weight_grams) > 0:
        return int(order.shipping_weight_grams)
    auto_w = order_auto_weight_grams(order)
    if auto_w and auto_w > 0:
        return auto_w
    qty = sum(max(1, int(it.quantity or 1)) for it in _active_items(order)) or 1
    return qty * DEFAULT_WEIGHT_PER_ITEM_GRAMS


def format_ems_phone(raw: Optional[str]) -> str:
    """Bỏ số 0 đầu (và mã +84) giống mẫu file EMS: 0905107570 → 905107570."""
    digits = re.sub(r"\D", "", str(raw or ""))
    if not digits:
        return ""
    if digits.startswith("84") and len(digits) >= 10:
        digits = digits[2:]
    digits = digits.lstrip("0")
    return digits


def build_ems_recipient_name(customer_name: str, order_codes: Sequence[str]) -> str:
    """Ghép «<Tên khách> shop188 <Mã đơn>» (tránh lặp lại nếu đã có sẵn)."""
    base = (customer_name or "").strip()
    lower = base.lower()
    parts = [base] if base else []
    if "shop188" not in lower:
        parts.append("shop188")
    for code in order_codes:
        c = (code or "").strip().upper()
        if c and c.lower() not in lower:
            parts.append(c)
    return " ".join(p for p in parts if p).strip()


def build_ems_product_summary(orders: Sequence[Order]) -> str:
    """
    Cột E TEN_SAN_PHAM:
    - SP có trên web DB → lấy danh mục cấp 3 (fallback cấp 2 / cấp 1 / tên SP).
    - Đơn ngoài Zalo/FB không có SP trên DB → lấy tên SP lúc tạo đơn.
    - Luôn gắn «(Đồng Kiểm)» ở cuối.
    """
    names: List[str] = []
    seen = set()
    for order in orders:
        for it in _active_items(order):
            raw = (it.short_ems_name or it.product_name or "").strip()
            raw = re.sub(r"\s*\(đồng\s*kiểm\)\s*$", "", raw, flags=re.IGNORECASE).strip()
            if not raw:
                continue
            key = raw.lower()
            if key not in seen:
                seen.add(key)
                names.append(raw)
    joined = ", ".join(names) if names else "Quần Áo / Giày Dép"
    return f"{joined} (Đồng Kiểm)"


def build_ems_note(orders: Sequence[Order]) -> str:
    """Cột I GHI_CHU: có cọc vs không cọc."""
    has_deposit = any(float(o.deposit_paid or 0) > 0 for o in orders)
    return NOTE_HAS_DEPOSIT if has_deposit else NOTE_NO_DEPOSIT


def order_total_quantity(orders: Sequence[Order]) -> int:
    total = sum(max(1, int(it.quantity or 1)) for o in orders for it in _active_items(o))
    return max(1, total)


def order_cod_amount(order: Order) -> int:
    total = float(order.total_amount or 0)
    dep = float(order.deposit_paid or 0)
    return max(0, int(round(total - dep)))


def _ems_ref_prefix(day: date) -> str:
    return f"H{day.strftime('%d%m%y')}"


def package_number_from_ref(raw: Optional[str]) -> Optional[int]:
    """Số gói trong ngày từ mã H<DDMMYY><số> (H23122624 → 24)."""
    m = re.fullmatch(r"H\d{6}(\d+)", str(raw or "").strip().upper())
    return int(m.group(1)) if m else None


def used_ems_ref_numbers(db: Session, day: date) -> set[int]:
    """Mọi số gói đã cấp mã EMS H<DDMMYY><số> trong ngày."""
    prefix = _ems_ref_prefix(day)
    plen = len(prefix)
    used: set[int] = set()

    existing_refs = [
        r[0]
        for r in db.query(EmsShippingRecord.reference_code)
        .filter(func.upper(EmsShippingRecord.reference_code).like(f"{prefix}%"))
        .all()
    ]
    existing_batch_refs = [
        r[0]
        for r in db.query(EmsShippingImportBatchRow.reference_code)
        .filter(
            EmsShippingImportBatchRow.reference_code.isnot(None),
            func.upper(EmsShippingImportBatchRow.reference_code).like(f"{prefix}%"),
        )
        .all()
    ]
    for raw in existing_refs + existing_batch_refs:
        code = str(raw or "").strip().upper()
        if not code.startswith(prefix):
            continue
        tail = code[plen:]
        if tail.isdigit():
            used.add(int(tail))
    return used


def assign_package_numbers(
    db: Session,
    dispatch_date: date,
    parcels: Sequence[Tuple[Dict[str, Any], List[Order]]],
) -> List[Tuple[int, Dict[str, Any], List[Order]]]:
    """
    Gắn số gói trong ngày cho từng gói gửi, trả về theo thứ tự số tăng dần:
    - Đơn đã có số lúc «Đang đóng hàng» của đúng ngày gửi → giữ nguyên số đó (gói ghép lấy số nhỏ nhất).
    - Đơn chưa có số (hoặc số đã bị mã khác dùng) → nối tiếp sau số lớn nhất của ngày.
    """
    used = used_ems_ref_numbers(db, dispatch_date)
    next_number = max(max(used, default=0), max_reserved_packing_seq(db, dispatch_date)) + 1

    def _own_numbers(orders: Sequence[Order]) -> List[int]:
        return sorted(
            int(o.packing_seq)
            for o in orders
            if o.packing_seq is not None and o.packing_seq_date == dispatch_date
        )

    def _pack_order(orders: Sequence[Order]) -> Tuple[date, int]:
        # Gửi khác ngày đóng → vẫn giữ thứ tự đóng khi cấp số mới; đơn không có số xếp cuối.
        return min(
            (
                (o.packing_seq_date or date.min, int(o.packing_seq))
                for o in orders
                if o.packing_seq is not None
            ),
            default=(date.max, 0),
        )

    numbered: List[Tuple[int, Dict[str, Any], List[Order]]] = []
    for spec, orders in sorted(parcels, key=lambda p: _pack_order(p[1])):
        number = next((n for n in _own_numbers(orders) if n not in used), None)
        if number is None:
            number = next_number
            next_number += 1
        used.add(number)
        numbered.append((number, spec, orders))
    numbered.sort(key=lambda row: row[0])
    return numbered


def update_order_packing(
    db: Session,
    order_id: int,
    *,
    shipping_weight_grams: Optional[int] = None,
    clear_weight: bool = False,
    cod_amount: Optional[int] = None,
) -> Order:
    """Cập nhật trọng lượng (gram) và/hoặc số tiền COD lúc đóng hàng cho một đơn."""
    order = (
        db.query(Order)
        .options(selectinload(Order.items))
        .filter(Order.id == order_id)
        .first()
    )
    if order is None:
        raise EmsDispatchError("Không tìm thấy đơn hàng")

    if clear_weight:
        order.shipping_weight_grams = None
    elif shipping_weight_grams is not None:
        w = int(shipping_weight_grams)
        if w < 0 or w > 100_000:
            raise EmsDispatchError("Trọng lượng không hợp lệ (0–100.000g)")
        order.shipping_weight_grams = w if w > 0 else None

    if cod_amount is not None:
        cod = int(cod_amount)
        if cod < 0:
            raise EmsDispatchError("Số tiền COD không được âm")
        old_cod = order_cod_amount(order)
        dep = Decimal(str(order.deposit_paid or 0))
        new_cod = Decimal(str(cod))
        order.remaining_amount = new_cod.quantize(Decimal("0.01"))
        order.total_amount = (dep + new_cod).quantize(Decimal("0.01"))
        if old_cod != cod:
            note_line = f"[Sửa COD đóng hàng] {old_cod:,} → {cod:,} đ".replace(",", ".")
            order.admin_notes = "\n".join(p for p in [order.admin_notes, note_line] if p)
            # Nếu đơn đã gửi EMS rồi mà sửa COD → đồng bộ sang vận đơn EMS & gắn nhãn «Sửa COD»
            ems_rec = (
                db.query(EmsShippingRecord)
                .filter(
                    (EmsShippingRecord.order_id == order.id)
                    | (func.upper(EmsShippingRecord.order_code) == (order.order_code or "").upper())
                )
                .first()
            )
            if ems_rec is not None:
                if getattr(ems_rec, "cod_original_amount", None) is None:
                    ems_rec.cod_original_amount = int(ems_rec.cod_amount or old_cod)
                ems_rec.cod_amount = cod
                ems_rec.cod_edited_at = datetime.now(timezone.utc)
                ems_rec.cod_edit_note = f"Sửa từ trang đơn ({old_cod:,} → {cod:,} đ)".replace(",", ".")
                from app.services.purchase_flow import COD_EDITED_TAG_KEY, COD_EDITED_TAG_NAME

                cur_tags = tags_from_db(order.admin_tags)
                if not any(t.strip().lower() == COD_EDITED_TAG_KEY for t in cur_tags):
                    cur_tags.append(COD_EDITED_TAG_NAME)
                    order.admin_tags = tags_to_db(cur_tags)

    db.flush()
    return order


def _order_already_has_ems(db: Session, order: Order) -> Optional[str]:
    rec = (
        db.query(EmsShippingRecord)
        .filter(
            (EmsShippingRecord.order_id == order.id)
            | (func.upper(EmsShippingRecord.order_code) == (order.order_code or "").upper())
        )
        .first()
    )
    if rec:
        return rec.reference_code
    return None


def _primary_sku_for_orders(orders: Sequence[Order]) -> Optional[str]:
    for o in orders:
        for it in _active_items(o):
            sku = (it.product_sku or "").strip()
            if sku:
                return sku[:255]
    return None


def validate_order_ready_for_ems_dispatch(order: Order) -> Optional[str]:
    """Đơn nhiều sản phẩm chỉ được gửi EMS khi mọi dòng còn hiệu lực đều đã đánh dấu «Đang đóng hàng»
    (hoặc các dòng còn lại đã đánh dấu «Hết hàng» / lỗi / huỷ). Trả thông báo lỗi nếu chưa đủ."""
    items = list(order.items or [])
    if not items:
        return None
    active = _active_items(order)
    if not active:
        return f"Đơn {order.order_code} không còn sản phẩm hợp lệ để gửi (tất cả đã hết hàng/huỷ)."
    packed = [it for it in active if getattr(it, "packing_at", None) is not None]
    unpacked = [it for it in active if getattr(it, "packing_at", None) is None]
    if (len(active) > 1 and unpacked) or (packed and unpacked):
        missing_names = ", ".join(
            (it.product_name or it.product_sku or f"SP #{it.id}")[:40]
            for it in unpacked[:3]
        )
        if len(unpacked) > 3:
            missing_names += f" (+{len(unpacked) - 3} SP)"
        return (
            f"Đơn {order.order_code} mới đóng {len(packed)}/{len(active)} sản phẩm "
            f"(chưa đóng: {missing_names}). Hãy đánh dấu «8 Đang đóng hàng» hoặc «4 Hết hàng» "
            f"cho sản phẩm còn lại trước khi gửi EMS."
        )
    return None


def dispatch_orders_to_ems(
    db: Session,
    *,
    parcels: Sequence[Dict[str, Any]],
    dispatch_date: Optional[date] = None,
    admin_id: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Đẩy danh sách gói hàng (đơn lẻ hoặc đơn ghép) sang Vận chuyển EMS:
    - Tạo mã H<DDMMYY><STT> không trùng trong ngày.
    - Lưu EmsShippingRecord + EmsShippingImportBatch + EmsShippingImportBatchRow (có snapshot 16 cột).
    - Đồng bộ từng đơn sang trạng thái Đã gửi + cập nhật timeline vận chuyển.
    """
    if not parcels:
        raise EmsDispatchError("Chưa chọn đơn hàng nào để gửi")

    send_date = dispatch_date or vn_today()
    now_utc = datetime.now(timezone.utc)

    # Nạp toàn bộ đơn liên quan trong 1 lượt
    all_order_ids: List[int] = []
    seen_ids = set()
    for p in parcels:
        for oid in p.get("order_ids") or []:
            iv = int(oid)
            if iv in seen_ids:
                raise EmsDispatchError(f"Đơn #{iv} bị trùng trong danh sách gói gửi")
            seen_ids.add(iv)
            all_order_ids.append(iv)

    if not all_order_ids:
        raise EmsDispatchError("Chưa có đơn hàng hợp lệ để gửi")

    orders_by_id: Dict[int, Order] = {
        o.id: o
        for o in db.query(Order)
        .options(selectinload(Order.items))
        .filter(Order.id.in_(all_order_ids))
        .all()
    }
    missing_ids = [oid for oid in all_order_ids if oid not in orders_by_id]
    if missing_ids:
        raise EmsDispatchError(f"Không tìm thấy đơn ID: {', '.join(map(str, missing_ids))}")

    # Lọc bỏ đơn đã gửi EMS trước đó (báo lại cho người dùng biết, không tạo trùng mã H...)
    skipped_already_sent: List[Dict[str, str]] = []
    valid_parcels: List[Tuple[Dict[str, Any], List[Order]]] = []
    for p in parcels:
        p_orders: List[Order] = []
        for oid in p.get("order_ids") or []:
            o = orders_by_id[int(oid)]
            existing_ref = _order_already_has_ems(db, o)
            if existing_ref:
                skipped_already_sent.append(
                    {"order_code": o.order_code, "reference_code": existing_ref}
                )
            else:
                p_orders.append(o)
        if p_orders:
            valid_parcels.append((p, p_orders))

    if not valid_parcels:
        codes = ", ".join(f"{x['order_code']} ({x['reference_code']})" for x in skipped_already_sent)
        raise EmsDispatchError(f"Các đơn đã chọn đều đã gửi EMS trước đó: {codes}")

    # Kiểm tra đơn nhiều sản phẩm đã đóng gói đủ các dòng còn hiệu lực chưa
    incomplete_msgs: List[str] = []
    for _, p_orders in valid_parcels:
        for o in p_orders:
            err = validate_order_ready_for_ems_dispatch(o)
            if err:
                incomplete_msgs.append(err)
    if incomplete_msgs:
        raise EmsDispatchError(" | ".join(incomplete_msgs))

    # Chặn gửi EMS khi đơn chưa đủ thông tin nhận hàng (SĐT / địa chỉ) — trừ khi đã nhập trong modal gửi.
    from app.services.purchase_flow import recipient_info_missing

    missing_info_msgs: List[str] = []
    for spec, p_orders in valid_parcels:
        primary = p_orders[0]
        missing = recipient_info_missing(
            spec.get("phone") or primary.customer_phone,
            spec.get("address") or primary.customer_address,
            spec.get("recipient_name") or primary.customer_name,
        )
        if missing:
            missing_info_msgs.append(
                f"Đơn {primary.order_code} chưa đủ thông tin nhận hàng (thiếu {', '.join(missing)}) — "
                "sửa đơn bổ sung trước khi gửi EMS"
            )
    if missing_info_msgs:
        raise EmsDispatchError(" | ".join(missing_info_msgs))

    # Tính số thứ tự đợt gửi trong ngày (Đợt 1, Đợt 2...)
    prev_seq = (
        db.query(func.max(EmsShippingImportBatch.dispatch_seq))
        .filter(EmsShippingImportBatch.dispatch_date == send_date)
        .scalar()
    )
    dispatch_seq = int(prev_seq or 0) + 1
    source_filename = (
        f"HÀNG GỬI NGÀY {send_date.strftime('%d-%m-%Y')} - ĐỢT {dispatch_seq} ({len(valid_parcels)} ĐƠN).xlsx"
    )

    # Số gói lúc đóng hàng = đuôi mã EMS; các gói đi theo thứ tự số tăng dần.
    roll_over_packing_seq(db)
    lock_package_numbers(db)
    numbered_parcels = assign_package_numbers(db, send_date, valid_parcels)
    ref_codes = [f"{_ems_ref_prefix(send_date)}{number:02d}" for number, _, _ in numbered_parcels]

    created = updated = orders_synced = 0
    imported_record_ids: List[int] = []
    batch_rows_payload: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []

    for idx, ((_, spec, p_orders), ref_code) in enumerate(zip(numbered_parcels, ref_codes), start=1):
        primary = p_orders[0]
        order_codes = [o.order_code for o in p_orders]

        # Tính mặc định + áp dụng các giá trị người đóng đã chỉnh trong modal
        ten_sp = (spec.get("product_name") or "").strip() or build_ems_product_summary(p_orders)
        if "đồng kiểm" not in ten_sp.lower():
            ten_sp = f"{ten_sp} (Đồng Kiểm)"

        default_weight = sum(order_effective_weight_grams(o) for o in p_orders)
        khoi_luong = (
            int(spec["weight_grams"])
            if spec.get("weight_grams") is not None and int(spec["weight_grams"]) > 0
            else default_weight
        )

        default_qty = order_total_quantity(p_orders)
        so_luong = (
            int(spec["quantity"])
            if spec.get("quantity") is not None and int(spec["quantity"]) > 0
            else default_qty
        )

        default_goods_total = sum(int(round(float(o.total_amount or 0))) for o in p_orders)
        tong_tien_hang = (
            int(spec["goods_total"])
            if spec.get("goods_total") is not None and int(spec["goods_total"]) >= 0
            else default_goods_total
        )

        default_cod = sum(order_cod_amount(o) for o in p_orders)
        cod_thu_ho = (
            int(spec["cod_amount"])
            if spec.get("cod_amount") is not None and int(spec["cod_amount"]) >= 0
            else default_cod
        )

        ghi_chu = (spec.get("note") or "").strip() or build_ems_note(p_orders)
        ten_nguoi_nhan = (spec.get("recipient_name") or "").strip() or build_ems_recipient_name(
            primary.customer_name, order_codes
        )
        dien_thoai = format_ems_phone(spec.get("phone") or primary.customer_phone)
        dia_chi = (spec.get("address") or "").strip() or (primary.customer_address or "").strip()

        # Nếu là đơn lẻ và người đóng có chỉnh trọng lượng / COD trong modal → lưu lại vào đơn luôn
        if len(p_orders) == 1:
            if spec.get("weight_grams") is not None and int(spec["weight_grams"]) > 0:
                primary.shipping_weight_grams = int(spec["weight_grams"])
            if spec.get("cod_amount") is not None and int(spec["cod_amount"]) != order_cod_amount(primary):
                update_order_packing(db, primary.id, cod_amount=int(spec["cod_amount"]))

        # Đồng bộ trạng thái từng đơn sang Đã gửi + cập nhật timeline EMS
        any_synced = False
        sync_messages: List[str] = []
        for o in p_orders:
            synced, msg = ems_imp._try_sync_shop_on_ems_import(
                db,
                o,
                admin_id=admin_id,
                reference_code=ref_code,
                ems_tracking_code=ref_code,
                ems_status_description=f"Đã tạo đơn gửi EMS ({ref_code})",
                ems_phase="posted",
            )
            if synced:
                any_synced = True
            if msg:
                sync_messages.append(msg)
            # Đảm bảo đơn có tracking_number, shipping_provider, shipped_at và trạng thái Đã gửi
            if not (o.tracking_number or "").strip():
                o.tracking_number = ref_code
            if not (o.shipping_provider or "").strip():
                o.shipping_provider = "EMS"
            if o.shipped_at is None:
                o.shipped_at = now_utc
            st_val = getattr(o.status, "value", o.status) or ""
            if st_val not in (
                OrderStatus.SHIPPING.value,
                OrderStatus.DELIVERED.value,
                OrderStatus.COMPLETED.value,
                OrderStatus.RETURNED.value,
                OrderStatus.CANCELLED.value,
            ):
                o.status = OrderStatus.SHIPPING
            # Chuyển sang Đã gửi → tự gỡ «Đang đóng hàng» (số gói đã nằm trong mã EMS)
            clear_order_packing(o)

        if any_synced:
            orders_synced += 1

        step_key, _ = ems_imp._order_timeline_summary(db, primary)
        result_dict: Dict[str, Any] = {
            "row_number": idx,
            "reference_code": ref_code,
            "recipient_label": ten_nguoi_nhan,
            "product_code": _primary_sku_for_orders(p_orders) or "",
            "order_code": primary.order_code,
            "order_id": primary.id,
            "order_status": getattr(primary.status, "value", primary.status),
            "current_step_key": step_key,
            "tracking_number_saved": primary.tracking_number or ref_code,
            "ems_tracking_code": None,
            "ems_status": None,
            "ems_phase": "posted",
            "ems_error": None,
            "sync_status": "synced" if any_synced else "pending",
            "sync_message": " · ".join(sync_messages) or f"{primary.order_code} · Đã gửi sang Vận chuyển EMS",
            "cod_amount": cod_thu_ho,
            "order_synced": any_synced,
        }
        record, was_created = ems_imp._upsert_record(
            db,
            result_dict,
            admin_id=admin_id,
            source_filename=source_filename,
        )
        imported_record_ids.append(int(record.id))
        if was_created:
            created += 1
        else:
            updated += 1

        row_dict = ems_imp._enrich_row_from_live_order(db, ems_imp._record_to_dict(record))
        row_dict["import_action"] = "created" if was_created else "updated"

        export_payload = {
            "dich_vu": DEFAULT_SERVICE_NAME,
            "dich_vu_cong_them": "",
            "ma_don_hang": ref_code,
            "ten_san_pham": ten_sp,
            "khoi_luong": khoi_luong,
            "so_luong": so_luong,
            "tong_tien_hang": tong_tien_hang,
            "ghi_chu": ghi_chu,
            "ten_nguoi_nhan": ten_nguoi_nhan,
            "ten_khach": (primary.customer_name or "").strip(),
            "dien_thoai": dien_thoai,
            "sdt_day_du": (spec.get("phone") or primary.customer_phone or "").strip(),
            "tinh_thanh": "",
            "quan_huyen": "",
            "buu_chinh": "",
            "so_nha_ten_duong": dia_chi,
            "tong_tien_thu_ho": cod_thu_ho,
            "ma_sp": result_dict.get("product_code") or "",
            "merged_order_ids": [o.id for o in p_orders],
            "merged_order_codes": order_codes,
        }
        batch_rows_payload.append((row_dict, export_payload))

    total_cod = sum(int(r.get("cod_amount") or 0) for r, _ in batch_rows_payload)
    batch = EmsShippingImportBatch(
        source_filename=source_filename,
        imported_by_admin_id=admin_id,
        file_rows_processed=len(batch_rows_payload),
        order_count=len(batch_rows_payload),
        created_count=created,
        updated_count=updated,
        skipped_no_reference_count=0,
        orders_synced_count=orders_synced,
        total_cod_amount=total_cod,
        dispatch_date=send_date,
        dispatch_seq=dispatch_seq,
        batch_source="purchase_dispatch",
    )
    db.add(batch)
    db.flush()

    for row_dict, export_payload in batch_rows_payload:
        db.add(
            EmsShippingImportBatchRow(
                batch_id=batch.id,
                ems_shipping_record_id=row_dict.get("id"),
                excel_row_number=row_dict.get("row_number"),
                reference_code=(row_dict.get("reference_code") or "").strip() or None,
                recipient_label=row_dict.get("recipient_label"),
                order_code=row_dict.get("order_code"),
                order_id=row_dict.get("order_id"),
                cod_amount=row_dict.get("cod_amount"),
                import_action=row_dict.get("import_action"),
                sync_status=row_dict.get("sync_status"),
                sync_message=row_dict.get("sync_message"),
                ems_export_payload=export_payload,
            )
        )

    db.commit()

    # Đẩy ngay các đơn đến từ shop đối tác (vd gudo.vn / NanoAI) sang cổng nhận fulfillment-sync
    try:
        from app.services import partner_fulfillment_export as partner_sync_svc

        dispatched_external_ids = [
            o.id for _, p_orders in valid_parcels for o in p_orders if o.external_source_id and o.external_ref
        ]
        if dispatched_external_ids:
            partner_sync_svc.enqueue_partner_fulfillment_push(dispatched_external_ids)
    except Exception:
        pass

    # Xếp hàng job tra cứu EMS nền y hệt import file Excel
    tracking_refresh_job_id = None
    try:
        from app.services import ems_tracking_refresh as ems_refresh_svc

        tracking_refresh_job_id = ems_refresh_svc.enqueue_tracking_refresh(
            imported_record_ids,
            admin_id=admin_id,
            source="purchase_dispatch",
        )
    except Exception:
        tracking_refresh_job_id = None

    return {
        "ok": True,
        "batch_id": batch.id,
        "dispatch_date": send_date.isoformat(),
        "dispatch_seq": dispatch_seq,
        "source_filename": source_filename,
        "parcel_count": len(batch_rows_payload),
        "order_count": sum(len(p_orders) for _, p_orders in valid_parcels),
        "total_cod_amount": total_cod,
        "reference_codes": ref_codes,
        "skipped_already_sent": skipped_already_sent,
        "tracking_refresh_job_id": tracking_refresh_job_id,
    }


def list_ems_dispatch_batches(db: Session, *, limit: int = 80) -> Dict[str, Any]:
    """Liệt kê các ngày gửi & từng đợt gửi EMS (cho bộ chọn Xuất Excel gửi EMS)."""
    batches = (
        db.query(EmsShippingImportBatch)
        .filter(
            EmsShippingImportBatch.batch_source == "purchase_dispatch",
            EmsShippingImportBatch.dispatch_date.isnot(None),
        )
        .order_by(
            EmsShippingImportBatch.dispatch_date.desc(),
            EmsShippingImportBatch.dispatch_seq.asc(),
            EmsShippingImportBatch.id.asc(),
        )
        .limit(limit)
        .all()
    )

    by_date: Dict[str, Dict[str, Any]] = {}
    date_order: List[str] = []
    for b in batches:
        d_iso = b.dispatch_date.isoformat()
        if d_iso not in by_date:
            date_order.append(d_iso)
            by_date[d_iso] = {
                "dispatch_date": d_iso,
                "label": b.dispatch_date.strftime("%d/%m/%Y"),
                "parcel_count": 0,
                "total_cod_amount": 0,
                "batches": [],
            }
        time_label = ""
        if b.created_at:
            try:
                dt = b.created_at
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                time_label = dt.astimezone(VN_TZ).strftime("%H:%M")
            except Exception:
                time_label = ""
        entry = {
            "id": b.id,
            "dispatch_seq": int(b.dispatch_seq or 1),
            "time_label": time_label,
            "parcel_count": int(b.order_count or 0),
            "total_cod_amount": int(b.total_cod_amount or 0),
            "source_filename": b.source_filename or "",
        }
        by_date[d_iso]["batches"].append(entry)
        by_date[d_iso]["parcel_count"] += entry["parcel_count"]
        by_date[d_iso]["total_cod_amount"] += entry["total_cod_amount"]

    return {"dates": [by_date[d] for d in date_order]}


def _fallback_export_payload(db: Session, row: EmsShippingImportBatchRow) -> Dict[str, Any]:
    """Fallback nếu dòng batch không có ems_export_payload (dự phòng tương thích ngược)."""
    order = (
        db.query(Order).options(selectinload(Order.items)).filter(Order.id == row.order_id).first()
        if row.order_id
        else None
    )
    if order:
        return {
            "dich_vu": DEFAULT_SERVICE_NAME,
            "dich_vu_cong_them": "",
            "ma_don_hang": row.reference_code or "",
            "ten_san_pham": build_ems_product_summary([order]),
            "khoi_luong": order_effective_weight_grams(order),
            "so_luong": order_total_quantity([order]),
            "tong_tien_hang": int(round(float(order.total_amount or 0))),
            "ghi_chu": build_ems_note([order]),
            "ten_nguoi_nhan": row.recipient_label
            or build_ems_recipient_name(order.customer_name, [order.order_code]),
            "dien_thoai": format_ems_phone(order.customer_phone),
            "tinh_thanh": "",
            "quan_huyen": "",
            "buu_chinh": "",
            "so_nha_ten_duong": order.customer_address or "",
            "tong_tien_thu_ho": int(row.cod_amount) if row.cod_amount is not None else order_cod_amount(order),
        }
    return {
        "dich_vu": DEFAULT_SERVICE_NAME,
        "dich_vu_cong_them": "",
        "ma_don_hang": row.reference_code or "",
        "ten_san_pham": "Hàng hoá (Đồng Kiểm)",
        "khoi_luong": DEFAULT_WEIGHT_PER_ITEM_GRAMS,
        "so_luong": 1,
        "tong_tien_hang": int(row.cod_amount or 0),
        "ghi_chu": NOTE_HAS_DEPOSIT,
        "ten_nguoi_nhan": row.recipient_label or "",
        "dien_thoai": "",
        "tinh_thanh": "",
        "quan_huyen": "",
        "buu_chinh": "",
        "so_nha_ten_duong": "",
        "tong_tien_thu_ho": int(row.cod_amount or 0),
    }


def _safe_excel_str(val: Any) -> str:
    """Chặn Excel Formula Injection cho các ô chuỗi do khách/người dùng nhập."""
    s = "" if val is None else str(val)
    if s and s[0] in ("=", "+", "-", "@", "\t", "\r", "\n"):
        return "'" + s
    return s


def _rows_in_package_order(
    batches: Sequence[EmsShippingImportBatch],
    rows: Sequence[EmsShippingImportBatchRow],
) -> List[EmsShippingImportBatchRow]:
    """Dòng xuất file theo số gói tăng dần từ trên xuống; dòng không có mã H xếp cuối theo đợt."""
    batch_pos = {b.id: i for i, b in enumerate(batches)}

    def _key(r: EmsShippingImportBatchRow):
        number = package_number_from_ref(r.reference_code)
        return (
            number is None,
            number or 0,
            batch_pos.get(r.batch_id, len(batch_pos)),
            int(r.excel_row_number or 0),
            int(r.id),
        )

    return sorted(rows, key=_key)


def export_ems_dispatch_excel(
    db: Session,
    *,
    dispatch_date: Optional[date] = None,
    batch_id: Optional[int] = None,
) -> Tuple[bytes, str]:
    """
    Xuất file Excel (.xlsx) ĐÚNG 16 CỘT mẫu (Sheet1, A–P) cho 1 đợt gửi hoặc toàn bộ đợt trong 1 ngày.
    """
    import openpyxl

    if batch_id is not None:
        batch = db.query(EmsShippingImportBatch).filter(EmsShippingImportBatch.id == batch_id).first()
        if batch is None:
            raise EmsDispatchError("Không tìm thấy đợt gửi EMS này")
        batches = [batch]
        d_str = (batch.dispatch_date or vn_today()).strftime("%d-%m-%Y")
        seq = int(batch.dispatch_seq or 1)
        filename = f"HANG_GUI_EMS_{d_str}_DOT_{seq}.xlsx"
    elif dispatch_date is not None:
        batches = (
            db.query(EmsShippingImportBatch)
            .filter(
                EmsShippingImportBatch.batch_source == "purchase_dispatch",
                EmsShippingImportBatch.dispatch_date == dispatch_date,
            )
            .order_by(EmsShippingImportBatch.dispatch_seq.asc(), EmsShippingImportBatch.id.asc())
            .all()
        )
        if not batches:
            raise EmsDispatchError(f"Không có đơn gửi EMS nào trong ngày {dispatch_date.strftime('%d/%m/%Y')}")
        filename = f"HANG_GUI_EMS_{dispatch_date.strftime('%d-%m-%Y')}_CA_NGAY.xlsx"
    else:
        raise EmsDispatchError("Chọn ngày gửi hoặc đợt gửi cần xuất")

    batch_ids = [b.id for b in batches]
    all_rows = (
        db.query(EmsShippingImportBatchRow)
        .filter(EmsShippingImportBatchRow.batch_id.in_(batch_ids))
        .order_by(
            EmsShippingImportBatchRow.batch_id.asc(),
            EmsShippingImportBatchRow.excel_row_number.asc(),
            EmsShippingImportBatchRow.id.asc(),
        )
        .all()
    )

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws.append(EMS_EXPORT_HEADERS)

    last_stt = 0
    for r in _rows_in_package_order(batches, all_rows):
        # Cột STT = đúng số gói đã đánh lúc đóng hàng (đợt 2 nối tiếp đợt 1)
        stt = package_number_from_ref(r.reference_code) or last_stt + 1
        last_stt = stt
        p = r.ems_export_payload if isinstance(r.ems_export_payload, dict) else _fallback_export_payload(db, r)
        phone_raw = format_ems_phone(p.get("dien_thoai"))
        phone_val: Any = int(phone_raw) if phone_raw.isdigit() else phone_raw
        ws.append(
            [
                stt,
                _safe_excel_str(p.get("dich_vu") or DEFAULT_SERVICE_NAME),
                _safe_excel_str(p.get("dich_vu_cong_them") or ""),
                _safe_excel_str(p.get("ma_don_hang") or r.reference_code or ""),
                _safe_excel_str(p.get("ten_san_pham") or ""),
                int(p.get("khoi_luong") or DEFAULT_WEIGHT_PER_ITEM_GRAMS),
                int(p.get("so_luong") or 1),
                int(p.get("tong_tien_hang") or 0),
                _safe_excel_str(p.get("ghi_chu") or ""),
                _safe_excel_str(p.get("ten_nguoi_nhan") or r.recipient_label or ""),
                phone_val,
                _safe_excel_str(p.get("tinh_thanh") or ""),
                _safe_excel_str(p.get("quan_huyen") or ""),
                _safe_excel_str(p.get("buu_chinh") or ""),
                _safe_excel_str(p.get("so_nha_ten_duong") or ""),
                int(p.get("tong_tien_thu_ho") or 0),
            ]
        )

    col_widths = [6, 20, 18, 14, 28, 12, 10, 16, 44, 28, 14, 12, 12, 12, 54, 16]
    for idx, width in enumerate(col_widths, start=1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(idx)].width = width

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue(), filename


def _format_vn_phone_full(raw: Optional[str]) -> str:
    """Chuẩn hoá SĐT VN giữ số 0 đầu (vd 0901234567) đúng mẫu cột SDT_KH trên file Gui EMS."""
    s = re.sub(r"\D+", "", str(raw or "").strip())
    if not s:
        return ""
    if s.startswith("84") and len(s) >= 10:
        s = "0" + s[2:]
    elif len(s) == 9 and not s.startswith("0"):
        s = "0" + s
    return s


def export_ems_shipping_import_excel(
    db: Session,
    *,
    dispatch_date: Optional[date] = None,
    batch_id: Optional[int] = None,
) -> Tuple[bytes, str]:
    """
    Xuất file Excel (.xlsx) ĐÚNG 9 CỘT mẫu import trang Vận chuyển EMS (sheet «Gui EMS»):
    MA_VAN_DON | TEN_SP | TRONG_LUONG | TEN_KH | DIA_CHI_KH | SDT_KH | COD | MA_SP | DON_HANG
    Mỗi đợt gửi (batch_id) hoặc cả ngày (dispatch_date) đều xuất lại được để lưu / import lại.
    """
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill

    if batch_id is not None:
        batch = db.query(EmsShippingImportBatch).filter(EmsShippingImportBatch.id == batch_id).first()
        if batch is None:
            raise EmsDispatchError("Không tìm thấy đợt gửi EMS này")
        batches = [batch]
        d_str = (batch.dispatch_date or vn_today()).strftime("%d-%m-%Y")
        seq = int(batch.dispatch_seq or 1)
        filename = f"IMPORT_VAN_CHUYEN_{d_str}_DOT_{seq}.xlsx"
    elif dispatch_date is not None:
        batches = (
            db.query(EmsShippingImportBatch)
            .filter(
                EmsShippingImportBatch.batch_source == "purchase_dispatch",
                EmsShippingImportBatch.dispatch_date == dispatch_date,
            )
            .order_by(EmsShippingImportBatch.dispatch_seq.asc(), EmsShippingImportBatch.id.asc())
            .all()
        )
        if not batches:
            raise EmsDispatchError(f"Không có đơn gửi EMS nào trong ngày {dispatch_date.strftime('%d/%m/%Y')}")
        filename = f"IMPORT_VAN_CHUYEN_{dispatch_date.strftime('%d-%m-%Y')}_CA_NGAY.xlsx"
    else:
        raise EmsDispatchError("Chọn ngày gửi hoặc đợt gửi cần xuất")

    batch_ids = [b.id for b in batches]
    all_rows = (
        db.query(EmsShippingImportBatchRow)
        .filter(EmsShippingImportBatchRow.batch_id.in_(batch_ids))
        .order_by(
            EmsShippingImportBatchRow.batch_id.asc(),
            EmsShippingImportBatchRow.excel_row_number.asc(),
            EmsShippingImportBatchRow.id.asc(),
        )
        .all()
    )
    rec_ids = set()
    order_ids = set()
    for r in all_rows:
        if r.ems_shipping_record_id:
            rec_ids.add(int(r.ems_shipping_record_id))
        if r.order_id:
            order_ids.add(int(r.order_id))

    records_by_id: Dict[int, EmsShippingRecord] = (
        {
            rec.id: rec
            for rec in db.query(EmsShippingRecord).filter(EmsShippingRecord.id.in_(rec_ids)).all()
        }
        if rec_ids
        else {}
    )
    orders_by_id: Dict[int, Order] = (
        {
            o.id: o
            for o in db.query(Order)
            .options(selectinload(Order.items))
            .filter(Order.id.in_(order_ids))
            .all()
        }
        if order_ids
        else {}
    )

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Gui EMS"
    ws.append(SHIPPING_IMPORT_HEADERS)

    header_fill = PatternFill(start_color="0F766E", end_color="0F766E", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF", size=10)
    for col_idx in range(1, len(SHIPPING_IMPORT_HEADERS) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[1].height = 22
    ws.freeze_panes = "A2"

    row_num = 1
    for r in _rows_in_package_order(batches, all_rows):
        row_num += 1
        p = r.ems_export_payload if isinstance(r.ems_export_payload, dict) else _fallback_export_payload(db, r)
        rec = records_by_id.get(int(r.ems_shipping_record_id)) if r.ems_shipping_record_id else None
        order = orders_by_id.get(int(r.order_id)) if r.order_id else None

        ma_van_don = (
            ((rec.ems_tracking_code or "").strip() if rec else "")
            or (r.reference_code or "").strip()
            or str(p.get("ma_don_hang") or "").strip()
        )
        ten_sp_raw = str(p.get("ten_san_pham") or "").strip()
        ten_sp = re.sub(r"\s*\(đồng\s*kiểm\)\s*$", "", ten_sp_raw, flags=re.IGNORECASE).strip() or ten_sp_raw
        khoi_luong_g = int(p.get("khoi_luong") or DEFAULT_WEIGHT_PER_ITEM_GRAMS)
        trong_luong_kg = round(khoi_luong_g / 1000.0, 3)

        ten_kh = (
            str(p.get("ten_khach") or "").strip()
            or ((order.customer_name or "").strip() if order else "")
            or str(p.get("ten_nguoi_nhan") or r.recipient_label or "").strip()
        )
        dia_chi = (
            str(p.get("so_nha_ten_duong") or "").strip()
            or ((order.customer_address or "").strip() if order else "")
        )
        sdt_kh = _format_vn_phone_full(
            p.get("sdt_day_du")
            or ((order.customer_phone or "") if order else "")
            or p.get("dien_thoai")
        )
        if rec is not None and rec.cod_amount is not None:
            cod_val = int(rec.cod_amount)
        elif p.get("tong_tien_thu_ho") is not None:
            cod_val = int(p.get("tong_tien_thu_ho") or 0)
        else:
            cod_val = int(r.cod_amount or 0)

        ma_sp = (
            str(p.get("ma_sp") or "").strip()
            or ((rec.product_code or "").strip() if rec else "")
            or (_primary_sku_for_orders([order]) if order else "")
            or ""
        )
        merged_codes = [str(c).strip() for c in (p.get("merged_order_codes") or []) if str(c).strip()]
        don_hang = ", ".join(merged_codes) or (r.order_code or (order.order_code if order else "") or "")

        ws.append(
            [
                _safe_excel_str(ma_van_don),
                _safe_excel_str(ten_sp),
                trong_luong_kg,
                _safe_excel_str(ten_kh),
                _safe_excel_str(dia_chi),
                _safe_excel_str(sdt_kh),
                cod_val,
                _safe_excel_str(ma_sp),
                _safe_excel_str(don_hang),
            ]
        )
        ws.cell(row=row_num, column=6).number_format = "@"
        ws.cell(row=row_num, column=7).number_format = "#,##0"

    col_widths = [18, 30, 14, 24, 46, 15, 14, 18, 16]
    for idx, width in enumerate(col_widths, start=1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(idx)].width = width

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue(), filename
