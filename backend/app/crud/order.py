# backend/app/crud/order.py - COMPLETE ORDER CRUD WITH DEPOSIT
from sqlalchemy.orm import Session, selectinload
from sqlalchemy import and_, case, exists, or_, func, desc, nullslast, select
from typing import List, Optional, Dict, Any
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import logging
import re

from app.core.config import settings
from app.models.order import (
    Order,
    OrderItem,
    OrderStatus,
    PaymentStatus,
    PaymentMethod,
    DepositType,
    OrderStatusOverride,
)
from app.models.product import Product
from app.schemas.order import OrderCreate, OrderUpdate
from app.crud.deposit_settings import (
    apply_partial_deposit,
    get_rule,
    line_requires_deposit,
    partial_percent_for_goods,
)
from app.services import affiliate_wallet as affiliate_svc
from app.services import order_shipment_timeline as shipment_svc
from app.services.fulfillment_transition_contract import (
    SOURCE_ROUTINE_TRANSITIONS,
    transition_is_allowed_for_tenant,
)

logger = logging.getLogger(__name__)

def generate_order_code(db: Session) -> str:
    """Mã đơn hàng ngắn: DH001, DH002, ... (2 chữ + 3 số)"""
    max_id = db.query(func.coalesce(func.max(Order.id), 0)).scalar() or 0
    return f"DH{max_id + 1:03d}"

def calculate_deposit(
    product: Product,
    deposit_type: str,
    partial_percent: int = 30,
    min_amount: int = 100_000,
) -> Decimal:
    """Calculate deposit amount for a product"""
    unit_price = getattr(product, "price", None)
    if not line_requires_deposit(product.deposit_require, unit_price):
        return Decimal('0')
    
    if deposit_type == DepositType.PERCENT_30.value:
        pct = partial_percent_for_goods(partial_percent, unit_price)
        return apply_partial_deposit(Decimal(product.price or 0), pct, min_amount)
    elif deposit_type == DepositType.PERCENT_100.value:
        return product.price
    else:
        return Decimal('0')

def create_order_with_deposit(
    db: Session,
    user_id: Optional[int],
    customer_name: str,
    customer_phone: str,
    customer_email: Optional[str],
    customer_address: str,
    customer_note: Optional[str],
    payment_method: str,
    shipping_method: Optional[str],
    subtotal: Decimal,
    shipping_fee: Decimal,
    total_amount: Decimal,
    requires_deposit: bool,
    deposit_type: Optional[str],
    deposit_percentage: int,
    deposit_amount: Decimal,
    remaining_amount: Decimal,
    items: List[Dict],
    discount_amount: Decimal = Decimal('0'),
    admin_notes: Optional[str] = None,
    referrer_user_id: Optional[int] = None,
    fulfillment_source: str = "vietnam",
    checkout_group_id: Optional[str] = None,
    split_index: int = 1,
    stock_hold_expires_at: Optional[datetime] = None,
    meta_ads_context: Optional[Dict] = None,
    commit: bool = True,
) -> Order:
    """Create new order with deposit calculation"""
    try:
        # Generate order code (DH001, DH002, ...)
        order_code = generate_order_code(db)
        
        # Create order
        # Convert string values to enums for SQLAlchemy
        deposit_type_enum = DepositType(deposit_type) if deposit_type else None
        status_enum = OrderStatus.WAITING_DEPOSIT if requires_deposit else OrderStatus.CONFIRMED
        payment_status_enum = PaymentStatus.PENDING
        payment_method_enum = PaymentMethod(payment_method) if payment_method else None

        order = Order(
            order_code=order_code,
            user_id=user_id,
            customer_name=customer_name,
            customer_phone=customer_phone,
            customer_email=customer_email,
            customer_address=customer_address,
            shipping_address=customer_address,  # legacy column; keep in sync
            customer_note=customer_note,
            subtotal=subtotal,
            shipping_fee=shipping_fee,
            total_amount=total_amount,
            discount_amount=discount_amount,
            admin_notes=admin_notes,
            referrer_user_id=referrer_user_id,
            fulfillment_source=fulfillment_source,
            checkout_group_id=checkout_group_id,
            split_index=split_index,
            stock_hold_expires_at=stock_hold_expires_at,
            meta_ads_context=meta_ads_context,
            requires_deposit=requires_deposit,
            deposit_type=deposit_type_enum,
            deposit_percentage=deposit_percentage,
            deposit_amount=deposit_amount,
            remaining_amount=remaining_amount,
            payment_method=payment_method_enum,
            shipping_method=shipping_method,
            status=status_enum,
            payment_status=payment_status_enum,
        )
        db.add(order)
        db.flush()  # Get order ID
        
        # Create order items
        for item_data in items:
            order_item = OrderItem(
                order_id=order.id,
                product_id=item_data['product_id'],
                product_name=item_data['product_name'],
                product_image=item_data['product_image'],
                unit_price=item_data['unit_price'],
                price=item_data['unit_price'],  # legacy column; keep in sync
                quantity=item_data['quantity'],
                total_price=item_data['total_price'],
                selected_size=item_data.get('selected_size'),
                selected_color=item_data.get('selected_color'),
                selected_color_name=item_data.get('selected_color_name'),
                requires_deposit=item_data['requires_deposit'],
                deposit_amount=item_data['deposit_amount'],
                fulfillment_source=item_data.get('fulfillment_source', fulfillment_source),
                source_platform=item_data.get('source_platform'),
                source_url=item_data.get('source_url'),
                product_sku_snapshot=item_data.get('product_sku_snapshot'),
                is_warehouse_item=bool(item_data.get('is_warehouse_item', False)),
            )
            db.add(order_item)
        
        if commit:
            db.commit()
            db.refresh(order)
        else:
            db.flush()
        
        logger.info(f"Created order {order_code} with deposit: {requires_deposit}")
        return order
        
    except Exception as e:
        if commit:
            db.rollback()
        logger.error(f"Error creating order: {str(e)}")
        raise

def get_order(db: Session, order_id: int) -> Optional[Order]:
    """Get order by ID"""
    return db.query(Order).filter(Order.id == order_id).first()


def get_order_with_items(db: Session, order_id: int) -> Optional[Order]:
    """GET chi tiết đơn (khách/API) — eager load items để response luôn có dòng hàng."""
    return (
        db.query(Order)
        .options(selectinload(Order.items))
        .filter(Order.id == order_id)
        .first()
    )


def update_order_deposit_type(
    db: Session,
    order_id: int,
    user_id: int,
    deposit_type: str,
) -> Optional[Order]:
    """Khách hàng đổi mức cọc (mức cấu hình hoặc 100%) khi đơn đang chờ đặt cọc."""
    order = db.query(Order).filter(Order.id == order_id, Order.user_id == user_id).first()
    if not order:
        return None
    status_val = getattr(order.status, "value", order.status)
    if status_val != OrderStatus.WAITING_DEPOSIT.value:
        return None
    if deposit_type not in (DepositType.PERCENT_30.value, DepositType.PERCENT_100.value):
        return None
    total = Decimal(str(order.total_amount or 0)).quantize(Decimal("0.01"))
    deposit_base = max(Decimal("0"), total - Decimal(str(order.shipping_fee or 0)))
    if deposit_type == DepositType.PERCENT_100.value:
        # 100% là thanh toán hết đơn, gồm phí ship.
        order.deposit_percentage = 100
        order.deposit_amount = total
        order.remaining_amount = Decimal("0.00")
    else:
        partial, minimum, high_order, high_percent = get_rule(db)
        partial = partial_percent_for_goods(partial, deposit_base, high_order, high_percent)
        order.deposit_percentage = partial
        order.deposit_amount = apply_partial_deposit(deposit_base, partial, minimum)
        order.remaining_amount = (total - order.deposit_amount).quantize(Decimal('0.01'))
    order.deposit_type = DepositType(deposit_type)
    order.updated_at = datetime.now()
    db.commit()
    db.refresh(order)
    return order


def sync_unpaid_full_deposit(order: Order) -> bool:
    """Đơn chờ cọc 100% chưa thu: số cọc bằng tổng đơn, gồm phí ship."""
    status_val = getattr(order.status, "value", order.status)
    if status_val != OrderStatus.WAITING_DEPOSIT.value:
        return False
    if Decimal(str(order.deposit_paid or 0)) > 0:
        return False
    deposit_type = getattr(order.deposit_type, "value", order.deposit_type)
    if deposit_type != DepositType.PERCENT_100.value:
        return False
    total = Decimal(str(order.total_amount or 0)).quantize(Decimal("0.01"))
    deposit = Decimal(str(order.deposit_amount or 0)).quantize(Decimal("0.01"))
    remaining = Decimal(str(order.remaining_amount or 0)).quantize(Decimal("0.01"))
    if deposit == total and remaining == Decimal("0.00"):
        return False
    order.deposit_percentage = 100
    order.deposit_amount = total
    order.remaining_amount = Decimal("0.00")
    order.updated_at = datetime.now()
    return True


def sync_unpaid_full_deposits(db: Session, orders: List[Order]) -> bool:
    changed = False
    for order in orders:
        if sync_unpaid_full_deposit(order):
            db.add(order)
            changed = True
    if changed:
        db.commit()
    return changed

def get_order_by_code(db: Session, order_code: str) -> Optional[Order]:
    """Get order by order code (DHxxx — không phân biệt hoa thường)."""
    code = (order_code or "").strip()
    if not code:
        return None
    return (
        db.query(Order)
        .options(selectinload(Order.items))
        .filter(Order.order_code.ilike(code))
        .first()
    )

def get_user_orders(
    db: Session, 
    user_id: int,
    skip: int = 0,
    limit: int = 100,
    status: Optional[str] = None
) -> List[Order]:
    """Get orders for a user"""
    query = db.query(Order).filter(Order.user_id == user_id)
    
    if status:
        query = query.filter(Order.status == status)
    
    query = query.order_by(desc(Order.created_at))
    return query.offset(skip).limit(limit).all()

def own_shop_orders_clause():
    """Đơn của shop 188: loại trừ đơn đồng bộ từ cổng nguồn đối tác ngoài (vd Gudo.vn).

    Đơn đồng bộ từ nguồn ngoài (external_source_id IS NOT NULL) chỉ nằm trong luồng
    «Quản lý đơn đặt và gửi», không lẫn vào mục «Đơn hàng» (/admin/orders),
    thống kê doanh thu hay bảng Chi phí & lợi nhuận của 188.
    """
    return Order.external_source_id.is_(None)


def order_platform_clause(
    order_channel: Optional[str] = None,
    external_source_id: Optional[int] = None,
):
    """Điều kiện SQL lọc đơn theo nền tảng (kênh nội bộ hoặc nguồn đối tác ngoài)."""
    clauses = []
    if external_source_id is not None:
        clauses.append(Order.external_source_id == external_source_id)
    if order_channel == "external":
        clauses.append(Order.order_channel.in_(["zalo", "facebook", "other", "nanoai"]))
    elif order_channel == "web":
        clauses.append(
            and_(
                Order.external_source_id.is_(None),
                or_(Order.order_channel.is_(None), Order.order_channel.in_(["", "web"])),
            )
        )
    elif order_channel:
        clauses.append(Order.order_channel == order_channel)
        if order_channel in ("zalo", "facebook", "other"):
            clauses.append(Order.external_source_id.is_(None))
    if not clauses:
        return None
    return and_(*clauses) if len(clauses) > 1 else clauses[0]


_ADMIN_SEARCH_DIGIT_RUN_RE = re.compile(r"\d{6,}")
_ADMIN_SEARCH_PK_MAX = 2_147_483_647


def admin_order_search_needles(tok: str) -> List[str]:
    """Các cụm cần khớp cho một token tìm đơn: nguyên văn, bản gọn, và dãy số dài (mã 1688/Taobao)."""
    raw = (tok or "").strip()
    if not raw:
        return []
    needles = [raw]
    compact = raw.replace("-", "").replace(" ", "")
    if compact and compact not in needles:
        needles.append(compact)
    for match in _ADMIN_SEARCH_DIGIT_RUN_RE.finditer(raw):
        digits = match.group(0)
        if digits not in needles:
            needles.append(digits)
    return needles


def _admin_search_pk(needle: str) -> Optional[int]:
    if not needle.isdigit():
        return None
    try:
        value = int(needle)
    except ValueError:
        return None
    if 0 < value <= _ADMIN_SEARCH_PK_MAX:
        return value
    return None


def _description_match_clause(search_mode: str, q: str, min_score: Optional[int] = None):
    """Điều kiện trên OrderItem.search_text cho một mức tìm: exact | prefix | loose | partial."""
    from app.services.order_item_search import like_groups

    groups = like_groups(
        q,
        prefix_last=search_mode != "exact",
        ignore_accents=search_mode in ("loose", "partial"),
    )
    if not groups:
        return None
    clauses = [or_(*(OrderItem.search_text.like(p) for p in patterns)) for patterns in groups]
    if search_mode != "partial":
        return and_(*clauses)
    if min_score is None:
        return None
    return _description_score(clauses) >= min_score


def _description_score(clauses):
    score = case((clauses[0], 1), else_=0)
    for clause in clauses[1:]:
        score = score + case((clause, 1), else_=0)
    return score


def _description_partial_score_expr(q: str):
    from app.services.order_item_search import like_groups

    groups = like_groups(q, prefix_last=True, ignore_accents=True)
    return _description_score(
        [or_(*(OrderItem.search_text.like(p) for p in patterns)) for patterns in groups]
    )


def _admin_orders_filtered_query(
    db: Session,
    *,
    status: Optional[str] = None,
    payment_status: Optional[str] = None,
    requires_deposit: Optional[bool] = None,
    fulfillment_source: Optional[str] = None,
    deposit_hold_overdue: Optional[bool] = None,
    fulfillment_needs_review: Optional[bool] = None,
    preset: Optional[str] = None,
    deposit_preset: Optional[str] = None,
    date_from: Optional[datetime] = None,
    date_to: Optional[datetime] = None,
    q: Optional[str] = None,
    order_channel: Optional[str] = None,
    external_source_id: Optional[int] = None,
    purchase_stage: Optional[str] = None,
    tag: Optional[str] = None,
    shop_name_chinese: Optional[str] = None,
    include_external_synced: bool = False,
    date_basis: Optional[str] = None,
    match_item_ids: Optional[List[int]] = None,
    search_mode: str = "exact",
    search_min_score: Optional[int] = None,
):
    """Query đơn admin sau bộ lọc (chưa order/limit)."""
    query = db.query(Order)

    show_external_synced = (
        include_external_synced
        or preset == "awaiting_ship"
        or bool(purchase_stage)
        or bool(tag)
        or bool((shop_name_chinese or "").strip())
        or order_channel in ("external", "nanoai")
        or external_source_id is not None
    )
    if not show_external_synced:
        query = query.filter(own_shop_orders_clause())

    shop_cn = (shop_name_chinese or "").strip()
    if shop_cn:
        shop_lower = shop_cn.lower()
        query = query.filter(
            or_(
                exists().where(
                    OrderItem.order_id == Order.id,
                    OrderItem.product_id == Product.id,
                    func.lower(func.trim(func.coalesce(Product.shop_name_chinese, ""))) == shop_lower,
                ),
                exists().where(
                    OrderItem.order_id == Order.id,
                    func.lower(func.trim(func.coalesce(OrderItem.shop_name_chinese_snapshot, ""))) == shop_lower,
                ),
            )
        )

    if tag:
        from app.services.purchase_flow import tag_filter_clause

        for raw_tag in str(tag).split(","):
            t = raw_tag.strip()
            if not t:
                continue
            tag_clause = tag_filter_clause(t)
            if tag_clause is not None:
                query = query.filter(tag_clause)

    if purchase_stage:
        from app.services.purchase_flow import purchase_stage_clause

        for raw_stage in str(purchase_stage).split(","):
            st = raw_stage.strip()
            if not st:
                continue
            query = query.filter(purchase_stage_clause(st))

    platform_clause = order_platform_clause(order_channel, external_source_id)
    if platform_clause is not None:
        query = query.filter(platform_clause)

    if status:
        status_list = [s.strip() for s in status.split(",") if s.strip()]
        if len(status_list) == 1:
            query = query.filter(Order.status == status_list[0])
        elif status_list:
            query = query.filter(Order.status.in_(status_list))

    if payment_status:
        payment_list = [p.strip() for p in payment_status.split(",") if p.strip()]
        if len(payment_list) == 1:
            query = query.filter(Order.payment_status == payment_list[0])
        elif payment_list:
            query = query.filter(Order.payment_status.in_(payment_list))

    if requires_deposit is not None:
        query = query.filter(Order.requires_deposit == requires_deposit)
    if fulfillment_source:
        query = query.filter(Order.fulfillment_source == fulfillment_source)
    if deposit_hold_overdue is not None:
        query = query.filter(Order.deposit_hold_overdue == deposit_hold_overdue)
    if fulfillment_needs_review is not None:
        query = query.filter(Order.fulfillment_needs_review == fulfillment_needs_review)
    if preset == "china_no_deposit":
        query = query.filter(
            Order.fulfillment_source == "china",
            Order.requires_deposit.is_(False),
            Order.status.in_([OrderStatus.CONFIRMED.value, OrderStatus.PROCESSING.value]),
            Order.shipped_at.is_(None),
        )
    elif preset == "deposited_no_ems":
        query = query.filter(deposited_without_ems_clause())
        query = _filter_by_deposit_preset(query, deposit_preset)
    elif preset == "awaiting_ship":
        query = query.filter(awaiting_ship_clause())
        query = _filter_by_deposit_preset(query, deposit_preset)

    if (date_basis or "").strip() and (date_from or date_to):
        # Quản lý đơn đặt & gửi: lọc theo ngày admin nhập dữ liệu (đã đặt, mã VC, gắn tag…)
        from app.services.purchase_flow import date_basis_clause

        query = query.filter(date_basis_clause(date_basis, date_from, date_to))
    else:
        if date_from:
            query = query.filter(Order.created_at >= _aware_vn(date_from))

        if date_to:
            query = query.filter(Order.created_at <= _aware_vn(date_to))

    if match_item_ids is not None:
        query = query.filter(
            exists().where(OrderItem.order_id == Order.id, OrderItem.id.in_(match_item_ids))
        )

    term = (q or "").strip()
    if term:
        from app.models.order_shipment import EmsShippingRecord

        # Hỗ trợ gõ liền hoặc nhiều cụm số/chữ cách nhau bằng dấu cách: mỗi cụm đều phải khớp để thu hẹp dần kết quả.
        # Mỗi cụm khớp mã đơn, khách, mã VC, mã SP, ID SP, mã/link 1688-Taobao hoặc mã đơn TQ.
        code_clauses = []
        tokens = term.split()
        # Nhiều từ mà không có cụm số nào = câu mô tả / tên khách: khỏi dò bảng mã VC, link (chậm, vô ích).
        words_only = len(tokens) > 1 and not re.search(r"\d{3,}", term)
        for tok in tokens:
            needles = admin_order_search_needles(tok)
            item_clauses = []
            product_clauses = []
            ems_clauses = []
            order_clauses = []
            for needle in needles:
                like = f"%{needle}%"
                compact = needle.replace("-", "").replace(" ", "")
                compact_like = f"%{compact}%"
                item_clauses.extend(
                    [
                        OrderItem.tq_tracking_no.ilike(like),
                        func.replace(func.coalesce(OrderItem.tq_tracking_no, ""), " ", "").ilike(compact_like),
                        OrderItem.tq_order_no.ilike(like),
                        func.replace(func.coalesce(OrderItem.tq_order_no, ""), " ", "").ilike(compact_like),
                        OrderItem.product_sku_snapshot.ilike(like),
                    ]
                )
                product_clauses.extend(
                    [
                        Product.code.ilike(like),
                        Product.product_id.ilike(like),
                        Product.base_sku.ilike(like),
                    ]
                )
                # Link chỉ so khi có số: chữ «ao», «m» có sẵn trong mọi link taobao.com.
                if any(ch.isdigit() for ch in needle):
                    item_clauses.append(OrderItem.source_url.ilike(like))
                    product_clauses.append(Product.link_default.ilike(like))
                ems_clauses.extend(
                    [
                        EmsShippingRecord.ems_tracking_code.ilike(like),
                        EmsShippingRecord.reference_code.ilike(like),
                        EmsShippingRecord.tracking_number_saved.ilike(like),
                    ]
                )
                order_clauses.extend(
                    [
                        Order.order_code.ilike(like),
                        Order.customer_name.ilike(like),
                        Order.customer_phone.ilike(like),
                        func.replace(func.coalesce(Order.customer_phone, ""), " ", "").ilike(compact_like),
                        Order.tracking_number.ilike(like),
                        func.replace(func.coalesce(Order.tracking_number, ""), " ", "").ilike(compact_like),
                    ]
                )
                pk = _admin_search_pk(needle)
                if pk is not None:
                    item_clauses.append(OrderItem.product_id == pk)
                    product_clauses.append(Product.id == pk)
            if words_only:
                code_clauses.append(or_(*order_clauses))
                continue
            has_item_match = exists().where(
                OrderItem.order_id == Order.id,
                or_(*item_clauses),
            )
            has_product_match = exists().where(
                OrderItem.order_id == Order.id,
                OrderItem.product_id == Product.id,
                or_(*product_clauses),
            )
            has_ems_match = exists().where(
                EmsShippingRecord.order_id == Order.id,
                or_(*ems_clauses),
            )
            code_clauses.append(
                or_(
                    *order_clauses,
                    has_item_match,
                    has_product_match,
                    has_ems_match,
                )
            )

        # Hoặc: có một dòng hàng khớp toàn bộ mô tả (tên, màu, size đã đặt…).
        search_clause = and_(*code_clauses)
        description = _description_match_clause(search_mode, term, search_min_score)
        if description is not None:
            same_item = [OrderItem.order_id == Order.id, description]
            if match_item_ids is not None:
                same_item.append(OrderItem.id.in_(match_item_ids))
            search_clause = or_(search_clause, exists().where(*same_item))
        query = query.filter(search_clause)

    return query


def deposited_without_ems_clause():
    """Đơn khách đã cọc, chưa gửi: chưa có mã vận chuyển EMS và chưa sang trạng thái giao."""
    from app.models.order_shipment import EmsShippingRecord

    has_ems_code = exists().where(
        EmsShippingRecord.order_id == Order.id,
        func.length(func.trim(func.coalesce(EmsShippingRecord.ems_tracking_code, ""))) > 0,
    )
    has_tracking_number = func.length(func.trim(func.coalesce(Order.tracking_number, ""))) > 0
    deposited = or_(
        Order.deposit_paid_at.isnot(None),
        Order.deposit_paid > 0,
        Order.payment_status == PaymentStatus.DEPOSIT_PAID.value,
        Order.status == OrderStatus.DEPOSIT_PAID.value,
    )
    awaiting_ship = Order.status.in_(
        [
            OrderStatus.DEPOSIT_PAID.value,
            OrderStatus.CONFIRMED.value,
            OrderStatus.PROCESSING.value,
        ]
    )
    return and_(deposited, awaiting_ship, ~has_ems_code, ~has_tracking_number)


def ready_to_fulfill_clause():
    """Đơn đã được xử lý tiếp: khách đã cọc, hoặc đơn không cần cọc (SP không yêu cầu cọc)."""
    deposited = or_(
        Order.deposit_paid_at.isnot(None),
        Order.deposit_paid > 0,
        Order.payment_status == PaymentStatus.DEPOSIT_PAID.value,
        Order.status == OrderStatus.DEPOSIT_PAID.value,
    )
    no_deposit_needed = or_(Order.requires_deposit.is_(False), Order.requires_deposit.is_(None))
    return or_(deposited, no_deposit_needed)


def awaiting_ship_clause():
    """Trang Quản lý đơn đặt và gửi: đơn đã cọc hoặc không cần cọc, đã xác nhận, chưa có mã EMS."""
    from app.models.order_shipment import EmsShippingRecord

    has_ems_code = exists().where(
        EmsShippingRecord.order_id == Order.id,
        func.length(func.trim(func.coalesce(EmsShippingRecord.ems_tracking_code, ""))) > 0,
    )
    has_tracking_number = func.length(func.trim(func.coalesce(Order.tracking_number, ""))) > 0
    open_status = Order.status.in_(
        [
            OrderStatus.DEPOSIT_PAID.value,
            OrderStatus.CONFIRMED.value,
            OrderStatus.PROCESSING.value,
        ]
    )
    return and_(ready_to_fulfill_clause(), open_status, Order.shipped_at.is_(None), ~has_ems_code, ~has_tracking_number)


def _admin_orders_ordered(query, preset: Optional[str]):
    if preset == "awaiting_ship":
        return query.order_by(
            func.coalesce(Order.deposit_paid_at, Order.created_at).desc(),
            Order.id.desc(),
        )
    if preset == "deposited_no_ems":
        return query.order_by(
            nullslast(Order.deposit_paid_at.asc()),
            Order.created_at.asc(),
            Order.id.asc(),
        )
    return query.order_by(desc(Order.created_at))


def _aware_vn(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=_VN_TZ)
    return value


def _filter_by_deposit_preset(query, deposit_preset: Optional[str]):
    """Lọc đơn chưa gửi theo ngày bắt đầu đặt cọc (giờ Việt Nam)."""
    key = (deposit_preset or "").strip().lower()
    if not key:
        return query
    start, end, *_rest = resolve_order_stats_range(preset=key)
    anchor = func.coalesce(Order.deposit_paid_at, Order.created_at)
    start_at = _aware_vn(start)
    end_at = _aware_vn(end)
    if start_at is not None:
        query = query.filter(anchor >= start_at)
    if end_at is not None:
        query = query.filter(anchor <= end_at)
    return query


def _receivable_totals(db: Session, deposit_preset: Optional[str] = None, clause=None) -> Dict[str, Any]:
    paid = func.coalesce(Order.deposit_paid, 0)
    total = func.coalesce(Order.total_amount, 0)
    due = case((total > paid, total - paid), else_=0)
    query = (
        db.query(
            func.count(Order.id),
            func.coalesce(func.sum(total), 0),
            func.coalesce(func.sum(paid), 0),
            func.coalesce(func.sum(due), 0),
        )
        .filter(clause if clause is not None else deposited_without_ems_clause())
    )
    query = _filter_by_deposit_preset(query, deposit_preset)
    order_count, order_total, deposit_collected, amount_due = query.one()
    return {
        "order_count": int(order_count or 0),
        "order_total": order_total or 0,
        "deposit_collected": deposit_collected or 0,
        "amount_due": amount_due or 0,
    }


def summarize_deposited_without_ems(
    db: Session,
    preset: str = "deposited_no_ems",
    *,
    include_external_synced: Optional[bool] = None,
    order_channel: Optional[str] = None,
    external_source_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Tổng tiền còn phải thu của đơn chưa có mã EMS (đã cọc; với awaiting_ship gồm cả đơn không cần cọc)."""
    show_ext = (preset == "awaiting_ship") if include_external_synced is None else include_external_synced
    clause = awaiting_ship_clause() if preset == "awaiting_ship" else deposited_without_ems_clause()
    if not show_ext and external_source_id is None and order_channel not in ("external", "nanoai"):
        clause = and_(clause, own_shop_orders_clause())
    platform_clause = order_platform_clause(order_channel, external_source_id)
    if platform_clause is not None:
        clause = and_(clause, platform_clause)
    overall = _receivable_totals(db, clause=clause)
    periods = []
    for key, label in (
        ("today", "Hôm nay"),
        ("this_week", "Tuần này"),
        ("last_week", "Tuần trước"),
        ("this_month", "Tháng này"),
        ("last_month", "Tháng trước"),
    ):
        periods.append({"key": key, "label": label, **_receivable_totals(db, key, clause=clause)})
    return {**overall, "periods": periods}


def get_orders_admin(
    db: Session,
    skip: int = 0,
    limit: int = 100,
    status: Optional[str] = None,
    payment_status: Optional[str] = None,
    requires_deposit: Optional[bool] = None,
    fulfillment_source: Optional[str] = None,
    deposit_hold_overdue: Optional[bool] = None,
    fulfillment_needs_review: Optional[bool] = None,
    preset: Optional[str] = None,
    deposit_preset: Optional[str] = None,
    date_from: Optional[datetime] = None,
    date_to: Optional[datetime] = None,
    q: Optional[str] = None,
    include_external_synced: bool = False,
) -> List[Order]:
    """Admin: Get all orders with filters. status có thể là một giá trị hoặc nhiều giá trị cách nhau bởi dấu phẩy."""
    query = _admin_orders_filtered_query(
        db,
        status=status,
        payment_status=payment_status,
        requires_deposit=requires_deposit,
        fulfillment_source=fulfillment_source,
        deposit_hold_overdue=deposit_hold_overdue,
        fulfillment_needs_review=fulfillment_needs_review,
        preset=preset,
        deposit_preset=deposit_preset,
        date_from=date_from,
        date_to=date_to,
        q=q,
        include_external_synced=include_external_synced,
    )
    return _admin_orders_ordered(query, preset).offset(skip).limit(limit).all()


def get_orders_admin_paginated(
    db: Session,
    skip: int = 0,
    limit: int = 50,
    status: Optional[str] = None,
    payment_status: Optional[str] = None,
    requires_deposit: Optional[bool] = None,
    fulfillment_source: Optional[str] = None,
    deposit_hold_overdue: Optional[bool] = None,
    fulfillment_needs_review: Optional[bool] = None,
    preset: Optional[str] = None,
    deposit_preset: Optional[str] = None,
    date_from: Optional[datetime] = None,
    date_to: Optional[datetime] = None,
    q: Optional[str] = None,
    order_channel: Optional[str] = None,
    external_source_id: Optional[int] = None,
    purchase_stage: Optional[str] = None,
    tag: Optional[str] = None,
    shop_name_chinese: Optional[str] = None,
    include_external_synced: bool = False,
    date_basis: Optional[str] = None,
    match_item_ids: Optional[List[int]] = None,
    search_info: Optional[Dict[str, Any]] = None,
) -> tuple[List[Order], int]:
    """
    Admin: danh sách đơn + tổng sau lọc (phân trang).

    `q` không khớp gì thì nới dần: khớp đủ từ → từ cuối gõ dở → bỏ qua dấu → khớp gần đúng.
    `match_item_ids`: order_items.id tìm bằng vector ảnh (giống nhất trước). `search_info` (nếu truyền) nhận
    `mode` = exact | loose | partial và `matched_item_ids` của trang đang xem.
    """
    filters: Dict[str, Any] = dict(
        status=status,
        payment_status=payment_status,
        requires_deposit=requires_deposit,
        fulfillment_source=fulfillment_source,
        deposit_hold_overdue=deposit_hold_overdue,
        fulfillment_needs_review=fulfillment_needs_review,
        preset=preset,
        deposit_preset=deposit_preset,
        date_from=date_from,
        date_to=date_to,
        order_channel=order_channel,
        external_source_id=external_source_id,
        purchase_stage=purchase_stage,
        tag=tag,
        shop_name_chinese=shop_name_chinese,
        include_external_synced=include_external_synced,
        date_basis=date_basis,
        match_item_ids=match_item_ids,
    )
    query = _admin_orders_filtered_query(db, q=q, **filters)
    filtered_total = query.count()
    term = (q or "").strip()
    search_mode = "exact"
    min_score: Optional[int] = None
    if term and filtered_total == 0:
        from app.services.order_item_search import like_groups, partial_min_score

        group_count = len(like_groups(term))
        for mode in ("prefix", "loose", "partial") if group_count else ():
            if mode == "partial":
                min_score = partial_min_score(group_count)
                if min_score is None:
                    break
                scope = _admin_orders_filtered_query(db, **filters).with_entities(Order.id)
                best_query = db.query(func.max(_description_partial_score_expr(term))).filter(
                    OrderItem.order_id.in_(scope)
                )
                if match_item_ids is not None:
                    best_query = best_query.filter(OrderItem.id.in_(match_item_ids))
                best = best_query.scalar() or 0
                if best < min_score:
                    break
                # Chỉ giữ nhóm sát nhất, tránh đổ cả trăm đơn chỉ trúng «áo nữ».
                min_score = max(min_score, best - 1)
            candidate = _admin_orders_filtered_query(
                db, q=q, search_mode=mode, search_min_score=min_score, **filters
            )
            filtered_total = candidate.count()
            if filtered_total:
                query, search_mode = candidate, mode
                break
    stage_list = [s.strip() for s in str(purchase_stage or "").split(",") if s.strip()]
    if "shipped" in stage_list:
        # Đơn đã gửi: gửi gần nhất lên trên
        ordered = query.order_by(
            nullslast(Order.shipped_at.desc()), Order.updated_at.desc(), Order.id.desc()
        )
    elif "returned" in stage_list:
        # Đơn hoàn: mới hoàn / mới cập nhật lên trên
        ordered = query.order_by(
            nullslast(Order.returned_at.desc()), Order.updated_at.desc(), Order.id.desc()
        )
    elif "all_orders" in stage_list:
        # Tất cả đơn (chưa gửi + đã gửi): mới nhất lên trên
        ordered = query.order_by(
            nullslast(Order.deposit_paid_at.desc()), Order.created_at.desc(), Order.id.desc()
        )
    elif stage_list:
        # Luồng mua hàng: đơn mới nhất lên trên (đơn vừa tạo hiện ngay hàng đầu)
        ordered = query.order_by(
            nullslast(Order.deposit_paid_at.desc()), Order.created_at.desc(), Order.id.desc()
        )
    else:
        ordered = _admin_orders_ordered(query, preset)
    relevance = []
    if search_mode == "partial":
        relevance.append(
            select(func.max(_description_partial_score_expr(term)))
            .where(OrderItem.order_id == Order.id)
            .correlate(Order)
            .scalar_subquery()
            .desc()
        )
    if match_item_ids:
        rank = {item_id: idx for idx, item_id in enumerate(match_item_ids)}
        relevance.append(
            select(func.min(case(rank, value=OrderItem.id, else_=len(rank))))
            .where(OrderItem.order_id == Order.id)
            .correlate(Order)
            .scalar_subquery()
            .asc()
        )
    if relevance:
        by_date = ordered._order_by_clauses
        ordered = ordered.order_by(None).order_by(*relevance, *by_date)
    items = ordered.offset(skip).limit(limit).all()

    if search_info is not None:
        search_info["mode"] = "exact" if search_mode == "prefix" else search_mode
        search_info["matched_item_ids"] = []
        item_filters = []
        if match_item_ids is not None:
            item_filters.append(OrderItem.id.in_(match_item_ids))
        if term:
            description = _description_match_clause(search_mode, term, min_score)
            if description is not None:
                item_filters.append(description)
        if items and item_filters:
            search_info["matched_item_ids"] = [
                row[0]
                for row in db.query(OrderItem.id).filter(
                    OrderItem.order_id.in_([o.id for o in items]), *item_filters
                )
            ]
    return items, filtered_total

def admin_update_order(
    db: Session,
    order_id: int,
    order_update: OrderUpdate,
    admin_id: int
) -> Optional[Order]:
    """Admin: Update order"""
    order = db.query(Order).filter(Order.id == order_id).first()
    if not order:
        return None
    
    update_data = order_update.model_dump(exclude_unset=True)
    old_status = getattr(order.status, "value", order.status)
    
    override_reason = str(update_data.pop("override_reason", "") or "").strip()
    status_was_overridden = False

    # Update status timestamps
    if 'status' in update_data:
        new_status = update_data['status']
        new_status_val = getattr(new_status, "value", new_status)
        if new_status_val != old_status:
            terminal_targets = {
                OrderStatus.CANCELLED.value,
                OrderStatus.DELIVERED.value,
                OrderStatus.COMPLETED.value,
                OrderStatus.RETURNED.value,
            }
            normally_allowed = transition_is_allowed_for_tenant(
                settings.SERVER_NAME,
                old_status,
                new_status_val,
            )
            source = (order.fulfillment_source or "vietnam").strip().lower()
            is_source_routine = new_status_val in SOURCE_ROUTINE_TRANSITIONS.get(
                source, {}
            ).get(old_status, set())
            if new_status_val not in terminal_targets:
                if not override_reason:
                    route_hint = (
                        "dùng nút soạn/đóng gói hoặc nhập EMS"
                        if source == "vietnam"
                        else "dùng timeline Trung Quốc/EMS"
                    )
                    if not is_source_routine:
                        route_hint = f"chuyển trạng thái này không thuộc luồng {source}"
                    raise ValueError(
                        f"Không đổi trạng thái vận hành trực tiếp; {route_hint}. "
                        "Nếu thật sự cần ghi đè, phải nhập override_reason."
                    )
                status_was_overridden = True
            elif not normally_allowed and not override_reason:
                raise ValueError(
                    f"Không thể chuyển trạng thái từ {old_status or 'trống'} sang {new_status_val}."
                )
            elif not normally_allowed:
                status_was_overridden = True
        now = datetime.now()
        
        if new_status_val == OrderStatus.CONFIRMED.value:
            order.confirmed_at = now
        elif new_status_val == OrderStatus.SHIPPING.value:
            order.shipped_at = now
        elif new_status_val == OrderStatus.DELIVERED.value:
            pass
        elif new_status_val == OrderStatus.COMPLETED.value:
            order.completed_at = now
        elif new_status_val == OrderStatus.CANCELLED.value:
            order.cancelled_at = now
        elif new_status_val == OrderStatus.RETURNED.value:
            order.returned_at = now
    
    if "purchase_note" in update_data:
        raw_note = update_data["purchase_note"]
        cleaned_note = str(raw_note).strip() if raw_note is not None else ""
        update_data["purchase_note"] = cleaned_note[:2000] if cleaned_note else None

    # Update fields
    for field, value in update_data.items():
        if hasattr(order, field):
            setattr(order, field, value)
    if 'status' in update_data and new_status_val in {
        OrderStatus.SHIPPING.value,
        OrderStatus.DELIVERED.value,
        OrderStatus.COMPLETED.value,
        OrderStatus.RETURNED.value,
        OrderStatus.CANCELLED.value,
    }:
        # Đơn đã gửi / hoàn / huỷ thì không còn «Đang đóng hàng»
        from app.services.purchase_flow import clear_order_packing

        clear_order_packing(order)
    if status_was_overridden:
        audit_note = (
            f"[Ghi đè trạng thái] {old_status} → {new_status_val}; lý do: {override_reason}"
        )
        order.admin_notes = "\n".join(
            part for part in [order.admin_notes, audit_note] if part
        )
        db.add(
            OrderStatusOverride(
                order_id=order.id,
                from_status=old_status or "",
                to_status=str(new_status_val),
                admin_id=admin_id,
                reason=override_reason,
            )
        )
    
    order.processed_by = admin_id
    order.updated_at = datetime.now()

    commission_confirmed = False
    if 'status' in update_data:
        new_status_val = getattr(update_data['status'], "value", update_data['status'])
        from app.services.warehouse_stock import sync_warehouse_stock_on_status_change

        if new_status_val == OrderStatus.DELIVERED.value:
            from app.services.order_delivery import mark_order_delivered

            mark_order_delivered(
                db,
                order,
                source="admin",
                admin_id=admin_id,
                previous_status=old_status,
            )
            commission_confirmed = bool(
                getattr(order, "_delivery_commission_confirmed", False)
            )
        else:
            sync_warehouse_stock_on_status_change(db, order, old_status, new_status_val)
            commission_confirmed = affiliate_svc.handle_order_status_change(
                db, order, old_status, new_status_val
            )
    if 'payment_status' in update_data:
        affiliate_svc.handle_order_payment_status_change(db, order, update_data['payment_status'])
    
    db.commit()
    db.refresh(order)
    if commission_confirmed:
        affiliate_svc.notify_referrer_commission_confirmed_task(order.id)
    return order

def cancel_order(
    db: Session,
    order_id: int,
    user_id: int,
    reason: str
) -> Optional[Order]:
    """Cancel order (user)"""
    order = db.query(Order).filter(
        Order.id == order_id,
        Order.user_id == user_id
    ).first()
    
    if not order:
        return None
    status_val = getattr(order.status, "value", order.status)
    
    # Check if order can be cancelled
    if status_val in (
        OrderStatus.DELIVERED.value,
        OrderStatus.COMPLETED.value,
        OrderStatus.RETURNED.value,
    ):
        return None
    
    order.status = OrderStatus.CANCELLED.value
    order.cancelled_reason = reason
    order.cancelled_at = datetime.now()
    order.updated_at = datetime.now()

    old_status = status_val
    from app.services.warehouse_stock import sync_warehouse_stock_on_status_change

    sync_warehouse_stock_on_status_change(db, order, old_status, OrderStatus.CANCELLED.value)
    affiliate_svc.handle_order_status_change(db, order, old_status, OrderStatus.CANCELLED.value)
    
    db.commit()
    db.refresh(order)
    return order

def confirm_received(
    db: Session,
    order_id: int,
    user_id: int
) -> Optional[Order]:
    """Khách hàng xác nhận đã nhận hàng (shipping + bước awaiting_confirm active -> delivered)"""
    order = db.query(Order).filter(
        Order.id == order_id,
        Order.user_id == user_id
    ).first()
    if not order:
        return None
    status_val = getattr(order.status, "value", order.status)
    if status_val != OrderStatus.SHIPPING.value:
        return None
    if not shipment_svc.can_customer_confirm_received(db, order):
        return None
    from app.services.order_delivery import mark_order_delivered

    mark_order_delivered(db, order, source="customer_confirm")
    commission_confirmed = bool(
        getattr(order, "_delivery_commission_confirmed", False)
    )
    db.commit()
    db.refresh(order)
    if commission_confirmed:
        affiliate_svc.notify_referrer_commission_confirmed_task(order.id)
    return order

_VN_TZ = timezone(timedelta(hours=7))
_ORDER_STATS_PRESETS = frozenset(
    {"today", "this_week", "last_week", "this_month", "last_month"}
)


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


def _datetime_start(day: date) -> datetime:
    return datetime.combine(day, datetime.min.time(), tzinfo=_VN_TZ)


def _datetime_end(day: date) -> datetime:
    return datetime.combine(day, datetime.max.time(), tzinfo=_VN_TZ)


def resolve_order_stats_range(
    *,
    period: str = "today",
    preset: str | None = None,
    on_date: str | None = None,
    year: int | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
) -> tuple[datetime | None, datetime | None, str, str | None, str | None]:
    """
    Trả về (start_dt, end_dt, period_label, iso_from, iso_to).
    start/end None = không lọc theo ngày (period=all).
    """
    preset_key = (preset or "").strip().lower()
    if preset_key and preset_key not in _ORDER_STATS_PRESETS:
        raise ValueError(
            "preset phải là today, this_week, last_week, this_month hoặc last_month."
        )

    if on_date and not date_from and not date_to:
        day = _parse_iso_date(on_date)
        assert day is not None
        return (
            _datetime_start(day),
            _datetime_end(day),
            day.strftime("%d/%m/%Y"),
            day.isoformat(),
            day.isoformat(),
        )

    if preset_key == "today":
        today = _vn_today()
        return (
            _datetime_start(today),
            _datetime_end(today),
            f"Hôm nay ({today.strftime('%d/%m/%Y')})",
            today.isoformat(),
            today.isoformat(),
        )

    if preset_key == "this_week":
        today = _vn_today()
        start = today - timedelta(days=today.weekday())
        end = start + timedelta(days=6)
        label = f"Tuần này ({start.strftime('%d/%m')} – {end.strftime('%d/%m/%Y')})"
        return _datetime_start(start), _datetime_end(end), label, start.isoformat(), end.isoformat()

    if preset_key == "last_week":
        today = _vn_today()
        this_monday = today - timedelta(days=today.weekday())
        start = this_monday - timedelta(days=7)
        end = start + timedelta(days=6)
        label = f"Tuần trước ({start.strftime('%d/%m')} – {end.strftime('%d/%m/%Y')})"
        return _datetime_start(start), _datetime_end(end), label, start.isoformat(), end.isoformat()

    if preset_key == "this_month":
        today = _vn_today()
        start, end = _month_bounds(today.year, today.month)
        label = f"Tháng này ({today.month:02d}/{today.year})"
        return _datetime_start(start), _datetime_end(end), label, start.isoformat(), end.isoformat()

    if preset_key == "last_month":
        today = _vn_today()
        prev_year = today.year - 1 if today.month == 1 else today.year
        prev_month = 12 if today.month == 1 else today.month - 1
        start, end = _month_bounds(prev_year, prev_month)
        label = f"Tháng trước ({prev_month:02d}/{prev_year})"
        return _datetime_start(start), _datetime_end(end), label, start.isoformat(), end.isoformat()

    if year is not None:
        y = int(year)
        if y < 1970 or y > 2100:
            raise ValueError("Năm không hợp lệ.")
        start = date(y, 1, 1)
        end = date(y, 12, 31)
        return _datetime_start(start), _datetime_end(end), str(y), start.isoformat(), end.isoformat()

    parsed_from = _parse_iso_date(date_from) if date_from else None
    parsed_to = _parse_iso_date(date_to) if date_to else None
    if parsed_from or parsed_to:
        start = parsed_from or parsed_to
        end = parsed_to or parsed_from
        assert start is not None and end is not None
        if start > end:
            start, end = end, start
        if start == end:
            label = start.strftime("%d/%m/%Y")
        else:
            label = f"{start.strftime('%d/%m/%Y')} – {end.strftime('%d/%m/%Y')}"
        return _datetime_start(start), _datetime_end(end), label, start.isoformat(), end.isoformat()

    legacy = (period or "today").strip().lower()
    if legacy == "week":
        today = _vn_today()
        start = today - timedelta(days=today.weekday())
        end = start + timedelta(days=6)
        label = f"Tuần này ({start.strftime('%d/%m')} – {end.strftime('%d/%m/%Y')})"
        return _datetime_start(start), _datetime_end(end), label, start.isoformat(), end.isoformat()

    if legacy == "month":
        today = _vn_today()
        start, end = _month_bounds(today.year, today.month)
        label = f"Tháng này ({today.month:02d}/{today.year})"
        return _datetime_start(start), _datetime_end(end), label, start.isoformat(), end.isoformat()

    if legacy == "year":
        today = _vn_today()
        start = date(today.year, 1, 1)
        end = date(today.year, 12, 31)
        return (
            _datetime_start(start),
            _datetime_end(end),
            f"Năm {today.year}",
            start.isoformat(),
            end.isoformat(),
        )

    if legacy == "all":
        return None, None, "Tất cả", None, None

    today = _vn_today()
    return (
        _datetime_start(today),
        _datetime_end(today),
        f"Hôm nay ({today.strftime('%d/%m/%Y')})",
        today.isoformat(),
        today.isoformat(),
    )


def _enum_value(value: Any) -> str:
    if value is None:
        return ""
    raw = getattr(value, "value", value)
    return str(raw or "")


def _money_key(value: Any) -> str:
    try:
        return format(Decimal(value or 0).quantize(Decimal("0.01")), "f")
    except Exception:
        return "0.00"


def _phone_key(phone: str | None) -> str:
    digits = "".join(ch for ch in (phone or "") if ch.isdigit())
    if digits.startswith("84") and len(digits) >= 11:
        digits = "0" + digits[2:]
    return digits


def _items_signature(items: Any) -> tuple:
    parts = []
    for item in items or []:
        unit = item.unit_price if item.unit_price is not None else item.price
        pid = int(item.product_id or 0)
        name_key = (
            ""
            if pid > 0
            else (getattr(item, "product_name", None) or "").strip().lower()
        )
        parts.append(
            (
                pid,
                name_key,
                int(item.quantity or 0),
                (item.selected_size or "").strip().lower(),
                (item.selected_color or "").strip().lower(),
                _money_key(unit),
            )
        )
    parts.sort()
    return tuple(parts)


def revenue_duplicate_key(order: Order, items: Any = None) -> tuple:
    """Đơn trùng: cùng SĐT, cùng tổng tiền, cùng dòng hàng (SP, SL, biến thể, giá)."""
    return (
        _phone_key(order.customer_phone),
        _money_key(order.total_amount),
        _items_signature(items if items is not None else getattr(order, "items", None)),
    )


def order_counts_as_deposited(order: Order) -> bool:
    if _enum_value(order.status) == OrderStatus.CANCELLED.value:
        return False
    if _enum_value(order.payment_status) == PaymentStatus.REFUNDED.value:
        return False
    if Decimal(order.deposit_paid or 0) > 0:
        return True
    if order.deposit_paid_at is not None:
        return True
    if _enum_value(order.payment_status) == PaymentStatus.DEPOSIT_PAID.value:
        return True
    return _enum_value(order.status) == OrderStatus.DEPOSIT_PAID.value


def _aware_dt(value: datetime | None) -> datetime:
    if value is None:
        return datetime.min.replace(tzinfo=timezone.utc)
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def pick_revenue_representative(orders: List[Order]) -> Order:
    """
    Một nhóm đơn trùng chỉ giữ 1 đơn.
    Có đơn đã cọc thì giữ đơn đã cọc; không có thì giữ 1 đơn chưa cọc.
    """
    deposited = [order for order in orders if order_counts_as_deposited(order)]
    if deposited:
        pool = deposited
    else:
        live = [
            order
            for order in orders
            if _enum_value(order.payment_status) != PaymentStatus.REFUNDED.value
        ]
        pool = live or list(orders)

    def rank(order: Order) -> tuple:
        return (
            _aware_dt(order.deposit_paid_at),
            _aware_dt(order.created_at),
            int(order.id or 0),
        )

    return max(pool, key=rank)


def dedupe_orders_for_revenue(
    orders: List[Order],
    items_by_order: Optional[Dict[int, list]] = None,
) -> List[Order]:
    grouped: Dict[tuple, List[Order]] = {}
    lookup = items_by_order or {}
    for order in orders:
        key = revenue_duplicate_key(order, lookup.get(order.id, []))
        grouped.setdefault(key, []).append(order)
    return [pick_revenue_representative(group) for group in grouped.values()]


def _collected_deposit(order: Order) -> Decimal:
    paid = Decimal(order.deposit_paid or 0)
    if paid != 0:
        return paid
    return Decimal(order.deposit_amount or 0)


def deposit_percent_of_order(order: Order) -> int:
    """% cọc đã chốt trên đơn: ưu tiên cột lưu, rồi loại cọc, rồi suy từ tiền đã thu."""
    pct = int(getattr(order, "deposit_percentage", None) or 0)
    if pct >= 100:
        return 100
    if 0 < pct < 100:
        return pct
    deposit_type = _enum_value(getattr(order, "deposit_type", None))
    if deposit_type == DepositType.PERCENT_100.value:
        return 100
    if deposit_type == DepositType.PERCENT_30.value:
        return 30
    paid = _collected_deposit(order)
    shipping = Decimal(getattr(order, "shipping_fee", 0) or 0)
    total = Decimal(order.total_amount or 0)
    goods = total - shipping
    base = goods if goods > 0 else total
    if base > 0 and paid > 0:
        inferred = int((paid * Decimal(100) / base).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        if inferred >= 100:
            return 100
        if inferred > 0:
            return inferred
    return 0


def recognized_order_revenue(order: Order) -> Decimal:
    """Doanh thu ghi nhận: tiền hàng sau giảm giá (không gồm phí ship); đơn hủy/hoàn = 0."""
    status_val = _enum_value(order.status)
    if status_val in (OrderStatus.CANCELLED.value, OrderStatus.RETURNED.value):
        return Decimal("0")
    from app.services.ad_spend_profit import collected_goods_vnd

    return collected_goods_vnd(
        getattr(order, "subtotal", None),
        getattr(order, "discount_amount", None),
        getattr(order, "total_amount", None),
        getattr(order, "shipping_fee", None),
        getattr(order, "wallet_amount_used", None),
    )


def deposit_percent_breakdown(orders: List[Order]) -> List[Dict[str, Any]]:
    buckets: Dict[int, Dict[str, Any]] = {}
    for order in orders:
        percent = deposit_percent_of_order(order)
        bucket = buckets.get(percent)
        if bucket is None:
            bucket = {
                "percent": percent,
                "orders": 0,
                "revenue": Decimal("0"),
                "amount": Decimal("0"),
            }
            buckets[percent] = bucket
        bucket["orders"] += 1
        bucket["revenue"] += recognized_order_revenue(order)
        bucket["amount"] += _collected_deposit(order)
    return sorted(buckets.values(), key=lambda row: (row["percent"] == 0, row["percent"]))


def get_order_stats(
    db: Session,
    period: str = "today",
    *,
    preset: str | None = None,
    on_date: str | None = None,
    year: int | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
) -> Dict[str, Any]:
    """Thống kê đơn hàng + doanh thu theo khoảng thời gian.

    Mốc ngày thống nhất với bảng Chi phí & lợi nhuận và Đơn chờ gửi:
    đơn đã cọc tính theo ngày đặt cọc (deposit_paid_at), đơn chưa cọc tính theo ngày tạo (created_at).
    Doanh thu tính tiền hàng sau giảm giá (không gồm phí ship), không tính đơn hủy và đơn hoàn.
    """
    start_dt, end_dt, period_label, iso_from, iso_to = resolve_order_stats_range(
        period=period,
        preset=preset,
        on_date=on_date,
        year=year,
        date_from=date_from,
        date_to=date_to,
    )

    anchor = func.coalesce(Order.deposit_paid_at, Order.created_at)
    query = db.query(Order).filter(own_shop_orders_clause())

    if start_dt is not None and end_dt is not None:
        query = query.filter(
            anchor >= start_dt,
            anchor <= end_dt,
        )

    cancelled_orders = query.filter(Order.status == OrderStatus.CANCELLED.value).count()
    # Doanh thu và tổng đơn không gồm đơn đã hủy.
    # Đơn trùng (cùng SĐT + cùng hàng + cùng tổng tiền) chỉ tính 1 lần;
    # trong nhóm có đơn đã cọc thì chỉ tính đơn đã cọc.
    active_orders = query.filter(Order.status != OrderStatus.CANCELLED.value).all()
    items_by_order: Dict[int, list] = {}
    order_ids = [order.id for order in active_orders if order.id is not None]
    if order_ids:
        # Chỉ cột dòng hàng — không load Product (relationship joined kéo bảng products).
        item_rows = (
            db.query(
                OrderItem.order_id,
                OrderItem.product_id,
                OrderItem.product_name,
                OrderItem.quantity,
                OrderItem.selected_size,
                OrderItem.selected_color,
                OrderItem.unit_price,
                OrderItem.price,
            )
            .filter(OrderItem.order_id.in_(order_ids))
            .all()
        )
        for row in item_rows:
            items_by_order.setdefault(row.order_id, []).append(row)
    representatives = dedupe_orders_for_revenue(active_orders, items_by_order)
    total_orders = len(representatives)
    total_revenue = sum(
        (recognized_order_revenue(order) for order in representatives),
        Decimal("0"),
    )
    orders_including_cancelled = total_orders + cancelled_orders

    status_counts: Dict[str, int] = {f"{status.value}_orders": 0 for status in OrderStatus}
    status_counts["cancelled_orders"] = cancelled_orders
    deposit_overdue_orders = 0
    for order in representatives:
        key = f"{_enum_value(order.status)}_orders"
        if key == "waiting_deposit_orders" and order.deposit_hold_overdue:
            # Quá 72 giờ chưa cọc: đếm ở tab riêng, không lẫn vào đơn đang chờ cọc.
            deposit_overdue_orders += 1
        elif key in status_counts and key != "cancelled_orders":
            status_counts[key] += 1

    deposited_orders_list = [order for order in representatives if order_counts_as_deposited(order)]
    deposited_orders = len(deposited_orders_list)
    deposited_revenue = sum(
        (recognized_order_revenue(order) for order in deposited_orders_list),
        Decimal("0"),
    )
    deposited_amount = sum(
        (_collected_deposit(order) for order in deposited_orders_list),
        Decimal("0"),
    )
    deposit_by_percent = deposit_percent_breakdown(deposited_orders_list)

    ems_count_query = db.query(func.count(Order.id)).filter(own_shop_orders_clause())
    if start_dt is not None and end_dt is not None:
        ems_count_query = ems_count_query.filter(
            anchor >= start_dt,
            anchor <= end_dt,
        )
    deposited_no_ems_orders = (
        ems_count_query.filter(deposited_without_ems_clause()).scalar() or 0
    )

    return {
        "total_orders": total_orders,
        "deposit_overdue_orders": deposit_overdue_orders,
        "total_revenue": total_revenue,
        "orders_including_cancelled": orders_including_cancelled,
        "deposited_orders": deposited_orders,
        "deposited_revenue": deposited_revenue,
        "deposited_amount": deposited_amount,
        "deposit_percent_breakdown": deposit_by_percent,
        "deposited_no_ems_orders": deposited_no_ems_orders,
        "period_label": period_label,
        "date_from": iso_from,
        "date_to": iso_to,
        **status_counts,
    }


def has_user_purchased_product(db: Session, user_id: int, product_id: int) -> bool:
    """Kiểm tra user đã mua sản phẩm (có đơn hàng chứa product_id, trạng thái không hủy)."""
    from app.models.order import OrderItem
    row = (
        db.query(OrderItem.id)
        .join(Order, OrderItem.order_id == Order.id)
        .filter(
            Order.user_id == user_id,
            OrderItem.product_id == product_id,
            Order.status != OrderStatus.CANCELLED.value,
        )
        .limit(1)
        .first()
    )
    return row is not None


def mark_order_completed_if_reviewed(db: Session, user_id: int, product_id: int) -> None:
    """Khi khách đánh giá 1 sản phẩm trong đơn → cập nhật đơn delivered sang completed."""
    from app.models.order import OrderItem
    order = (
        db.query(Order)
        .join(OrderItem, OrderItem.order_id == Order.id)
        .filter(
            Order.user_id == user_id,
            OrderItem.product_id == product_id,
            Order.status == OrderStatus.DELIVERED.value,
        )
        .first()
    )
    if order:
        old_status = OrderStatus.DELIVERED.value
        order.status = OrderStatus.COMPLETED.value
        order.completed_at = datetime.now()
        commission_confirmed = affiliate_svc.handle_order_status_change(db, order, old_status, OrderStatus.COMPLETED.value)
        db.commit()
        if commission_confirmed:
            affiliate_svc.notify_referrer_commission_confirmed_task(order.id)


def has_user_purchased_product_for_review(db: Session, user_id: int, product_id: int) -> bool:
    """Chỉ cho phép đánh giá khi đã nhận hàng (delivered hoặc completed)."""
    from app.models.order import OrderItem
    row = (
        db.query(OrderItem.id)
        .join(Order, OrderItem.order_id == Order.id)
        .filter(
            Order.user_id == user_id,
            OrderItem.product_id == product_id,
            Order.status.in_([OrderStatus.DELIVERED.value, OrderStatus.COMPLETED.value]),
        )
        .limit(1)
        .first()
    )
    return row is not None