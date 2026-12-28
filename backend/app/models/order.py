# backend/app/models/order.py - COMPLETE WITH FIXED RELATIONSHIPS
from sqlalchemy import Column, Integer, String, Boolean, Date, DateTime, Enum, Text, Float, ForeignKey, JSON, Numeric, event, inspect
from sqlalchemy.sql import func
from sqlalchemy.orm import relationship
import enum
import re
from app.db.base import Base

_PURE_DIGITS_8PLUS_RE = re.compile(r"^\d{8,}$")
_A188_SHORT_CODE_RE = re.compile(r"a188([A-Za-z][A-Za-z0-9/_-]{1,30})$", re.IGNORECASE)


def is_polluted_variant_sku_snapshot(val: str | None) -> bool:
    """
    Nhận diện `product_sku_snapshot` bị lưu nhầm từ skuId số của 1688 (vd 6130592272410)
    hoặc tên màu biến thể (vd 'màu đen', 'B1859 # đỏ rượu') thay vì mã SP dạng chữ+số (W8059, B7139).
    Giữ nguyên các mã hợp lệ như W8059, B7139, Q0140/37/1, CL3009/38, A690798493077/M/17.
    """
    s = (val or "").strip()
    if not s:
        return True
    if _PURE_DIGITS_8PLUS_RE.match(s):
        return True
    if not any(ch.isdigit() for ch in s):
        return True
    if " " in s or "#" in s:
        return True
    return False


def extract_product_short_code(product) -> str | None:
    """Lấy mã SP chuẩn của shop (dạng chữ+4 số như W8059, B7139) từ đối tượng Product."""
    if product is None:
        return None
    code = (getattr(product, "code", None) or "").strip()
    if code:
        return code[:100]
    pid = (getattr(product, "product_id", None) or "").strip()
    if pid:
        m = _A188_SHORT_CODE_RE.search(pid)
        if m:
            return m.group(1).upper()[:100]
    base_sku = (getattr(product, "base_sku", None) or "").strip()
    if base_sku:
        return base_sku[:100]
    return pid[:100] or None

class OrderStatus(enum.Enum):
    PENDING = "pending"              # Chờ xác nhận
    WAITING_DEPOSIT = "waiting_deposit"  # Chờ đặt cọc
    DEPOSIT_PAID = "deposit_paid"    # Đã đặt cọc
    CONFIRMED = "confirmed"          # Đã xác nhận
    PROCESSING = "processing"        # Đang xử lý
    SHIPPING = "shipping"            # Đang giao hàng
    DELIVERED = "delivered"          # Đã giao hàng
    COMPLETED = "completed"          # Đã hoàn thành (đã đánh giá)
    RETURNED = "returned"            # Đơn hoàn đã trả shop (shop xác nhận đã nhận lại)
    CANCELLED = "cancelled"          # Đã hủy

class PaymentMethod(enum.Enum):
    COD = "cod"                      # Thanh toán khi nhận hàng
    BANK_TRANSFER = "bank_transfer"  # Chuyển khoản ngân hàng
    VNPAY = "vnpay"
    MOMO = "momo"
    ZALOPAY = "zalopay"

class PaymentStatus(enum.Enum):
    PENDING = "pending"              # Chờ thanh toán
    DEPOSIT_PAID = "deposit_paid"    # Đã đặt cọc
    PARTIALLY_PAID = "partially_paid" # Đã thanh toán một phần
    PAID = "paid"                    # Đã thanh toán đủ
    FAILED = "failed"                # Thanh toán thất bại
    REFUNDED = "refunded"            # Đã hoàn tiền

class DepositType(enum.Enum):
    NONE = "none"                    # Không cần cọc
    PERCENT_30 = "percent_30"        # Cọc 30%
    PERCENT_100 = "percent_100"      # Cọc 100%

class Order(Base):
    __tablename__ = "orders"
    
    id = Column(Integer, primary_key=True, index=True)
    order_code = Column(String(50), unique=True, index=True, nullable=False)
    
    # Thông tin khách hàng
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=True)  # nullable=True cho khách vãng lai
    customer_name = Column(String(255), nullable=False)
    customer_phone = Column(String(20), nullable=False)
    customer_email = Column(String(255))
    customer_address = Column(Text, nullable=False)
    shipping_address = Column(Text, nullable=True)  # legacy DB column; copy from customer_address when creating
    customer_note = Column(Text)
    # fbp/fbc/IP/UA/geo lúc checkout — Purchase CAPI (webhook) vẫn khớp click Meta.
    meta_ads_context = Column(JSON, nullable=True)
    
    # Thông tin đơn hàng
    subtotal = Column(Numeric(12, 2), default=0)
    shipping_fee = Column(Numeric(12, 2), default=0)
    discount_amount = Column(Numeric(12, 2), default=0)
    wallet_amount_used = Column(Numeric(12, 2), default=0)
    total_amount = Column(Numeric(12, 2), default=0)
    referrer_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)

    # Tuyến xử lý được snapshot khi checkout; các đơn cùng checkout_group_id
    # là các phần TQ/VN được tách từ cùng một giỏ hàng.
    fulfillment_source = Column(String(20), nullable=False, default="vietnam", index=True)
    # Kênh tạo đơn: web (khách tự đặt) | zalo | facebook | other (admin nhập đơn ngoài). Rỗng/NULL = web.
    order_channel = Column(String(20), nullable=True, default="web", index=True)
    # Đơn kéo về từ cổng xuất bên ngoài (vd shop NanoAI): nguồn + id đơn bên đó — upsert không trùng.
    external_source_id = Column(Integer, nullable=True, index=True)
    external_ref = Column(String(64), nullable=True, index=True)
    fulfillment_needs_review = Column(Boolean, nullable=False, default=False, index=True)
    checkout_group_id = Column(String(36), nullable=True, index=True)
    split_index = Column(Integer, nullable=False, default=1)
    stock_hold_expires_at = Column(DateTime(timezone=True), nullable=True, index=True)
    deposit_reminded_at_2h = Column(DateTime(timezone=True), nullable=True)
    deposit_reminded_at_20h = Column(DateTime(timezone=True), nullable=True)
    deposit_hold_overdue = Column(Boolean, nullable=False, default=False, index=True)
    stock_hold_released_at = Column(DateTime(timezone=True), nullable=True)
    # Ưu đãi cọc sớm (nhắc lần 2): trừ vào tiền còn lại nếu cọc trước hạn — xem services/deposit_offer.py.
    deposit_offer_amount = Column(Numeric(12, 2), nullable=True)
    deposit_offer_expires_at = Column(DateTime(timezone=True), nullable=True)
    deposit_offer_applied_at = Column(DateTime(timezone=True), nullable=True)
    deposit_exception = Column(Boolean, nullable=False, default=False, index=True)
    deposit_exception_note = Column(Text, nullable=True)
    
    # Thông tin đặt cọc (Enum dùng value trong DB: 'percent_30', 'waiting_deposit', ...)
    _enum_values = lambda x: [e.value for e in x]
    requires_deposit = Column(Boolean, default=False)
    deposit_type = Column(Enum(DepositType, values_callable=_enum_values), default=DepositType.NONE)
    deposit_percentage = Column(Integer, default=0)
    deposit_amount = Column(Numeric(12, 2), default=0)
    deposit_paid = Column(Numeric(12, 2), default=0)
    remaining_amount = Column(Numeric(12, 2), default=0)

    # Trạng thái
    status = Column(Enum(OrderStatus, values_callable=_enum_values), default=OrderStatus.PENDING)
    payment_method = Column(Enum(PaymentMethod, values_callable=_enum_values))
    payment_status = Column(Enum(PaymentStatus, values_callable=_enum_values), default=PaymentStatus.PENDING)
    
    # Thông tin vận chuyển
    shipping_method = Column(String(100))
    shipping_provider = Column(String(100))
    tracking_number = Column(String(100))
    estimated_delivery = Column(DateTime(timezone=True))
    actual_delivery = Column(DateTime(timezone=True))
    
    # Thông tin quản trị
    admin_notes = Column(Text)
    # Ghi chú / chú ý riêng của admin cho đơn trên bảng Quản lý đơn đặt và gửi (khác customer_note và nhật ký hệ thống admin_notes).
    purchase_note = Column(Text, nullable=True)
    # Tag admin tự gắn cho đơn (theo dõi nội bộ), lưu dạng ",tag 1,tag 2," để lọc bằng LIKE.
    admin_tags = Column(String(500), nullable=True)
    # Ngày admin gắn từng tag: {"tag thường": "YYYY-MM-DDTHH:MM:SSZ"} (UTC) — lọc theo ngày gắn tag.
    admin_tag_stamps = Column(JSON, nullable=True)
    # Trọng lượng đóng gói (gram) do người đóng đơn nhập — ưu tiên hơn Product.weight khi gửi EMS.
    shipping_weight_grams = Column(Integer, nullable=True)
    # Số gói ghi trên kiện: nối tiếp mã EMS H<DDMMYY><số> đã cấp trong ngày và các kiện chưa gửi; giữ nguyên qua ngày,
    # chỉ về 1 khi sang ngày mới và không còn kiện nào chờ gửi.
    # Tự xoá khi đơn rời «Đang đóng hàng»; lúc gửi EMS số này thành đuôi mã H của gói.
    packing_seq = Column(Integer, nullable=True)
    # Ngày (giờ VN) đánh số gói.
    packing_seq_date = Column(Date, nullable=True)
    cancelled_reason = Column(Text)
    processed_by = Column(Integer, ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True)
    # Nhân viên chốt đơn đã liên hệ tư vấn khách
    staff_consultation_contacted = Column(Boolean, default=False, nullable=False)
    
    # Timestamps
    deposit_paid_at = Column(DateTime(timezone=True))
    confirmed_at = Column(DateTime(timezone=True))
    shipped_at = Column(DateTime(timezone=True))
    delivered_at = Column(DateTime(timezone=True))
    review_reminder_sent_at = Column(DateTime(timezone=True), nullable=True)
    completed_at = Column(DateTime(timezone=True))
    cancelled_at = Column(DateTime(timezone=True))
    returned_at = Column(DateTime(timezone=True))
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())
    
    # ========== RELATIONSHIPS ==========
    user = relationship("User", back_populates="orders", foreign_keys=[user_id])
    items = relationship("OrderItem", back_populates="order", cascade="all, delete-orphan")
    payments = relationship("Payment", back_populates="order", cascade="all, delete-orphan")
    admin_manager = relationship("AdminUser", back_populates="orders_managed")
    # ===================================
    
    @property
    def auto_weight_grams(self):
        """Tổng trọng lượng ước tính (gram) từ Product.weight của các dòng còn hiệu lực."""
        from app.services.purchase_ems_dispatch import order_auto_weight_grams

        return order_auto_weight_grams(self)

    def __repr__(self):
        return f"<Order {self.order_code}>"

class OrderItem(Base):
    __tablename__ = "order_items"
    
    id = Column(Integer, primary_key=True, index=True)
    order_id = Column(Integer, ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, index=True)
    # NULL: dòng hàng đơn ngoài (Zalo/FB) chưa có sản phẩm trên web — chỉ có link TQ.
    product_id = Column(Integer, ForeignKey("products.id", ondelete="SET NULL"), nullable=True, index=True)
    product_name = Column(String(500), nullable=False)
    product_image = Column(String(500))
    
    # Thông tin sản phẩm tại thời điểm đặt hàng
    unit_price = Column(Numeric(12, 2), nullable=False)
    price = Column(Numeric(12, 2), nullable=True)  # legacy DB column; copy from unit_price
    quantity = Column(Integer, nullable=False, default=1)
    total_price = Column(Numeric(12, 2), nullable=False)
    
    # Thông tin variant
    selected_size = Column(String(500))
    selected_color = Column(String(500))
    selected_color_name = Column(String(500))
    
    # Đặt cọc cho sản phẩm
    requires_deposit = Column(Boolean, default=False)
    deposit_amount = Column(Numeric(12, 2), default=0)

    # Snapshot nguồn/route để lịch sử đơn không đổi khi sản phẩm bị sửa.
    fulfillment_source = Column(String(20), nullable=False, default="vietnam", index=True)
    source_platform = Column(String(20), nullable=True)
    source_url = Column(Text, nullable=True)
    product_sku_snapshot = Column(String(100), nullable=True)
    # Snapshot phục vụ đơn ngoài / đơn đồng bộ từ shop đối tác (vd gudo.vn — product_id = NULL)
    shop_name_chinese_snapshot = Column(String(255), nullable=True)
    short_ems_name_snapshot = Column(String(200), nullable=True)
    weight_grams_snapshot = Column(Integer, nullable=True)

    # Mua hàng TQ (1688/Taobao) cho dòng này — admin nhập; dùng để ghép hàng về đúng khách.
    tq_order_no = Column(String(64), nullable=True, index=True)  # Mã đơn 1688/Taobao
    tq_tracking_no = Column(String(64), nullable=True, index=True)  # Mã vận chuyển TQ
    # Ngày admin nhập mã đơn TQ / mã vận chuyển TQ / đánh dấu hết hàng (tự ghi khi đổi giá trị).
    tq_order_at = Column(DateTime(timezone=True), nullable=True)
    tq_tracking_at = Column(DateTime(timezone=True), nullable=True)
    out_of_stock_at = Column(DateTime(timezone=True), nullable=True)
    # '' = bình thường | out_of_stock = hết hàng | defect = hàng lỗi | cancelled = khách huỷ dòng
    purchase_status = Column(String(20), nullable=True)
    purchased_at = Column(DateTime(timezone=True), nullable=True)
    received_at = Column(DateTime(timezone=True), nullable=True, index=True)  # Đã về kho VN
    packing_at = Column(DateTime(timezone=True), nullable=True)  # Đang đóng gói dòng sản phẩm này
    is_warehouse_item = Column(Boolean, nullable=False, default=False)

    # Tồn kho thanh lý: giữ khi đã cọc, trừ khi giao thành công
    warehouse_stock_reserved_at = Column(DateTime(timezone=True), nullable=True)
    warehouse_stock_deducted_at = Column(DateTime(timezone=True), nullable=True)
    warehouse_stock_additive = Column(Boolean, nullable=False, default=False)

    # Mô tả + màu + size đã chuẩn hóa để tìm theo chữ — tự ghi khi lưu dòng (xem services/order_item_search.py).
    search_text = Column(Text, nullable=True)
    
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    
    # ========== RELATIONSHIPS ==========
    order = relationship("Order", back_populates="items")
    product = relationship("Product", lazy="joined")
    # ===================================

    @property
    def product_slug(self):
        return self.product.slug if self.product else None

    @property
    def product_code(self):
        return self.product.product_id if self.product else None

    @property
    def product_sku(self):
        snap = (self.product_sku_snapshot or "").strip()
        prod_code = extract_product_short_code(self.product) if self.product else None
        if snap and (not prod_code or not is_polluted_variant_sku_snapshot(snap)):
            return snap
        return prod_code or (snap or None)

    @property
    def product_url(self):
        """Link nguồn TQ (Excel `product_url` → `link_default`)."""
        return self.source_url or (self.product.link_default if self.product else None)

    @property
    def shop_name_chinese(self):
        """Tên shop Trung Quốc của sản phẩm (ưu tiên snapshot nhập tay / đối tác, fallback DB 188)."""
        snap = (self.shop_name_chinese_snapshot or "").strip()
        if snap:
            return snap
        val = (self.product.shop_name_chinese or "").strip() if self.product else ""
        return val or None

    @property
    def short_ems_name(self):
        """Tên tóm tắt cho file gửi EMS: danh mục cấp 3 trên web, hoặc snapshot từ nguồn ngoài, fallback tên SP."""
        if self.product:
            for attr in ("sub_subcategory", "subcategory", "category"):
                v = (getattr(self.product, attr, None) or "").strip()
                if v:
                    return v
        snap = (self.short_ems_name_snapshot or "").strip()
        if snap:
            return snap
        return (self.product_name or "").strip() or None

    @property
    def product_weight_grams(self):
        """Trọng lượng 1 sản phẩm đổi ra gram từ Product.weight hoặc snapshot nguồn ngoài (nếu có)."""
        if self.product:
            from app.services.purchase_ems_dispatch import parse_weight_to_grams

            w = parse_weight_to_grams(self.product.weight)
            if w:
                return w
        if self.weight_grams_snapshot and int(self.weight_grams_snapshot) > 0:
            return int(self.weight_grams_snapshot)
        return None


@event.listens_for(OrderItem, "before_insert")
def _order_item_search_text_on_insert(_mapper, connection, target):
    from app.services.order_item_search import refresh_item_before_save

    refresh_item_before_save(connection, target)


@event.listens_for(OrderItem, "before_update")
def _order_item_search_text_on_update(_mapper, connection, target):
    from app.services.order_item_search import ITEM_SOURCE_FIELDS, refresh_item_before_save

    attrs = inspect(target).attrs
    if any(attrs[f].history.has_changes() for f in ITEM_SOURCE_FIELDS):
        refresh_item_before_save(connection, target)


class Payment(Base):
    __tablename__ = "payments"
    
    id = Column(Integer, primary_key=True, index=True)
    payment_code = Column(String(50), unique=True, index=True)
    order_id = Column(Integer, ForeignKey("orders.id", ondelete="CASCADE"), nullable=False)
    
    # Thông tin thanh toán (Enum dùng value trong DB)
    _enum_values = lambda x: [e.value for e in x]
    amount = Column(Numeric(12, 2), nullable=False)
    payment_method = Column(Enum(PaymentMethod, values_callable=_enum_values), nullable=False)
    payment_type = Column(String(50))
    payment_status = Column(Enum(PaymentStatus, values_callable=_enum_values), default=PaymentStatus.PENDING)
    
    # Thông tin chuyển khoản
    bank_name = Column(String(100))
    account_number = Column(String(50))
    account_name = Column(String(255))
    # Nội dung CK khớp QR SePay (pending → webhook đối chiếu trực tiếp, không suy đoán từ SMS)
    transfer_content = Column(Text, nullable=True)
    transaction_code = Column(String(100))
    transfer_date = Column(DateTime(timezone=True))
    
    # Xác nhận của admin
    confirmed_by = Column(Integer, ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True)
    confirmed_at = Column(DateTime(timezone=True))
    confirmation_note = Column(Text)
    
    # Metadata
    payment_gateway_data = Column(JSON)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())
    
    # ========== RELATIONSHIPS ==========
    order = relationship("Order", back_populates="payments")
    admin_confirmer = relationship("AdminUser")
    # ===================================


class OrderStatusOverride(Base):
    __tablename__ = "order_status_overrides"

    id = Column(Integer, primary_key=True, index=True)
    order_id = Column(Integer, ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, index=True)
    from_status = Column(String(40), nullable=False)
    to_status = Column(String(40), nullable=False)
    admin_id = Column(Integer, ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True, index=True)
    reason = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class OrderRevision(Base):
    """Lịch sử admin sửa đơn: lưu bản chụp đầy đủ trước/sau mỗi lần sửa + danh sách thay đổi."""

    __tablename__ = "order_revisions"

    id = Column(Integer, primary_key=True, index=True)
    order_id = Column(Integer, ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, index=True)
    revision_no = Column(Integer, nullable=False, default=1)
    admin_id = Column(Integer, ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True, index=True)
    admin_name = Column(String(255), nullable=True)
    reason = Column(Text, nullable=True)
    # [{scope, action, field, label, item_id, item_name, old, new}]
    changes = Column(JSON, nullable=False, default=list)
    snapshot_before = Column(JSON, nullable=False)
    snapshot_after = Column(JSON, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

# ---------------------------------------------------------------------------
# Tự ghi ngày admin nhập dữ liệu (dùng cho bộ lọc ngày ở Quản lý đơn đặt & gửi).
# Gắn vào sự kiện gán thuộc tính để mọi nơi ghi (bảng sheet, quét, import...) đều được ghi ngày.
# ---------------------------------------------------------------------------
from datetime import datetime as _dt, timezone as _tz  # noqa: E402

from sqlalchemy import event as _sa_event  # noqa: E402

TAG_STAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def _utc_now():
    return _dt.now(_tz.utc)


def _str_or_empty(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def tag_stamp_key(tag: str) -> str:
    return " ".join(str(tag or "").split()).lower()


def _tag_keys(raw) -> set:
    if not isinstance(raw, str):
        return set()
    return {tag_stamp_key(t) for t in raw.split(",") if t.strip()}


@_sa_event.listens_for(OrderItem.tq_order_no, "set", active_history=True)
def _stamp_tq_order_no(target, value, oldvalue, initiator):
    new, old = _str_or_empty(value), _str_or_empty(oldvalue)
    if new.upper() != old.upper():
        target.tq_order_at = _utc_now() if new else None


@_sa_event.listens_for(OrderItem.tq_tracking_no, "set", active_history=True)
def _stamp_tq_tracking_no(target, value, oldvalue, initiator):
    new, old = _str_or_empty(value), _str_or_empty(oldvalue)
    if new.upper() != old.upper():
        target.tq_tracking_at = _utc_now() if new else None


@_sa_event.listens_for(OrderItem.purchase_status, "set", active_history=True)
def _stamp_out_of_stock(target, value, oldvalue, initiator):
    new, old = _str_or_empty(value), _str_or_empty(oldvalue)
    if new == old:
        return
    target.out_of_stock_at = _utc_now() if new == "out_of_stock" else None


@_sa_event.listens_for(Order.admin_tags, "set", active_history=True)
def _stamp_admin_tags(target, value, oldvalue, initiator):
    new_keys, old_keys = _tag_keys(value), _tag_keys(oldvalue)
    if new_keys == old_keys:
        return
    stamps = dict(target.admin_tag_stamps or {})
    now = _utc_now().strftime(TAG_STAMP_FORMAT)
    for key in new_keys - old_keys:
        stamps[key] = now
    for key in old_keys - new_keys:
        stamps.pop(key, None)
    target.admin_tag_stamps = stamps or None
