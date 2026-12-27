"""
Đơn ngoài: admin nhập đơn khách đặt qua Zalo / Facebook (không qua giỏ hàng web).

- Dòng hàng có thể gắn SP web (tra theo mã SKU, vd C0156 hoặc C0156/XL/2)
  hoặc chỉ có link TQ (1688/Taobao) — khi đó product_id = NULL.
- Tiền: tổng = tiền hàng + phí ship; «đã cọc / đã trả» trừ ra phần thu khi giao.
- Không gửi email, không Meta CAPI, không hoa hồng affiliate (đơn không đến từ web).
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Dict, List, Optional

import httpx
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
# Mã sản phẩm bên gudo.vn thường gồm >=2 chữ cái + số (vd Cl3009, Ci0870, Cf1314).
_GUDO_SKU_RE = re.compile(r"^[A-Z]{2,}\d+$")

logger = logging.getLogger(__name__)

DEFAULT_GUDO_PRODUCT_LOOKUP_URL = "https://gudo.vn/api/site/gudo-vn-3f93/products"
GUDO_LOOKUP_TIMEOUT_SECONDS = 6.0
_GUDO_CACHE_TTL_SECONDS = 300.0
_GUDO_CACHE_MAX_SIZE = 500
_gudo_cache: Dict[str, tuple[float, Optional[Dict[str, Any]]]] = {}
_gudo_cache_lock = threading.Lock()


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


def _parse_weight_grams(raw: Any) -> Optional[int]:
    if raw is None or raw == "":
        return None
    if isinstance(raw, (int, float)):
        val = int(round(float(raw)))
        return val if 1 <= val <= 100_000 else None
    from app.services.purchase_ems_dispatch import parse_weight_to_grams

    return parse_weight_to_grams(str(raw))


def product_lookup_payload(p: Product) -> Dict[str, Any]:
    from app.services.fulfillment_routing import FULFILLMENT_VIETNAM, fulfillment_source_from_url
    from app.services.warehouse_clearance import is_warehouse_cart_product

    short_ems = None
    for attr in ("sub_subcategory", "subcategory", "category"):
        v = (getattr(p, attr, None) or "").strip()
        if v:
            short_ems = v[:200]
            break
    source_url = (p.link_default or "").strip() or None
    source = (
        FULFILLMENT_VIETNAM
        if is_warehouse_cart_product(p)
        else fulfillment_source_from_url(source_url)
    )
    return {
        "product_id": p.id,
        "code": (p.code or "").strip(),
        "name": (p.name or "").strip(),
        "price": float(p.price or 0),
        "image": (p.main_image or "").strip() or None,
        "source_url": source_url,
        "shop_name_chinese": (p.shop_name_chinese or "").strip() or None,
        "short_ems_name": short_ems,
        "weight_grams": _parse_weight_grams(getattr(p, "weight", None)),
        "source_site": "188",
        "fulfillment_source": source,
    }


def is_gudo_sku_candidate(raw_code: str) -> bool:
    """Mã có dạng Gudo (>=2 chữ cái + chữ số, vd Cl3009, Ci0870), không phải mã sàn trực tiếp A/T."""
    if _DIRECT_PLATFORM_SKU_RE.match(raw_code or ""):
        return False
    base = sku_base(raw_code)
    return bool(base and _GUDO_SKU_RE.match(base))


def _gudo_lookup_url() -> str:
    env_val = os.getenv("GUDO_PRODUCT_LOOKUP_URL")
    if env_val is not None:
        return env_val.strip()
    return DEFAULT_GUDO_PRODUCT_LOOKUP_URL


def _parse_gudo_price(item: Dict[str, Any]) -> float:
    site_sale = item.get("siteSale")
    candidates: List[Any] = []
    if isinstance(site_sale, dict):
        candidates.append(site_sale.get("displayPrice"))
    candidates.extend([item.get("salePriceAmount"), item.get("priceAmount")])
    for val in candidates:
        if val is None or val == "":
            continue
        try:
            num = float(val)
            if num > 0:
                return num
        except (TypeError, ValueError):
            continue
    hint = str(item.get("priceHint") or "")
    digits = re.sub(r"[^0-9]", "", hint)
    if digits:
        try:
            num = float(int(digits))
            if num > 0:
                return num
        except ValueError:
            pass
    return 0.0


def _http_fetch_gudo_products(base_url: str, sku: str) -> List[Dict[str, Any]]:
    with httpx.Client(timeout=GUDO_LOOKUP_TIMEOUT_SECONDS, follow_redirects=True) as client:
        resp = client.get(
            base_url,
            params={"q": sku, "limit": 5},
            headers={"Accept": "application/json", "User-Agent": "188-sku-lookup/1"},
        )
    if resp.status_code != 200:
        return []
    body = resp.json()
    if not isinstance(body, dict):
        return []
    products = body.get("products")
    return products if isinstance(products, list) else []


def clear_gudo_lookup_cache() -> None:
    with _gudo_cache_lock:
        _gudo_cache.clear()


def lookup_gudo_product_for_sku(
    raw_code: str,
    *,
    fetch_fn: Optional[Callable[[str, str], List[Dict[str, Any]]]] = None,
) -> Optional[Dict[str, Any]]:
    """Tra sản phẩm trên gudo.vn theo mã SKU chính xác (không phân biệt hoa/thường)."""
    base = sku_base(raw_code)
    if not base or not is_gudo_sku_candidate(raw_code):
        return None
    base_url = _gudo_lookup_url()
    if not base_url:
        return None

    use_cache = fetch_fn is None
    now = time.monotonic()
    if use_cache:
        with _gudo_cache_lock:
            cached = _gudo_cache.get(base)
            if cached is not None and now - cached[0] < _GUDO_CACHE_TTL_SECONDS:
                return dict(cached[1]) if cached[1] is not None else None

    fetcher = fetch_fn or _http_fetch_gudo_products
    try:
        products = fetcher(base_url, base)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Gudo product lookup failed for %s: %s", base, exc)
        return None

    matched: Optional[Dict[str, Any]] = None
    for p in products:
        if not isinstance(p, dict):
            continue
        p_sku = str(p.get("sku") or "").strip()
        if p_sku and p_sku.upper() == base:
            matched = p
            break

    result: Optional[Dict[str, Any]] = None
    if matched is not None:
        name = str(matched.get("name") or "").strip()
        if name:
            shop_cn = (
                str(matched.get("sourceShopNameChinese") or "").strip()
                or str(matched.get("sourceShopName") or "").strip()
                or None
            )
            short_ems = (
                str(matched.get("categoryL3") or "").strip()
                or str(matched.get("categoryL2") or "").strip()
                or None
            )
            result = {
                "product_id": None,
                "code": str(matched.get("sku") or base).strip(),
                "name": name,
                "price": _parse_gudo_price(matched),
                "image": str(matched.get("imageUrl") or "").strip() or None,
                "source_url": str(matched.get("productUrl") or "").strip() or None,
                "shop_name_chinese": shop_cn,
                "short_ems_name": short_ems[:200] if short_ems else None,
                "weight_grams": _parse_weight_grams(matched.get("weight")),
                "source_site": "gudo",
                "fulfillment_source": "china",
            }

    if use_cache:
        with _gudo_cache_lock:
            if len(_gudo_cache) >= _GUDO_CACHE_MAX_SIZE:
                _gudo_cache.clear()
            _gudo_cache[base] = (now, dict(result) if result is not None else None)
    return result


def lookup_external_product(
    db: Session,
    raw_code: str,
    *,
    gudo_fetch_fn: Optional[Callable[[str, str], List[Dict[str, Any]]]] = None,
) -> Optional[Dict[str, Any]]:
    """Ưu tiên tra SP trong DB 188.com.vn; không có và mã dạng Gudo (Cl3009) → tra thêm bên gudo.vn."""
    product = lookup_product_for_sku(db, raw_code)
    if product is not None:
        return product_lookup_payload(product)
    return lookup_gudo_product_for_sku(raw_code, fetch_fn=gudo_fetch_fn)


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
    created_at: Optional[datetime] = None,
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
    # Khách chưa cho SĐT / địa chỉ vẫn tạo được đơn → tự gắn tag «Chưa đủ thông tin».
    if phone and len(re.sub(r"\D", "", phone)) < 9:
        raise ExternalOrderError("Số điện thoại không hợp lệ")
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
        raw_name = (raw.get("product_name") or "").strip()
        raw_url = (raw.get("source_url") or "").strip()
        raw_image = (raw.get("image") or "").strip()
        raw_shop_cn = (raw.get("shop_name_chinese") or "").strip()
        raw_unit = _money(raw.get("unit_price"))
        gudo_product: Optional[Dict[str, Any]] = None
        if (
            product is None
            and code_raw
            and is_gudo_sku_candidate(code_raw)
            and (not raw_name or raw_unit <= 0 or not raw_url or not raw_image or not raw_shop_cn)
        ):
            gudo_product = lookup_gudo_product_for_sku(code_raw)

        pname = raw_name or (product.name if product else "") or (gudo_product["name"] if gudo_product else "")
        pname = pname.strip()
        if not pname:
            raise ExternalOrderError(f"Dòng {idx}: thiếu tên sản phẩm")
        qty = int(raw.get("quantity") or 1)
        if qty < 1:
            raise ExternalOrderError(f"Dòng {idx}: số lượng phải ≥ 1")
        unit = raw_unit
        if unit <= 0 and product is not None:
            unit = _money(product.price)
        elif unit <= 0 and gudo_product is not None:
            unit = _money(gudo_product.get("price"))
        if unit < 0:
            raise ExternalOrderError(f"Dòng {idx}: giá không hợp lệ")
        url = (
            raw_url
            or ((product.link_default or "").strip() if product else "")
            or ((gudo_product.get("source_url") or "").strip() if gudo_product else "")
            or (infer_source_url_from_sku(code_raw) or "")
        )
        total = (unit * qty).quantize(Decimal("0.01"))
        subtotal += total
        color = (raw.get("color") or "").strip() or None
        size = (raw.get("size") or "").strip() or infer_size_from_sku(code_raw) or None
        image = (
            raw_image[:500]
            or ((product.main_image or "").strip()[:500] if product else "")
            or ((gudo_product.get("image") or "").strip()[:500] if gudo_product else "")
            or None
        )
        shop_cn_snap = (
            (raw.get("shop_name_chinese") or "").strip()[:255]
            or ((product.shop_name_chinese or "").strip()[:255] if product else "")
            or ((gudo_product.get("shop_name_chinese") or "").strip()[:255] if gudo_product else "")
            or None
        )
        short_ems_snap = (
            (raw.get("short_ems_name") or raw.get("category_l3") or raw.get("short_name") or "").strip()[:200]
            or ((gudo_product.get("short_ems_name") or "").strip()[:200] if gudo_product else "")
            or None
        )
        weight_snap = (
            _parse_weight_grams(raw.get("weight_grams") if raw.get("weight_grams") is not None else raw.get("weight"))
            or (gudo_product.get("weight_grams") if gudo_product else None)
        )
        lines.append(
            {
                "product_id": product.id if product else None,
                "product_name": pname[:500],
                "product_image": image,
                "unit_price": unit,
                "quantity": qty,
                "total_price": total,
                "selected_size": size,
                "selected_color": color,
                "selected_color_name": color,
                "source_url": url or None,
                "source_platform": detect_source_platform(url),
                "product_sku_snapshot": normalize_order_sku(
                    code_raw,
                    fallback_code=(
                        (product.code or "")
                        if product
                        else ((gudo_product.get("code") or "") if gudo_product else "")
                    ),
                ),
                "shop_name_chinese_snapshot": shop_cn_snap,
                "short_ems_name_snapshot": short_ems_snap,
                "weight_grams_snapshot": weight_snap,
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

    order_kwargs: Dict[str, Any] = dict(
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
    if created_at is not None:
        order_kwargs["created_at"] = created_at
    order = Order(**order_kwargs)
    from app.services.purchase_flow import sync_incomplete_info_tag

    sync_incomplete_info_tag(order)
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
