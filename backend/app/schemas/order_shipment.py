from datetime import datetime
from typing import List, Optional

from pydantic import BaseModel, Field


class ShipmentEventResponse(BaseModel):
    step_key: str
    title: str
    status: str
    scheduled_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    note: Optional[str] = None


class EmsTrackingEventResponse(BaseModel):
    status_code: Optional[int] = None
    description: str
    address: Optional[str] = None
    traced_at: Optional[datetime] = None


class EmsTrackingResponse(BaseModel):
    available: bool = False
    tracking_code: Optional[str] = None
    current_status: Optional[int] = None
    current_status_description: Optional[str] = None
    events: List[EmsTrackingEventResponse] = []
    error: Optional[str] = None


class OrderShipmentTimelineResponse(BaseModel):
    order_id: int
    order_code: str
    order_status: str
    fulfillment_source: str = "vietnam"
    timeline_variant: str = "vn_domestic"
    tracking_number: Optional[str] = None
    shipping_provider: Optional[str] = None
    footer_note: str
    current_step_key: Optional[str] = None
    waiting_admin_at_customs: bool = False
    waiting_admin_domestic_delivery: bool = False
    can_confirm_received: bool = False
    events: List[ShipmentEventResponse]
    ems_tracking: Optional[EmsTrackingResponse] = None


class AdminClearCustomsIn(BaseModel):
    pass


class AdminApproveReturnReceivedIn(BaseModel):
    note: Optional[str] = Field(default=None, max_length=500)


class AdminMarkOutForConfirmIn(BaseModel):
    tracking_number: Optional[str] = Field(default=None, max_length=100)
    shipping_provider: Optional[str] = Field(default=None, max_length=100)


class EmsShippingOperationsStatsResponse(BaseModel):
    total_ems_records: int = 0
    total_with_cod: int = 0
    in_transit_count: int = 0
    delivered_count: int = 0
    returned_count: int = 0
    return_shop_received_count: int = 0
    pending_status_count: int = 0
    cod_in_transit_unpaid_count: int = 0
    cod_delivered_unpaid_count: int = 0
    cod_paid_count: int = 0
    cod_manual_confirmed_count: int = 0
    cod_manual_confirmed_total: int = 0
    cod_returned_unpaid_count: int = 0
    cod_pending_unpaid_count: int = 0
    cod_in_transit_unpaid_total: int = 0
    cod_delivered_unpaid_total: int = 0
    cod_paid_total: int = 0
    cod_returned_unpaid_total: int = 0
    cod_pending_unpaid_total: int = 0
    total_cod_sum: int = 0
    total_cod_amount: int = 0
    in_transit_cod_total: int = 0
    delivered_cod_total: int = 0
    returned_cod_total: int = 0
    return_shop_received_cod_total: int = 0
    pending_cod_total: int = 0
    shop_linked_count: int = 0
    shop_return_received_count: int = 0
    freight_unsettled_count: int = 0
    shop_shipping_orders: int = 0
    shop_delivered_orders: int = 0
    shop_returned_orders: int = 0
    # Legacy
    shipping_orders: int = 0
    delivered_success_orders: int = 0
    returned_orders: int = 0
    cod_success_unpaid_count: int = 0
    cod_success_unpaid_total: int = 0
    cod_success_paid_count: int = 0
    cod_success_paid_total: int = 0
    shipping_cod_unpaid_count: int = 0


class EmsShippingTimelineItemResponse(BaseModel):
    period_key: str
    period_label: str
    period_start: str
    period_end: str
    total: int = 0
    in_transit_count: int = 0
    delivered_count: int = 0
    returned_count: int = 0
    return_shop_received_count: int = 0
    pending_status_count: int = 0
    total_cod_sum: int = 0
    in_transit_cod_total: int = 0
    delivered_cod_total: int = 0
    returned_cod_total: int = 0
    return_shop_received_cod_total: int = 0
    pending_cod_total: int = 0
    total_with_cod: int = 0
    cod_in_transit_unpaid_count: int = 0
    cod_in_transit_unpaid_total: int = 0
    cod_delivered_unpaid_count: int = 0
    cod_delivered_unpaid_total: int = 0
    cod_returned_unpaid_count: int = 0
    cod_returned_unpaid_total: int = 0
    cod_paid_count: int = 0
    total_cod_amount: int = 0
    cod_paid_total: int = 0


class EmsShippingTimelineTotalsResponse(BaseModel):
    total: int = 0
    in_transit_count: int = 0
    delivered_count: int = 0
    returned_count: int = 0
    return_shop_received_count: int = 0
    pending_status_count: int = 0
    total_cod_sum: int = 0
    in_transit_cod_total: int = 0
    delivered_cod_total: int = 0
    returned_cod_total: int = 0
    return_shop_received_cod_total: int = 0
    pending_cod_total: int = 0
    total_with_cod: int = 0
    cod_in_transit_unpaid_count: int = 0
    cod_in_transit_unpaid_total: int = 0
    cod_delivered_unpaid_count: int = 0
    cod_delivered_unpaid_total: int = 0
    cod_returned_unpaid_count: int = 0
    cod_returned_unpaid_total: int = 0
    cod_paid_count: int = 0
    total_cod_amount: int = 0
    cod_paid_total: int = 0


class EmsShippingTimelineStatsResponse(BaseModel):
    granularity: str
    timezone: str = "Asia/Ho_Chi_Minh"
    date_field: str = "created_at"
    limit: int = 36
    filter_from: Optional[str] = None
    filter_to: Optional[str] = None
    filter_label: Optional[str] = None
    preset: Optional[str] = None
    year: Optional[int] = None
    available_years: List[int] = Field(default_factory=list)
    items: List[EmsShippingTimelineItemResponse] = []
    totals: EmsShippingTimelineTotalsResponse = Field(default_factory=EmsShippingTimelineTotalsResponse)


class EmsShippingReceivedTimelineItemResponse(BaseModel):
    period_key: str
    period_label: str
    period_start: str
    period_end: str
    cod_received_count: int = 0
    cod_received_total: int = 0
    return_received_count: int = 0
    return_received_cod_total: int = 0


class EmsShippingReceivedTimelineTotalsResponse(BaseModel):
    cod_received_count: int = 0
    cod_received_total: int = 0
    return_received_count: int = 0
    return_received_cod_total: int = 0


class EmsShippingReceivedTimelineStatsResponse(BaseModel):
    granularity: str
    timezone: str = "Asia/Ho_Chi_Minh"
    date_field: str = "received"
    limit: int = 36
    filter_from: Optional[str] = None
    filter_to: Optional[str] = None
    filter_label: Optional[str] = None
    preset: Optional[str] = None
    year: Optional[int] = None
    available_years: List[int] = Field(default_factory=list)
    items: List[EmsShippingReceivedTimelineItemResponse] = []
    totals: EmsShippingReceivedTimelineTotalsResponse = Field(
        default_factory=EmsShippingReceivedTimelineTotalsResponse
    )


class EmsShippingDeleteRequest(BaseModel):
    ids: List[int] = Field(..., min_length=1)


class EmsTrackingRefreshRequest(BaseModel):
    """Tra lại EMS theo id dòng, theo từ khóa tìm kiếm, hoặc theo bộ lọc trạng thái."""

    ids: Optional[List[int]] = None
    q: Optional[str] = None
    sync_status: Optional[str] = None
    non_terminal_only: bool = False


class EmsShippingDeleteResponse(BaseModel):
    ok: bool = True
    deleted: int


class EmsShippingImportRowResponse(BaseModel):
    id: Optional[int] = None
    row_number: int
    reference_code: str
    recipient_label: str
    order_code: Optional[str] = None
    order_id: Optional[int] = None
    order_status: Optional[str] = None
    current_step_key: Optional[str] = None
    tracking_number_saved: Optional[str] = None
    ems_tracking_code: Optional[str] = None
    ems_reference_code: Optional[str] = None
    ems_status: Optional[str] = None
    ems_phase: Optional[str] = None
    sync_status: str
    sync_message: str
    ems_error: Optional[str] = None
    cod_amount: Optional[int] = None
    cod_original_amount: Optional[int] = None
    cod_edited_at: Optional[str] = None
    cod_edit_note: Optional[str] = None
    cod_paid_amount: Optional[int] = None
    cod_paid_date: Optional[str] = None
    cod_settlement_status: Optional[str] = None
    cod_settlement_message: Optional[str] = None
    cod_unpaid_reason: Optional[str] = None
    ems_delivered_at: Optional[str] = None
    cod_manual_confirmed_at: Optional[str] = None
    cod_unpaid_note_enabled: bool = False
    cod_manual_confirm_eligible: bool = False
    cod_manual_confirm_hint: Optional[str] = None
    freight_amount: Optional[int] = None
    freight_settled_at: Optional[str] = None
    freight_settlement_status: Optional[str] = None
    freight_settlement_message: Optional[str] = None
    freight_high_fee_warning: Optional[str] = None
    return_to_shop_label: Optional[str] = None


class EmsShippingBreakdownItem(BaseModel):
    key: str
    count: int
    cod_total: int = 0


class EmsShippingImportSummaryResponse(BaseModel):
    total_rows: int
    matched: int
    in_progress: int
    mismatch: int
    unlinked: int = 0
    order_not_found: int
    ems_not_found: int
    parse_error: int
    total_cod_amount: int = 0
    breakdown: List[EmsShippingBreakdownItem] = []


class EmsShippingImportStatsResponse(BaseModel):
    """Thống kê lần import vừa chạy (upsert theo mã tham chiếu)."""
    file_rows_processed: int = 0
    created: int = 0
    updated: int = 0
    skipped_no_reference: int = 0
    orders_synced: int = 0


class EmsShippingImportReportRowResponse(EmsShippingImportRowResponse):
    """Dòng trong báo cáo lần import vừa chạy."""
    import_action: Optional[str] = None  # created | updated


class EmsShippingImportReportResponse(BaseModel):
    """Báo cáo chi tiết lần import file gửi EMS vừa xong."""
    order_count: int = 0
    total_cod_amount: int = 0
    created: int = 0
    updated: int = 0
    skipped_no_reference: int = 0
    orders_synced: int = 0
    rows: List[EmsShippingImportReportRowResponse] = []


class EmsShippingListPaginationResponse(BaseModel):
    skip: int = 0
    limit: int = 50
    total: int = 0
    filtered_total: int = 0
    search: Optional[str] = None


class EmsShippingImportBatchResponse(BaseModel):
    """Một lần import file gửi EMS — lưu DB để mở lại báo cáo."""

    id: int
    source_filename: Optional[str] = None
    created_at: Optional[str] = None
    file_rows_processed: int = 0
    order_count: int = 0
    created_count: int = 0
    updated_count: int = 0
    skipped_no_reference_count: int = 0
    orders_synced_count: int = 0
    total_cod_amount: int = 0
    import_report: EmsShippingImportReportResponse


class EmsShippingImportBatchesListResponse(BaseModel):
    ok: bool = True
    batches: List[EmsShippingImportBatchResponse] = []
    import_batch: Optional[EmsShippingImportBatchResponse] = None


class EmsShippingImportResponse(BaseModel):
    ok: bool = True
    warnings: List[str] = []
    summary: EmsShippingImportSummaryResponse
    import_stats: Optional[EmsShippingImportStatsResponse] = None
    import_report: Optional[EmsShippingImportReportResponse] = None
    import_batch: Optional[EmsShippingImportBatchResponse] = None
    batches: List[EmsShippingImportBatchResponse] = []
    tracking_refresh_job_id: Optional[str] = None
    pagination: Optional[EmsShippingListPaginationResponse] = None
    rows: List[EmsShippingImportRowResponse] = []


class EmsShippingOperationsRecordsResponse(BaseModel):
    ok: bool = True
    bucket: str
    bucket_label: str
    period_key: Optional[str] = None
    granularity: Optional[str] = None
    pagination: EmsShippingListPaginationResponse
    rows: List[EmsShippingImportRowResponse] = []


class EmsTrackingRefreshJobResponse(BaseModel):
    job_id: str
    status: str
    source: Optional[str] = None
    total: int = 0
    processed: int = 0
    ok: int = 0
    errors: int = 0
    message: str = ""
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    seconds_since_update: Optional[int] = None
    is_stale: bool = False
    resume_ok: Optional[bool] = None
    resume_message: Optional[str] = None


class EmsTrackingRefreshActiveResponse(BaseModel):
    """GET .../ems-tracking-refresh/active — không dùng 404 khi không có job."""

    active: bool = False
    job: Optional[EmsTrackingRefreshJobResponse] = None


class EmsTrackingRefreshEnqueueResponse(BaseModel):
    ok: bool = True
    job_id: Optional[str] = None
    queued: int = 0
    message: str = ""


class EmsCodSettlementRowResponse(BaseModel):
    id: Optional[int] = None
    batch_id: Optional[int] = None
    row_number: int
    ems_reference_code: Optional[str] = None
    ems_tracking_code: Optional[str] = None
    paid_amount: Optional[int] = None
    ems_shipping_record_id: Optional[int] = None
    db_cod_amount: Optional[int] = None
    amount_difference: Optional[int] = None
    reconcile_status: str
    reconcile_message: str = ""


class EmsCodSettlementBreakdownItem(BaseModel):
    key: str
    count: int
    paid_total: int = 0
    db_cod_total: int = 0


class EmsCodSettlementSummaryResponse(BaseModel):
    total_rows: int
    matched: int
    amount_mismatch: int
    record_not_found: int
    parse_error: int
    total_paid_amount: int = 0
    total_db_cod_amount: int = 0
    total_amount_difference: int = 0
    breakdown: List[EmsCodSettlementBreakdownItem] = []


class EmsCodSettlementBatchResponse(BaseModel):
    id: int
    payment_date: Optional[str] = None
    source_filename: Optional[str] = None
    total_rows: int
    matched_count: int
    amount_mismatch_count: int
    record_not_found_count: int
    parse_error_count: int
    total_paid_amount: int = 0
    total_db_cod_amount: int = 0
    total_amount_difference: int = 0
    created_at: Optional[str] = None
    rows: List[EmsCodSettlementRowResponse] = []


class EmsCodSettlementImportResponse(BaseModel):
    ok: bool = True
    warnings: List[str] = []
    summary: EmsCodSettlementSummaryResponse
    import_batch: Optional[EmsCodSettlementBatchResponse] = None
    batches: List[EmsCodSettlementBatchResponse] = []


class EmsFreightSettlementRowResponse(BaseModel):
    id: Optional[int] = None
    batch_id: Optional[int] = None
    row_number: int
    ems_tracking_code: Optional[str] = None
    freight_amount: Optional[int] = None
    ems_shipping_record_id: Optional[int] = None
    high_fee_warning: Optional[str] = None
    reconcile_status: str
    reconcile_message: str = ""


class EmsFreightSettlementBreakdownItem(BaseModel):
    key: str
    count: int
    freight_total: int = 0


class EmsFreightSettlementSummaryResponse(BaseModel):
    total_rows: int
    settled: int
    already_settled: int
    record_not_found: int
    parse_error: int
    high_fee_warning_count: int = 0
    total_freight_amount: int = 0
    breakdown: List[EmsFreightSettlementBreakdownItem] = []


class EmsFreightSettlementBatchResponse(BaseModel):
    id: int
    settlement_date: Optional[str] = None
    source_filename: Optional[str] = None
    total_rows: int
    settled_count: int
    record_not_found_count: int
    already_settled_count: int
    parse_error_count: int
    high_fee_warning_count: int = 0
    total_freight_amount: int = 0
    created_at: Optional[str] = None
    rows: List[EmsFreightSettlementRowResponse] = []


class EmsFreightSettlementImportResponse(BaseModel):
    ok: bool = True
    warnings: List[str] = []
    summary: EmsFreightSettlementSummaryResponse
    import_batch: Optional[EmsFreightSettlementBatchResponse] = None
    batches: List[EmsFreightSettlementBatchResponse] = []


class ShopReturnConfirmRowResponse(BaseModel):
    row_number: int = 0
    raw: str = ""
    order_code: Optional[str] = None
    order_id: Optional[int] = None
    status: str
    message: str = ""
    ems_status: Optional[str] = None
    ems_phase: Optional[str] = None
    ems_tracking_code: Optional[str] = None
    order_status: Optional[str] = None
    can_confirm: bool = False
    can_show_warehouse: bool = False
    warehouse_sku: Optional[str] = None
    ems_record_id: Optional[int] = None


class ShopReturnConfirmRequest(BaseModel):
    """Nhập mã EMS hoặc mã tham chiếu. Mã đơn shop chỉ hiện để xem, không dùng để đối chiếu."""

    order_codes: Optional[List[str]] = None
    text: Optional[str] = Field(
        default=None,
        description="Hoặc dán nhiều mã — xuống dòng / dấu phẩy.",
    )
    note: Optional[str] = Field(default=None, max_length=500)


class ShopReturnConfirmResponse(BaseModel):
    ok: bool = True
    preview: bool = False
    source: str = "manual"
    total_rows: int = 0
    confirmed_count: int = 0
    confirmable_count: int = 0
    warehouse_eligible_count: int = 0
    error_count: int = 0
    not_found_count: int = 0
    invalid_code_count: int = 0
    already_returned_count: int = 0
    invalid_status_count: int = 0
    duplicate_count: int = 0
    ems_not_return_count: int = 0
    ems_not_linked_count: int = 0
    rows: List[ShopReturnConfirmRowResponse] = []
    warnings: List[str] = []


class ReturnWarehouseColorOption(BaseModel):
    key: str
    name: str
    image: Optional[str] = None
    color_index: Optional[int] = None


class ReturnWarehouseVariantRow(BaseModel):
    product_id: str
    color: Optional[str] = None
    size: Optional[str] = None
    available: int = 0
    is_active: bool = True
    price: float = 0


class ReturnWarehouseParentSummary(BaseModel):
    id: int
    product_id: str
    name: str
    price: float = 0
    slug: Optional[str] = None
    chinese_name: Optional[str] = None
    category: Optional[str] = None
    subcategory: Optional[str] = None
    sub_subcategory: Optional[str] = None
    link_default: Optional[str] = None
    main_image: Optional[str] = None
    listing_prefix_matched: bool = False


class ReturnWarehouseListingSource(BaseModel):
    platform: str
    listing_prefix: str
    offer_id: str
    link_default: str
    origin: str


class ResolveReturnWarehouseSkuResponse(BaseModel):
    """Mã SKU kho (cột H EMS) trích từ mã EMS hoặc mã tham chiếu."""

    ok: bool = True
    sku: Optional[str] = None
    order_code: Optional[str] = None
    source: Optional[str] = None
    message: Optional[str] = None


class ReturnWarehouseLookupResponse(BaseModel):
    ok: bool = True
    base_sku: str
    input: str = ""
    has_parent: bool = False
    needs_parent_publish: bool = Field(
        False,
        description="Chưa có dòng kho A/T — cần tên Trung + giá để tạo SP sale kho độc lập (không đăng SP gốc)",
    )
    listing_source: Optional[ReturnWarehouseListingSource] = None
    parent: Optional[ReturnWarehouseParentSummary] = None
    colors: List[ReturnWarehouseColorOption] = []
    sizes: List[str] = []
    variants: List[ReturnWarehouseVariantRow] = []
    warehouse_row_count: int = 0
    default_unit: Optional[str] = Field(
        None,
        description="Hậu tố mã kho dạng base/size/unit (vd. khH0723/40/3 → unit 3)",
    )
    warehouse_product_id: Optional[str] = Field(
        None,
        description="Mã kho đầy đủ nhân viên gõ (vd. H9441/1/xl) — nhập kho lưu đúng chuỗi này",
    )
    parsed_size: Optional[str] = None
    parsed_color_key: Optional[str] = None
    parsed_color_image_index: Optional[int] = Field(
        None,
        description="Ô ảnh màu trên 1688 (vd. A757876600366/4 → 4; A757876600366/45/4 → 4)",
    )


class ReturnWarehouseIntakeRequest(BaseModel):
    sku: str = Field(..., description="Mã SKU gốc hoặc mã kho dạng H0723/40/3")
    warehouse_product_id: Optional[str] = Field(
        None,
        description="Mã kho đầy đủ (cột A import) — ưu tiên hơn ghép từ màu/size UI",
    )
    color: Optional[str] = Field(None, description="Màu đã chọn (key hoặc tên)")
    color_label: Optional[str] = Field(
        None,
        max_length=100,
        description="Tên màu hiển thị (có thể sửa — dùng khi đăng SP / nhập kho)",
    )
    color_index: Optional[int] = Field(None, ge=0, description="Chỉ số ô màu trên SP gốc (0-based)")
    color_image: Optional[str] = Field(None, description="URL ảnh màu đã chọn (từ tra cứu)")
    size: str = Field("", description="Size UI (chỉ bắt buộc khi không gửi warehouse_product_id)")
    quantity: int = Field(1, ge=1, le=500)
    note: Optional[str] = Field(None, max_length=500)
    chinese_name: Optional[str] = Field(
        None,
        max_length=500,
        description="Tên tiếng Trung — bắt buộc khi tạo SP sale kho độc lập từ mã A/T",
    )
    price: Optional[float] = Field(
        None, gt=0, description="Giá list VNĐ — khi tạo SP sale kho độc lập từ mã A/T"
    )


class ReturnWarehouseIntakeResponse(BaseModel):
    ok: bool = True
    action: str
    product_id: str
    slug: Optional[str] = Field(None, description="Slug PDP — mở trang sản phẩm kho")
    available_before: int = 0
    available_after: int = 0
    quantity_added: int = 0
    message: str = ""


class ReturnWarehousePublishParentRequest(BaseModel):
    base_sku: str = Field(..., description="Mã gốc A<id> hoặc T<id>, vd. A932203996836")
    chinese_name: str = Field(..., min_length=1, max_length=500, description="Tên tiếng Trung")
    price: float = Field(..., gt=0, description="Giá list (VNĐ)")
    size: str = Field(..., min_length=1, max_length=40, description="Size variant")
    color_image: Optional[str] = Field(None, max_length=2000, description="URL ảnh màu")
    color_name: str = Field("Như ảnh", max_length=100, description="Tên màu hiển thị")


class ReturnWarehousePublishParentResponse(BaseModel):
    ok: bool = True
    product_id: str
    name: str
    slug: Optional[str] = None
    category: Optional[str] = None
    subcategory: Optional[str] = None
    sub_subcategory: Optional[str] = None
    link_default: Optional[str] = None
    warnings: List[str] = []
    message: str = ""
