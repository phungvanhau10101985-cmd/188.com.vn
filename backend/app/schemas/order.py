# backend/app/schemas/order.py - ORDER SCHEMAS WITH DEPOSIT
from pydantic import BaseModel, Field, field_validator, EmailStr
from typing import Optional, List, Dict, Any
from datetime import datetime
from enum import Enum
from decimal import Decimal

class OrderStatus(str, Enum):
    PENDING = "pending"
    WAITING_DEPOSIT = "waiting_deposit"
    DEPOSIT_PAID = "deposit_paid"
    CONFIRMED = "confirmed"
    PROCESSING = "processing"
    SHIPPING = "shipping"
    DELIVERED = "delivered"
    COMPLETED = "completed"
    RETURNED = "returned"
    CANCELLED = "cancelled"

class PaymentStatus(str, Enum):
    PENDING = "pending"
    DEPOSIT_PAID = "deposit_paid"
    PARTIALLY_PAID = "partially_paid"
    PAID = "paid"
    FAILED = "failed"
    REFUNDED = "refunded"

class PaymentMethod(str, Enum):
    COD = "cod"
    BANK_TRANSFER = "bank_transfer"
    VNPAY = "vnpay"
    MOMO = "momo"
    ZALOPAY = "zalopay"

class DepositType(str, Enum):
    NONE = "none"
    PERCENT_30 = "percent_30"
    PERCENT_100 = "percent_100"

# ========== ORDER ITEM SCHEMAS ==========
class OrderItemCreate(BaseModel):
    product_id: int
    quantity: int = Field(1, ge=1)
    selected_size: Optional[str] = None
    selected_color: Optional[str] = None
    selected_color_name: Optional[str] = None
    google_pv2_token: Optional[str] = Field(
        None,
        max_length=4096,
        description="JWT pv2 chiết khấu tự động Google (tuỳ chọn — ưu tiên khóa giá từ giỏ hàng)",
    )

class OrderItemResponse(BaseModel):
    id: int
    product_id: Optional[int] = None
    product_slug: Optional[str] = None
    product_code: Optional[str] = None
    product_sku: Optional[str] = None
    product_name: str
    product_image: Optional[str]
    unit_price: Decimal
    quantity: int
    total_price: Decimal
    selected_size: Optional[str]
    selected_color: Optional[str]
    selected_color_name: Optional[str]
    requires_deposit: bool
    deposit_amount: Decimal
    fulfillment_source: str = "vietnam"
    source_platform: Optional[str] = None
    is_warehouse_item: bool = False
    
    class Config:
        from_attributes = True

# ========== ORDER SCHEMAS ==========
class OrderCreate(BaseModel):
    """Schema for creating order"""
    customer_name: str = Field(..., min_length=2, max_length=255)
    customer_phone: str = Field(..., min_length=10, max_length=20)
    customer_email: EmailStr = Field(..., description="Bắt buộc cho mọi đơn (kể cả khách)")
    customer_address: str = Field(..., min_length=5)
    customer_note: Optional[str] = None
    payment_method: PaymentMethod
    shipping_method: Optional[str] = None
    items: List[OrderItemCreate]
    
    # Deposit information (calculated on backend)
    deposit_type: Optional[DepositType] = None
    wallet_amount: Optional[Decimal] = Field(default=None, ge=0, description="Số tiền trả bằng ví affiliate")
    referral_code: Optional[str] = Field(default=None, max_length=32, description="Mã ref từ cookie/link affiliate")
    promo_code: Optional[str] = Field(default=None, max_length=50, description="Mã khuyến mãi (vd: WELCOME188)")
    meta_fbp: Optional[str] = Field(default=None, max_length=128, description="Cookie _fbp Meta")
    meta_fbc: Optional[str] = Field(default=None, max_length=2048, description="Cookie _fbc / click ID Meta")
    shipping_province: Optional[str] = Field(default=None, max_length=255)
    shipping_district: Optional[str] = Field(default=None, max_length=255)

class OrderUpdate(BaseModel):
    """Schema for updating order (admin only)"""
    status: Optional[OrderStatus] = None
    payment_status: Optional[PaymentStatus] = None
    admin_notes: Optional[str] = None
    purchase_note: Optional[str] = Field(None, max_length=2000)
    tracking_number: Optional[str] = None
    shipping_provider: Optional[str] = None
    estimated_delivery: Optional[datetime] = None
    cancelled_reason: Optional[str] = None
    staff_consultation_contacted: Optional[bool] = None
    override_reason: Optional[str] = Field(default=None, min_length=5, max_length=1000)

class OrderResponse(BaseModel):
    """Order response for users"""
    id: int
    order_code: str
    customer_name: str
    customer_phone: str
    customer_email: Optional[str]
    customer_address: Optional[str] = None  # legacy DB có thể NULL
    customer_note: Optional[str]
    
    # Order amounts
    subtotal: Decimal
    shipping_fee: Decimal
    discount_amount: Decimal
    wallet_amount_used: Decimal = Decimal('0')
    total_amount: Decimal
    fulfillment_source: str = "vietnam"
    fulfillment_needs_review: bool = False
    checkout_group_id: Optional[str] = None
    split_index: int = 1
    
    # Deposit information
    requires_deposit: bool
    deposit_type: Optional[DepositType]
    deposit_percentage: Optional[int]
    deposit_amount: Decimal
    deposit_paid: Decimal
    remaining_amount: Decimal
    
    # Status
    status: OrderStatus
    payment_method: Optional[PaymentMethod]
    payment_status: PaymentStatus
    
    # Shipping
    shipping_method: Optional[str]
    shipping_provider: Optional[str]
    tracking_number: Optional[str]
    estimated_delivery: Optional[datetime]
    actual_delivery: Optional[datetime]
    stock_hold_expires_at: Optional[datetime] = None
    deposit_hold_overdue: bool = False
    deposit_offer_amount: Optional[Decimal] = None
    deposit_offer_expires_at: Optional[datetime] = None
    deposit_offer_applied_at: Optional[datetime] = None
    deposit_exception: bool = False
    deposit_exception_note: Optional[str] = None
    
    # Items
    items: List[OrderItemResponse]
    
    # Timestamps
    created_at: Optional[datetime] = None  # DB có thể trả None
    deposit_paid_at: Optional[datetime]
    confirmed_at: Optional[datetime]
    shipped_at: Optional[datetime]
    delivered_at: Optional[datetime]
    completed_at: Optional[datetime]
    can_confirm_received: bool = False

    @field_validator("status", "deposit_type", "payment_method", "payment_status", mode="before")
    @classmethod
    def coerce_enum_from_value(cls, v, info):
        """Chấp nhận enum từ model (có .value) hoặc chuỗi để tránh lỗi khi trả order từ SQLAlchemy."""
        if v is None:
            return None
        if isinstance(v, str):
            enum_cls = {"status": OrderStatus, "deposit_type": DepositType, "payment_method": PaymentMethod, "payment_status": PaymentStatus}[info.field_name]
            return enum_cls(v)
        if hasattr(v, "value"):
            enum_cls = {"status": OrderStatus, "deposit_type": DepositType, "payment_method": PaymentMethod, "payment_status": PaymentStatus}[info.field_name]
            return enum_cls(v.value)
        return v
    
    class Config:
        from_attributes = True


class OrderCreateResponse(BaseModel):
    orders: List[OrderResponse]
    checkout_group_id: str
    charged_shipping_fee: Decimal
    next_action_order_id: Optional[int] = None

# ========== ADMIN ORDER SCHEMAS ==========
class AdminOrderItemResponse(OrderItemResponse):
    """Chi tiết dòng đơn cho admin — gồm link nguồn TQ & tên shop TQ (không trả cho khách)."""
    product_url: Optional[str] = None
    shop_name_chinese: Optional[str] = None
    short_ems_name: Optional[str] = None
    product_weight_grams: Optional[int] = None
    tq_order_no: Optional[str] = None
    tq_tracking_no: Optional[str] = None
    purchase_status: Optional[str] = None
    purchased_at: Optional[datetime] = None
    received_at: Optional[datetime] = None
    packing_at: Optional[datetime] = None
    tq_order_at: Optional[datetime] = None
    tq_tracking_at: Optional[datetime] = None
    out_of_stock_at: Optional[datetime] = None

    class Config:
        from_attributes = True


class AdminOrderResponse(OrderResponse):
    """Extended order response for admin"""
    user_id: Optional[int]
    processed_by: Optional[int]
    admin_notes: Optional[str]
    purchase_note: Optional[str] = None
    order_channel: Optional[str] = "web"
    external_source_id: Optional[int] = None
    external_source_name: Optional[str] = None
    admin_tags: List[str] = Field(default_factory=list)
    shipping_weight_grams: Optional[int] = None
    auto_weight_grams: Optional[int] = None
    packing_seq: Optional[int] = None
    cancelled_reason: Optional[str]
    updated_at: Optional[datetime]
    staff_consultation_contacted: bool = False
    sla_warnings: List[str] = Field(default_factory=list)
    items: List[AdminOrderItemResponse]

    @field_validator("admin_tags", mode="before")
    @classmethod
    def split_admin_tags(cls, v):
        if v is None:
            return []
        if isinstance(v, str):
            return [t for t in v.split(",") if t.strip()]
        return v
    
    class Config:
        from_attributes = True


class AdminOrderListPagination(BaseModel):
    skip: int = 0
    limit: int = 50
    filtered_total: int = 0


class ReceivablePeriodStat(BaseModel):
    key: str
    label: str
    order_count: int = 0
    order_total: Decimal = Decimal("0")
    deposit_collected: Decimal = Decimal("0")
    amount_due: Decimal = Decimal("0")


class DepositedNoEmsReceivable(BaseModel):
    """Tổng tiền còn phải thu của đơn đã cọc, chưa gửi (chưa có mã EMS)."""
    order_count: int = 0
    order_total: Decimal = Decimal("0")
    deposit_collected: Decimal = Decimal("0")
    amount_due: Decimal = Decimal("0")
    periods: List[ReceivablePeriodStat] = []


class AdminOrderSearchInfo(BaseModel):
    """exact = khớp đủ | loose = khớp khi bỏ qua dấu | partial = không có đơn khớp hết, đang hiện đơn gần nhất."""
    mode: str = "exact"
    matched_item_ids: List[int] = []


class PurchaseVisualSearchOut(BaseModel):
    """Kết quả tìm bằng vector ảnh: dòng hàng trong đơn, giống nhất trước."""
    item_ids: List[int] = []
    images_ready: int = 0
    images_total: int = 0


class AdminOrderListResponse(BaseModel):
    items: List[AdminOrderResponse]
    pagination: AdminOrderListPagination
    search: Optional[AdminOrderSearchInfo] = None
    receivable: Optional[DepositedNoEmsReceivable] = None


class DepositConfirmedEmailOut(BaseModel):
    """Kết quả gửi email «Đã nhận cọc» cho khách (admin xác nhận cọc)."""
    sent: bool = False
    to: Optional[str] = None
    detail: str = ""


class AdminOrderDepositConfirmOut(BaseModel):
    order: AdminOrderResponse
    deposit_email: DepositConfirmedEmailOut

class DepositPercentStat(BaseModel):
    """Một mức % đặt cọc trong kỳ (chỉ đơn đã cọc, đã khử trùng)."""
    percent: int = 0
    orders: int = 0
    revenue: Decimal = Decimal("0")
    amount: Decimal = Decimal("0")


class AdminOrderStats(BaseModel):
    """Order statistics for admin dashboard"""
    total_orders: int
    total_revenue: Decimal
    orders_including_cancelled: int = 0
    pending_orders: int
    waiting_deposit_orders: int
    deposit_overdue_orders: int = 0
    deposit_paid_orders: int
    confirmed_orders: int
    processing_orders: int
    shipping_orders: int
    delivered_orders: int
    completed_orders: int
    returned_orders: int = 0
    cancelled_orders: int
    deposited_orders: int = 0
    deposited_revenue: Decimal = Decimal("0")
    deposited_amount: Decimal = Decimal("0")
    deposited_no_ems_orders: int = 0
    deposit_percent_breakdown: List[DepositPercentStat] = []
    period_label: Optional[str] = None
    date_from: Optional[str] = None
    date_to: Optional[str] = None

# ========== PAYMENT SCHEMAS ==========
class PaymentCreate(BaseModel):
    """Schema for creating payment (deposit)"""
    order_id: int
    amount: Decimal = Field(..., gt=0)
    payment_method: PaymentMethod
    bank_name: Optional[str] = None
    account_number: Optional[str] = None
    account_name: Optional[str] = None
    transaction_code: Optional[str] = None
    transfer_date: Optional[datetime] = None

class PaymentConfirm(BaseModel):
    """Schema for admin to confirm payment"""
    payment_id: int
    is_confirmed: bool = True
    confirmation_note: Optional[str] = None
    received_amount: Optional[Decimal] = Field(
        None,
        gt=0,
        description="Số tiền đã nhận cọc; bắt buộc khi xác nhận",
    )


class ExternalOrderItemIn(BaseModel):
    """Dòng hàng đơn ngoài: có mã SKU web (tuỳ chọn) hoặc chỉ link TQ."""
    sku: Optional[str] = Field(None, max_length=100, description="Mã đặt, vd C0156/XL/2 hoặc Cl3009/38")
    product_name: Optional[str] = Field(None, max_length=500)
    image: Optional[str] = Field(None, max_length=500)
    source_url: Optional[str] = Field(None, max_length=2000)
    shop_name_chinese: Optional[str] = Field(None, max_length=255)
    short_ems_name: Optional[str] = Field(None, max_length=200)
    weight_grams: Optional[int] = Field(None, ge=1, le=100_000)
    color: Optional[str] = Field(None, max_length=200)
    size: Optional[str] = Field(None, max_length=100)
    quantity: int = Field(1, ge=1, le=999)
    unit_price: Decimal = Field(Decimal("0"), ge=0)


class OrderSourceTestIn(BaseModel):
    url: str = Field(..., min_length=8, max_length=2000)


class OrderSourceCreate(BaseModel):
    name: Optional[str] = Field(None, max_length=120)
    url: str = Field(..., min_length=8, max_length=2000)


class OrderSourceUpdate(BaseModel):
    name: Optional[str] = Field(None, max_length=120)
    url: Optional[str] = Field(None, max_length=2000)
    enabled: Optional[bool] = None
    outbound_enabled: Optional[bool] = None


class ExternalOrderCreate(BaseModel):
    """Admin tạo đơn khách đặt qua Zalo / Facebook."""
    channel: str = Field(..., pattern="^(zalo|facebook|other)$")
    customer_name: str = Field(..., min_length=1, max_length=255)
    customer_phone: str = Field("", max_length=30, description="Có thể để trống nếu khách chưa cho — đơn tự gắn tag «Chưa đủ thông tin»")
    customer_address: str = Field("", max_length=2000, description="Có thể để trống nếu khách chưa cho")
    customer_note: Optional[str] = None
    fulfillment_source: str = Field("china", pattern="^(china|vietnam)$")
    shipping_fee: Decimal = Field(Decimal("0"), ge=0)
    paid_amount: Decimal = Field(Decimal("0"), ge=0, description="Đã cọc / đã trả trước")
    admin_note: Optional[str] = None
    items: List[ExternalOrderItemIn] = Field(..., min_length=1, max_length=50)


class ItemPurchaseUpdate(BaseModel):
    """None = giữ nguyên; chuỗi rỗng = xoá."""
    item_ids: List[int] = Field(..., min_length=1, max_length=500)
    product_sku: Optional[str] = Field(None, max_length=100)
    tq_order_no: Optional[str] = Field(None, max_length=64)
    tq_tracking_no: Optional[str] = Field(None, max_length=64)
    purchase_status: Optional[str] = Field(None, pattern="^(|out_of_stock|defect|cancelled)$")
    received: Optional[bool] = None
    purchased: Optional[bool] = None
    packing: Optional[bool] = None


class OrderTagsIn(BaseModel):
    tags: List[str] = Field(default_factory=list, max_length=20)


class OrderTagOptionIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=60)


class ItemIdsIn(BaseModel):
    item_ids: List[int] = Field(..., min_length=1, max_length=500)


class TrackingBulkIn(BaseModel):
    text: str = Field(..., min_length=1, max_length=200_000)


class OrderPackingUpdate(BaseModel):
    """Sửa trọng lượng đóng gói (gram), số tiền COD và/hoặc ghi chú chú ý của admin cho đơn."""
    shipping_weight_grams: Optional[int] = Field(None, ge=0, le=100_000)
    clear_weight: bool = False
    cod_amount: Optional[int] = Field(None, ge=0)
    purchase_note: Optional[str] = Field(None, max_length=2000)


class EmsDispatchParcelIn(BaseModel):
    """Một gói hàng gửi EMS (1 đơn lẻ hoặc nhiều đơn ghép vào 1 gói)."""
    order_ids: List[int] = Field(..., min_length=1, max_length=30)
    product_name: Optional[str] = Field(None, max_length=300)
    weight_grams: Optional[int] = Field(None, ge=1, le=100_000)
    quantity: Optional[int] = Field(None, ge=1, le=999)
    goods_total: Optional[int] = Field(None, ge=0)
    cod_amount: Optional[int] = Field(None, ge=0)
    note: Optional[str] = Field(None, max_length=500)
    recipient_name: Optional[str] = Field(None, max_length=300)
    phone: Optional[str] = Field(None, max_length=40)
    address: Optional[str] = Field(None, max_length=1000)


class EmsDispatchIn(BaseModel):
    dispatch_date: Optional[str] = Field(None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    parcels: List[EmsDispatchParcelIn] = Field(..., min_length=1, max_length=500)


class ExternalProductLookupOut(BaseModel):
    product_id: Optional[int] = None
    code: str
    name: str
    price: float
    image: Optional[str] = None
    source_url: Optional[str] = None
    shop_name_chinese: Optional[str] = None
    short_ems_name: Optional[str] = None
    weight_grams: Optional[int] = None
    source_site: str = "188"
    fulfillment_source: Optional[str] = None


class AdminOrderEditItemIn(BaseModel):
    """Dòng sản phẩm khi admin sửa đơn: có `id` = sửa dòng cũ; không có `id` = thêm dòng mới."""
    id: Optional[int] = None
    sku: Optional[str] = Field(None, max_length=100)
    product_name: Optional[str] = Field(None, max_length=500)
    product_image: Optional[str] = Field(None, max_length=500)
    source_url: Optional[str] = Field(None, max_length=2000)
    shop_name_chinese: Optional[str] = Field(None, max_length=255)
    color: Optional[str] = Field(None, max_length=500)
    size: Optional[str] = Field(None, max_length=500)
    quantity: int = Field(1, ge=1, le=9999)
    unit_price: Decimal = Field(Decimal("0"), ge=0)


class AdminOrderEditIn(BaseModel):
    """Admin sửa đơn. Trường None/không gửi = giữ nguyên; `items` gửi lên = danh sách dòng mới đầy đủ."""
    customer_name: Optional[str] = Field(None, max_length=255)
    customer_phone: Optional[str] = Field(None, max_length=30)
    customer_email: Optional[str] = Field(None, max_length=255)
    customer_address: Optional[str] = Field(None, max_length=2000)
    customer_note: Optional[str] = Field(None, max_length=5000)
    fulfillment_source: Optional[str] = Field(None, pattern="^(china|vietnam)$")
    shipping_fee: Optional[Decimal] = Field(None, ge=0)
    discount_amount: Optional[Decimal] = Field(None, ge=0)
    deposit_amount: Optional[Decimal] = Field(None, ge=0)
    deposit_paid: Optional[Decimal] = Field(None, ge=0)
    items: Optional[List[AdminOrderEditItemIn]] = Field(None, max_length=100)
    reason: Optional[str] = Field(None, max_length=2000)


class OrderRevisionOut(BaseModel):
    id: int
    order_id: int
    revision_no: int
    admin_id: Optional[int] = None
    admin_name: Optional[str] = None
    reason: Optional[str] = None
    changes: List[Dict[str, Any]] = Field(default_factory=list)
    snapshot_before: Dict[str, Any] = Field(default_factory=dict)
    snapshot_after: Dict[str, Any] = Field(default_factory=dict)
    created_at: Optional[datetime] = None

    class Config:
        from_attributes = True


class ManualDepositConfirm(BaseModel):
    """Xác nhận cọc thủ công (chưa có giao dịch trong hệ thống)."""
    confirmation_note: Optional[str] = None
    received_amount: Decimal = Field(..., gt=0, description="Số tiền đã nhận cọc")

class PaymentResponse(BaseModel):
    """Payment response"""
    id: int
    payment_code: str
    order_id: int
    amount: Decimal
    payment_method: PaymentMethod
    payment_type: str
    payment_status: PaymentStatus
    bank_name: Optional[str]
    transaction_code: Optional[str]
    confirmed_by: Optional[int]
    confirmed_at: Optional[datetime]
    created_at: Optional[datetime] = None  # DB có thể trả None
    
    class Config:
        from_attributes = True


class SepayDepositInfoResponse(BaseModel):
    """QR SePay + nội dung CK cho trang đặt cọc."""

    enabled: bool
    transfer_content: str
    amount: Decimal
    qr_image_url: Optional[str] = None
    bank_code: Optional[str] = None
    account_number: Optional[str] = None
    register_webhook_url: Optional[str] = None