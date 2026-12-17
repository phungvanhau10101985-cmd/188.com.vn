"""
Đơn ngoài: admin nhập đơn khách đặt qua Zalo / Facebook (không qua giỏ hàng web).

- Dòng hàng có thể gắn SP web (tra theo mã SKU, vd C0156 hoặc C0156/XL/2)
  hoặc chỉ có link TQ (1688/Taobao) — khi đó product_id = NULL.
- Tiền: tổng = tiền hàng + phí ship; «đã cọc / đã trả» trừ ra phần thu khi giao.
- Không gửi email, không Meta CAPI, không hoa hồng affiliate (đơn không đến từ web).
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from app.crud.order import generate_order_code
from app.crud.product import get_product_by_code
from app.models.order import (
    DepositType,
    Order,
    OrderItem,
    OrderStatus,
    PaymentMethod,
    PaymentStatus,
)
from app.models.product import Product

EXTERNAL_CHANNELS = ("zalo", "facebook", "other", "nanoai")
# Kênh admin được tạo tay (nanoai chỉ đến từ đồng bộ cổng xuất).
MANUAL_CHANNELS = ("zalo", "facebook", "other")
CHANNEL_LABELS = {"zalo": "Zalo", "facebook": "Facebook", "other": "Khác", "nanoai": "NanoAI", "web": "Web"}

# Mã gốc trước dấu «/»: C0156/XL/2 → C0156 ; T1045675551284/L/2 → T1045675551284
_SKU_BASE_RE = re.compile(r"^\s*([A-Za-z0-9]+)")
# Mã sàn trực tiếp theo ID sản phẩm:
# - A690798493077 hoặc A690798493077/M/17 → 1688 (offer ID = 690798493077)
# - T690798493077 hoặc T690798493077/M/17 → Taobao/Tmall (item ID = 690798493077)
_DIRECT_PLATFORM_SKU_RE = re.compile(r"^\s*([AT])(\d{8,})(?:[/\s\-]|$)", re.IGNORECASE)


class ExternalOrderError(ValueError):
    pass


def sku_base(raw: str) -> str:
    m = _SKU_BASE_RE.match(raw or "")
    return m.group(1).upper() if m else ""


def infer_source_url_from_sku(raw_code: str) -> Optional[str]:
    """Suy ra link 1688 / Taobao-Tmall khi mã có dạng A<id>/... hoặc T<id>/..."""
    m = _DIRECT_PLATFORM_SKU_RE.match(raw_code or "")
    if not m:
        return None
    prefix = m.group(1).upper()
    item_id = m.group(2)
    if prefix == "A":
        return f"https://detail.1688.com/offer/{item_id}.html"
    if prefix == "T":
        return f"https://item.taobao.com/item.htm?id={item_id}"
    return None


def infer_size_from_sku(raw_code: str) -> Optional[str]:
    """Lấy phần size ở đoạn thứ 2 trong mã kiểu A690798493077/M/17 hoặc B9886/L/2."""
    parts = [p.strip() for p in (raw_code or "").split("/")]
    if len(parts) >= 2 and parts[1]:
        return parts[1][:50]
    return None


def normalize_order_sku(raw_code: str, fallback_code: str = "") -> Optional[str]:
    """Giữ nguyên hậu tố ký hiệu (vd B9886/L/2, A690798493077/M/17), viết hoa phần mã đầu."""
    raw = (raw_code or "").strip()
    if not raw:
        return (fallback_code or "").strip()[:100] or None
    parts = raw.split("/")
    parts[0] = parts[0].strip().upper()
    cleaned = "/".join(p.strip() for p in parts if p.strip())
    return (cleaned or fallback_code).strip()[:100] or None


def detect_source_platform(url: str) -> Optional[str]:
    u = (url or "").lower()
    if "1688.com" in u:
        return "1688"
    if "tmall.com" in u:
        return "tmall"
    if "taobao.com" in u:
        return "taobao"
    return None


def _money(v: Any) -> Decimal:
    try:
        d = Decimal(str(v if v is not None else 0))
    except Exception:
        return Decimal("0")
    return d.quantize(Decimal("0.01"))


def lookup_product_for_sku(db: Session, raw_code: str) -> Optional[Product]:
    base = sku_base(raw_code)
    if not base:
        return None
    return get_product_by_code(db, code=base)


def product_lookup_payload(p: Product) -> Dict[str, Any]:
    return {
        "product_id": p.id,
        "code": (p.code or "").strip(),
        "name": (p.name or "").strip(),
        "price": float(p.price or 0),
        "image": (p.main_image or "").strip() or None,
        "source_url": (p.link_default or "").strip() or None,
        "shop_name_chinese": (p.shop_name_chinese or "").strip() or None,
    }


def create_external_order(
    db: Session,
    *,
    channel: str,
    customer_name: str,
    customer_phone: str,
    customer_address: str,
    customer_note: Optional[str],
    fulfillment_source: str,
    shipping_fee: Any,
    paid_amount: Any,
    items: List[Dict[str, Any]],
    admin_note: Optional[str],
    admin_id: Optional[int],
    admin_name: Optional[str] = None,
    discount_amount: Any = 0,
    paid_at: Optional[datetime] = None,
    note_header: Optional[str] = None,
    external_source_id: Optional[int] = None,
    external_ref: Optional[str] = None,
) -> Order:
    channel = (channel or "").strip().lower()
    if channel not in EXTERNAL_CHANNELS:
        raise ExternalOrderError("Kênh đơn phải là Zalo, Facebook, NanoAI hoặc Khác")
    name = (customer_name or "").strip()
    phone = re.sub(r"[^0-9+]", "", customer_phone or "")
    address = (customer_address or "").strip()
    if not name:
        raise ExternalOrderError("Thiếu tên khách")
    if len(re.sub(r"\D", "", phone)) < 9:
        raise ExternalOrderError("Số điện thoại không hợp lệ")
    if not address:
        raise ExternalOrderError("Thiếu địa chỉ giao hàng")
    if not items:
        raise ExternalOrderError("Đơn phải có ít nhất 1 sản phẩm")
    source = (fulfillment_source or "china").strip().lower()
    if source not in ("china", "vietnam"):
        source = "china"

    lines: List[Dict[str, Any]] = []
    subtotal = Decimal("0")
    for idx, raw in enumerate(items, start=1):
        code_raw = (raw.get("sku") or "").strip()
        product = lookup_product_for_sku(db, code_raw) if code_raw else None
        pname = (raw.get("product_name") or "").strip() or (product.name if product else "") or ""
        pname = pname.strip()
        if not pname:
            raise ExternalOrderError(f"Dòng {idx}: thiếu tên sản phẩm")
        qty = int(raw.get("quantity") or 1)
        if qty < 1:
            raise ExternalOrderError(f"Dòng {idx}: số lượng phải ≥ 1")
        unit = _money(raw.get("unit_price"))
        if unit <= 0 and product is not None:
            unit = _money(product.price)
        if unit < 0:
            raise ExternalOrderError(f"Dòng {idx}: giá không hợp lệ")
        url = (
            (raw.get("source_url") or "").strip()
            or ((product.link_default or "").strip() if product else "")
            or (infer_source_url_from_sku(code_raw) or "")
        )
        total = (unit * qty).quantize(Decimal("0.01"))
        subtotal += total
        color = (raw.get("color") or "").strip() or None
        size = (raw.get("size") or "").strip() or infer_size_from_sku(code_raw) or None
        image = (raw.get("image") or "").strip()[:500] or None
        lines.append(
            {
                "product_id": product.id if product else None,
                "product_name": pname[:500],
                "product_image": image or (product.main_image if product else None) or None,
                "unit_price": unit,
                "quantity": qty,
                "total_price": total,
                "selected_size": size,
                "selected_color": color,
                "selected_color_name": color,
                "source_url": url or None,
                "source_platform": detect_source_platform(url),
                "product_sku_snapshot": normalize_order_sku(
                    code_raw, fallback_code=(product.code or "") if product else ""
                ),
            }
        )

    ship = _money(shipping_fee)
    if ship < 0:
        raise ExternalOrderError("Phí ship không hợp lệ")
    discount = _money(discount_amount)
    if discount < 0 or discount > subtotal + ship:
        raise ExternalOrderError("Giảm giá không hợp lệ")
    total_amount = (subtotal + ship - discount).quantize(Decimal("0.01"))
    paid = _money(paid_amount)
    if paid < 0:
        raise ExternalOrderError("Số tiền đã cọc không hợp lệ")
    if paid > total_amount:
        raise ExternalOrderError("Số tiền đã cọc/đã trả không được lớn hơn tổng đơn")
    remaining = (total_amount - paid).quantize(Decimal("0.01"))

    now = datetime.now(timezone.utc)
    if paid <= 0:
        status, pay_status = OrderStatus.CONFIRMED, PaymentStatus.PENDING
    elif remaining <= 0:
        status, pay_status = OrderStatus.CONFIRMED, PaymentStatus.PAID
    else:
        status, pay_status = OrderStatus.DEPOSIT_PAID, PaymentStatus.DEPOSIT_PAID

    label = CHANNEL_LABELS.get(channel, channel)
    who = f" bởi {admin_name}" if admin_name else ""
    notes = note_header or (
        f"[Đơn ngoài {label}] Tạo tay{who} lúc {now.astimezone().strftime('%d/%m/%Y %H:%M')}"
    )
    if paid > 0:
        notes += f" — đã nhận {int(paid):,} đ".replace(",", ".")
    if (admin_note or "").strip():
        notes += f"\n{admin_note.strip()}"

    order = Order(
        order_code=generate_order_code(db),
        user_id=None,
        customer_name=name[:255],
        customer_phone=phone[:20],
        customer_email=None,
        customer_address=address,
        shipping_address=address,
        customer_note=(customer_note or "").strip() or None,
        subtotal=subtotal,
        shipping_fee=ship,
        discount_amount=discount,
        total_amount=total_amount,
        fulfillment_source=source,
        order_channel=channel,
        external_source_id=external_source_id,
        external_ref=(external_ref or None),
        requires_deposit=paid > 0,
        deposit_type=DepositType.NONE,
        deposit_percentage=0,
        deposit_amount=paid,
        deposit_paid=paid,
        remaining_amount=remaining,
        deposit_paid_at=(paid_at or now) if paid > 0 else None,
        confirmed_at=now,
        payment_method=PaymentMethod.COD,
        status=status,
        payment_status=pay_status,
        admin_notes=notes,
        processed_by=admin_id,
    )
    db.add(order)
    db.flush()
    for ln in lines:
        db.add(
            OrderItem(
                order_id=order.id,
                price=ln["unit_price"],
                requires_deposit=False,
                deposit_amount=Decimal("0"),
                fulfillment_source=source,
                is_warehouse_item=False,
                **ln,
            )
        )
    db.flush()

    from app.services import order_shipment_timeline as shipment_svc

    shipment_svc.ensure_shipment_timeline(db, order)
    return order
