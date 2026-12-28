# backend/app/api/endpoints/orders.py - COMPLETE ORDER API WITH DEPOSIT
import io
import logging
import re
from fastapi import APIRouter, Depends, HTTPException, Query, Body, status, BackgroundTasks, Header, UploadFile, File, Form, Request
from fastapi.responses import Response, StreamingResponse
from sqlalchemy.orm import Session
from typing import List, Optional
from datetime import datetime
from decimal import Decimal

from app.db.session import get_db, release_db_connection_for_slow_work
from app import crud, models, schemas
from app.crud.deposit_settings import apply_partial_deposit, clamp_partial_percent, get_min_amount, get_partial_percent
from app.models.order import (
    OrderStatus as OrderStatusEnum,
    DepositType as DepositTypeEnum,
    PaymentStatus as PaymentStatusEnum,
)
from app.core.security import (
    get_current_user,
    get_current_user_optional,
    require_module_permission,
    verify_recent_admin_auth,
)
from app.core.config import settings
from app.core.secret_hygiene import secret_equals
from app.services.email_service import (
    deliver_deposit_confirmed_email,
    send_order_email,
    schedule_deposit_confirmed_email,
    send_order_received_confirmed_email_task,
)
from app.services.facebook_capi import schedule_meta_purchase_capi_for_order
from app.services.google_sheets_purchase_orders_sync import (
    get_purchase_orders_sheet_sync_status,
    schedule_purchase_orders_sheet_sync,
    sync_purchase_orders_to_google_sheet,
)
from app.services import sepay as sepay_svc
from app.services import affiliate_wallet as affiliate_svc
from app.services import order_shipment_timeline as shipment_svc
from app.services import order_shipper_notify as shipper_notify_svc
from app.services import ems_shipment_import as ems_import_svc
from app.services import ems_tracking_refresh as ems_refresh_svc
from app.services import ems_cod_settlement_import as cod_settlement_svc
from app.services import ems_freight_settlement_import as freight_settlement_svc
from app.services import shipping_operations as shipping_ops_svc
from app.services import shop_return_confirm as shop_return_confirm_svc
from app.services import ems_import_sample_templates as ems_sample_tpl_svc
from app.services import checkout_fulfillment as checkout_fulfillment_svc
from app.services import deposit_sla as deposit_sla_svc
from app.services import review_reminder as review_reminder_svc
from app.schemas import order_shipment as shipment_schemas

logger = logging.getLogger(__name__)


def _serialize_user_order(db: Session, order: models.Order) -> schemas.OrderResponse:
    base = schemas.OrderResponse.model_validate(order)
    return base.model_copy(
        update={"can_confirm_received": shipment_svc.can_customer_confirm_received(db, order)}
    )


def _serialize_user_orders(db: Session, orders: List[models.Order]) -> List[schemas.OrderResponse]:
    flags = shipment_svc.batch_can_confirm_received(db, orders)
    return [
        schemas.OrderResponse.model_validate(order).model_copy(
            update={"can_confirm_received": flags.get(order.id, False)}
        )
        for order in orders
    ]


def _dec(v) -> Decimal:
    """Chuẩn hóa Numeric/Decimal/str về Decimal (0 nếu rỗng)."""
    if v is None:
        return Decimal("0")
    return Decimal(str(v))


def _admin_expected_deposit_rows(order: models.Order) -> bool:
    """Đơn cần cọc theo cờ Order hoặc theo ít nhất một dòng hàng có requires_deposit (dữ liệu lệch cờ)."""
    if getattr(order, "requires_deposit", False):
        return True
    for row in getattr(order, "items", None) or []:
        if getattr(row, "requires_deposit", False):
            return True
    return False


def resolve_order_deposit_due(
    order: models.Order,
    *,
    partial_percent: int = 30,
    min_amount: int = 100_000,
) -> Decimal:
    """
    Số tiền cọc cần thu: ưu tiên deposit_amount đã lưu.
    Nếu bằng 0 nhưng đơn cần cọc thì tính trên giá trị hàng (tổng − ship), theo % đã chốt trên đơn
    hoặc mức cọc đang cấu hình.
    """
    stored = _dec(getattr(order, "deposit_amount", None))
    if stored > 0:
        return stored.quantize(Decimal("0.01"))

    if not _admin_expected_deposit_rows(order):
        return Decimal("0")

    total = _dec(order.total_amount)
    if total <= 0:
        return Decimal("0")

    goods = max(Decimal("0"), total - _dec(getattr(order, "shipping_fee", None)))
    dt = getattr(order.deposit_type, "value", order.deposit_type)
    pct = int(getattr(order, "deposit_percentage", None) or 0)

    if dt == DepositTypeEnum.PERCENT_100.value or pct >= 100:
        return total.quantize(Decimal("0.01"))

    applied = pct if 0 < pct < 100 else clamp_partial_percent(partial_percent)
    if dt == DepositTypeEnum.PERCENT_30.value or 0 < pct < 100:
        return apply_partial_deposit(goods, applied, min_amount)

    status_val = getattr(order.status, "value", order.status)
    if status_val == OrderStatusEnum.WAITING_DEPOSIT.value:
        return apply_partial_deposit(goods, applied, min_amount)
    return Decimal("0")


def _coerce_received_deposit_amount(raw: object, *, total: Decimal) -> Decimal:
    """Số tiền admin nhập khi xác nhận đã nhận cọc."""
    amount = _dec(raw)
    if amount <= 0:
        raise HTTPException(status_code=400, detail="Nhập số tiền đã nhận cọc lớn hơn 0")
    if amount > total:
        raise HTTPException(
            status_code=400,
            detail="Số tiền đã nhận cọc không được lớn hơn tổng đơn hàng",
        )
    return amount.quantize(Decimal("0.01"))


def _apply_admin_deposit_received(
    db: Session,
    order: models.Order,
    received: Decimal,
    *,
    paid_at: Optional[datetime] = None,
) -> None:
    """Ghi nhận cọc thực nhận và số tiền khách trả khi nhận hàng (total − cọc)."""
    from app.services.deposit_offer import ADMIN_GRACE, SEPAY_GRACE, apply_deposit_offer

    # Khách đã gửi form báo chuyển khoản thì tính theo giờ gửi, không theo giờ admin bấm duyệt.
    apply_deposit_offer(
        db, order, received, paid_at=paid_at, grace=SEPAY_GRACE if paid_at else ADMIN_GRACE
    )
    total = _dec(order.total_amount)
    remaining = (total - received).quantize(Decimal("0.01"))
    if remaining < 0:
        remaining = Decimal("0.00")
    order.deposit_paid = received
    order.deposit_paid_at = datetime.now()
    order.remaining_amount = remaining
    if remaining <= 0:
        order.payment_status = PaymentStatusEnum.PAID
        order.status = OrderStatusEnum.CONFIRMED
        if not getattr(order, "confirmed_at", None):
            order.confirmed_at = datetime.now()
    else:
        order.payment_status = PaymentStatusEnum.DEPOSIT_PAID
        order.status = OrderStatusEnum.DEPOSIT_PAID


def _append_deposit_confirm_admin_note(
    order: models.Order,
    received: Decimal,
    extra_note: Optional[str] = None,
    *,
    manual: bool = False,
) -> None:
    label = "Xác nhận cọc thủ công" if manual else "Xác nhận cọc"
    amount_txt = f"{int(received):,}".replace(",", ".")
    line = f"\n[{label}] Đã nhận {amount_txt} đ"
    note = (extra_note or "").strip()
    if note:
        line += f" — {note}"
    order.admin_notes = (order.admin_notes or "") + line


router = APIRouter()

# ========== USER ORDER ENDPOINTS ==========
@router.post("", response_model=schemas.OrderCreateResponse, include_in_schema=False)
@router.post("/", response_model=schemas.OrderCreateResponse)
def create_order(
    order_data: schemas.OrderCreate,
    background_tasks: BackgroundTasks,
    request: Request,
    db: Session = Depends(get_db),
    current_user: Optional[models.User] = Depends(get_current_user_optional),
):
    """
    Create new order with deposit calculation.
    Khách chưa đăng nhập: user_id để trống, không áp dụng giảm giá loyalty.
    """
    try:
        from app.services.facebook_capi import build_meta_ads_context

        meta_ads_context = build_meta_ads_context(
            fbp=order_data.meta_fbp,
            fbc=order_data.meta_fbc,
            province=order_data.shipping_province,
            district=order_data.shipping_district,
            address=order_data.customer_address,
            request=request,
            user_id=current_user.id if current_user else None,
        )
        out = checkout_fulfillment_svc.create_checkout_fulfillment(
            db=db,
            order_data=order_data,
            current_user=current_user,
            background_tasks=background_tasks,
            meta_ads_context=meta_ads_context,
        )
        schedule_purchase_orders_sheet_sync("web_order_created")
        return out
    except Exception:
        db.rollback()
        raise

@router.get("", response_model=List[schemas.OrderResponse], include_in_schema=False)
@router.get("/", response_model=List[schemas.OrderResponse])
def read_orders(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
    skip: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
    status: Optional[str] = None
):
    """
    Get user's orders
    """
    orders = crud.order.get_user_orders(
        db, user_id=current_user.id,
        skip=skip, limit=limit, status=status
    )
    crud.order.sync_unpaid_full_deposits(db, orders)
    return _serialize_user_orders(db, orders)

# ========== PAYMENT/DEPOSIT ENDPOINTS (specific paths before /{order_id}) ==========
@router.patch("/{order_id}/deposit-type", response_model=schemas.OrderResponse)
def update_deposit_type(
    order_id: int,
    body: dict = Body(default={}),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user)
):
    """
    Khách hàng đổi mức cọc (mức đang cấu hình hoặc 100%) khi đơn đang chờ đặt cọc.
    Body: { "deposit_type": "percent_30" | "percent_100" }
    """
    deposit_type = body.get("deposit_type")
    if deposit_type not in ("percent_30", "percent_100"):
        raise HTTPException(status_code=400, detail="deposit_type phải là percent_30 hoặc percent_100")
    order = crud.order.update_order_deposit_type(
        db=db,
        order_id=order_id,
        user_id=current_user.id,
        deposit_type=deposit_type,
    )
    if not order:
        raise HTTPException(status_code=404, detail="Order not found or cannot update")
    return order

@router.get("/{order_id}/sepay-deposit-info", response_model=schemas.SepayDepositInfoResponse)
def get_sepay_deposit_info(
    order_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """
    Thông tin QR SePay (qr.sepay.vn) + nội dung CK — chỉ khi đơn chờ cọc.
    Cấu hình: SEPAY_QR_BANK_CODE, SEPAY_QR_ACCOUNT_NUMBER trong .env backend.
    """
    order = crud.order.get_order(db, order_id=order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if order.user_id != current_user.id:
        raise HTTPException(status_code=403, detail="Not authorized")
    status_val = getattr(order.status, "value", order.status)
    if status_val != OrderStatusEnum.WAITING_DEPOSIT.value or not order.requires_deposit:
        raise HTTPException(status_code=400, detail="Đơn không ở trạng thái chờ đặt cọc")

    crud.order.sync_unpaid_full_deposits(db, [order])
    transfer_content = sepay_svc.build_transfer_content_for_order(order)
    amount = Decimal(str(order.deposit_amount))
    crud.payment.upsert_pending_sepay_deposit_payment(
        db,
        order_id=order.id,
        transfer_content=transfer_content,
        amount=amount,
    )
    enabled = sepay_svc.sepay_configured_for_qr()
    qr_url = None
    if enabled:
        qr_url = sepay_svc.build_sepay_qr_image_url(
            account_number=settings.SEPAY_QR_ACCOUNT_NUMBER,
            bank_code=settings.SEPAY_QR_BANK_CODE,
            amount=amount,
            des=transfer_content,
        )
    hook = (getattr(settings, "SEPAY_WEBHOOK_PUBLIC_URL", "") or "").strip().rstrip("/") or None
    if not hook:
        base = (settings.BACKEND_PUBLIC_URL or "").rstrip("/")
        hook = f"{base}/api/v1/sepay/webhook" if base else None
    return schemas.SepayDepositInfoResponse(
        enabled=enabled,
        transfer_content=transfer_content,
        amount=amount,
        qr_image_url=qr_url,
        bank_code=settings.SEPAY_QR_BANK_CODE or None,
        account_number=settings.SEPAY_QR_ACCOUNT_NUMBER or None,
        register_webhook_url=hook,
    )


@router.get("/{order_id}/deposit-qr-image")
def download_deposit_qr_image(
    order_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Tải ảnh QR cọc qua backend (tránh CORS từ qr.sepay.vn / vietqr.io trên trình duyệt)."""
    order = crud.order.get_order(db, order_id=order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if order.user_id != current_user.id:
        raise HTTPException(status_code=403, detail="Not authorized")
    status_val = getattr(order.status, "value", order.status)
    if status_val != OrderStatusEnum.WAITING_DEPOSIT.value or not order.requires_deposit:
        raise HTTPException(status_code=400, detail="Đơn không ở trạng thái chờ đặt cọc")

    crud.order.sync_unpaid_full_deposits(db, [order])
    transfer_content = sepay_svc.build_transfer_content_for_order(order)
    amount = Decimal(str(order.deposit_amount))
    crud.payment.upsert_pending_sepay_deposit_payment(
        db,
        order_id=order.id,
        transfer_content=transfer_content,
        amount=amount,
    )

    qr_url = sepay_svc.resolve_deposit_qr_image_url(db, order)
    if not qr_url:
        raise HTTPException(status_code=404, detail="Không tạo được mã QR")

    try:
        raw = sepay_svc.fetch_qr_image_bytes(qr_url)
    except Exception as exc:
        raise HTTPException(status_code=502, detail="Không tải được ảnh QR") from exc

    safe_code = re.sub(r"[^\w.-]+", "_", (order.order_code or f"don-{order_id}").strip()) or str(order_id)
    return Response(
        content=raw,
        media_type="image/png",
        headers={"Content-Disposition": f'attachment; filename="qr-chuyen-khoan-{safe_code}.png"'},
    )


@router.post("/{order_id}/pay-deposit", response_model=schemas.PaymentResponse)
def pay_deposit(
    order_id: int,
    payment_data: schemas.PaymentCreate,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user)
):
    """
    Pay deposit for order
    """
    # 1. Get order
    order = crud.order.get_order(db, order_id=order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    
    # 2. Check permission
    if order.user_id != current_user.id:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    # 3. Check if deposit is required
    if not order.requires_deposit:
        raise HTTPException(status_code=400, detail="This order doesn't require deposit")
    
    # 4. Check if deposit already paid
    if order.deposit_paid >= order.deposit_amount:
        raise HTTPException(status_code=400, detail="Deposit already paid")
    
    # 5. Check payment amount
    if payment_data.amount != order.deposit_amount:
        raise HTTPException(
            status_code=400, 
            detail=f"Deposit amount must be {order.deposit_amount}"
        )
    
    # 6. Create payment record
    payment = crud.payment.create_payment(
        db=db,
        order_id=order_id,
        amount=payment_data.amount,
        payment_method=payment_data.payment_method.value,
        payment_type="deposit",
        bank_name=payment_data.bank_name,
        account_number=payment_data.account_number,
        account_name=payment_data.account_name,
        transaction_code=payment_data.transaction_code,
        transfer_date=payment_data.transfer_date
    )
    
    # 7. Update order status (still pending admin confirmation)
    order.payment_status = models.PaymentStatus.PENDING.value
    
    db.commit()
    db.refresh(payment)
    
    # 8. Alert admins after commit; webhook/SePay automatic confirmations are separate.
    from app.services.manual_transfer_notify import notify_admin_manual_transfer

    background_tasks.add_task(notify_admin_manual_transfer, payment.id)
    
    return payment

@router.post("/{order_id}/cancel", response_model=schemas.OrderResponse)
def cancel_order(
    order_id: int,
    reason: str = Query(..., description="Cancellation reason"),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user)
):
    """
    Cancel order
    """
    order = crud.order.cancel_order(
        db=db,
        order_id=order_id,
        user_id=current_user.id,
        reason=reason
    )
    
    if not order:
        raise HTTPException(status_code=404, detail="Order not found or not authorized")
    
    return order

@router.post("/{order_id}/confirm-received", response_model=schemas.OrderResponse)
def confirm_received(
    order_id: int,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user)
):
    """
    Khách hàng xác nhận đã nhận hàng (chỉ khi bước awaiting_confirm đang active)
    """
    order = crud.order.get_order_with_items(db, order_id=order_id)
    if not order or order.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Order not found")
    if not shipment_svc.can_customer_confirm_received(db, order):
        raise HTTPException(
            status_code=400,
            detail="Đơn hàng chưa sẵn sàng để xác nhận nhận hàng. Vui lòng đợi 188.com.vn hoàn tất giao hàng.",
        )
    order = crud.order.confirm_received(
        db=db,
        order_id=order_id,
        user_id=current_user.id
    )
    if not order:
        raise HTTPException(status_code=400, detail="Không thể xác nhận đơn hàng lúc này")
    background_tasks.add_task(shipper_notify_svc.notify_customer_delivered_with_review, order.id)
    background_tasks.add_task(send_order_received_confirmed_email_task, order.id)
    return order

@router.get("/{order_id}/shipment-timeline", response_model=shipment_schemas.OrderShipmentTimelineResponse)
def get_order_shipment_timeline(
    order_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    order = crud.order.get_order(db, order_id=order_id)
    if not order or order.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Order not found")
    payload = shipment_svc.get_timeline_payload(db, order)
    db.commit()
    return payload


@router.get("/{order_id}", response_model=schemas.OrderResponse)
def read_order(
    order_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user)
):
    """Get order detail"""
    order = crud.order.get_order_with_items(db, order_id=order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if order.user_id != current_user.id:
        raise HTTPException(status_code=403, detail="Not authorized")
    crud.order.sync_unpaid_full_deposits(db, [order])
    return _serialize_user_order(db, order)

# ========== ADMIN ORDER ENDPOINTS ==========
def _parse_id_list(raw: Optional[str]) -> Optional[List[int]]:
    if not raw:
        return None
    return [n for n in dict.fromkeys(int(x) for x in raw.split(",")) if n <= 2_147_483_647]


@router.get("/admin/all", response_model=schemas.AdminOrderListResponse)
def admin_get_orders(
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("orders")),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    status: Optional[str] = None,
    payment_status: Optional[str] = None,
    requires_deposit: Optional[bool] = None,
    fulfillment_source: Optional[str] = Query(None, pattern="^(china|vietnam)$"),
    deposit_hold_overdue: Optional[bool] = None,
    fulfillment_needs_review: Optional[bool] = None,
    preset: Optional[str] = Query(None, pattern="^(china_no_deposit|deposited_no_ems|awaiting_ship)$"),
    deposit_preset: Optional[str] = Query(
        None, pattern="^(today|this_week|last_week|this_month|last_month)$"
    ),
    date_from: Optional[datetime] = None,
    date_to: Optional[datetime] = None,
    q: Optional[str] = Query(None, description="Tra mã vận chuyển (TQ/EMS), mã đơn, mã SP, ID SP, mã 1688/Taobao, mã đơn TQ, tên hoặc SĐT khách"),
    order_channel: Optional[str] = Query(
        None, pattern="^(web|external|zalo|facebook|other|nanoai)$", description="Kênh tạo đơn"
    ),
    external_source_id: Optional[int] = Query(
        None, ge=1, description="ID nguồn đơn đối tác ngoài (vd gudo.vn)"
    ),
    purchase_stage: Optional[str] = Query(
        None,
        max_length=200,
        description="Luồng mua hàng (có thể nhiều giai đoạn cách nhau dấu phẩy): all_orders,need_purchase,purchased,has_tq_order,no_tq_order,no_tracking,has_tracking,waiting_arrival,ready_to_ship,shipped,out_of_stock,returned",
    ),
    tag: Optional[str] = Query(
        None,
        max_length=400,
        description="Lọc theo tag admin gắn cho đơn (có thể nhiều tag cách nhau dấu phẩy)",
    ),
    shop_name_chinese: Optional[str] = Query(
        None,
        max_length=200,
        description="Lọc toàn bộ đơn có sản phẩm thuộc shop Trung Quốc này",
    ),
    include_external_synced: bool = Query(
        False,
        description="Có bao gồm đơn đồng bộ từ cổng nguồn đối tác ngoài (vd Gudo.vn / NanoAI) hay không — chỉ bật ở mục Quản lý đơn đặt và gửi.",
    ),
    date_basis: Optional[str] = Query(
        None,
        max_length=120,
        description="Mốc ngày lọc theo dữ liệu admin nhập: confirmed|purchased|tq_order|tq_tracking|received_full|shipped|out_of_stock|returned|tag:<tên tag>. Bỏ trống = ngày khách đặt.",
    ),
    match_item_ids: Optional[str] = Query(
        None,
        max_length=4000,
        pattern=r"^\d{1,10}(,\d{1,10})*$",
        description="ID dòng hàng từ tìm bằng ảnh, giống nhất trước, cách nhau dấu phẩy",
    ),
):
    """
    Admin: Get all orders with filters + pagination
    """
    from app.services.purchase_flow import PurchaseFlowError

    search_info: dict = {}
    try:
        items, filtered_total = crud.order.get_orders_admin_paginated(
            db=db,
            skip=skip,
            limit=limit,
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
            order_channel=order_channel,
            external_source_id=external_source_id,
            purchase_stage=purchase_stage,
            tag=tag,
            shop_name_chinese=shop_name_chinese,
            include_external_synced=include_external_synced,
            date_basis=date_basis,
            match_item_ids=_parse_id_list(match_item_ids),
            search_info=search_info,
        )
    except PurchaseFlowError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    from app.services.order_sla import enrich_admin_orders_sla

    enrich_admin_orders_sla(db, items)
    payload = {
        "items": items,
        "pagination": {
            "skip": skip,
            "limit": limit,
            "filtered_total": filtered_total,
        },
    }
    if (q or "").strip() or match_item_ids:
        payload["search"] = search_info
    if (
        preset in ("deposited_no_ems", "awaiting_ship")
        or (include_external_synced and bool(purchase_stage))
    ) and not (q or "").strip():
        rec_preset = preset if preset in ("deposited_no_ems", "awaiting_ship") else "awaiting_ship"
        payload["receivable"] = crud.order.summarize_deposited_without_ems(
            db,
            rec_preset,
            include_external_synced=(include_external_synced or rec_preset == "awaiting_ship"),
            order_channel=order_channel,
            external_source_id=external_source_id,
        )
    return payload

@router.get("/admin/stats", response_model=schemas.AdminOrderStats)
def admin_order_stats(
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("orders")),
    period: str = Query("today", pattern="^(today|week|month|year|all)$"),
    preset: Optional[str] = Query(
        None,
        description="today | this_week | last_week | this_month | last_month",
    ),
    date: Optional[str] = Query(None, description="Một ngày cụ thể (YYYY-MM-DD)"),
    year: Optional[int] = Query(None, ge=1970, le=2100),
    date_from: Optional[str] = Query(None, description="Từ ngày (YYYY-MM-DD)"),
    date_to: Optional[str] = Query(None, description="Đến ngày (YYYY-MM-DD)"),
):
    """
    Admin: thống kê đơn + doanh thu theo ngày/tuần/tháng/năm hoặc khoảng ngày tùy chọn.
    """
    try:
        return crud.order.get_order_stats(
            db,
            period=period,
            preset=preset,
            on_date=date,
            year=year,
            date_from=date_from,
            date_to=date_to,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/admin/purchase/counts")
def admin_purchase_counts(
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("orders")),
    date_from: Optional[datetime] = None,
    date_to: Optional[datetime] = None,
    order_channel: Optional[str] = Query(
        None, pattern="^(web|external|zalo|facebook|other|nanoai)$", description="Kênh tạo đơn"
    ),
    external_source_id: Optional[int] = Query(
        None, ge=1, description="ID nguồn đơn đối tác ngoài"
    ),
):
    """Số đơn từng mục; có khoảng ngày thì đếm theo ngày admin nhập dữ liệu của mục đó."""
    from app.services import purchase_flow

    return purchase_flow.purchase_stage_counts(
        db,
        date_from=date_from,
        date_to=date_to,
        order_channel=order_channel,
        external_source_id=external_source_id,
    )


@router.get("/admin/purchase/export-excel")
def admin_purchase_export_excel(
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("orders")),
    preset: Optional[str] = Query(None, pattern="^(china_no_deposit|deposited_no_ems|awaiting_ship)$"),
    deposit_preset: Optional[str] = Query(
        None, pattern="^(today|this_week|last_week|this_month|last_month)$"
    ),
    date_from: Optional[datetime] = None,
    date_to: Optional[datetime] = None,
    order_channel: Optional[str] = Query(
        None, pattern="^(web|external|zalo|facebook|other|nanoai)$", description="Kênh tạo đơn"
    ),
    external_source_id: Optional[int] = Query(
        None, ge=1, description="ID nguồn đơn đối tác ngoài"
    ),
    purchase_stage: Optional[str] = Query(None, max_length=200),
    tag: Optional[str] = Query(None, max_length=400),
    shop_name_chinese: Optional[str] = Query(None, max_length=200),
    q: Optional[str] = Query(None, description="Tra mã vận chuyển (TQ/EMS), mã đơn, mã SP, ID SP, mã 1688/Taobao, mã đơn TQ, tên hoặc SĐT khách"),
    date_basis: Optional[str] = Query(None, max_length=120),
    match_item_ids: Optional[str] = Query(
        None,
        max_length=4000,
        pattern=r"^\d{1,10}(,\d{1,10})*$",
        description="ID dòng hàng từ tìm bằng ảnh, giống nhất trước, cách nhau dấu phẩy",
    ),
):
    """Xuất Excel (.xlsx) danh sách đơn đặt & gửi theo trạng thái / tag / bộ lọc đã chọn."""
    from io import BytesIO
    import re
    from fastapi.responses import StreamingResponse
    from app.services import purchase_flow

    try:
        items, _ = crud.order.get_orders_admin_paginated(
            db=db,
            skip=0,
            limit=5000,
            preset=preset,
            deposit_preset=deposit_preset,
            date_from=date_from,
            date_to=date_to,
            order_channel=order_channel,
            external_source_id=external_source_id,
            purchase_stage=purchase_stage,
            tag=tag,
            shop_name_chinese=shop_name_chinese,
            q=q,
            include_external_synced=True,
            date_basis=date_basis,
            match_item_ids=_parse_id_list(match_item_ids),
        )
    except purchase_flow.PurchaseFlowError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    from app.services.order_sla import enrich_admin_orders_external_source

    enrich_admin_orders_external_source(db, items)
    xlsx_bytes = purchase_flow.export_purchase_orders_excel(
        items,
        purchase_stage=purchase_stage,
        tag=tag,
        shop_name_chinese=shop_name_chinese,
        date_basis=date_basis if (date_from or date_to) else None,
        date_from=date_from,
        date_to=date_to,
    )
    raw_slug = purchase_stage or preset or ("tag" if tag else "tat_ca")
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(raw_slug)).strip("_")[:40] or "don_hang"
    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    filename = f"don_dat_gui_{slug}_{stamp}.xlsx"
    return StreamingResponse(
        BytesIO(xlsx_bytes),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/admin/purchase/visual-search", response_model=schemas.order.PurchaseVisualSearchOut)
def admin_purchase_visual_search(
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("orders", need="view")),
    file: Optional[UploadFile] = File(None),
    q: Optional[str] = Form(None, max_length=300),
):
    """Tìm dòng hàng trong đơn theo ảnh (file) hoặc theo nghĩa câu mô tả (q), giống nhất trước."""
    from app.services import order_image_search as image_search

    text = (q or "").strip()
    if file is None and len(text) < 2:
        raise HTTPException(status_code=400, detail="Cần gửi ảnh hoặc mô tả sản phẩm")
    if not image_search.is_configured():
        raise HTTPException(status_code=503, detail="Chưa cấu hình GEMINI_API_KEY trên server.")
    raw = b""
    if file is not None:
        max_bytes = 10 * 1024 * 1024
        raw = file.file.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise HTTPException(status_code=400, detail="Ảnh vượt quá 10 MB")
    release_db_connection_for_slow_work(db)  # Gemini có thể trả lời chậm hàng chục giây
    try:
        vector = image_search.embed_image(raw) if file is not None else image_search.embed_text(text)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="File không phải ảnh đọc được.") from exc
    except image_search.EmbeddingError as exc:
        logger.warning("visual-search: %s", exc)
        raise HTTPException(status_code=502, detail="Gemini tạm thời không phản hồi, thử lại sau ít giây.") from exc
    margin = image_search.IMAGE_SCORE_MARGIN if file is not None else image_search.TEXT_SCORE_MARGIN
    ready, total = image_search.vector_progress(db)
    return {
        "item_ids": image_search.rank_order_items(db, vector, margin=margin),
        "images_ready": ready,
        "images_total": total,
    }


@router.get("/admin/order-tags")
def admin_order_tags(
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("orders")),
    date_from: Optional[datetime] = None,
    date_to: Optional[datetime] = None,
    order_channel: Optional[str] = Query(
        None, pattern="^(web|external|zalo|facebook|other|nanoai)$", description="Kênh tạo đơn"
    ),
    external_source_id: Optional[int] = Query(
        None, ge=1, description="ID nguồn đơn đối tác ngoài"
    ),
):
    """Danh sách tag có sẵn để gắn cho đơn, kèm số đơn đang gắn (có khoảng ngày = đếm theo ngày gắn tag)."""
    from app.services import purchase_flow

    return purchase_flow.list_tag_options(
        db,
        date_from=date_from,
        date_to=date_to,
        order_channel=order_channel,
        external_source_id=external_source_id,
    )


@router.post("/admin/order-tags")
def admin_add_order_tag(
    body: schemas.order.OrderTagOptionIn,
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("orders")),
):
    """Thêm một tag vào danh sách có sẵn."""
    from app.services import purchase_flow

    try:
        out = purchase_flow.add_tag_option(db, body.name)
        db.commit()
    except purchase_flow.PurchaseFlowError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return out


@router.put("/admin/{order_id}/tags", response_model=schemas.AdminOrderResponse)
def admin_set_order_tags(
    order_id: int,
    body: schemas.order.OrderTagsIn,
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("orders")),
):
    """Thay toàn bộ tag của một đơn (danh sách rỗng = gỡ hết)."""
    from app.services import purchase_flow

    try:
        purchase_flow.set_order_tags(db, order_id, body.tags)
        db.commit()
    except purchase_flow.PurchaseFlowError as exc:
        db.rollback()
        status = 404 if "Không tìm thấy" in str(exc) else 400
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    order = crud.order.get_order(db, order_id=order_id)
    if order:
        from app.services.order_sla import enrich_admin_orders_external_source

        enrich_admin_orders_external_source(db, [order])
    if order and order.external_source_id and order.external_ref:
        from app.services import partner_fulfillment_export as partner_sync_svc

        partner_sync_svc.enqueue_partner_fulfillment_push([order.id])
    schedule_purchase_orders_sheet_sync("order_tags")
    return order


@router.patch("/admin/{order_id}/packing", response_model=schemas.AdminOrderResponse)
def admin_update_order_packing(
    order_id: int,
    body: schemas.order.OrderPackingUpdate,
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("orders")),
):
    """Cập nhật trọng lượng (gram) và/hoặc số tiền COD lúc đóng hàng."""
    from app.services import purchase_ems_dispatch as dispatch_svc

    try:
        dispatch_svc.update_order_packing(
            db,
            order_id,
            shipping_weight_grams=body.shipping_weight_grams,
            clear_weight=body.clear_weight,
            cod_amount=body.cod_amount,
            purchase_note=body.purchase_note,
        )
        db.commit()
    except dispatch_svc.EmsDispatchError as exc:
        db.rollback()
        status = 404 if "Không tìm thấy" in str(exc) else 400
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    order = crud.order.get_order(db, order_id=order_id)
    if order:
        from app.services.order_sla import enrich_admin_orders_external_source

        enrich_admin_orders_external_source(db, [order])
    if order and order.external_source_id and order.external_ref:
        from app.services import partner_fulfillment_export as partner_sync_svc

        partner_sync_svc.enqueue_partner_fulfillment_push([order.id])
    schedule_purchase_orders_sheet_sync("order_packing")
    return order


@router.post("/admin/purchase/dispatch-ems")
def admin_purchase_dispatch_ems(
    body: schemas.order.EmsDispatchIn,
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("orders")),
):
    """Gửi hàng: sinh mã H<DDMMYY><STT>, đẩy sang Vận chuyển EMS (có đủ báo cáo) và chuyển đơn sang Đã gửi."""
    from datetime import date as date_cls
    from app.services import purchase_ems_dispatch as dispatch_svc

    send_date = None
    if body.dispatch_date:
        try:
            send_date = date_cls.fromisoformat(body.dispatch_date)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Ngày gửi không hợp lệ (YYYY-MM-DD)") from exc
    try:
        out = dispatch_svc.dispatch_orders_to_ems(
            db,
            parcels=[p.model_dump() for p in body.parcels],
            dispatch_date=send_date,
            admin_id=getattr(current_admin, "id", None),
        )
    except dispatch_svc.EmsDispatchError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    schedule_purchase_orders_sheet_sync("dispatch_ems")
    return out


@router.get("/admin/purchase/google-sheet-sync/status")
def admin_purchase_google_sheet_sync_status(
    current_admin: models.AdminUser = Depends(require_module_permission("orders")),
):
    """Trạng thái đồng bộ thời gian thực bảng Quản lý đơn đặt và gửi sang Google Sheet."""
    del current_admin
    return get_purchase_orders_sheet_sync_status()


@router.post("/admin/purchase/google-sheet-sync")
def admin_purchase_google_sheet_sync_now(
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("orders")),
):
    """Đồng bộ ngay bảng Quản lý đơn đặt và gửi lên Google Sheet (bỏ qua cache hash)."""
    del current_admin
    try:
        res = sync_purchase_orders_to_google_sheet(db, force=True, reason="manual_admin")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail="Không thể đồng bộ Google Sheet lúc này. Vui lòng kiểm tra cấu hình quyền truy cập hoặc log máy chủ.",
        ) from exc
    return {**res, "status": get_purchase_orders_sheet_sync_status()}


@router.get("/admin/purchase/ems-dispatch-batches")
def admin_purchase_ems_dispatch_batches(
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("orders")),
    limit: int = Query(80, ge=1, le=200),
):
    """Danh sách ngày gửi & từng đợt gửi EMS để chọn xuất file Excel gửi EMS."""
    from app.services import purchase_ems_dispatch as dispatch_svc

    return dispatch_svc.list_ems_dispatch_batches(db, limit=limit)


@router.get("/admin/purchase/ems-dispatch-export")
def admin_purchase_ems_dispatch_export(
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("orders")),
    batch_id: Optional[int] = Query(None, ge=1),
    dispatch_date: Optional[str] = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
    format: str = Query("ems_16", pattern="^(ems_16|shipping_import)$"),
):
    """Xuất file Excel gửi EMS (16 cột ems_16 hoặc 9 cột mẫu import trang Vận chuyển shipping_import) theo 1 đợt gửi hoặc cả ngày."""
    from datetime import date as date_cls
    from io import BytesIO
    from fastapi.responses import StreamingResponse
    from app.services import purchase_ems_dispatch as dispatch_svc

    parsed_date = None
    if dispatch_date:
        try:
            parsed_date = date_cls.fromisoformat(dispatch_date)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Ngày gửi không hợp lệ (YYYY-MM-DD)") from exc
    try:
        exporter = (
            dispatch_svc.export_ems_shipping_import_excel
            if format == "shipping_import"
            else dispatch_svc.export_ems_dispatch_excel
        )
        xlsx_bytes, filename = exporter(
            db,
            dispatch_date=parsed_date,
            batch_id=batch_id,
        )
    except dispatch_svc.EmsDispatchError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return StreamingResponse(
        BytesIO(xlsx_bytes),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.patch("/admin/items/purchase", response_model=List[schemas.AdminOrderResponse])
def admin_update_items_purchase(
    body: schemas.order.ItemPurchaseUpdate,
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("orders")),
):
    """Ghi mã đơn TQ / mã VC / trạng thái / đã về kho cho một hoặc nhiều dòng hàng."""
    from app.services import purchase_flow

    try:
        items = purchase_flow.update_items(
            db,
            body.item_ids,
            product_sku=body.product_sku,
            tq_order_no=body.tq_order_no,
            tq_tracking_no=body.tq_tracking_no,
            purchase_status=body.purchase_status,
            received=body.received,
            purchased=body.purchased,
            packing=body.packing,
        )
        db.commit()
    except purchase_flow.PurchaseFlowError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    order_ids = sorted({it.order_id for it in items})
    orders_out = [o for o in (crud.order.get_order(db, order_id=oid) for oid in order_ids) if o is not None]
    from app.services.order_sla import enrich_admin_orders_external_source

    enrich_admin_orders_external_source(db, orders_out)
    ext_ids = [o.id for o in orders_out if o and o.external_source_id and o.external_ref]
    if ext_ids:
        from app.services import partner_fulfillment_export as partner_sync_svc

        partner_sync_svc.enqueue_partner_fulfillment_push(ext_ids)
    schedule_purchase_orders_sheet_sync("items_purchase")
    return orders_out


@router.post("/admin/purchase/tracking-bulk")
def admin_purchase_tracking_bulk(
    body: schemas.order.TrackingBulkIn,
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("orders")),
):
    """Dán nhiều dòng «mã đơn TQ  mã VC» → gán mã VC cho các dòng hàng thuộc mã đơn đó."""
    from app.services import purchase_flow

    pairs = purchase_flow.parse_tracking_pairs(body.text)
    if not pairs:
        raise HTTPException(status_code=400, detail="Không đọc được cặp «mã đơn TQ  mã VC» nào")
    out = purchase_flow.set_tracking_for_tq_orders(db, pairs)
    db.commit()
    affected_ids = out.pop("affected_order_ids", [])
    if affected_ids:
        from app.services import partner_fulfillment_export as partner_sync_svc

        partner_sync_svc.enqueue_partner_fulfillment_push(affected_ids)
    schedule_purchase_orders_sheet_sync("tracking_bulk")
    return {"pairs": len(pairs), **out}


@router.get("/admin/purchase/scan")
def admin_purchase_scan(
    code: str = Query(..., min_length=1, max_length=64),
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("orders")),
):
    """Hàng về: tra mã vận chuyển TQ (hoặc mã đơn TQ) → kiện này gồm hàng của khách nào."""
    from app.services import purchase_flow

    try:
        return purchase_flow.scan_tracking(db, code)
    except purchase_flow.PurchaseFlowError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/admin/purchase/receive")
def admin_purchase_receive(
    body: schemas.order.ItemIdsIn,
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("orders")),
):
    """Đánh dấu các dòng hàng đã về kho VN; trả tiến độ từng đơn (đủ hàng / còn thiếu)."""
    from app.services import purchase_flow

    try:
        out = purchase_flow.receive_items(db, body.item_ids)
        db.commit()
    except purchase_flow.PurchaseFlowError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        rec_order_ids = [
            int(o["order_id"])
            for o in (out.get("orders") or [])
            if isinstance(o, dict) and o.get("order_id") is not None
        ]
        if rec_order_ids:
            from app.services import partner_fulfillment_export as partner_sync_svc

            partner_sync_svc.enqueue_partner_fulfillment_push(rec_order_ids)
    except Exception:
        pass
    schedule_purchase_orders_sheet_sync("purchase_receive")
    return out


@router.get(
    "/admin/external/product-lookup",
    response_model=Optional[schemas.order.ExternalProductLookupOut],
)
def admin_external_product_lookup(
    sku: str = Query(..., min_length=1, max_length=100),
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("orders")),
):
    """Tra SP theo mã đặt trên 188.com.vn (vd C9234/XL/2) và gudo.vn (vd Cl3009/38). Không có → null."""
    from app.services import external_order as external_order_svc

    return external_order_svc.lookup_external_product(db, sku)


# ---------- Nguồn đơn ngoài (cổng xuất đơn đã cọc, vd shop NanoAI) ----------


def _order_source_or_404(db: Session, source_id: int):
    from app.models.external_order_source import ExternalOrderSource

    src = db.get(ExternalOrderSource, source_id)
    if src is None:
        raise HTTPException(status_code=404, detail="Không tìm thấy nguồn đơn")
    return src


@router.get("/admin/order-sources")
def admin_list_order_sources(
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("orders")),
):
    from app.models.external_order_source import ExternalOrderSource
    from app.services import external_order_sync as sync_svc
    from app.services import partner_fulfillment_export as partner_sync_svc

    rows = db.query(ExternalOrderSource).order_by(ExternalOrderSource.id.asc()).all()
    mutated = False
    for s in rows:
        if not (s.outbound_token or "").strip():
            partner_sync_svc.ensure_outbound_token(s)
            mutated = True
    if mutated:
        db.commit()
    return {
        "items": [sync_svc.source_payload(s) for s in rows],
        "interval_seconds": sync_svc.sync_interval_seconds(),
    }


@router.post("/admin/order-sources/test")
def admin_test_order_source(
    body: schemas.order.OrderSourceTestIn,
    current_admin: models.AdminUser = Depends(require_module_permission("orders")),
):
    from app.services import external_order_sync as sync_svc

    try:
        return sync_svc.test_source_url(body.url)
    except sync_svc.OrderSourceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/admin/order-sources")
def admin_create_order_source(
    body: schemas.order.OrderSourceCreate,
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("orders")),
):
    """Lưu link cổng xuất; kiểm tra link chạy được rồi đồng bộ lần đầu ngay."""
    from app.models.external_order_source import ExternalOrderSource
    from app.services import external_order_sync as sync_svc
    from app.services import partner_fulfillment_export as partner_sync_svc

    try:
        url = sync_svc.validate_source_url(body.url)
        probe = sync_svc.test_source_url(url)
    except sync_svc.OrderSourceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if db.query(ExternalOrderSource).filter(ExternalOrderSource.url == url).first():
        raise HTTPException(status_code=400, detail="Link này đã được thêm")
    src = ExternalOrderSource(
        name=(body.name or "").strip()[:120] or (probe.get("shop_name") or "Shop NanoAI"),
        kind="nanoai",
        url=url,
        enabled=True,
        shop_name=probe.get("shop_name"),
    )
    partner_sync_svc.ensure_outbound_token(src)
    db.add(src)
    db.commit()
    db.refresh(src)
    try:
        stats = sync_svc.sync_source(db, src)
    except sync_svc.OrderSourceError as exc:
        db.refresh(src)
        return {"source": sync_svc.source_payload(src), "stats": None, "error": str(exc)}
    db.refresh(src)
    return {"source": sync_svc.source_payload(src), "stats": stats, "error": None}


@router.patch("/admin/order-sources/{source_id}")
def admin_update_order_source(
    source_id: int,
    body: schemas.order.OrderSourceUpdate,
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("orders")),
):
    from app.services import external_order_sync as sync_svc

    src = _order_source_or_404(db, source_id)
    if body.name is not None:
        src.name = body.name.strip()[:120] or src.name
    if body.enabled is not None:
        src.enabled = bool(body.enabled)
    if body.outbound_enabled is not None:
        src.outbound_enabled = bool(body.outbound_enabled)
    if body.url is not None and body.url.strip():
        try:
            url = sync_svc.validate_source_url(body.url)
            sync_svc.test_source_url(url)
        except sync_svc.OrderSourceError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        src.url = url
    db.commit()
    db.refresh(src)
    return sync_svc.source_payload(src)


@router.delete("/admin/order-sources/{source_id}")
def admin_delete_order_source(
    source_id: int,
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("orders")),
):
    """Gỡ kết nối. Đơn đã kéo về vẫn giữ nguyên trên 188."""
    src = _order_source_or_404(db, source_id)
    db.delete(src)
    db.commit()
    return {"ok": True}


@router.post("/admin/order-sources/{source_id}/sync")
def admin_sync_order_source(
    source_id: int,
    full: bool = Query(False, description="Kéo lại toàn bộ, bỏ qua mốc lần trước"),
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("orders")),
):
    from app.services import external_order_sync as sync_svc

    src = _order_source_or_404(db, source_id)
    try:
        stats = sync_svc.sync_source(db, src, full=full)
    except sync_svc.OrderSourceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    db.refresh(src)
    return {"source": sync_svc.source_payload(src), "stats": stats}


@router.post("/admin/order-sources/{source_id}/outbound-rotate")
def admin_rotate_order_source_outbound_token(
    source_id: int,
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("orders")),
):
    """Tạo mới link cổng API đơn đã gửi & trạng thái xử lý (link cũ hết hiệu lực ngay)."""
    from app.services import external_order_sync as sync_svc
    from app.services import partner_fulfillment_export as partner_sync_svc

    src = _order_source_or_404(db, source_id)
    partner_sync_svc.rotate_outbound_token(src)
    db.commit()
    db.refresh(src)
    return sync_svc.source_payload(src)


@router.post("/admin/order-sources/{source_id}/push-all")
def admin_push_order_source_fulfillment(
    source_id: int,
    only_shipped: bool = Query(False, description="Chỉ đẩy các đơn đã gửi / giao / hoàn"),
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("orders")),
):
    """Đẩy ngay toàn bộ trạng thái đơn & vận đơn EMS của nguồn này sang NanoAI."""
    from app.services import external_order_sync as sync_svc
    from app.services import partner_fulfillment_export as partner_sync_svc

    src = _order_source_or_404(db, source_id)
    result = partner_sync_svc.push_all_source_orders(db, src, only_shipped=only_shipped)
    db.refresh(src)
    return {"source": sync_svc.source_payload(src), "result": result}


@router.get("/partner-fulfillment/export/{token}")
def partner_fulfillment_export_portal(
    token: str,
    response: Response,
    updated_since: Optional[str] = Query(None, description="ISO-8601 UTC, chỉ lấy đơn cập nhật từ mốc này"),
    only_shipped: bool = Query(False, description="Chỉ trả đơn đã gửi EMS / giao / hoàn"),
    page: int = Query(1, ge=1, le=100_000),
    limit: int = Query(100, ge=1, le=200),
    db: Session = Depends(get_db),
):
    """Cổng API xuất đơn đã gửi & trạng thái xử lý cho đối tác (contracts/partner-fulfillment-sync-v1.md)."""
    from app.services import partner_fulfillment_export as partner_sync_svc

    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Robots-Tag"] = "noindex"
    try:
        return partner_sync_svc.export_partner_fulfillment_page(
            db,
            token,
            updated_since=updated_since,
            only_shipped=only_shipped,
            page=page,
            limit=limit,
        )
    except partner_sync_svc.PartnerFulfillmentExportError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@router.post("/partner-fulfillment/export/{token}/notify", status_code=202)
def partner_order_notify(
    token: str,
    response: Response,
    db: Session = Depends(get_db),
):
    """NanoAI báo đơn đã cọc / không cần cọc / huỷ vừa thay đổi → 188 kéo cổng xuất đơn của nguồn ngay.

    Không nhận dữ liệu đơn từ body (188 luôn tự kéo lại qua cổng deposited-orders-export),
    nên gọi lặp hay giả mạo cũng chỉ làm 188 kéo thêm một lần. Hợp đồng: contracts/partner-fulfillment-sync-v1.md §1C.
    """
    from app.services import partner_fulfillment_export as partner_sync_svc

    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Robots-Tag"] = "noindex"
    try:
        return partner_sync_svc.handle_partner_order_notify(db, token)
    except partner_sync_svc.PartnerFulfillmentExportError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@router.post("/admin/external", response_model=schemas.AdminOrderResponse)
def admin_create_external_order(
    body: schemas.order.ExternalOrderCreate,
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("orders")),
):
    """Admin tạo đơn ngoài (khách đặt qua Zalo / Facebook)."""
    from app.services import external_order as external_order_svc

    try:
        order = external_order_svc.create_external_order(
            db,
            channel=body.channel,
            customer_name=body.customer_name,
            customer_phone=body.customer_phone,
            customer_address=body.customer_address,
            customer_note=body.customer_note,
            fulfillment_source=body.fulfillment_source,
            shipping_fee=body.shipping_fee,
            paid_amount=body.paid_amount,
            items=[it.model_dump() for it in body.items],
            admin_note=body.admin_note,
            admin_id=current_admin.id,
            admin_name=(current_admin.full_name or current_admin.username or "").strip() or None,
        )
        db.commit()
    except external_order_svc.ExternalOrderError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception:
        db.rollback()
        raise
    db.refresh(order)
    schedule_purchase_orders_sheet_sync("external_order_created")
    return order


@router.get("/admin/lookup-by-code/{order_code}", response_model=schemas.AdminOrderResponse)
def admin_lookup_order_by_code(
    order_code: str,
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("orders")),
):
    """Tra cứu đơn theo mã DHxxx (dùng từ trang vận chuyển EMS)."""
    code = order_code.strip().upper()
    if not code:
        raise HTTPException(status_code=400, detail="Thiếu mã đơn")
    order = crud.order.get_order_by_code(db, code)
    if not order:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy đơn {code} trên 188.com.vn")
    from app.services.order_sla import enrich_admin_orders_external_source

    enrich_admin_orders_external_source(db, [order])
    schedule_purchase_orders_sheet_sync("admin_update_order")
    return order


@router.get("/admin/shipping/ems-records", response_model=shipment_schemas.EmsShippingImportResponse)
def admin_list_ems_shipping_records(
    skip: int = 0,
    limit: int = 50,
    sync_status: Optional[str] = None,
    q: Optional[str] = None,
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("ems_shipping")),
):
    """Danh sách bảng quản lý vận chuyển EMS đã lưu (phân trang + tra cứu)."""
    return ems_import_svc.list_ems_shipping_records(
        db,
        skip=skip,
        limit=limit,
        sync_status=sync_status,
        search=q,
    )


@router.get(
    "/admin/shipping/ems-import-batches",
    response_model=shipment_schemas.EmsShippingImportBatchesListResponse,
)
def admin_list_ems_import_batches(
    limit: int = 30,
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("ems_shipping")),
):
    """Danh sách các lần import file gửi EMS — mở lại báo cáo từng lần."""
    return ems_import_svc.list_ems_import_batches(db, limit=limit)


@router.get("/admin/shipping/ems-import/sample")
def admin_download_ems_shipment_import_sample(
    current_admin: models.AdminUser = Depends(require_module_permission("ems_shipping")),
):
    """Tải file Excel mẫu import gửi EMS (file gui ems.xlsx)."""
    content, filename = ems_sample_tpl_svc.build_ems_shipment_sample_xlsx()
    return StreamingResponse(
        io.BytesIO(content),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/admin/shipping/ems-import", response_model=shipment_schemas.EmsShippingImportResponse)
async def admin_import_ems_shipment_excel(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("ems_shipping")),
):
    """Import file gui ems.xlsx — cột A mã vận đơn, I đơn hàng (DHxxx), G COD, D tên khách."""
    filename = (file.filename or "").lower()
    if not filename.endswith((".xlsx", ".xlsm")):
        raise HTTPException(status_code=400, detail="Chỉ hỗ trợ file Excel .xlsx")

    raw = await file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="File trống.")
    if len(raw) > 10 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="File quá lớn (tối đa 10MB).")

    try:
        payload = ems_import_svc.import_ems_shipment_excel(
            db,
            raw,
            admin_id=current_admin.id,
            source_filename=file.filename,
        )
    except ems_import_svc.EmsShipmentImportFormatError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=f"Không đọc được file Excel: {exc}") from exc

    schedule_purchase_orders_sheet_sync("ems_import")
    return payload


@router.post(
    "/admin/shipping/ems-tracking-refresh/resume/{job_id}",
    response_model=shipment_schemas.EmsTrackingRefreshJobResponse,
)
def admin_resume_ems_tracking_refresh_job(
    job_id: str,
    current_admin: models.AdminUser = Depends(require_module_permission("ems_shipping")),
):
    """Tiếp tục job tra EMS bị dừng giữa chừng (worker crash / restart server)."""
    job = ems_refresh_svc.resume_tracking_refresh_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Không tìm thấy job tra EMS.")
    return job


@router.get(
    "/admin/shipping/ems-tracking-refresh/active",
    response_model=shipment_schemas.EmsTrackingRefreshActiveResponse,
)
def admin_get_active_ems_tracking_refresh_job(
    current_admin: models.AdminUser = Depends(require_module_permission("ems_shipping")),
):
    """Job tra EMS đang chạy gần nhất (queued/running) — dùng khi F5 trang admin."""
    job = ems_refresh_svc.get_active_tracking_refresh_job()
    if not job:
        return shipment_schemas.EmsTrackingRefreshActiveResponse(active=False, job=None)
    return shipment_schemas.EmsTrackingRefreshActiveResponse(active=True, job=job)


@router.get(
    "/admin/shipping/ems-tracking-refresh/job/{job_id}",
    response_model=shipment_schemas.EmsTrackingRefreshJobResponse,
)
def admin_get_ems_tracking_refresh_job(
    job_id: str,
    current_admin: models.AdminUser = Depends(require_module_permission("ems_shipping")),
):
    """Poll tiến trình tra EMS nền sau import / cron."""
    job = ems_refresh_svc.get_tracking_refresh_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Không tìm thấy job tra EMS.")
    return job


@router.post(
    "/admin/shipping/ems-tracking-refresh",
    response_model=shipment_schemas.EmsTrackingRefreshEnqueueResponse,
)
def admin_enqueue_ems_tracking_refresh(
    body: shipment_schemas.EmsTrackingRefreshRequest,
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("ems_shipping")),
):
    """Tra lại EMS cho dòng đã chọn, kết quả tìm kiếm, hoặc bộ lọc trạng thái (chạy nền)."""
    ids = [int(x) for x in (body.ids or []) if int(x) > 0]
    search_q = (body.q or "").strip()
    filter_status = (body.sync_status or "").strip()

    if not ids:
        if search_q:
            ids = ems_import_svc.collect_record_ids_for_refresh(
                db,
                search=search_q,
                sync_status=filter_status if filter_status and filter_status != "all" else None,
                non_terminal_only=bool(body.non_terminal_only),
            )
        elif filter_status and filter_status != "all":
            ids = ems_import_svc.collect_record_ids_for_refresh(
                db,
                sync_status=filter_status,
                non_terminal_only=bool(body.non_terminal_only),
            )
        else:
            raise HTTPException(
                status_code=400,
                detail="Chọn dòng, nhập mã tra cứu, hoặc chọn bộ lọc trạng thái.",
            )

    if not ids:
        if search_q and body.non_terminal_only:
            return {
                "ok": True,
                "job_id": None,
                "queued": 0,
                "message": "Đơn đã hoàn tất — không cần tra EMS lại.",
            }
        raise HTTPException(status_code=404, detail="Không tìm thấy dòng vận chuyển nào để tra EMS.")

    job_id = ems_refresh_svc.enqueue_tracking_refresh(
        ids,
        admin_id=current_admin.id,
        source="manual_search" if search_q else "manual",
    )
    label = f"«{search_q}»" if search_q else f"{len(ids)} dòng"
    return {
        "ok": True,
        "job_id": job_id,
        "queued": len(ids),
        "message": f"Đã xếp hàng tra EMS cho {label}.",
    }


@router.delete("/admin/shipping/ems-records", response_model=shipment_schemas.EmsShippingDeleteResponse)
def admin_delete_ems_shipping_records(
    body: shipment_schemas.EmsShippingDeleteRequest,
    request: Request,
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("ems_shipping", need="delete")),
):
    """Xóa vĩnh viễn các dòng khỏi bảng vận chuyển EMS."""
    if len(body.ids) > 1:
        verify_recent_admin_auth(request, current_admin)
    deleted = ems_import_svc.delete_ems_shipping_records(db, body.ids)
    return {"ok": True, "deleted": deleted}


@router.get(
    "/admin/shipping/cod-settlement-batches",
    response_model=shipment_schemas.EmsCodSettlementImportResponse,
)
def admin_list_cod_settlement_batches(
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("ems_shipping")),
):
    """Danh sách các lần import đối soát COD đã thanh toán."""
    return cod_settlement_svc.list_cod_settlement_batches(db)


@router.get("/admin/shipping/cod-settlement-import/sample")
def admin_download_cod_settlement_import_sample(
    current_admin: models.AdminUser = Depends(require_module_permission("ems_shipping")),
):
    """Tải file Excel mẫu đối soát COD EMS trả shop."""
    content, filename = ems_sample_tpl_svc.build_cod_settlement_sample_xlsx()
    return StreamingResponse(
        io.BytesIO(content),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post(
    "/admin/shipping/cod-settlement-import",
    response_model=shipment_schemas.EmsCodSettlementImportResponse,
)
async def admin_import_cod_settlement_excel(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("ems_shipping")),
):
    """Import file Doi soat cod — cột C mã vận chuyển EMS, cột D số tiền đã trả, E1 ngày trả tiền."""
    filename = (file.filename or "").lower()
    if not filename.endswith((".xls", ".xlsx", ".xlsm")):
        raise HTTPException(status_code=400, detail="Chỉ hỗ trợ file Excel .xls / .xlsx")

    raw = await file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="File trống.")
    if len(raw) > 10 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="File quá lớn (tối đa 10MB).")

    try:
        payload = cod_settlement_svc.import_cod_settlement_excel(
            db,
            raw,
            admin_id=current_admin.id,
            source_filename=file.filename,
        )
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=f"Không đọc được file đối soát COD: {exc}") from exc

    return payload


@router.post("/admin/shipping/cod-confirm-full")
def admin_confirm_cod_paid_in_full(
    record_id: int = Body(..., embed=True),
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("ems_shipping")),
):
    """Shop xác nhận EMS đã trả đủ thu hộ cho đơn đối soát lệch."""
    del current_admin
    try:
        row = cod_settlement_svc.confirm_cod_paid_in_full(db, record_id)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "row": row}


@router.post("/admin/shipping/cod-unpaid-reason")
def admin_save_cod_unpaid_reason(
    record_id: int = Body(...),
    reason: str = Body(""),
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("ems_shipping")),
):
    """Ghi lý do đơn giao thành công nhưng EMS chưa trả COD."""
    del current_admin
    try:
        row = cod_settlement_svc.save_cod_unpaid_reason(db, record_id, reason)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "row": row}


@router.post("/admin/shipping/cod-manual-confirm")
def admin_confirm_cod_paid_manually(
    record_id: int = Body(..., embed=True),
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("ems_shipping")),
):
    """Giao thành công quá 1 tháng, đã ghi lý do — xác nhận thủ công EMS đã trả COD."""
    try:
        row = cod_settlement_svc.confirm_cod_paid_manually(
            db,
            record_id,
            admin_id=current_admin.id,
        )
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "row": row}


@router.post("/admin/shipping/cod-edit")
def admin_edit_ems_record_cod(
    record_id: int = Body(...),
    cod_amount: int = Body(...),
    note: str = Body(""),
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("ems_shipping")),
):
    """Sửa số tiền COD sau khi đơn đã ấn gửi EMS, tự đồng bộ tag «Sửa COD» sang Quản lý đơn đặt và gửi."""
    try:
        row = shipping_ops_svc.edit_ems_record_cod(
            db,
            record_id,
            cod_amount=cod_amount,
            note=note,
            admin_id=current_admin.id,
        )
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    schedule_purchase_orders_sheet_sync("cod_edit")
    return {"ok": True, "row": row}


@router.get("/admin/shipping/operations-stats")
def admin_shipping_operations_stats(
    view: str | None = None,
    granularity: str = "month",
    limit: int | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    preset: str | None = None,
    year: int | None = None,
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("ems_shipping")),
):
    """Thống kê vận hành hoặc timeline (`view=timeline`)."""
    if (view or "").strip().lower() == "timeline":
        try:
            return shipping_ops_svc.get_shipping_timeline_stats(
                db,
                granularity=granularity,
                limit=limit,
                date_from=date_from,
                date_to=date_to,
                preset=preset,
                year=year,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    return shipping_ops_svc.get_shipping_operations_stats(db)


@router.get(
    "/admin/shipping/operations-stats/timeline",
    response_model=shipment_schemas.EmsShippingTimelineStatsResponse,
)
def admin_shipping_timeline_stats(
    granularity: str = "month",
    limit: int | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    preset: str | None = None,
    year: int | None = None,
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("ems_shipping")),
):
    """Thống kê vận đơn EMS theo năm / tháng / tuần / ngày (theo ngày import)."""
    try:
        return shipping_ops_svc.get_shipping_timeline_stats(
            db,
            granularity=granularity,
            limit=limit,
            date_from=date_from,
            date_to=date_to,
            preset=preset,
            year=year,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get(
    "/admin/shipping/operations-stats/received-timeline",
    response_model=shipment_schemas.EmsShippingReceivedTimelineStatsResponse,
)
def admin_shipping_received_timeline_stats(
    granularity: str = "month",
    limit: int | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    preset: str | None = None,
    year: int | None = None,
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("ems_shipping")),
):
    """Thống kê thực nhận: COD theo ngày EMS trả, hoàn theo ngày admin nhận."""
    try:
        return shipping_ops_svc.get_shipping_received_timeline_stats(
            db,
            granularity=granularity,
            limit=limit,
            date_from=date_from,
            date_to=date_to,
            preset=preset,
            year=year,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get(
    "/admin/shipping/operations-stats/records",
    response_model=shipment_schemas.EmsShippingOperationsRecordsResponse,
)
def admin_shipping_operations_records(
    bucket: str,
    skip: int = 0,
    limit: int = 25,
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("ems_shipping")),
):
    """Danh sách vận đơn EMS theo nhóm thống kê vận hành."""
    try:
        return shipping_ops_svc.list_operations_bucket_records(
            db,
            bucket,
            skip=skip,
            limit=limit,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get(
    "/admin/shipping/operations-stats/timeline/records",
    response_model=shipment_schemas.EmsShippingOperationsRecordsResponse,
)
def admin_shipping_timeline_records(
    bucket: str,
    granularity: str = "week",
    period_key: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    preset: str | None = None,
    year: int | None = None,
    skip: int = 0,
    limit: int = 25,
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("ems_shipping")),
):
    """Danh sách vận đơn EMS theo kỳ timeline và nhóm thống kê."""
    try:
        return shipping_ops_svc.list_timeline_bucket_records(
            db,
            bucket,
            granularity=granularity,
            period_key=period_key,
            date_from=date_from,
            date_to=date_to,
            preset=preset,
            year=year,
            skip=skip,
            limit=limit,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get(
    "/admin/shipping/operations-stats/received-timeline/records",
    response_model=shipment_schemas.EmsShippingOperationsRecordsResponse,
)
def admin_shipping_received_timeline_records(
    bucket: str,
    granularity: str = "month",
    period_key: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    preset: str | None = None,
    year: int | None = None,
    skip: int = 0,
    limit: int = 25,
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("ems_shipping")),
):
    """Danh sách theo kỳ thực nhận (COD đã nhận / hoàn admin nhận)."""
    try:
        return shipping_ops_svc.list_received_timeline_bucket_records(
            db,
            bucket,
            granularity=granularity,
            period_key=period_key,
            date_from=date_from,
            date_to=date_to,
            preset=preset,
            year=year,
            skip=skip,
            limit=limit,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/admin/{order_id}/approve-return-received", response_model=schemas.AdminOrderResponse)
def admin_approve_return_received(
    order_id: int,
    body: shipment_schemas.AdminApproveReturnReceivedIn,
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("ems_shipping")),
):
    """Shop xác nhận đã nhận hàng hoàn — hủy hoa hồng affiliate."""
    try:
        order = shipping_ops_svc.admin_approve_return_received(
            db,
            order_id,
            admin_id=current_admin.id,
            note=body.note,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    schedule_purchase_orders_sheet_sync("return_received")
    return order


@router.post(
    "/admin/shipping/shop-return-preview",
    response_model=shipment_schemas.ShopReturnConfirmResponse,
)
def admin_preview_shop_returns_bulk(
    body: shipment_schemas.ShopReturnConfirmRequest,
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("ems_shipping")),
):
    """Tra cứu trạng thái EMS/đơn — không xác nhận."""
    del current_admin
    text = (body.text or "").strip()
    codes = [str(c).strip() for c in (body.order_codes or []) if str(c).strip()]
    if not text and not codes:
        raise HTTPException(status_code=400, detail="Nhập ít nhất một mã.")
    try:
        if text:
            return shop_return_confirm_svc.preview_shop_returns_from_text(db, text)
        return shop_return_confirm_svc.preview_shop_returns_from_text(db, "\n".join(codes))
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post(
    "/admin/shipping/shop-return-confirm",
    response_model=shipment_schemas.ShopReturnConfirmResponse,
)
def admin_confirm_shop_returns_bulk(
    body: shipment_schemas.ShopReturnConfirmRequest,
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("ems_shipping")),
):
    """Xác nhận đơn hoàn đã trả shop — nhập mã EMS hoặc mã tham chiếu."""
    text = (body.text or "").strip()
    codes = [str(c).strip() for c in (body.order_codes or []) if str(c).strip()]
    if not text and not codes:
        raise HTTPException(status_code=400, detail="Nhập ít nhất một mã EMS hoặc mã tham chiếu.")
    try:
        if text:
            res = shop_return_confirm_svc.confirm_shop_returns_from_text(
                db,
                text,
                admin_id=current_admin.id,
                note=body.note,
            )
        else:
            res = shop_return_confirm_svc.confirm_shop_returns_from_text(
                db,
                "\n".join(codes),
                admin_id=current_admin.id,
                note=body.note,
            )
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    schedule_purchase_orders_sheet_sync("shop_return_confirm")
    return res


@router.get(
    "/admin/shipping/resolve-return-warehouse-sku",
    response_model=shipment_schemas.ResolveReturnWarehouseSkuResponse,
)
def admin_resolve_return_warehouse_sku(
    code: str = Query(..., min_length=1, description="Mã EMS hoặc mã tham chiếu"),
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("ems_shipping")),
):
    """Trích mã SKU cột H file EMS → điền ô nhập kho thanh lý."""
    data = shop_return_confirm_svc.resolve_warehouse_sku_for_return_intake(db, code)
    return shipment_schemas.ResolveReturnWarehouseSkuResponse(**data)


@router.get(
    "/admin/shipping/return-warehouse-lookup",
    response_model=shipment_schemas.ReturnWarehouseLookupResponse,
)
def admin_return_warehouse_lookup(
    sku: str = Query(..., min_length=1, description="Mã SKU gốc hoặc mã kho H0723/40/3"),
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("ems_shipping")),
):
    """Tra cứu màu/size của SKU để nhập hàng hoàn vào kho thanh lý."""
    from app.services import return_warehouse_intake as rw_intake_svc

    try:
        data = rw_intake_svc.lookup_return_intake_catalog(db, sku)
        return shipment_schemas.ReturnWarehouseLookupResponse(**data)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post(
    "/admin/shipping/return-warehouse-intake",
    response_model=shipment_schemas.ReturnWarehouseIntakeResponse,
)
def admin_return_warehouse_intake(
    body: shipment_schemas.ReturnWarehouseIntakeRequest,
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("ems_shipping")),
):
    """Nhập hàng hoàn vào kho thanh lý — tạo/cộng tồn dòng is_warehouse_clearance."""
    from app.services import return_warehouse_intake as rw_intake_svc

    try:
        result = rw_intake_svc.intake_return_to_warehouse(
            db,
            base_sku=body.sku,
            color=body.color,
            size=body.size or "",
            quantity=body.quantity,
            color_index=body.color_index,
            color_image=body.color_image,
            color_label=body.color_label,
            warehouse_product_id=body.warehouse_product_id,
            admin_id=current_admin.id,
            chinese_name=body.chinese_name,
            price=body.price,
        )
        pid = result["product_id"]
        msg = (
            f"Đã cộng {result['quantity_added']} vào tồn «{pid}» "
            f"(tồn {result['available_before']} → {result['available_after']})."
            if result["action"] == "updated"
            else f"Đã tạo dòng kho thanh lý «{pid}» với tồn {result['available_after']}."
        )
        return shipment_schemas.ReturnWarehouseIntakeResponse(
            ok=True,
            action=result["action"],
            product_id=pid,
            slug=result.get("slug"),
            available_before=result["available_before"],
            available_after=result["available_after"],
            quantity_added=result["quantity_added"],
            message=msg,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post(
    "/admin/shipping/return-warehouse-publish-parent",
    response_model=shipment_schemas.ReturnWarehousePublishParentResponse,
)
def admin_return_warehouse_publish_parent(
    body: shipment_schemas.ReturnWarehousePublishParentRequest,
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("ems_shipping")),
):
    """Đăng SP gốc từ mã nguồn A/T (legacy — luồng nhập kho mặc định tạo SP sale độc lập)."""
    from app.services import return_warehouse_intake as rw_intake_svc

    try:
        result = rw_intake_svc.publish_listing_parent_for_return_intake(
            db,
            base_sku=body.base_sku,
            chinese_name=body.chinese_name,
            price=body.price,
            size=body.size,
            color_image=body.color_image,
            color_name=body.color_name,
            admin_id=current_admin.id,
        )
        return shipment_schemas.ReturnWarehousePublishParentResponse(**result)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/admin/shipping/shop-return-confirm-import/sample")
def admin_download_shop_return_confirm_import_sample(
    current_admin: models.AdminUser = Depends(require_module_permission("ems_shipping")),
):
    """Tải file Excel mẫu xác nhận đơn hoàn đã trả shop."""
    content, filename = ems_sample_tpl_svc.build_shop_return_confirm_sample_xlsx()
    return StreamingResponse(
        io.BytesIO(content),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post(
    "/admin/shipping/shop-return-confirm-import",
    response_model=shipment_schemas.ShopReturnConfirmResponse,
)
async def admin_confirm_shop_returns_excel(
    file: UploadFile = File(...),
    note: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("ems_shipping")),
):
    """Import Excel xác nhận đơn hoàn — cột mã EMS hoặc mã tham chiếu."""
    filename = (file.filename or "").lower()
    if not filename.endswith((".xlsx", ".xlsm", ".xls")):
        raise HTTPException(status_code=400, detail="Chỉ hỗ trợ file Excel .xls / .xlsx")

    raw = await file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="File trống.")
    if len(raw) > 5 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="File quá lớn (tối đa 5MB).")

    try:
        res = shop_return_confirm_svc.confirm_shop_returns_from_excel(
            db,
            raw,
            admin_id=current_admin.id,
            note=(note or "").strip() or None,
            source_filename=file.filename,
        )
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=f"Không xử lý được file: {exc}") from exc
    schedule_purchase_orders_sheet_sync("shop_return_excel")
    return res


@router.get(
    "/admin/shipping/freight-settlement-batches",
    response_model=shipment_schemas.EmsFreightSettlementImportResponse,
)
def admin_list_freight_settlement_batches(
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("ems_shipping")),
):
    """Danh sách các lần import đối soát cước EMS."""
    return freight_settlement_svc.list_freight_settlement_batches(db)


@router.get("/admin/shipping/freight-settlement-import/sample")
def admin_download_freight_settlement_import_sample(
    current_admin: models.AdminUser = Depends(require_module_permission("ems_shipping")),
):
    """Tải file Excel mẫu đối soát cước EMS."""
    content, filename = ems_sample_tpl_svc.build_freight_settlement_sample_xlsx()
    return StreamingResponse(
        io.BytesIO(content),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post(
    "/admin/shipping/freight-settlement-import",
    response_model=shipment_schemas.EmsFreightSettlementImportResponse,
)
async def admin_import_freight_settlement_excel(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("ems_shipping")),
):
    """Import file cước shop — cột A mã đơn, cột B ngày gửi, cột L cước, cột W mã tham chiếu."""
    filename = (file.filename or "").lower()
    if not filename.endswith((".xls", ".xlsx", ".xlsm")):
        raise HTTPException(status_code=400, detail="Chỉ hỗ trợ file Excel .xls / .xlsx")

    raw = await file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="File trống.")
    if len(raw) > 10 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="File quá lớn (tối đa 10MB).")

    try:
        payload = freight_settlement_svc.import_freight_settlement_excel(
            db,
            raw,
            admin_id=current_admin.id,
            source_filename=file.filename,
        )
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=f"Không đọc được file đối soát cước: {exc}") from exc

    return payload


@router.put("/admin/{order_id}/edit", response_model=schemas.AdminOrderResponse)
def admin_edit_order(
    order_id: int,
    body: schemas.order.AdminOrderEditIn,
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("orders")),
):
    """Admin sửa đơn (người nhận, SĐT, địa chỉ, sản phẩm, tiền) — lưu bản đơn cũ vào lịch sử sửa."""
    from app.services import order_edit as order_edit_svc

    payload = body.model_dump(exclude_unset=True)
    if body.items is not None:
        payload["items"] = [it.model_dump(exclude_unset=True) for it in body.items]
    try:
        order_edit_svc.edit_order(
            db,
            order_id,
            payload,
            admin_id=current_admin.id,
            admin_name=(current_admin.full_name or current_admin.username or "").strip() or None,
        )
        db.commit()
    except order_edit_svc.OrderEditError as exc:
        db.rollback()
        status_code = 404 if "Không tìm thấy" in str(exc) else 400
        raise HTTPException(status_code=status_code, detail=str(exc)) from exc
    except Exception:
        db.rollback()
        raise
    order = crud.order.get_order(db, order_id=order_id)
    if order is None:
        raise HTTPException(status_code=404, detail="Order not found")
    db.refresh(order)
    from app.services.order_sla import enrich_admin_orders_external_source

    enrich_admin_orders_external_source(db, [order])
    if order.external_source_id and order.external_ref:
        from app.services import partner_fulfillment_export as partner_sync_svc

        partner_sync_svc.enqueue_partner_fulfillment_push([order.id])
    schedule_purchase_orders_sheet_sync("admin_edit_order")
    return order


@router.get("/admin/{order_id}/revisions", response_model=List[schemas.order.OrderRevisionOut])
def admin_list_order_revisions(
    order_id: int,
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("orders")),
):
    """Lịch sử sửa đơn (mới nhất trước) — mỗi bản ghi có bản chụp đơn trước/sau khi sửa."""
    from app.services import order_edit as order_edit_svc

    if crud.order.get_order(db, order_id=order_id) is None:
        raise HTTPException(status_code=404, detail="Order not found")
    return order_edit_svc.list_revisions(db, order_id)


@router.put("/admin/{order_id}", response_model=schemas.AdminOrderResponse)
@router.patch("/admin/{order_id}", response_model=schemas.AdminOrderResponse)
def admin_update_order(
    order_id: int,
    order_update: schemas.OrderUpdate,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("orders")),
):
    """
    Admin: Update order status
    """
    order_before = crud.order.get_order(db, order_id=order_id)
    if not order_before:
        raise HTTPException(status_code=404, detail="Order not found")
    old_status_val = getattr(order_before.status, "value", order_before.status)
    update_payload = order_update.model_dump(exclude_unset=True)

    try:
        order = crud.order.admin_update_order(
            db=db,
            order_id=order_id,
            order_update=order_update,
            admin_id=current_admin.id
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    new_status_val = getattr(order.status, "value", order.status)
    if update_payload.get("status") is not None and str(new_status_val) != str(old_status_val):
        deposit_confirmed_statuses = {
            OrderStatusEnum.DEPOSIT_PAID.value,
            OrderStatusEnum.CONFIRMED.value,
        }
        if (
            str(old_status_val) == OrderStatusEnum.WAITING_DEPOSIT.value
            and str(new_status_val) in deposit_confirmed_statuses
        ):
            schedule_deposit_confirmed_email(order_id)
            schedule_meta_purchase_capi_for_order(order_id)
        if str(new_status_val) == OrderStatusEnum.DELIVERED.value:
            background_tasks.add_task(
                shipper_notify_svc.notify_customer_delivered_with_review,
                order_id,
                source="admin",
            )
        recipient = order.customer_email or (order.user.email if order.user else None)
        if recipient:
            background_tasks.add_task(
                send_order_email,
                recipient,
                f"Cập nhật trạng thái đơn {order.order_code}",
                f"Đơn hàng của bạn đã được cập nhật trạng thái: {order.status}.",
            )
    if order.external_source_id and order.external_ref:
        from app.services import partner_fulfillment_export as partner_sync_svc

        partner_sync_svc.enqueue_partner_fulfillment_push([order.id])
    from app.services.order_sla import enrich_admin_orders_external_source

    enrich_admin_orders_external_source(db, [order])
    schedule_purchase_orders_sheet_sync("admin_update_order")
    return order

@router.post("/admin/{order_id}/confirm-deposit", response_model=schemas.AdminOrderDepositConfirmOut)
def admin_confirm_deposit(
    order_id: int,
    payment_data: schemas.PaymentConfirm,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("orders")),
):
    """
    Admin: Confirm deposit payment
    """
    order = crud.order.get_order(db, order_id=order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    received: Optional[Decimal] = None
    if payment_data.is_confirmed:
        if payment_data.received_amount is None:
            raise HTTPException(status_code=400, detail="Nhập số tiền đã nhận cọc")
        received = _coerce_received_deposit_amount(
            payment_data.received_amount,
            total=_dec(order.total_amount),
        )

    payment = crud.payment.confirm_payment(
        db=db,
        payment_id=payment_data.payment_id,
        admin_id=current_admin.id,
        is_confirmed=payment_data.is_confirmed,
        note=payment_data.confirmation_note
    )
    
    if not payment:
        raise HTTPException(status_code=404, detail="Payment not found")
    
    if payment_data.is_confirmed and received is not None:
        payment.amount = received
        _apply_admin_deposit_received(
            db,
            order,
            received,
            paid_at=payment.created_at if payment.payment_type == "deposit" else None,
        )
        _append_deposit_confirm_admin_note(order, received, payment_data.confirmation_note)
        commission = affiliate_svc.grant_deposit_commission_for_order(db, order)
        shipment_svc.ensure_shipment_timeline(db, order)
        from app.services.warehouse_stock import (
            WarehouseStockError,
            reload_order_with_items,
            reserve_warehouse_stock_for_order,
        )

        order_loaded = reload_order_with_items(db, order.id)
        if order_loaded:
            try:
                reserve_warehouse_stock_for_order(db, order_loaded)
            except WarehouseStockError as exc:
                db.rollback()
                raise HTTPException(status_code=400, detail=exc.message) from exc
    else:
        # Payment rejected
        order.status = OrderStatusEnum.WAITING_DEPOSIT
        commission = None
    
    db.commit()
    db.refresh(order)
    schedule_purchase_orders_sheet_sync("confirm_deposit")

    deposit_email_out = schemas.DepositConfirmedEmailOut(
        sent=False,
        to=None,
        detail="Chưa gửi email (cọc chưa được xác nhận)",
    )
    if payment_data.is_confirmed:
        raw_email = deliver_deposit_confirmed_email(order_id)
        deposit_email_out = schemas.DepositConfirmedEmailOut(**raw_email)
        schedule_meta_purchase_capi_for_order(order_id)
        if commission:
            background_tasks.add_task(affiliate_svc.notify_referrer_deposit_commission_task, order_id)

    return schemas.AdminOrderDepositConfirmOut(order=order, deposit_email=deposit_email_out)

@router.post("/admin/{order_id}/confirm-deposit-manual", response_model=schemas.AdminOrderDepositConfirmOut)
def admin_confirm_deposit_manual(
    order_id: int,
    background_tasks: BackgroundTasks,
    body: schemas.ManualDepositConfirm,
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("orders")),
):
    """
    Admin: Xác nhận cọc khi chưa có giao dịch trong hệ thống (khách đã chuyển khoản nhưng không gửi form).
    Body: { "received_amount": 1200000, "confirmation_note": "..." }
    """
    order = crud.order.get_order(db, order_id=order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    status_val = getattr(order.status, "value", order.status)
    if status_val != OrderStatusEnum.WAITING_DEPOSIT.value:
        raise HTTPException(status_code=400, detail="Chỉ xác nhận được đơn đang chờ đặt cọc")
    amount_due = resolve_order_deposit_due(
        order,
        partial_percent=get_partial_percent(db),
        min_amount=get_min_amount(db),
    )
    if not _admin_expected_deposit_rows(order) and _dec(order.deposit_amount) <= 0:
        raise HTTPException(status_code=400, detail="Đơn không yêu cầu cọc")
    if amount_due <= 0:
        raise HTTPException(
            status_code=400,
            detail="Không xác định được số tiền cọc — kiểm tra tổng đơn hoặc cập nhật loại / % đặt cọc",
        )

    stored_amt = _dec(order.deposit_amount)
    dt_val = getattr(order.deposit_type, "value", order.deposit_type)
    if stored_amt != amount_due:
        order.deposit_amount = amount_due
        if dt_val in (None, DepositTypeEnum.NONE.value, "", "none"):
            order.deposit_type = DepositTypeEnum.PERCENT_30
            stored_pct = int(getattr(order, "deposit_percentage", None) or 0)
            order.deposit_percentage = (
                stored_pct if 0 < stored_pct < 100 else get_partial_percent(db)
            )

    received = _coerce_received_deposit_amount(
        body.received_amount,
        total=_dec(order.total_amount),
    )
    _apply_admin_deposit_received(db, order, received)
    _append_deposit_confirm_admin_note(
        order,
        received,
        body.confirmation_note,
        manual=True,
    )
    commission = affiliate_svc.grant_deposit_commission_for_order(db, order)
    shipment_svc.ensure_shipment_timeline(db, order)
    from app.services.warehouse_stock import (
        WarehouseStockError,
        reload_order_with_items,
        reserve_warehouse_stock_for_order,
    )

    order_loaded = reload_order_with_items(db, order.id)
    if order_loaded:
        try:
            reserve_warehouse_stock_for_order(db, order_loaded)
        except WarehouseStockError as exc:
            db.rollback()
            raise HTTPException(status_code=400, detail=exc.message) from exc
    db.commit()
    db.refresh(order)
    schedule_purchase_orders_sheet_sync("confirm_deposit_manual")
    raw_email = deliver_deposit_confirmed_email(order_id)
    deposit_email_out = schemas.DepositConfirmedEmailOut(**raw_email)
    schedule_meta_purchase_capi_for_order(order_id)
    if commission:
        background_tasks.add_task(affiliate_svc.notify_referrer_deposit_commission_task, order_id)
    return schemas.AdminOrderDepositConfirmOut(order=order, deposit_email=deposit_email_out)


@router.post("/admin/{order_id}/refund-deposit", response_model=schemas.AdminOrderResponse)
def admin_refund_deposit(
    order_id: int,
    body: dict = Body(default={}),
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("orders")),
):
    """
    Admin: duyệt trả cọc cho đơn đã đặt cọc.
    Khi hoàn cọc, hoa hồng affiliate của đơn sẽ bị thu hồi.
    Body: { "refund_note": "..." } (tùy chọn)
    """
    order = crud.order.get_order(db, order_id=order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if _dec(order.deposit_paid) <= 0:
        raise HTTPException(status_code=400, detail="Đơn chưa ghi nhận tiền cọc")
    old_status_val = getattr(order.status, "value", order.status)

    note = (str(body.get("refund_note") or body.get("reason") or "").strip() or "Đã duyệt trả cọc")
    for payment in crud.payment.get_order_payments(db, order_id=order.id):
        payment_type = (payment.payment_type or "").lower()
        if "deposit" in payment_type:
            payment.payment_status = PaymentStatusEnum.REFUNDED
            payment.confirmation_note = note

    order.payment_status = PaymentStatusEnum.REFUNDED
    order.status = OrderStatusEnum.CANCELLED
    order.cancelled_reason = note
    order.cancelled_at = datetime.now()
    order.processed_by = current_admin.id
    order.updated_at = datetime.now()
    order.admin_notes = ((order.admin_notes or "") + f"\n[Hoàn cọc] {note}").strip()
    affiliate_svc.handle_order_payment_status_change(db, order, PaymentStatusEnum.REFUNDED)
    from app.services.warehouse_stock import sync_warehouse_stock_on_status_change

    sync_warehouse_stock_on_status_change(
        db, order, old_status_val, OrderStatusEnum.CANCELLED.value
    )

    db.commit()
    db.refresh(order)
    schedule_purchase_orders_sheet_sync("refund_deposit")
    return order


@router.get("/admin/{order_id}/payments", response_model=List[schemas.PaymentResponse])
def admin_get_order_payments(
    order_id: int,
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("orders")),
):
    """
    Admin: Get payments for order
    """
    order = crud.order.get_order(db, order_id=order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    
    return crud.payment.get_order_payments(db, order_id=order_id)


@router.get("/admin/{order_id}/shipment-timeline", response_model=shipment_schemas.OrderShipmentTimelineResponse)
def admin_get_order_shipment_timeline(
    order_id: int,
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("orders")),
):
    order = crud.order.get_order(db, order_id=order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    payload = shipment_svc.get_timeline_payload(db, order)
    db.commit()
    return payload


@router.post("/admin/{order_id}/shipment/clear-customs", response_model=schemas.AdminOrderResponse)
def admin_clear_customs_shipment(
    order_id: int,
    payload: shipment_schemas.AdminClearCustomsIn,
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("orders")),
):
    try:
        order = shipment_svc.admin_clear_customs_and_ship(
            db,
            order_id,
            current_admin.id,
        )
        db.commit()
        db.refresh(order)
        return order
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/admin/{order_id}/shipment/mark-out-for-confirm", response_model=schemas.AdminOrderResponse)
def admin_mark_out_for_customer_confirm(
    order_id: int,
    payload: shipment_schemas.AdminMarkOutForConfirmIn,
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("orders")),
):
    """Shop đóng hàng & gửi shipper — mở nút «Đã nhận hàng» cho khách."""
    try:
        order = shipment_svc.admin_mark_out_for_customer_confirm(
            db,
            order_id,
            current_admin.id,
            tracking_number=payload.tracking_number,
            shipping_provider=payload.shipping_provider,
        )
        db.commit()
        db.refresh(order)
        shipper_notify_svc.schedule_customer_shipper_confirmed_notify(order.id)
        return order
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/admin/{order_id}/shipment/start-vietnam-packing", response_model=schemas.AdminOrderResponse)
def admin_start_vietnam_packing(
    order_id: int,
    db: Session = Depends(get_db),
    current_admin: models.AdminUser = Depends(require_module_permission("orders")),
):
    try:
        order = shipment_svc.admin_start_vietnam_packing(
            db, order_id, current_admin.id
        )
        db.commit()
        db.refresh(order)
        return order
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _require_shipment_cron_secret(authorization: Optional[str]) -> None:
    expected = (settings.CRON_SECRET or "").strip()
    if not expected:
        raise HTTPException(status_code=503, detail="CRON_SECRET is not configured")
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not secret_equals(token, expected):
        raise HTTPException(status_code=401, detail="Unauthorized")


@router.get("/cron/advance-shipment-timelines")
def cron_advance_shipment_timelines(
    db: Session = Depends(get_db),
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
):
    _require_shipment_cron_secret(authorization)
    advanced = shipment_svc.advance_auto_milestones_batch(db)
    return {"ok": True, "advanced": advanced}


@router.get("/cron/process-deposit-sla")
def cron_process_deposit_sla(
    db: Session = Depends(get_db),
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
):
    _require_shipment_cron_secret(authorization)
    return deposit_sla_svc.process_deposit_sla(db)


@router.get("/cron/send-review-reminders")
def cron_send_review_reminders(
    db: Session = Depends(get_db),
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
):
    """
    Nhắc đánh giá: đơn đã giao 3–7 ngày, còn sản phẩm chưa review, mỗi đơn một lần.
    Gọi hàng ngày (hoặc gộp trong /promotions/cron/daily-all). Ví dụ:
      15 9 * * * curl -H "Authorization: Bearer $CRON_SECRET" .../orders/cron/send-review-reminders
    """
    _require_shipment_cron_secret(authorization)
    return review_reminder_svc.run_review_reminder_batch(db)


@router.get("/cron/refresh-ems-tracking", response_model=shipment_schemas.EmsTrackingRefreshEnqueueResponse)
def cron_refresh_ems_tracking(
    db: Session = Depends(get_db),
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
):
    """
    Cron tra EMS — đơn đang vận chuyển (chưa delivered/COD xong).
    Khuyến nghị 2 lần/ngày (sáng + chiều), ví dụ crontab:
      0 6,15 * * * curl -H "Authorization: Bearer $CRON_SECRET" ...
    """
    _require_shipment_cron_secret(authorization)
    return ems_refresh_svc.run_daily_ems_tracking_refresh(db)