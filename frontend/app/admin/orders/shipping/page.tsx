'use client';

import Link from 'next/link';
import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent, type ReactNode } from 'react';
import { resolveDisplayImageUrl } from '@/lib/cdn-url';
import {
  adminCodSettlementAPI,
  adminFreightSettlementAPI,
  adminOrderAPI,
  adminShippingAPI,
  type AdminOrder,
  type EmsCodSettlementImportResult,
  type EmsCodSettlementRow,
  type EmsFreightSettlementImportResult,
  type EmsFreightSettlementRow,
  type EmsShippingImportBatch,
  type EmsShippingImportReport,
  type EmsShippingImportReportRow,
  type EmsShippingImportResult,
  type EmsShippingImportBatchesResult,
  type EmsShippingImportRow,
  type EmsShippingOperationsStats,
  type EmsShippingTimelineGranularity,
  type EmsShippingTimelineItem,
  type EmsShippingTimelineParams,
  type EmsShippingTimelinePreset,
  type EmsShippingTimelineRecordsParams,
  type EmsShippingTimelineStats,
  type EmsShippingReceivedTimelineItem,
  type EmsShippingReceivedTimelineStats,
  type EmsTrackingRefreshJob,
  type OpsBucketKey,
  type ReceivedOpsBucketKey,
  type ShopReturnConfirmResult,
  type ShopReturnConfirmRow,
  type ReturnWarehouseLookupResult,
  type ReturnWarehouseIntakeResult,
} from '@/lib/admin-api';
import { productPathSlugFromApi } from '@/lib/product-path-slug';
import {
  normalizeWarehouseSkuFromEmsLabel,
  parseListingSourceSkuSegments,
} from '@/lib/warehouse-sku';

/** Mã cuối trong ô xác nhận hoàn (dòng / dấu phẩy / khoảng trắng). */
function lastShopReturnToken(text: string): string {
  const trimmed = text.trim();
  if (!trimmed) return '';
  const tokens: string[] = [];
  for (const line of trimmed.split(/\r?\n/)) {
    for (const part of line.split(/[\s,;|\t]+/)) {
      const t = part.trim();
      if (t) tokens.push(t);
    }
  }
  return tokens[tokens.length - 1] ?? '';
}

const EMS_LIST_PAGE_SIZES = [25, 50, 100] as const;
const EMS_LIST_DEFAULT_PAGE_SIZE = 50;
const EMS_SEARCH_PREVIEW_LIMIT = 5;
const OPS_LIST_PAGE_SIZE = 25;
const EMS_TRACKING_JOB_STORAGE_KEY = 'admin_ems_tracking_job_id';
const TIMELINE_GRANULARITY_LABELS: Record<EmsShippingTimelineGranularity, string> = {
  year: 'Năm',
  month: 'Tháng',
  week: 'Tuần',
  day: 'Ngày',
};

const TIMELINE_BUCKET_LABELS: Record<OpsBucketKey, string> = {
  total: 'Tổng vận đơn',
  in_transit: 'Đang giao',
  delivered: 'Giao OK',
  returned: 'Đơn hoàn chưa trả shop',
  pending: 'Chưa rõ EMS',
  has_cod: 'Có COD',
  cod_in_transit_unpaid: 'COD đang giao · chưa trả',
  cod_delivered_unpaid: 'Giao OK · EMS chưa trả COD',
  cod_paid: 'COD EMS trả shop',
  cod_manual_confirmed: 'Đơn duyệt thủ công đã trả COD',
  cod_edited: 'Đơn sửa COD',
  cod_received_in_period: 'COD nhận trong kỳ',
  cod_returned_unpaid: 'COD hoàn · chưa trả',
  cod_pending_unpaid: 'COD chưa rõ trạng thái',
  freight_unsettled: 'Chưa đối soát cước',
  shop_linked: 'Ghép đơn shop',
  shop_return_received: 'Đơn hoàn đã trả shop',
  shop_shipping: 'Đơn shop đang giao',
};

const RECEIVED_BUCKET_LABELS: Record<ReceivedOpsBucketKey, string> = {
  cod_received_in_period: 'COD nhận trong kỳ',
  shop_return_received: 'Hoàn admin nhận trong kỳ',
};

type TimelineFilterState = {
  dateFrom: string;
  dateTo: string;
  year: string;
  preset: EmsShippingTimelinePreset | null;
};

const EMPTY_TIMELINE_FILTER: TimelineFilterState = {
  dateFrom: '',
  dateTo: '',
  year: '',
  preset: null,
};

function buildTimelineApiParams(
  granularity: EmsShippingTimelineGranularity,
  filter: TimelineFilterState,
): EmsShippingTimelineParams {
  const params: EmsShippingTimelineParams = { granularity };
  if (filter.preset) {
    params.preset = filter.preset;
    return params;
  }
  if (granularity === 'year' && filter.year) {
    params.year = Number(filter.year);
    return params;
  }
  if (filter.dateFrom) params.date_from = filter.dateFrom;
  if (filter.dateTo) params.date_to = filter.dateTo;
  return params;
}

type TimelineBucketContext =
  | {
      mode: 'period';
      axis: 'import' | 'received';
      periodKey: string;
      periodLabel: string;
    }
  | {
      mode: 'range';
      axis: 'import' | 'received';
      periodLabel: string;
      recordsParams: Omit<EmsShippingTimelineRecordsParams, 'bucket' | 'skip' | 'limit'>;
    };

function buildTimelineRangeRecordsQuery(
  granularity: EmsShippingTimelineGranularity,
  filter: TimelineFilterState,
  items: Array<{ period_start: string; period_end: string }> | undefined,
): Omit<EmsShippingTimelineRecordsParams, 'bucket' | 'skip' | 'limit'> {
  const filterParams = buildTimelineApiParams(granularity, filter);
  if (filterParams.preset || filterParams.year || filterParams.date_from || filterParams.date_to) {
    return {
      granularity,
      preset: filterParams.preset,
      year: filterParams.year,
      date_from: filterParams.date_from,
      date_to: filterParams.date_to,
    };
  }
  if (items?.length) {
    const starts = items.map((item) => item.period_start).sort();
    const ends = items.map((item) => item.period_end).sort();
    return {
      granularity,
      date_from: starts[0],
      date_to: ends[ends.length - 1],
    };
  }
  return { granularity };
}

function buildTimelineRecordsQuery(
  granularity: EmsShippingTimelineGranularity,
  filter: TimelineFilterState,
  context: TimelineBucketContext,
  items: Array<{ period_start: string; period_end: string }> | undefined,
): Omit<EmsShippingTimelineRecordsParams, 'bucket' | 'skip' | 'limit'> {
  if (context.mode === 'period') {
    return { granularity, period_key: context.periodKey };
  }
  return { granularity, ...context.recordsParams };
}

function TimelineCountButton({
  count,
  onClick,
  className,
}: {
  count: number;
  onClick?: () => void;
  className?: string;
}) {
  if (count <= 0) {
    return <span className={`tabular-nums text-gray-400 ${className ?? ''}`}>0</span>;
  }
  if (!onClick) {
    return <span className={`tabular-nums ${className ?? ''}`}>{count.toLocaleString('vi-VN')}</span>;
  }
  return (
    <button
      type="button"
      onClick={onClick}
      className={`tabular-nums font-medium underline decoration-dotted underline-offset-2 hover:decoration-solid ${className ?? ''}`}
    >
      {count.toLocaleString('vi-VN')}
    </button>
  );
}

function TimelineCodCountCell({
  count,
  amount,
  onClick,
  className,
  amountClassName,
}: {
  count: number;
  amount: number;
  onClick?: () => void;
  className?: string;
  amountClassName?: string;
}) {
  return (
    <div className="flex flex-col items-end gap-0.5">
      <TimelineCountButton count={count} onClick={onClick} className={className} />
      <span
        className={`text-xs tabular-nums whitespace-nowrap ${amount > 0 ? amountClassName ?? 'text-gray-500' : 'text-gray-400'}`}
      >
        {formatVnd(amount)}
      </span>
    </div>
  );
}

function monthInputToDateRange(value: string): { from: string; to: string } | null {
  if (!/^\d{4}-\d{2}$/.test(value)) return null;
  const [year, month] = value.split('-').map(Number);
  const lastDay = new Date(year, month, 0).getDate();
  return {
    from: `${value}-01`,
    to: `${value}-${String(lastDay).padStart(2, '0')}`,
  };
}

function formatStaleSeconds(seconds?: number | null): string {
  if (seconds == null || seconds < 0) return '—';
  if (seconds < 60) return `${seconds} giây`;
  const mins = Math.floor(seconds / 60);
  if (mins < 60) return `${mins} phút`;
  const hours = Math.floor(mins / 60);
  const remMins = mins % 60;
  return remMins > 0 ? `${hours} giờ ${remMins} phút` : `${hours} giờ`;
}

const SYNC_LABELS: Record<string, string> = {
  matched: 'Khớp',
  in_progress: 'Đang xử lý',
  mismatch: 'Lệch trạng thái',
  unlinked: 'Chưa ghép đơn shop',
  order_not_found: 'Chưa ghép đơn shop',
  ems_not_found: 'Không tra được EMS',
  parse_error: 'Lỗi dữ liệu',
};

const ORDER_STATUS_TEXTS: Record<string, string> = {
  pending: 'Chờ xác nhận',
  waiting_deposit: 'Chờ đặt cọc',
  deposit_paid: 'Chờ gửi hàng',
  confirmed: 'Chờ gửi hàng',
  processing: 'Chờ gửi hàng',
  shipping: 'Chờ nhận hàng',
  delivered: 'Đã nhận hàng',
  completed: 'Đã đánh giá',
  returned: 'Đơn hoàn đã trả shop',
  cancelled: 'Đã hủy',
};

const ORDER_STATUS_BADGE: Record<string, string> = {
  pending: 'bg-gray-100 text-gray-800 border-gray-200',
  waiting_deposit: 'bg-amber-100 text-amber-900 border-amber-200',
  deposit_paid: 'bg-blue-100 text-blue-800 border-blue-200',
  confirmed: 'bg-blue-100 text-blue-800 border-blue-200',
  processing: 'bg-blue-100 text-blue-800 border-blue-200',
  shipping: 'bg-indigo-100 text-indigo-900 border-indigo-200',
  delivered: 'bg-emerald-100 text-emerald-800 border-emerald-200',
  completed: 'bg-emerald-100 text-emerald-800 border-emerald-200',
  cancelled: 'bg-red-100 text-red-800 border-red-200',
};

const TIMELINE_STEP_LABELS: Record<string, string> = {
  deposit_confirmed: 'Đã xác nhận đơn',
  tq_preparing: 'TQ chuẩn bị & đóng gói',
  tq_warehouse: 'Hàng về kho TQ',
  international_shipping: 'Vận chuyển quốc tế (TQ → VN)',
  at_customs: 'Thủ tục cửa khẩu',
  domestic_shipping: 'Hàng về shop đóng gói',
  awaiting_confirm: 'EMS đang giao — chờ bạn nhận hàng',
};

function orderStatusLabel(status: string | null | undefined): string {
  if (!status) return '—';
  return ORDER_STATUS_TEXTS[status] || status;
}

function emsShopOrderStatusLabel(row: EmsShippingImportRow): string {
  if (row.return_to_shop_label) return row.return_to_shop_label;
  if (!row.order_status) return '—';
  if (row.order_id && (row.reference_code || row.ems_reference_code)) {
    const st = row.order_status;
    if (st === 'shipping') return 'EMS đang giao tới bạn';
    if (st === 'delivered' || st === 'completed') return orderStatusLabel(st);
    if (st === 'deposit_paid' || st === 'confirmed' || st === 'processing') {
      return 'Đã gửi EMS';
    }
  }
  return orderStatusLabel(row.order_status);
}

function emsTimelineLabel(stepKey: string | null | undefined): string {
  if (!stepKey) return '—';
  return TIMELINE_STEP_LABELS[stepKey] || stepKey;
}

type ShipmentTimeline = Awaited<ReturnType<typeof adminOrderAPI.getOrderShipmentTimeline>>;

type OrderStatusModalState = {
  row: EmsShippingImportRow;
  loading: boolean;
  error: string | null;
  order: AdminOrder | null;
  timeline: ShipmentTimeline | null;
};

const SYNC_BADGE: Record<string, string> = {
  matched: 'bg-emerald-100 text-emerald-800 border-emerald-200',
  in_progress: 'bg-blue-100 text-blue-800 border-blue-200',
  mismatch: 'bg-amber-100 text-amber-900 border-amber-200',
  unlinked: 'bg-slate-100 text-slate-800 border-slate-200',
  order_not_found: 'bg-slate-100 text-slate-800 border-slate-200',
  ems_not_found: 'bg-orange-100 text-orange-900 border-orange-200',
  parse_error: 'bg-gray-100 text-gray-800 border-gray-200',
};

const COD_RECONCILE_LABELS: Record<string, string> = {
  matched: 'Khớp tiền',
  confirmed_full: 'Đã xác nhận trả đủ',
  manual_confirmed: 'Duyệt thủ công',
  amount_mismatch: 'Lệch tiền',
  record_not_found: 'Không có trong DB',
  parse_error: 'Lỗi dữ liệu',
};

const COD_RECONCILE_BADGE: Record<string, string> = {
  matched: 'bg-emerald-100 text-emerald-800 border-emerald-200',
  confirmed_full: 'bg-emerald-100 text-emerald-800 border-emerald-200',
  manual_confirmed: 'bg-amber-100 text-amber-950 border-amber-300',
  amount_mismatch: 'bg-amber-100 text-amber-900 border-amber-200',
  record_not_found: 'bg-red-100 text-red-800 border-red-200',
  parse_error: 'bg-gray-100 text-gray-800 border-gray-200',
};

const FREIGHT_RECONCILE_LABELS: Record<string, string> = {
  settled: 'Đã đối soát',
  already_settled: 'Đã đối soát trước',
  record_not_found: 'Không có trong DB',
  parse_error: 'Lỗi dữ liệu',
};

const FREIGHT_RECONCILE_BADGE: Record<string, string> = {
  settled: 'bg-emerald-100 text-emerald-800 border-emerald-200',
  already_settled: 'bg-orange-100 text-orange-900 border-orange-200',
  record_not_found: 'bg-red-100 text-red-800 border-red-200',
  parse_error: 'bg-gray-100 text-gray-800 border-gray-200',
};

type FilterKey = 'all' | EmsShippingImportRow['sync_status'];
type CodFilterKey = 'all' | EmsCodSettlementRow['reconcile_status'];
type FreightFilterKey = 'all' | EmsFreightSettlementRow['reconcile_status'];

function rowKey(row: EmsShippingImportRow): string {
  if (row.id != null) return String(row.id);
  return `${row.row_number}:${row.reference_code}:${row.order_code || ''}`;
}

function adminOrderDetailHref(orderCode: string): string {
  return `/admin/orders?q=${encodeURIComponent(orderCode)}&open=1`;
}

function formatVnd(amount: number | null | undefined): string {
  if (amount == null || !Number.isFinite(amount)) return '—';
  return `${Math.round(amount).toLocaleString('vi-VN')} đ`;
}

function formatCodAmount(amount: number | null | undefined): string {
  if (amount == null || !Number.isFinite(amount)) return '—';
  if (amount === 0) return 'Không thu hộ (0 đ)';
  return formatVnd(amount);
}

function isCodPaidStatus(status: string | null | undefined): boolean {
  const key = (status || '').trim().toLowerCase();
  return key === 'matched' || key === 'confirmed_full' || key === 'manual_confirmed';
}

function isManualCodConfirmed(row: EmsShippingImportRow): boolean {
  return (
    Boolean(row.cod_manual_confirmed_at) ||
    (row.cod_settlement_status || '').trim().toLowerCase() === 'manual_confirmed'
  );
}

function isCodMismatchStatus(status: string | null | undefined): boolean {
  return (status || '').trim().toLowerCase() === 'amount_mismatch';
}

function codRecordStatusLabel(status: string | null | undefined): string {
  if (isCodMismatchStatus(status)) return 'Đã đối soát nhưng lệch';
  if ((status || '').trim().toLowerCase() === 'confirmed_full') return 'Đã xác nhận trả đủ';
  if ((status || '').trim().toLowerCase() === 'manual_confirmed') return 'Duyệt thủ công';
  return COD_RECONCILE_LABELS[status || ''] || status || '';
}

function formatCodPaidDate(raw: string | null | undefined): string | null {
  if (!raw) return null;
  const iso = /^(\d{4})-(\d{2})-(\d{2})/.exec(raw.trim());
  if (iso) return `${iso[3]}/${iso[2]}/${iso[1]}`;
  return raw.trim();
}

function formatCodPaidDisplay(row: EmsShippingImportRow): ReactNode {
  if (!isCodPaidStatus(row.cod_settlement_status)) {
    return '—';
  }
  const amount = row.cod_paid_amount ?? row.cod_amount ?? null;
  const paidDate = formatCodPaidDate(row.cod_paid_date);
  if (amount == null && !paidDate) return '—';
  return (
    <>
      <span>{formatVnd(amount)}</span>
      {paidDate ? (
        <span className="block text-xs text-emerald-700 mt-0.5 font-medium">EMS trả shop: {paidDate}</span>
      ) : null}
      {(row.cod_settlement_status || '').trim().toLowerCase() === 'confirmed_full' ? (
        <span className="block text-xs text-emerald-700 mt-0.5 font-medium">Đã xác nhận trả đủ</span>
      ) : null}
      {isManualCodConfirmed(row) ? (
        <span className="block text-xs text-amber-800 mt-0.5 font-medium">Duyệt thủ công</span>
      ) : null}
    </>
  );
}

function formatCodCollectedHint(row: EmsShippingImportRow): ReactNode {
  if (isCodPaidStatus(row.cod_settlement_status) || isCodMismatchStatus(row.cod_settlement_status)) return null;
  if (!row.cod_amount || row.cod_amount <= 0) return null;
  const phase = (row.ems_phase || '').trim().toLowerCase();
  const status = (row.ems_status || '').toLowerCase();
  const collected =
    phase === 'cod_collected' ||
    phase === 'delivered' ||
    status.includes('phát thành công') ||
    status.includes('[cod]đã thu tiền') ||
    status.includes('đã thu tiền bưu tá');
  if (!collected) return null;
  return (
    <span className="block text-xs text-amber-800 mt-0.5 font-medium">
      EMS đã thu COD từ khách — chưa trả shop (chờ file đối soát)
    </span>
  );
}

const IMPORT_ACTION_LABELS: Record<string, string> = {
  created: 'Thêm mới',
  updated: 'Cập nhật',
};

function shopReturnResultBadge(status: string): { label: string; badge: string } {
  if (status === 'ready_to_confirm') {
    return { label: 'Có thể xác nhận', badge: 'bg-emerald-50 text-emerald-800 border-emerald-200' };
  }
  if (status === 'confirmed' || status === 'already_returned') {
    return { label: 'Đã xác nhận nhận hàng', badge: 'bg-amber-100 text-amber-900 border-amber-200' };
  }
  if (status === 'duplicate') {
    return { label: 'Trùng trong danh sách', badge: 'bg-slate-100 text-slate-700 border-slate-200' };
  }
  return { label: 'Chưa đủ điều kiện', badge: 'bg-slate-100 text-slate-800 border-slate-200' };
}

const SHOP_ORDER_STATUS_LABELS: Record<string, string> = {
  pending: 'Chờ xử lý',
  confirmed: 'Đã xác nhận',
  processing: 'Đang xử lý',
  shipping: 'Đang giao',
  delivered: 'Đã giao',
  completed: 'Hoàn tất',
  returned: 'Đơn hoàn (shop)',
  cancelled: 'Đã hủy',
};

function formatShopOrderStatus(status?: string | null): string {
  if (!status?.trim()) return '—';
  const key = status.trim().toLowerCase();
  return SHOP_ORDER_STATUS_LABELS[key] ?? status;
}

function formatEmsImportBatchLabel(batch: EmsShippingImportBatch): string {
  const when = batch.created_at
    ? new Date(batch.created_at).toLocaleString('vi-VN', {
        day: '2-digit',
        month: '2-digit',
        year: 'numeric',
        hour: '2-digit',
        minute: '2-digit',
      })
    : `#${batch.id}`;
  const file = batch.source_filename?.trim();
  const stats = `${batch.order_count.toLocaleString('vi-VN')} đơn · +${batch.created_count}/~${batch.updated_count}`;
  return file ? `${when} · ${file} · ${stats}` : `${when} · ${stats}`;
}

function EmsImportReportPanel({
  report,
  listExpanded,
  onToggleList,
  title = 'Báo cáo import',
}: {
  report: EmsShippingImportReport;
  listExpanded: boolean;
  onToggleList: () => void;
  title?: string;
}) {
  const listSummary = `${report.order_count.toLocaleString('vi-VN')} đơn · ${formatVnd(report.total_cod_amount)} COD · ${report.created} thêm · ${report.updated} cập nhật`;

  return (
    <div className="space-y-3 pt-1">
      <div className="bg-emerald-50 border border-emerald-200 rounded-xl px-4 py-4 text-sm text-emerald-950">
        <p className="font-semibold text-emerald-900 mb-3">{title}</p>
        <div className="grid grid-cols-2 sm:grid-cols-4 gap-4">
          <div>
            <div className="text-xs text-emerald-800/80 mb-1">Số đơn import</div>
            <TimelineCountButton
              count={report.order_count}
              onClick={report.order_count > 0 ? onToggleList : undefined}
              className="text-2xl text-emerald-900"
            />
            {report.order_count > 0 ? (
              <p className="text-xs text-emerald-700/80 mt-0.5">Bấm số để {listExpanded ? 'ẩn' : 'xem'} danh sách</p>
            ) : null}
          </div>
          <div>
            <div className="text-xs text-emerald-800/80 mb-1">Tổng COD</div>
            <div className="text-2xl font-semibold tabular-nums text-emerald-900">{formatVnd(report.total_cod_amount)}</div>
          </div>
          <div>
            <div className="text-xs text-emerald-800/80 mb-1">Thêm mới / Cập nhật</div>
            <div className="text-lg font-semibold tabular-nums">
              {report.created.toLocaleString('vi-VN')} / {report.updated.toLocaleString('vi-VN')}
            </div>
          </div>
          <div>
            <div className="text-xs text-emerald-800/80 mb-1">Đồng bộ đơn shop</div>
            <div className="text-lg font-semibold tabular-nums">{report.orders_synced.toLocaleString('vi-VN')}</div>
          </div>
        </div>
        {report.skipped_no_reference > 0 ? (
          <p className="text-xs text-amber-800 mt-3">
            {report.skipped_no_reference.toLocaleString('vi-VN')} dòng bỏ qua (thiếu mã vận đơn cột A).
          </p>
        ) : null}
      </div>

      {listExpanded && report.rows.length > 0 ? (
        <CollapsibleListPanel
          title="Danh sách đơn đã import"
          summary={listSummary}
          expanded
          onToggle={onToggleList}
        >
          <div className="overflow-x-auto rounded-xl border border-gray-200">
            <table className="min-w-full text-sm">
              <thead className="bg-gray-50 text-gray-600">
                <tr>
                  <th className="px-3 py-2 text-left font-medium">#</th>
                  <th className="px-3 py-2 text-left font-medium">Mã vận đơn</th>
                  <th className="px-3 py-2 text-left font-medium">Mã đơn shop</th>
                  <th className="px-3 py-2 text-left font-medium">Tên khách</th>
                  <th className="px-3 py-2 text-right font-medium">COD</th>
                  <th className="px-3 py-2 text-left font-medium">Thao tác</th>
                  <th className="px-3 py-2 text-left font-medium">Đối chiếu</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-gray-100">
                {report.rows.map((row: EmsShippingImportReportRow) => (
                  <tr key={rowKey(row)} className="hover:bg-gray-50/80">
                    <td className="px-3 py-2.5 text-gray-500 tabular-nums">{row.row_number || '—'}</td>
                    <td className="px-3 py-2.5 font-mono text-gray-900">{row.reference_code || '—'}</td>
                    <td className="px-3 py-2.5">
                      {row.order_code ? (
                        row.order_id ? (
                          <Link
                            href={adminOrderDetailHref(row.order_code)}
                            className="text-emerald-700 hover:underline font-medium"
                          >
                            {row.order_code}
                          </Link>
                        ) : (
                          <span className="font-medium text-gray-800">{row.order_code}</span>
                        )
                      ) : (
                        <span className="text-gray-400">—</span>
                      )}
                    </td>
                    <td className="px-3 py-2.5 text-gray-700 max-w-[200px] truncate" title={row.recipient_label || ''}>
                      {row.recipient_label || '—'}
                    </td>
                    <td className="px-3 py-2.5 text-right tabular-nums font-medium">{formatCodAmount(row.cod_amount)}</td>
                    <td className="px-3 py-2.5">
                      <span
                        className={`inline-flex rounded-full border px-2 py-0.5 text-xs font-medium ${
                          row.import_action === 'created'
                            ? 'bg-emerald-100 text-emerald-800 border-emerald-200'
                            : 'bg-sky-100 text-sky-800 border-sky-200'
                        }`}
                      >
                        {IMPORT_ACTION_LABELS[row.import_action || ''] || row.import_action || '—'}
                      </span>
                    </td>
                    <td className="px-3 py-2.5">
                      <span
                        className={`inline-flex rounded-full border px-2 py-0.5 text-xs font-medium ${
                          SYNC_BADGE[row.sync_status] || SYNC_BADGE.parse_error
                        }`}
                      >
                        {SYNC_LABELS[row.sync_status] || row.sync_status}
                      </span>
                    </td>
                  </tr>
                ))}
              </tbody>
              <tfoot className="bg-gray-50 font-semibold text-gray-900">
                <tr>
                  <td colSpan={4} className="px-3 py-2.5 text-right">
                    Tổng ({report.order_count} đơn)
                  </td>
                  <td className="px-3 py-2.5 text-right tabular-nums text-emerald-800">
                    {formatVnd(report.total_cod_amount)}
                  </td>
                  <td colSpan={2} />
                </tr>
              </tfoot>
            </table>
          </div>
        </CollapsibleListPanel>
      ) : null}
    </div>
  );
}

function formatCodBatchSummaryLine(batch: EmsCodSettlementImportResult['batches'][number]): string {
  return `${batch.total_rows.toLocaleString('vi-VN')} mã · ${batch.matched_count.toLocaleString('vi-VN')} khớp · ${batch.amount_mismatch_count.toLocaleString('vi-VN')} lệch · ${formatVnd(batch.total_paid_amount)} đã trả`;
}

function formatFreightBatchSummaryLine(batch: EmsFreightSettlementImportResult['batches'][number]): string {
  return `${batch.total_rows.toLocaleString('vi-VN')} mã · ${batch.settled_count.toLocaleString('vi-VN')} đối soát · ${formatVnd(batch.total_freight_amount)} tổng cước`;
}

function formatIsoDateVi(iso?: string | null): string | null {
  if (!iso) return null;
  const isoMatch = /^(\d{4})-(\d{2})-(\d{2})/.exec(iso);
  if (isoMatch) return `${isoMatch[3]}/${isoMatch[2]}/${isoMatch[1]}`;
  const slashMatch = /^(\d{1,2})\/(\d{1,2})\/(\d{4})/.exec(iso.trim());
  if (slashMatch) return iso.trim();
  return iso.slice(0, 10);
}

function codBatchDateLabel(batch: { payment_date?: string | null }): string {
  const d = formatIsoDateVi(batch.payment_date);
  return d ? `Ngày trả tiền: ${d}` : 'Ngày trả tiền: —';
}

function freightBatchDateLabel(batch: { settlement_date?: string | null }): string {
  const d = formatIsoDateVi(batch.settlement_date);
  return d ? `Ngày đối soát: ${d}` : 'Ngày đối soát: —';
}

function settlementBatchTitle(
  batch: {
    id: number;
    payment_date?: string | null;
    settlement_date?: string | null;
    created_at?: string | null;
    source_filename?: string | null;
  },
  kind: 'cod' | 'freight',
): string {
  const dateLine = kind === 'cod' ? codBatchDateLabel(batch) : freightBatchDateLabel(batch);
  return batch.source_filename ? `${dateLine} · ${batch.source_filename}` : dateLine;
}

/** Đợt mới nhất nằm đầu danh sách (ngày gần nhất ở trên). */
function latestSettlementBatchId<T extends { id: number }>(batches: T[]): number | null {
  if (!batches.length) return null;
  return batches[0]?.id ?? null;
}

function SettlementBatchHistoryList<
  T extends {
    id: number;
    payment_date?: string | null;
    settlement_date?: string | null;
    created_at?: string | null;
    source_filename?: string | null;
  },
>({
  countLabel,
  batches,
  selectedBatchId,
  onSelect,
  formatLine,
  accent,
  kind,
}: {
  countLabel: string;
  batches: T[];
  selectedBatchId: number | null;
  onSelect: (id: number) => void;
  formatLine: (batch: T) => string;
  accent: 'blue' | 'violet';
  kind: 'cod' | 'freight';
}) {
  if (!batches.length) return null;
  const selectedClass =
    accent === 'blue'
      ? 'bg-blue-50 border-blue-300 ring-1 ring-blue-200 text-blue-950'
      : 'bg-violet-50 border-violet-300 ring-1 ring-violet-200 text-violet-950';

  return (
    <div className="rounded-xl border border-gray-200 bg-gray-50/90 px-3 py-3 space-y-2">
      <p className="text-xs font-medium text-gray-600">
        {batches.length.toLocaleString('vi-VN')} {countLabel}
      </p>
      <ul className="space-y-1.5 max-h-52 overflow-y-auto" role="list">
        {batches.map((batch, index) => (
          <li key={batch.id}>
            <button
              type="button"
              onClick={() => onSelect(batch.id)}
              className={`w-full text-left rounded-lg border px-3 py-2 text-sm transition ${
                selectedBatchId === batch.id ? selectedClass : 'bg-white border-gray-200 hover:bg-gray-50 text-gray-800'
              }`}
            >
              <div className="font-medium">
                Đợt {index + 1} · {settlementBatchTitle(batch, kind)}
              </div>
              <div className="text-xs text-gray-500 mt-0.5 tabular-nums">{formatLine(batch)}</div>
            </button>
          </li>
        ))}
      </ul>
    </div>
  );
}

function CollapsibleListPanel({
  title,
  summary,
  expanded,
  onToggle,
  children,
}: {
  title: string;
  summary: string;
  expanded: boolean;
  onToggle: () => void;
  children: ReactNode;
}) {
  return (
    <div className="pt-2 border-t border-gray-100">
      <button
        type="button"
        onClick={onToggle}
        aria-expanded={expanded}
        className="w-full flex items-start sm:items-center justify-between gap-3 rounded-lg px-2 py-2.5 text-left hover:bg-gray-50 transition"
      >
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-2">
            <span
              className={`inline-flex h-5 w-5 shrink-0 items-center justify-center text-gray-500 transition-transform ${
                expanded ? 'rotate-90' : ''
              }`}
              aria-hidden
            >
              ▶
            </span>
            <span className="text-base font-semibold text-gray-900">{title}</span>
          </div>
          {!expanded && summary ? (
            <p className="text-sm text-gray-500 mt-1 ml-7 line-clamp-2">{summary}</p>
          ) : null}
        </div>
        <span className="text-sm text-emerald-700 shrink-0 font-medium whitespace-nowrap">
          {expanded ? 'Thu gọn' : 'Mở rộng'}
        </span>
      </button>
      {expanded ? <div className="space-y-4 mt-2">{children}</div> : null}
    </div>
  );
}

function OpsStatCard({
  label,
  count,
  amount,
  color,
  active,
  onClick,
  compact = false,
}: {
  label: string;
  count: number;
  amount?: number;
  color: string;
  active: boolean;
  onClick: () => void;
  compact?: boolean;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      aria-pressed={active}
      className={`rounded-xl border px-3 py-3 text-left transition hover:ring-2 hover:ring-emerald-100 w-full ${
        active ? 'border-emerald-500 ring-2 ring-emerald-100 bg-white' : 'border-gray-200 bg-gray-50'
      } ${compact ? 'py-2' : ''}`}
    >
      <div className="text-xs text-gray-500">{label}</div>
      <div className={`${compact ? 'text-lg' : 'text-2xl'} font-semibold tabular-nums ${color}`}>
        {Number(count).toLocaleString('vi-VN')}
      </div>
      {amount !== undefined ? (
        <div className="text-xs tabular-nums text-gray-500 mt-0.5">{formatVnd(amount)}</div>
      ) : null}
    </button>
  );
}

function ImportSampleDownloadButton({
  onDownload,
  onError,
  className,
}: {
  onDownload: () => Promise<void>;
  onError?: (message: string) => void;
  className?: string;
}) {
  const [busy, setBusy] = useState(false);
  return (
    <button
      type="button"
      disabled={busy}
      onClick={() => {
        setBusy(true);
        void onDownload()
          .catch((err: unknown) => {
            onError?.(err instanceof Error ? err.message : 'Tải file mẫu thất bại');
          })
          .finally(() => setBusy(false));
      }}
      className={
        className ??
        'inline-flex items-center justify-center rounded-lg border border-gray-300 bg-white px-4 py-2 text-sm font-medium text-gray-800 hover:bg-gray-50 disabled:opacity-50 shrink-0'
      }
      aria-label="Tải file Excel mẫu để điền dữ liệu import"
    >
      {busy ? 'Đang tải…' : 'Tải file mẫu'}
    </button>
  );
}

function DetailField({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="min-w-0">
      <dt className="text-xs text-gray-500">{label}</dt>
      <dd className="mt-0.5 text-sm text-gray-900 break-words">{children}</dd>
    </div>
  );
}

function CodUnpaidNoteEditor({
  row,
  onSaved,
  onConfirm,
}: {
  row: EmsShippingImportRow;
  onSaved: (row: EmsShippingImportRow) => void;
  onConfirm: (row: EmsShippingImportRow) => void;
}) {
  const saved = (row.cod_unpaid_reason || '').trim();
  const [draft, setDraft] = useState(row.cod_unpaid_reason || '');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    setDraft(row.cod_unpaid_reason || '');
    setError(null);
  }, [row.id, row.cod_unpaid_reason]);

  const dirty = draft.trim() !== saved;
  const canConfirm = !dirty && !busy && Boolean(row.cod_manual_confirm_eligible) && saved.length > 0;
  const fieldId = `cod-unpaid-reason-${row.id ?? row.reference_code}`;

  return (
    <div className="rounded-lg border border-amber-200 bg-white px-3 py-3 space-y-2">
      <label htmlFor={fieldId} className="block text-xs font-medium text-amber-950">
        Lý do chưa trả COD
      </label>
      <textarea
        id={fieldId}
        value={draft}
        maxLength={2000}
        rows={2}
        onChange={(e) => setDraft(e.target.value)}
        placeholder="Ví dụ: EMS đã thu nhưng kỳ đối soát chưa có mã này"
        className="w-full rounded-lg border border-amber-200 px-3 py-2 text-sm text-gray-900 focus:outline-none focus:ring-2 focus:ring-amber-200"
      />
      {row.cod_manual_confirm_hint ? <p className="text-xs text-amber-900">{row.cod_manual_confirm_hint}</p> : null}
      {error ? (
        <p className="text-xs text-red-700">
          {error}{' '}
          <button
            type="button"
            className="underline font-medium"
            onClick={() => {
              if (row.id == null || busy) return;
              setBusy(true);
              setError(null);
              void adminCodSettlementAPI
                .saveUnpaidReason(row.id, draft.trim())
                .then((res) => onSaved(res.row))
                .catch((err: unknown) => {
                  setError(err instanceof Error ? err.message : 'Không lưu được lý do');
                })
                .finally(() => setBusy(false));
            }}
          >
            Thử lại
          </button>
        </p>
      ) : null}
      <div className="flex flex-wrap items-center gap-2">
        <button
          type="button"
          disabled={busy || row.id == null || !dirty}
          onClick={() => {
            if (row.id == null) return;
            setBusy(true);
            setError(null);
            void adminCodSettlementAPI
              .saveUnpaidReason(row.id, draft.trim())
              .then((res) => onSaved(res.row))
              .catch((err: unknown) => {
                setError(err instanceof Error ? err.message : 'Không lưu được lý do');
              })
              .finally(() => setBusy(false));
          }}
          className="rounded-lg border border-amber-300 bg-amber-50 px-3 py-1.5 text-sm font-medium text-amber-950 hover:bg-amber-100 disabled:opacity-50"
        >
          {busy ? 'Đang lưu…' : 'Lưu lý do'}
        </button>
        {canConfirm ? (
          <button
            type="button"
            onClick={() => onConfirm(row)}
            className="rounded-lg bg-amber-700 px-3 py-1.5 text-sm font-medium text-white hover:bg-amber-800"
          >
            Xác nhận thủ công đã trả COD
          </button>
        ) : null}
      </div>
    </div>
  );
}

function EmsSearchResultCard({
  row,
  onViewStatus,
  onRefresh,
  refreshing,
  onConfirmCodFull,
  onCodReasonSaved,
  onConfirmCodManual,
  onEditCod,
}: {
  row: EmsShippingImportRow;
  onViewStatus: (row: EmsShippingImportRow) => void;
  onRefresh?: (row: EmsShippingImportRow) => void;
  refreshing?: boolean;
  onConfirmCodFull?: (row: EmsShippingImportRow) => void;
  onCodReasonSaved?: (row: EmsShippingImportRow) => void;
  onConfirmCodManual?: (row: EmsShippingImportRow) => void;
  onEditCod?: (row: EmsShippingImportRow) => void;
}) {
  const codMismatch = isCodMismatchStatus(row.cod_settlement_status);
  const manualCod = isManualCodConfirmed(row);
  const codEdited = Boolean(row.cod_edited_at);
  return (
    <article
      className={`rounded-xl border p-4 space-y-3 ${
        manualCod ? 'border-amber-300 bg-amber-50/60' : 'border-emerald-200 bg-emerald-50/40'
      }`}
    >
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div>
          <div className="font-semibold text-gray-900 font-mono">{row.reference_code || '—'}</div>
          <div className="text-sm text-gray-600 mt-0.5">
            {row.order_code ? (
              row.order_id ? (
                <Link
                  href={adminOrderDetailHref(row.order_code)}
                  className="text-emerald-700 hover:underline font-medium"
                >
                  {row.order_code}
                </Link>
              ) : (
                <span className="font-medium">{row.order_code}</span>
              )
            ) : (
              <span className="text-gray-500">Chưa có mã đơn shop</span>
            )}
          </div>
        </div>
        <div className="flex flex-wrap justify-end gap-1.5">
          {manualCod ? (
            <span className="inline-flex rounded-full border border-amber-300 bg-amber-100 px-2.5 py-0.5 text-xs font-medium text-amber-950">
              Duyệt thủ công
            </span>
          ) : null}
          {codEdited ? (
            <span className="inline-flex rounded-full border border-orange-300 bg-orange-100 px-2.5 py-0.5 text-xs font-medium text-orange-900">
              Sửa COD
            </span>
          ) : null}
          {codMismatch ? (
            <span className="inline-flex rounded-full border border-amber-200 bg-amber-100 px-2.5 py-0.5 text-xs font-medium text-amber-900">
              Đã đối soát nhưng lệch
            </span>
          ) : null}
          <span
            className={`inline-flex rounded-full border px-2.5 py-0.5 text-xs font-medium ${
              SYNC_BADGE[row.sync_status] || SYNC_BADGE.parse_error
            }`}
          >
            {SYNC_LABELS[row.sync_status] || row.sync_status}
          </span>
        </div>
      </div>

      <dl className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-x-4 gap-y-3">
        <DetailField label="Mã EMS">{row.ems_tracking_code || '—'}</DetailField>
        <DetailField label="Mã vận đơn shop (đã lưu)">{row.tracking_number_saved || '—'}</DetailField>
        <DetailField label="Thu hộ (COD)">
          {formatCodAmount(row.cod_amount)}
          {codEdited && row.cod_original_amount != null && row.cod_original_amount !== row.cod_amount ? (
            <span className="block text-xs text-orange-800 mt-0.5">
              Gốc: <span className="line-through">{formatCodAmount(row.cod_original_amount)}</span>
              {row.cod_edit_note ? ` · ${row.cod_edit_note}` : ''}
            </span>
          ) : codEdited && row.cod_edit_note ? (
            <span className="block text-xs text-orange-800 mt-0.5">{row.cod_edit_note}</span>
          ) : null}
        </DetailField>
        <DetailField label="COD EMS trả shop">
          {formatCodPaidDisplay(row)}
          {codMismatch ? (
            <span className="block text-xs text-amber-800 mt-0.5 font-medium">
              Đã đối soát nhưng lệch
              {row.cod_settlement_message ? (
                <span className="block font-normal mt-0.5">{row.cod_settlement_message}</span>
              ) : null}
            </span>
          ) : (
            formatCodCollectedHint(row)
          )}
        </DetailField>
        <DetailField label="Cước EMS">{formatVnd(row.freight_amount)}</DetailField>
        <DetailField label="Trạng thái EMS">
          {row.ems_status || row.ems_error || '—'}
          {row.ems_phase ? ` (${row.ems_phase})` : ''}
        </DetailField>
        <DetailField label="Trạng thái đơn shop">
          {row.order_status ? emsShopOrderStatusLabel(row) : '—'}
        </DetailField>
        <DetailField label="Người nhận">
          <span className="line-clamp-2">{row.recipient_label || '—'}</span>
        </DetailField>
        {row.current_step_key ? (
          <DetailField label="Timeline shop">
            {emsTimelineLabel(row.current_step_key)}
          </DetailField>
        ) : null}
      </dl>

      {row.sync_message ? (
        <p className="text-xs text-gray-600 bg-white/70 rounded-lg px-3 py-2 border border-emerald-100">
          {row.sync_message}
        </p>
      ) : null}

      {manualCod ? (
        <div className="rounded-lg border border-amber-200 bg-white px-3 py-2 text-sm text-amber-950">
          <p className="font-medium">Đã duyệt thủ công — EMS đã trả COD</p>
          {row.cod_manual_confirmed_at ? (
            <p className="text-xs mt-1">
              Ngày duyệt: {formatCodPaidDate(row.cod_manual_confirmed_at) || row.cod_manual_confirmed_at}
            </p>
          ) : null}
          {row.cod_unpaid_reason ? (
            <p className="text-xs mt-1 whitespace-pre-wrap">Lý do: {row.cod_unpaid_reason}</p>
          ) : null}
        </div>
      ) : row.cod_unpaid_note_enabled && onCodReasonSaved && onConfirmCodManual ? (
        <CodUnpaidNoteEditor row={row} onSaved={onCodReasonSaved} onConfirm={onConfirmCodManual} />
      ) : null}

      {row.order_code || (row.id != null && (onRefresh || onEditCod)) || (codMismatch && row.id != null && onConfirmCodFull) ? (
        <div className="flex flex-wrap items-center gap-3">
          {row.order_code ? (
            <button
              type="button"
              onClick={() => onViewStatus(row)}
              className="text-sm font-medium text-emerald-700 hover:text-emerald-900 hover:underline"
            >
              Xem chi tiết trạng thái đơn shop →
            </button>
          ) : null}
          {row.id != null && onEditCod ? (
            <button
              type="button"
              onClick={() => onEditCod(row)}
              className="rounded-lg border border-orange-300 bg-orange-50 px-2.5 py-1 text-xs font-semibold text-orange-900 hover:bg-orange-100"
            >
              Sửa COD
            </button>
          ) : null}
          {row.id != null && onRefresh ? (
            <button
              type="button"
              onClick={() => onRefresh(row)}
              disabled={refreshing}
              className="text-sm font-medium text-indigo-700 hover:text-indigo-900 hover:underline disabled:opacity-50"
            >
              {refreshing ? 'Đang tra EMS…' : 'Tra lại EMS'}
            </button>
          ) : null}
          {codMismatch && row.id != null && onConfirmCodFull ? (
            <button
              type="button"
              onClick={() => onConfirmCodFull(row)}
              className="rounded-lg border border-amber-300 bg-white px-3 py-1.5 text-sm font-medium text-amber-950 hover:bg-amber-50"
            >
              Xác nhận EMS đã trả đủ
            </button>
          ) : null}
        </div>
      ) : null}
    </article>
  );
}

export default function AdminShippingPage() {
  const fileRef = useRef<HTMLInputElement>(null);
  const codFileRef = useRef<HTMLInputElement>(null);
  const freightFileRef = useRef<HTMLInputElement>(null);
  const shopReturnFileRef = useRef<HTMLInputElement>(null);
  const [file, setFile] = useState<File | null>(null);
  const [codFile, setCodFile] = useState<File | null>(null);
  const [freightFile, setFreightFile] = useState<File | null>(null);
  const [loading, setLoading] = useState(false);
  const [codLoading, setCodLoading] = useState(false);
  const [freightLoading, setFreightLoading] = useState(false);
  const [listLoading, setListLoading] = useState(true);
  const [codListLoading, setCodListLoading] = useState(true);
  const [freightListLoading, setFreightListLoading] = useState(true);
  const [deleting, setDeleting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [codError, setCodError] = useState<string | null>(null);
  const [freightError, setFreightError] = useState<string | null>(null);
  const [result, setResult] = useState<EmsShippingImportResult | null>(null);
  const [codResult, setCodResult] = useState<EmsCodSettlementImportResult | null>(null);
  const [freightResult, setFreightResult] = useState<EmsFreightSettlementImportResult | null>(null);
  const [filter, setFilter] = useState<FilterKey>('all');
  const [listPage, setListPage] = useState(1);
  const [listPageSize, setListPageSize] = useState<number>(EMS_LIST_DEFAULT_PAGE_SIZE);
  const [searchInput, setSearchInput] = useState('');
  const [appliedSearch, setAppliedSearch] = useState('');
  const [codFilter, setCodFilter] = useState<CodFilterKey>('all');
  const [freightFilter, setFreightFilter] = useState<FreightFilterKey>('all');
  const [selectedBatchId, setSelectedBatchId] = useState<number | null>(null);
  const [selectedFreightBatchId, setSelectedFreightBatchId] = useState<number | null>(null);
  const [codListExpanded, setCodListExpanded] = useState(false);
  const [freightListExpanded, setFreightListExpanded] = useState(false);
  const [shopReturnText, setShopReturnText] = useState('');
  const [shopReturnFile, setShopReturnFile] = useState<File | null>(null);
  const [shopReturnLoading, setShopReturnLoading] = useState(false);
  const [shopReturnError, setShopReturnError] = useState<string | null>(null);
  const [shopReturnResult, setShopReturnResult] = useState<ShopReturnConfirmResult | null>(null);
  const [shopReturnPreview, setShopReturnPreview] = useState<ShopReturnConfirmResult | null>(null);
  const [shopReturnPreviewLoading, setShopReturnPreviewLoading] = useState(false);
  const [shopReturnPreviewError, setShopReturnPreviewError] = useState<string | null>(null);
  const [shopReturnListExpanded, setShopReturnListExpanded] = useState(true);

  const [returnWhSkuInput, setReturnWhSkuInput] = useState('');
  const [returnWhLookup, setReturnWhLookup] = useState<ReturnWarehouseLookupResult | null>(null);
  const [returnWhLookupLoading, setReturnWhLookupLoading] = useState(false);
  const [returnWhLookupError, setReturnWhLookupError] = useState<string | null>(null);
  const [returnWhColor, setReturnWhColor] = useState('');
  const [returnWhColorName, setReturnWhColorName] = useState('');
  const [returnWhSize, setReturnWhSize] = useState('');
  const [returnWhQty, setReturnWhQty] = useState(1);
  const [returnWhIntakeLoading, setReturnWhIntakeLoading] = useState(false);
  const [returnWhIntakeError, setReturnWhIntakeError] = useState<string | null>(null);
  const [returnWhIntakeResult, setReturnWhIntakeResult] = useState<ReturnWarehouseIntakeResult | null>(null);
  const [returnWhChineseName, setReturnWhChineseName] = useState('');
  const [returnWhPrice, setReturnWhPrice] = useState('');
  const [returnWhColorImage, setReturnWhColorImage] = useState('');
  const [returnWhNoSize, setReturnWhNoSize] = useState(false);
  const [emsTableExpanded, setEmsTableExpanded] = useState(true);
  const [importReportListExpanded, setImportReportListExpanded] = useState(false);
  const [emsImportBatches, setEmsImportBatches] = useState<EmsShippingImportBatchesResult | null>(null);
  const [emsImportBatchesLoading, setEmsImportBatchesLoading] = useState(true);
  const [selectedEmsImportBatchId, setSelectedEmsImportBatchId] = useState<number | null>(null);
  const [opsStats, setOpsStats] = useState<EmsShippingOperationsStats | null>(null);
  const [opsStatsLoading, setOpsStatsLoading] = useState(true);
  const [opsStatsError, setOpsStatsError] = useState<string | null>(null);
  const [timelineGranularity, setTimelineGranularity] = useState<EmsShippingTimelineGranularity>('month');
  const [timelineFilter, setTimelineFilter] = useState<TimelineFilterState>(EMPTY_TIMELINE_FILTER);
  const [timelineMonthPick, setTimelineMonthPick] = useState('');
  const [timelineStats, setTimelineStats] = useState<EmsShippingTimelineStats | null>(null);
  const [receivedTimelineStats, setReceivedTimelineStats] =
    useState<EmsShippingReceivedTimelineStats | null>(null);
  const [timelineLoading, setTimelineLoading] = useState(true);
  const [timelineError, setTimelineError] = useState<string | null>(null);
  const [receivedTimelineError, setReceivedTimelineError] = useState<string | null>(null);
  const [activeOpsBucket, setActiveOpsBucket] = useState<OpsBucketKey | null>(null);
  const [opsBucketLabel, setOpsBucketLabel] = useState('');
  const [opsBucketRows, setOpsBucketRows] = useState<EmsShippingImportRow[]>([]);
  const [opsBucketTotal, setOpsBucketTotal] = useState(0);
  const [opsBucketPage, setOpsBucketPage] = useState(1);
  const [opsBucketLoading, setOpsBucketLoading] = useState(false);
  const [opsBucketError, setOpsBucketError] = useState<string | null>(null);
  const [timelineBucketContext, setTimelineBucketContext] = useState<TimelineBucketContext | null>(null);
  const [opsBucketFromTimeline, setOpsBucketFromTimeline] = useState(false);
  const [codFullConfirm, setCodFullConfirm] = useState<EmsShippingImportRow | null>(null);
  const [codFullConfirmBusy, setCodFullConfirmBusy] = useState(false);
  const [codFullConfirmError, setCodFullConfirmError] = useState<string | null>(null);
  const [codManualConfirm, setCodManualConfirm] = useState<EmsShippingImportRow | null>(null);
  const [codManualConfirmBusy, setCodManualConfirmBusy] = useState(false);
  const [codManualConfirmError, setCodManualConfirmError] = useState<string | null>(null);
  const [codEditTarget, setCodEditTarget] = useState<EmsShippingImportRow | null>(null);
  const [codEditDraft, setCodEditDraft] = useState('');
  const [codEditNote, setCodEditNote] = useState('');
  const [codEditBusy, setCodEditBusy] = useState(false);
  const [codEditError, setCodEditError] = useState<string | null>(null);
  const [selectedKeys, setSelectedKeys] = useState<Set<string>>(new Set());
  const [deleteConfirmKeys, setDeleteConfirmKeys] = useState<string[] | null>(null);
  const [orderStatusModal, setOrderStatusModal] = useState<OrderStatusModalState | null>(null);
  const [trackingJob, setTrackingJob] = useState<EmsTrackingRefreshJob | null>(null);
  const [trackingResumeLoading, setTrackingResumeLoading] = useState(false);
  const [refreshingEms, setRefreshingEms] = useState(false);
  const trackingPollRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const trackingLastProcessedRef = useRef(0);

  const loadRecords = useCallback(async (options?: { silent?: boolean }) => {
    const silent = options?.silent ?? false;
    if (!silent) {
      setListLoading(true);
      setError(null);
    }
    try {
      const skip = (listPage - 1) * listPageSize;
      const data = await adminShippingAPI.listEmsRecords({
        skip,
        limit: listPageSize,
        sync_status: filter === 'all' ? undefined : filter,
        q: appliedSearch.trim() || undefined,
      });
      const filteredTotal = data.pagination?.filtered_total ?? data.rows.length;
      const maxPage = Math.max(1, Math.ceil(filteredTotal / listPageSize));
      if (filteredTotal > 0 && listPage > maxPage) {
        setListPage(maxPage);
        return;
      }
      setResult(data);
    } catch (err) {
      if (!silent) {
        setError(err instanceof Error ? err.message : 'Không tải được bảng vận chuyển');
      }
    } finally {
      if (!silent) {
        setListLoading(false);
      }
    }
  }, [appliedSearch, filter, listPage, listPageSize]);

  const loadEmsImportBatches = useCallback(async () => {
    setEmsImportBatchesLoading(true);
    try {
      const data = await adminShippingAPI.listEmsImportBatches(30);
      setEmsImportBatches(data);
      setSelectedEmsImportBatchId((prev) => {
        if (prev != null && data.batches.some((b) => b.id === prev)) return prev;
        return data.batches[0]?.id ?? null;
      });
    } catch {
      /* im lặng — báo cáo cũ không chặn trang */
    } finally {
      setEmsImportBatchesLoading(false);
    }
  }, []);

  const loadCodSettlements = useCallback(async () => {
    setCodListLoading(true);
    setCodError(null);
    try {
      const data = await adminCodSettlementAPI.listBatches();
      setCodResult(data);
      setSelectedBatchId((prev) => {
        if (prev != null && data.batches.some((b) => b.id === prev)) return prev;
        return latestSettlementBatchId(data.batches);
      });
    } catch (err) {
      setCodError(err instanceof Error ? err.message : 'Không tải được đối soát COD');
    } finally {
      setCodListLoading(false);
    }
  }, []);

  const loadFreightSettlements = useCallback(async () => {
    setFreightListLoading(true);
    setFreightError(null);
    try {
      const data = await adminFreightSettlementAPI.listBatches();
      setFreightResult(data);
      setSelectedFreightBatchId((prev) => {
        if (prev != null && data.batches.some((b) => b.id === prev)) return prev;
        return latestSettlementBatchId(data.batches);
      });
    } catch (err) {
      setFreightError(err instanceof Error ? err.message : 'Không tải được đối soát cước');
    } finally {
      setFreightListLoading(false);
    }
  }, []);

  const loadTimelineStats = useCallback(
    async (
      granularity: EmsShippingTimelineGranularity,
      filter: TimelineFilterState = timelineFilter,
    ) => {
      setTimelineLoading(true);
      setTimelineError(null);
      setReceivedTimelineError(null);
      const params = buildTimelineApiParams(granularity, filter);
      const [importResult, receivedResult] = await Promise.allSettled([
        adminShippingAPI.getTimelineStats(params),
        adminShippingAPI.getReceivedTimelineStats(params),
      ]);
      if (importResult.status === 'fulfilled') {
        setTimelineStats(importResult.value);
      } else {
        setTimelineStats(null);
        setTimelineError(
          importResult.reason instanceof Error
            ? importResult.reason.message
            : 'Không tải được thống kê theo đơn nhập',
        );
      }
      if (receivedResult.status === 'fulfilled') {
        setReceivedTimelineStats(receivedResult.value);
        setReceivedTimelineError(null);
      } else {
        setReceivedTimelineStats(null);
        setReceivedTimelineError(
          receivedResult.reason instanceof Error
            ? receivedResult.reason.message
            : 'Không tải được thống kê thực nhận',
        );
      }
      setTimelineLoading(false);
    },
    [timelineFilter],
  );

  const loadOpsStats = useCallback(async (options?: { silent?: boolean }) => {
    const silent = options?.silent ?? false;
    if (!silent) {
      setOpsStatsLoading(true);
      setTimelineLoading(true);
      setOpsStatsError(null);
      setTimelineError(null);
      setReceivedTimelineError(null);
    }
    const timelineParams = buildTimelineApiParams(timelineGranularity, timelineFilter);
    const [opsResult, timelineResult, receivedResult] = await Promise.allSettled([
      adminShippingAPI.getOperationsStats(),
      adminShippingAPI.getTimelineStats(timelineParams),
      adminShippingAPI.getReceivedTimelineStats(timelineParams),
    ]);
    if (opsResult.status === 'fulfilled') {
      setOpsStats(opsResult.value);
      if (!silent) setOpsStatsError(null);
    } else if (!silent) {
      setOpsStats(null);
      setOpsStatsError(
        opsResult.reason instanceof Error ? opsResult.reason.message : 'Không tải được tổng quan vận hành',
      );
    }
    if (timelineResult.status === 'fulfilled') {
      setTimelineStats(timelineResult.value);
      if (!silent) setTimelineError(null);
    } else if (!silent) {
      setTimelineStats(null);
      setTimelineError(
        timelineResult.reason instanceof Error
          ? timelineResult.reason.message
          : 'Không tải được thống kê theo đơn nhập',
      );
    }
    if (receivedResult.status === 'fulfilled') {
      setReceivedTimelineStats(receivedResult.value);
      if (!silent) setReceivedTimelineError(null);
    } else if (!silent) {
      setReceivedTimelineStats(null);
      setReceivedTimelineError(
        receivedResult.reason instanceof Error
          ? receivedResult.reason.message
          : 'Không tải được thống kê thực nhận',
      );
    }
    if (!silent) {
      setOpsStatsLoading(false);
      setTimelineLoading(false);
    }
  }, [timelineFilter, timelineGranularity]);

  const loadOpsBucketRecords = useCallback(
    async (bucket: OpsBucketKey, page: number, context?: TimelineBucketContext | null) => {
      setOpsBucketLoading(true);
      setOpsBucketError(null);
      try {
        const skip = (page - 1) * OPS_LIST_PAGE_SIZE;
        const timelineContext = context === undefined ? timelineBucketContext : context;
        const useTimelineApi = Boolean(timelineContext);
        const axis = timelineContext?.axis ?? 'import';
        const recordsQuery = timelineContext
          ? buildTimelineRecordsQuery(
              timelineGranularity,
              timelineFilter,
              timelineContext,
              axis === 'received' ? receivedTimelineStats?.items : timelineStats?.items,
            )
          : null;
        const data = useTimelineApi
          ? axis === 'received'
            ? await adminShippingAPI.listReceivedTimelineRecords({
                bucket,
                skip,
                limit: OPS_LIST_PAGE_SIZE,
                ...recordsQuery!,
              })
            : await adminShippingAPI.listTimelineRecords({
                bucket,
                skip,
                limit: OPS_LIST_PAGE_SIZE,
                ...recordsQuery!,
              })
          : await adminShippingAPI.listOperationsRecords({
              bucket,
              skip,
              limit: OPS_LIST_PAGE_SIZE,
            });
        setOpsBucketFromTimeline(useTimelineApi);
        setActiveOpsBucket(bucket);
        setOpsBucketLabel(data.bucket_label);
        setOpsBucketRows(data.rows);
        setOpsBucketTotal(data.pagination.filtered_total ?? data.rows.length);
        setOpsBucketPage(page);
      } catch (err) {
        setOpsBucketError(err instanceof Error ? err.message : 'Không tải được danh sách');
        setOpsBucketRows([]);
      } finally {
        setOpsBucketLoading(false);
      }
    },
    [
      timelineBucketContext,
      timelineFilter,
      timelineGranularity,
      timelineStats?.items,
      receivedTimelineStats?.items,
    ],
  );

  const patchShippingRow = useCallback((next: EmsShippingImportRow) => {
    const merge = (row: EmsShippingImportRow) =>
      row.id != null && row.id === next.id ? { ...row, ...next } : row;
    setResult((prev) => (prev?.rows ? { ...prev, rows: prev.rows.map(merge) } : prev));
    setOpsBucketRows((rows) => rows.map(merge));
  }, []);

  const openCodEditModal = useCallback((row: EmsShippingImportRow) => {
    setCodEditTarget(row);
    setCodEditDraft(row.cod_amount != null ? String(Math.round(row.cod_amount)) : '0');
    setCodEditNote(row.cod_edit_note || '');
    setCodEditError(null);
  }, []);

  const submitCodEdit = useCallback(async () => {
    if (codEditTarget?.id == null) return;
    const raw = codEditDraft.trim().toLowerCase().replace(/\s/g, '');
    const isK = raw.endsWith('k');
    const digits = raw.replace(/[^0-9]/g, '');
    if (!digits) {
      setCodEditError('Nhập số tiền COD mới (vd: 760000 hoặc 760k)');
      return;
    }
    const parsed = parseInt(digits, 10) * (isK ? 1000 : 1);
    if (!Number.isFinite(parsed) || parsed < 0) {
      setCodEditError('Số tiền COD không hợp lệ');
      return;
    }
    setCodEditBusy(true);
    setCodEditError(null);
    try {
      const res = await adminCodSettlementAPI.editCod(codEditTarget.id, parsed, codEditNote.trim());
      patchShippingRow(res.row);
      setCodEditTarget(null);
      await loadOpsStats({ silent: true });
      if (activeOpsBucket) await loadOpsBucketRecords(activeOpsBucket, opsBucketPage);
    } catch (err) {
      setCodEditError(err instanceof Error ? err.message : 'Không sửa được số tiền COD.');
    } finally {
      setCodEditBusy(false);
    }
  }, [activeOpsBucket, codEditDraft, codEditNote, codEditTarget, loadOpsBucketRecords, loadOpsStats, opsBucketPage, patchShippingRow]);

  const submitCodFullConfirm = useCallback(async () => {
    if (codFullConfirm?.id == null) return;
    setCodFullConfirmBusy(true);
    setCodFullConfirmError(null);
    try {
      await adminCodSettlementAPI.confirmPaidInFull(codFullConfirm.id);
      setCodFullConfirm(null);
      await loadRecords({ silent: true });
      await loadOpsStats({ silent: true });
      if (activeOpsBucket) await loadOpsBucketRecords(activeOpsBucket, opsBucketPage);
    } catch (err) {
      setCodFullConfirmError(err instanceof Error ? err.message : 'Không xác nhận được.');
    } finally {
      setCodFullConfirmBusy(false);
    }
  }, [activeOpsBucket, codFullConfirm, loadOpsBucketRecords, loadOpsStats, loadRecords, opsBucketPage]);

  const submitCodManualConfirm = useCallback(async () => {
    if (codManualConfirm?.id == null) return;
    setCodManualConfirmBusy(true);
    setCodManualConfirmError(null);
    try {
      await adminCodSettlementAPI.confirmManualPaid(codManualConfirm.id);
      setCodManualConfirm(null);
      await loadRecords({ silent: true });
      await loadOpsStats({ silent: true });
      if (activeOpsBucket) await loadOpsBucketRecords(activeOpsBucket, opsBucketPage);
    } catch (err) {
      setCodManualConfirmError(err instanceof Error ? err.message : 'Không xác nhận được.');
    } finally {
      setCodManualConfirmBusy(false);
    }
  }, [activeOpsBucket, codManualConfirm, loadOpsBucketRecords, loadOpsStats, loadRecords, opsBucketPage]);

  const closeOpsBucketModal = useCallback(() => {
    setActiveOpsBucket(null);
    setTimelineBucketContext(null);
    setOpsBucketFromTimeline(false);
    setOpsBucketRows([]);
    setOpsBucketError(null);
    setOpsBucketPage(1);
  }, []);

  const openOpsBucket = useCallback(
    (bucket: OpsBucketKey, label: string) => {
      setTimelineBucketContext(null);
      setOpsBucketFromTimeline(false);
      setOpsBucketLabel(label);
      setActiveOpsBucket(bucket);
      void loadOpsBucketRecords(bucket, 1, null);
    },
    [loadOpsBucketRecords],
  );

  const openTimelineBucket = useCallback(
    (item: EmsShippingTimelineItem, bucket: OpsBucketKey) => {
      const context: TimelineBucketContext = {
        mode: 'period',
        axis: 'import',
        periodKey: item.period_key,
        periodLabel: item.period_label,
      };
      setTimelineBucketContext(context);
      setOpsBucketFromTimeline(true);
      setOpsBucketLabel(`${TIMELINE_BUCKET_LABELS[bucket]} — ${item.period_label}`);
      setActiveOpsBucket(bucket);
      void loadOpsBucketRecords(bucket, 1, context);
    },
    [loadOpsBucketRecords],
  );

  const openTimelineBucketTotals = useCallback(
    (bucket: OpsBucketKey) => {
      const periodLabel = timelineStats?.filter_label || 'Tổng các kỳ hiển thị';
      const context: TimelineBucketContext = {
        mode: 'range',
        axis: 'import',
        periodLabel,
        recordsParams: buildTimelineRangeRecordsQuery(
          timelineGranularity,
          timelineFilter,
          timelineStats?.items,
        ),
      };
      setTimelineBucketContext(context);
      setOpsBucketFromTimeline(true);
      setOpsBucketLabel(`${TIMELINE_BUCKET_LABELS[bucket]} — ${periodLabel}`);
      setActiveOpsBucket(bucket);
      void loadOpsBucketRecords(bucket, 1, context);
    },
    [loadOpsBucketRecords, timelineFilter, timelineGranularity, timelineStats?.filter_label, timelineStats?.items],
  );

  const openReceivedTimelineBucket = useCallback(
    (item: EmsShippingReceivedTimelineItem, bucket: ReceivedOpsBucketKey) => {
      const context: TimelineBucketContext = {
        mode: 'period',
        axis: 'received',
        periodKey: item.period_key,
        periodLabel: item.period_label,
      };
      setTimelineBucketContext(context);
      setOpsBucketFromTimeline(true);
      setOpsBucketLabel(`${RECEIVED_BUCKET_LABELS[bucket]} — ${item.period_label}`);
      setActiveOpsBucket(bucket);
      void loadOpsBucketRecords(bucket, 1, context);
    },
    [loadOpsBucketRecords],
  );

  const openReceivedTimelineBucketTotals = useCallback(
    (bucket: ReceivedOpsBucketKey) => {
      const periodLabel = receivedTimelineStats?.filter_label || 'Tổng các kỳ hiển thị';
      const context: TimelineBucketContext = {
        mode: 'range',
        axis: 'received',
        periodLabel,
        recordsParams: buildTimelineRangeRecordsQuery(
          timelineGranularity,
          timelineFilter,
          receivedTimelineStats?.items,
        ),
      };
      setTimelineBucketContext(context);
      setOpsBucketFromTimeline(true);
      setOpsBucketLabel(`${RECEIVED_BUCKET_LABELS[bucket]} — ${periodLabel}`);
      setActiveOpsBucket(bucket);
      void loadOpsBucketRecords(bucket, 1, context);
    },
    [
      loadOpsBucketRecords,
      timelineFilter,
      timelineGranularity,
      receivedTimelineStats?.filter_label,
      receivedTimelineStats?.items,
    ],
  );

  const opsBucketTotalPages = Math.max(1, Math.ceil(opsBucketTotal / OPS_LIST_PAGE_SIZE));

  const stopTrackingPoll = useCallback(() => {
    if (trackingPollRef.current) {
      clearInterval(trackingPollRef.current);
      trackingPollRef.current = null;
    }
  }, []);

  const trackingPollInFlightRef = useRef(false);

  const startTrackingPoll = useCallback(
    (jobId: string) => {
      stopTrackingPoll();
      trackingLastProcessedRef.current = 0;
      if (typeof window !== 'undefined') {
        sessionStorage.setItem(EMS_TRACKING_JOB_STORAGE_KEY, jobId);
      }
      const poll = async () => {
        if (trackingPollInFlightRef.current) return;
        trackingPollInFlightRef.current = true;
        try {
          const job = await adminShippingAPI.getEmsTrackingRefreshJob(jobId);
          setTrackingJob(job);
          if (job.processed !== trackingLastProcessedRef.current) {
            trackingLastProcessedRef.current = job.processed;
            void loadOpsStats({ silent: true });
            void loadRecords({ silent: true });
          }
          if (job.status === 'completed' || job.status === 'failed') {
            stopTrackingPoll();
            if (typeof window !== 'undefined') {
              sessionStorage.removeItem(EMS_TRACKING_JOB_STORAGE_KEY);
            }
            await loadRecords({ silent: true });
            await loadOpsStats({ silent: true });
          }
        } catch {
          /* thử lại lần poll sau */
        } finally {
          trackingPollInFlightRef.current = false;
        }
      };
      void poll();
      trackingPollRef.current = setInterval(() => void poll(), 4000);
    },
    [loadOpsStats, loadRecords, stopTrackingPoll],
  );

  const runEmsTrackingRefresh = useCallback(
    async (payload: {
      ids?: number[];
      q?: string;
      sync_status?: string;
      non_terminal_only?: boolean;
    }) => {
      setRefreshingEms(true);
      setError(null);
      try {
        const data = await adminShippingAPI.enqueueEmsTrackingRefresh(payload);
        if (data.job_id) {
          startTrackingPoll(data.job_id);
        } else if (data.queued === 0 && payload.non_terminal_only) {
          setError(null);
        } else {
          setError(data.message || 'Không khởi chạy được tra EMS.');
        }
      } catch (err) {
        setError(err instanceof Error ? err.message : 'Không thể tra lại EMS');
      } finally {
        setRefreshingEms(false);
      }
    },
    [startTrackingPoll],
  );

  const refreshEmsRow = useCallback(
    (row: EmsShippingImportRow) => {
      if (row.id == null) return;
      void runEmsTrackingRefresh({ ids: [row.id] });
    },
    [runEmsTrackingRefresh],
  );

  const resumeTrackingJob = useCallback(async () => {
    if (!trackingJob?.job_id) return;
    setTrackingResumeLoading(true);
    setError(null);
    try {
      const job = await adminShippingAPI.resumeEmsTrackingRefreshJob(trackingJob.job_id);
      setTrackingJob(job);
      if (job.resume_ok) {
        startTrackingPoll(job.job_id);
      } else {
        setError(job.resume_message || 'Không thể tiếp tục job tra EMS trên server.');
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Không thể tiếp tục job tra EMS');
    } finally {
      setTrackingResumeLoading(false);
    }
  }, [startTrackingPoll, trackingJob?.job_id]);

  useEffect(() => () => stopTrackingPoll(), [stopTrackingPoll]);

  useEffect(() => {
    if (typeof window === 'undefined') return;
    const savedJobId = sessionStorage.getItem(EMS_TRACKING_JOB_STORAGE_KEY);
    if (savedJobId) {
      startTrackingPoll(savedJobId);
      return;
    }
    void (async () => {
      try {
        const active = await adminShippingAPI.getActiveEmsTrackingRefreshJob();
        if (active?.job_id) {
          startTrackingPoll(active.job_id);
        }
      } catch {
        /* backend cũ hoặc chưa có job — bỏ qua */
      }
    })();
  }, [startTrackingPoll]);

  useEffect(() => {
    void loadRecords();
    void loadEmsImportBatches();
    void loadCodSettlements();
    void loadFreightSettlements();
    void loadOpsStats();
  }, [loadRecords, loadEmsImportBatches, loadCodSettlements, loadFreightSettlements, loadOpsStats]);

  const selectTimelineGranularity = useCallback(
    (granularity: EmsShippingTimelineGranularity) => {
      const nextFilter = { ...EMPTY_TIMELINE_FILTER };
      setTimelineGranularity(granularity);
      setTimelineFilter(nextFilter);
      setTimelineMonthPick('');
      void loadTimelineStats(granularity, nextFilter);
    },
    [loadTimelineStats],
  );

  const applyTimelinePreset = useCallback(
    (preset: EmsShippingTimelinePreset) => {
      const nextFilter: TimelineFilterState = { ...EMPTY_TIMELINE_FILTER, preset };
      setTimelineFilter(nextFilter);
      setTimelineMonthPick('');
      void loadTimelineStats(timelineGranularity, nextFilter);
    },
    [loadTimelineStats, timelineGranularity],
  );

  const applyTimelineDateRange = useCallback(
    (dateFrom: string, dateTo: string) => {
      const nextFilter: TimelineFilterState = {
        ...EMPTY_TIMELINE_FILTER,
        dateFrom,
        dateTo: dateTo || dateFrom,
      };
      setTimelineFilter(nextFilter);
      void loadTimelineStats(timelineGranularity, nextFilter);
    },
    [loadTimelineStats, timelineGranularity],
  );

  const applyTimelineYear = useCallback(
    (year: string) => {
      const nextFilter: TimelineFilterState = { ...EMPTY_TIMELINE_FILTER, year };
      setTimelineFilter(nextFilter);
      void loadTimelineStats('year', nextFilter);
    },
    [loadTimelineStats],
  );

  const clearTimelineFilter = useCallback(() => {
    const nextFilter = { ...EMPTY_TIMELINE_FILTER };
    setTimelineFilter(nextFilter);
    setTimelineMonthPick('');
    void loadTimelineStats(timelineGranularity, nextFilter);
  }, [loadTimelineStats, timelineGranularity]);

  const applyFilter = useCallback((next: FilterKey) => {
    setFilter(next);
    setListPage(1);
    setSelectedKeys(new Set());
  }, []);

  const submitSearch = useCallback(
    (e?: FormEvent) => {
      e?.preventDefault();
      const next = searchInput.trim();
      setAppliedSearch(next);
      setListPage(1);
      setSelectedKeys(new Set());
      if (next) {
        void runEmsTrackingRefresh({ q: next, non_terminal_only: true });
      }
    },
    [runEmsTrackingRefresh, searchInput],
  );

  const clearSearch = useCallback(() => {
    setSearchInput('');
    setAppliedSearch('');
    setListPage(1);
    setSelectedKeys(new Set());
  }, []);

  const pageRows = result?.rows ?? [];

  const listPagination = result?.pagination;
  const filteredTotal = listPagination?.filtered_total ?? pageRows.length;
  const totalRows = listPagination?.total ?? result?.summary.total_rows ?? 0;
  const totalPages = Math.max(1, Math.ceil(filteredTotal / listPageSize));
  const displayFrom = filteredTotal === 0 ? 0 : (listPage - 1) * listPageSize + 1;
  const displayTo = Math.min(listPage * listPageSize, filteredTotal);

  const pageKeyList = useMemo(() => pageRows.map(rowKey), [pageRows]);

  const allPageSelected =
    pageKeyList.length > 0 && pageKeyList.every((key) => selectedKeys.has(key));

  const somePageSelected = pageKeyList.some((key) => selectedKeys.has(key));

  const selectedRecordIds = useMemo(
    () =>
      pageRows
        .filter((row) => selectedKeys.has(rowKey(row)) && row.id != null)
        .map((row) => row.id as number),
    [pageRows, selectedKeys],
  );

  const runManualEmsRefresh = useCallback(() => {
    if (selectedRecordIds.length > 0) {
      void runEmsTrackingRefresh({ ids: selectedRecordIds });
      return;
    }
    if (appliedSearch.trim()) {
      void runEmsTrackingRefresh({ q: appliedSearch.trim() });
      return;
    }
    if (filter !== 'all') {
      void runEmsTrackingRefresh({ sync_status: filter });
      return;
    }
    setError('Chọn dòng, nhập mã tra cứu, hoặc chọn bộ lọc trạng thái trước khi tra EMS.');
  }, [appliedSearch, filter, runEmsTrackingRefresh, selectedRecordIds]);

  const activeEmsImportBatch = useMemo(() => {
    if (!emsImportBatches?.batches.length) return null;
    if (selectedEmsImportBatchId != null) {
      return (
        emsImportBatches.batches.find((b) => b.id === selectedEmsImportBatchId) ??
        emsImportBatches.batches[0]
      );
    }
    return emsImportBatches.batches[0];
  }, [emsImportBatches, selectedEmsImportBatchId]);

  const activeEmsImportReport = activeEmsImportBatch?.import_report ?? null;

  const activeCodBatch = useMemo(() => {
    if (!codResult?.batches.length) return null;
    const fallback = codResult.batches[0];
    if (selectedBatchId != null) {
      return codResult.batches.find((b) => b.id === selectedBatchId) ?? fallback;
    }
    return fallback;
  }, [codResult, selectedBatchId]);

  const filteredCodRows = useMemo(() => {
    if (!activeCodBatch) return [];
    if (codFilter === 'all') return activeCodBatch.rows;
    return activeCodBatch.rows.filter((row) => row.reconcile_status === codFilter);
  }, [activeCodBatch, codFilter]);

  const codSummary = useMemo(() => {
    if (activeCodBatch) {
      return {
        total_rows: activeCodBatch.total_rows,
        matched: activeCodBatch.matched_count,
        amount_mismatch: activeCodBatch.amount_mismatch_count,
        record_not_found: activeCodBatch.record_not_found_count,
        parse_error: activeCodBatch.parse_error_count,
        total_paid_amount: activeCodBatch.total_paid_amount,
        total_db_cod_amount: activeCodBatch.total_db_cod_amount,
        total_amount_difference: activeCodBatch.total_amount_difference,
      };
    }
    return codResult?.summary ?? null;
  }, [activeCodBatch, codResult]);

  const activeFreightBatch = useMemo(() => {
    if (!freightResult?.batches.length) return null;
    const fallback = freightResult.batches[0];
    if (selectedFreightBatchId != null) {
      return freightResult.batches.find((b) => b.id === selectedFreightBatchId) ?? fallback;
    }
    return fallback;
  }, [freightResult, selectedFreightBatchId]);

  const filteredFreightRows = useMemo(() => {
    if (!activeFreightBatch) return [];
    if (freightFilter === 'all') return activeFreightBatch.rows;
    return activeFreightBatch.rows.filter((row) => row.reconcile_status === freightFilter);
  }, [activeFreightBatch, freightFilter]);

  const freightSummary = useMemo(() => {
    if (activeFreightBatch) {
      return {
        total_rows: activeFreightBatch.total_rows,
        settled: activeFreightBatch.settled_count,
        already_settled: activeFreightBatch.already_settled_count,
        record_not_found: activeFreightBatch.record_not_found_count,
        parse_error: activeFreightBatch.parse_error_count,
        high_fee_warning_count: activeFreightBatch.high_fee_warning_count,
        total_freight_amount: activeFreightBatch.total_freight_amount,
      };
    }
    return freightResult?.summary ?? null;
  }, [activeFreightBatch, freightResult]);

  const codListCollapseSummary = useMemo(() => {
    const n = codResult?.batches.length ?? 0;
    if (!n) return '';
    if (activeCodBatch) {
      return `${n} đợt đã lưu · đang xem: ${formatCodBatchSummaryLine(activeCodBatch)}`;
    }
    return `${n} đợt đối soát COD đã lưu`;
  }, [codResult?.batches.length, activeCodBatch]);

  const freightListCollapseSummary = useMemo(() => {
    const n = freightResult?.batches.length ?? 0;
    if (!n) return '';
    if (activeFreightBatch) {
      return `${n} đợt đã lưu · đang xem: ${formatFreightBatchSummaryLine(activeFreightBatch)}`;
    }
    return `${n} đợt đối soát cước đã lưu`;
  }, [freightResult?.batches.length, activeFreightBatch]);

  const runImport = useCallback(async () => {
    if (!file) {
      setError('Chọn file Excel trước.');
      return;
    }
    setLoading(true);
    setError(null);
    setDeleteConfirmKeys(null);
    try {
      const data = await adminShippingAPI.importEmsExcel(file);
      setListPage(1);
      setFilter('all');
      setSearchInput('');
      setAppliedSearch('');
      setSelectedKeys(new Set());
      setResult(data);
      if (data.batches?.length) {
        setEmsImportBatches({ ok: true, batches: data.batches, import_batch: data.import_batch ?? data.batches[0] });
        setSelectedEmsImportBatchId(data.import_batch?.id ?? data.batches[0]?.id ?? null);
      } else {
        await loadEmsImportBatches();
      }
      setImportReportListExpanded(true);
      setEmsTableExpanded(true);
      if (data.tracking_refresh_job_id) {
        startTrackingPoll(data.tracking_refresh_job_id);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Import thất bại');
    } finally {
      setLoading(false);
    }
  }, [file, loadEmsImportBatches, startTrackingPoll]);

  const runCodImport = useCallback(async () => {
    if (!codFile) {
      setCodError('Chọn file đối soát COD trước.');
      return;
    }
    setCodLoading(true);
    setCodError(null);
    try {
      const data = await adminCodSettlementAPI.importExcel(codFile);
      setCodResult(data);
      setSelectedBatchId(data.import_batch?.id ?? latestSettlementBatchId(data.batches));
      setCodFilter('all');
      setCodListExpanded(true);
      await loadRecords();
      await loadOpsStats();
    } catch (err) {
      setCodError(err instanceof Error ? err.message : 'Import đối soát COD thất bại');
    } finally {
      setCodLoading(false);
    }
  }, [codFile, loadRecords, loadOpsStats]);

  const runShopReturnConfirm = useCallback(async () => {
    const text = shopReturnText.trim();
    if (!text && !shopReturnFile) {
      setShopReturnError('Nhập mã EMS hoặc mã tham chiếu, hoặc chọn file Excel.');
      return;
    }
    if (!shopReturnFile && (shopReturnPreview?.confirmable_count ?? 0) < 1) {
      setShopReturnError(
        'Không có đơn nào «Có thể xác nhận». Cần EMS đã báo đơn hoàn và shop chưa xác nhận đã nhận hàng.',
      );
      return;
    }
    setShopReturnLoading(true);
    setShopReturnError(null);
    try {
      let data: ShopReturnConfirmResult;
      if (shopReturnFile) {
        data = await adminShippingAPI.confirmShopReturnsExcel(shopReturnFile);
      } else {
        data = await adminShippingAPI.confirmShopReturns({ text });
      }
      setShopReturnResult(data);
      setShopReturnPreview(null);
      setShopReturnListExpanded(true);
      if (data.confirmed_count > 0) {
        await loadRecords({ silent: true });
        await loadOpsStats();
      }
    } catch (err) {
      setShopReturnError(err instanceof Error ? err.message : 'Xác nhận hoàn thất bại');
    } finally {
      setShopReturnLoading(false);
    }
  }, [shopReturnFile, shopReturnText, shopReturnPreview, loadRecords, loadOpsStats]);

  const shopReturnPreviewTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const shopReturnDisplayRows = shopReturnPreview?.rows?.length
    ? shopReturnPreview.rows
    : shopReturnResult?.rows ?? [];

  const runReturnWarehouseLookup = useCallback(async (skuOverride?: string) => {
    const rawInput = (skuOverride ?? returnWhSkuInput).trim();
    const sku = normalizeWarehouseSkuFromEmsLabel(rawInput);
    if (sku && sku !== returnWhSkuInput.trim()) setReturnWhSkuInput(sku);
    if (!sku) {
      setReturnWhLookupError('Nhập mã SKU (vd. H0723 hoặc H0723/40/3).');
      return;
    }
    setReturnWhLookupLoading(true);
    setReturnWhLookupError(null);
    setReturnWhIntakeResult(null);
    setReturnWhIntakeError(null);
    setReturnWhSize('');
    setReturnWhColor('');
    setReturnWhColorName('');
    try {
      const data = await adminShippingAPI.returnWarehouseLookup(sku);
      const localSeg = parseListingSourceSkuSegments(sku);
      const colorImageIndex =
        data.parsed_color_image_index ?? localSeg?.colorImageIndex ?? null;
      const onlyColorIndex =
        colorImageIndex != null && localSeg?.colorImageIndex != null && !localSeg?.size;
      const parsedSize = onlyColorIndex
        ? null
        : (data.parsed_size?.trim() || localSeg?.size || '').trim() || null;

      const colors = [...(data.colors || [])];
      if (colorImageIndex != null && !colors.some((c) => c.key === `idx:${colorImageIndex}`)) {
        colors.unshift({
          key: `idx:${colorImageIndex}`,
          name: `Ảnh màu #${colorImageIndex} (1688)`,
          image: null,
          color_index: colorImageIndex,
        });
      }
      const sizes = (data.sizes || []).filter((s) => {
        if (onlyColorIndex && String(colorImageIndex) === s.trim()) return false;
        return true;
      });

      setReturnWhLookup({
        ...data,
        colors,
        sizes,
        parsed_size: parsedSize,
        parsed_color_image_index: colorImageIndex,
        parsed_color_key:
          colorImageIndex != null
            ? `idx:${colorImageIndex}`
            : data.parsed_color_key,
      });

      const sizeMatch =
        parsedSize && sizes.find((s) => s.toUpperCase() === parsedSize.toUpperCase());
      const colorKey =
        colorImageIndex != null
          ? `idx:${colorImageIndex}`
          : data.colors.find((c) => c.key === data.parsed_color_key)?.key ??
            data.colors[0]?.key ??
            '';
      const firstColorRow = colors.find((c) => c.key === colorKey) ?? colors[0];
      setReturnWhColor(colorKey);
      setReturnWhColorName(firstColorRow?.name?.trim() || 'Như ảnh');
      if (firstColorRow?.image) setReturnWhColorImage(firstColorRow.image);
      else if (colorImageIndex != null) setReturnWhColorImage('');

      const noSizeDefault =
        colorImageIndex != null && !parsedSize && !localSeg?.size;
      setReturnWhNoSize(noSizeDefault);
      if (noSizeDefault) {
        setReturnWhSize('');
      } else if (parsedSize) {
        setReturnWhSize(sizeMatch || parsedSize);
      } else {
        setReturnWhSize(sizes[0] ?? '');
      }
      setReturnWhQty(1);
      if (data.needs_parent_publish && !data.parent) {
        setReturnWhChineseName('');
        setReturnWhPrice('');
        if (!firstColorRow?.image) setReturnWhColorImage('');
      }
    } catch (err) {
      setReturnWhLookup(null);
      setReturnWhLookupError(err instanceof Error ? err.message : 'Không tra cứu được SKU');
    } finally {
      setReturnWhLookupLoading(false);
    }
  }, [returnWhSkuInput]);

  const syncWarehouseFromShopReturn = useCallback(
    async (token: string, preview: ShopReturnConfirmResult | null) => {
      const code = token.trim();
      if (code.length < 3) return;

      const whRows = (preview?.rows ?? []).filter((r) => r.can_show_warehouse || r.can_confirm);
      let sku: string | null = null;

      if (whRows.length) {
        const target = whRows[whRows.length - 1];
        const preset = target.warehouse_sku?.trim();
        if (preset) sku = normalizeWarehouseSkuFromEmsLabel(preset);
      }

      if (!sku) {
        try {
          const res = await adminShippingAPI.resolveReturnWarehouseSku(code);
          if (res.sku?.trim()) {
            sku = normalizeWarehouseSkuFromEmsLabel(res.sku);
          } else if (res.message?.trim()) {
            setReturnWhLookupError(res.message.trim());
          }
        } catch {
          /* thử mã kho trực tiếp */
        }
      }

      if (!sku) {
        const direct = normalizeWarehouseSkuFromEmsLabel(code);
        if (direct && (direct.includes('/') || /^[A-Za-z]?\d{4,}/.test(direct))) {
          sku = direct;
        }
      }

      if (!sku) return;

      setReturnWhSkuInput(sku);
      setReturnWhLookupError(null);
      await runReturnWarehouseLookup(sku);
    },
    [runReturnWarehouseLookup],
  );

  const syncWarehouseFromShopReturnRef = useRef(syncWarehouseFromShopReturn);
  syncWarehouseFromShopReturnRef.current = syncWarehouseFromShopReturn;

  useEffect(() => {
    const text = shopReturnText.trim();
    if (!text || shopReturnFile) {
      setShopReturnPreview(null);
      setShopReturnPreviewError(null);
      return;
    }

    const token = lastShopReturnToken(text);
    if (token.length < 3) {
      setShopReturnPreview(null);
      setShopReturnPreviewError(null);
      return;
    }

    if (shopReturnPreviewTimerRef.current) clearTimeout(shopReturnPreviewTimerRef.current);
    shopReturnPreviewTimerRef.current = setTimeout(() => {
      void (async () => {
        setShopReturnPreviewLoading(true);
        setShopReturnPreviewError(null);
        try {
          const data = await adminShippingAPI.previewShopReturns({ text });
          setShopReturnPreview(data);
          setShopReturnListExpanded(true);
          await syncWarehouseFromShopReturnRef.current(token, data);
        } catch (err) {
          setShopReturnPreview(null);
          setShopReturnPreviewError(
            err instanceof Error ? err.message : 'Không tra cứu được mã — thử lại',
          );
        } finally {
          setShopReturnPreviewLoading(false);
        }
      })();
    }, 400);

    return () => {
      if (shopReturnPreviewTimerRef.current) clearTimeout(shopReturnPreviewTimerRef.current);
    };
  }, [shopReturnText, shopReturnFile]);

  const returnWhIntakeGate = useMemo(() => {
    if (!returnWhLookup) {
      return { can: false, reason: 'Tra cứu SKU trước.' };
    }
    const needsPublish = Boolean(returnWhLookup.needs_parent_publish && !returnWhLookup.parent);
    const selectedColor = returnWhLookup.colors.find((c) => c.key === returnWhColor);
    const colorIdxFromUi =
      returnWhLookup.parsed_color_image_index ??
      selectedColor?.color_index ??
      (returnWhColor.startsWith('idx:')
        ? parseInt(returnWhColor.split(':')[1] || '', 10)
        : null);
    const hasColorIdx = colorIdxFromUi != null && Number.isFinite(colorIdxFromUi);
    const skuNorm = normalizeWarehouseSkuFromEmsLabel(returnWhSkuInput);
    const hasWhPath = Boolean(
      skuNorm.includes('/') || returnWhLookup.warehouse_product_id?.trim(),
    );
    const sizeOk = returnWhNoSize || Boolean(returnWhSize.trim()) || hasColorIdx || hasWhPath;
    if (!sizeOk) {
      return {
        can: false,
        reason:
          'Chọn size, bật «Không có size», hoặc tra mã có ô ảnh màu (vd. A757876600366/4).',
      };
    }
    if (needsPublish && (!returnWhChineseName.trim() || !returnWhPrice.trim())) {
      const missing: string[] = [];
      if (!returnWhChineseName.trim()) missing.push('tên tiếng Trung');
      if (!returnWhPrice.trim()) missing.push('giá list');
      return { can: false, reason: `Nhập ${missing.join(' và ')}.` };
    }
    return { can: true, reason: null as string | null };
  }, [
    returnWhLookup,
    returnWhSkuInput,
    returnWhSize,
    returnWhNoSize,
    returnWhChineseName,
    returnWhPrice,
    returnWhColor,
  ]);

  const runReturnWarehouseIntake = useCallback(async () => {
    if (!returnWhLookup) {
      setReturnWhIntakeError('Tra cứu SKU trước khi nhập kho.');
      return;
    }
    const needsPublish = Boolean(returnWhLookup.needs_parent_publish && !returnWhLookup.parent);
    const chinese = returnWhChineseName.trim();
    const priceRaw = returnWhPrice.trim().replace(/[^\d.]/g, '');
    const price = parseFloat(priceRaw);
    if (needsPublish) {
      if (!chinese) {
        setReturnWhIntakeError('Nhập tên tiếng Trung.');
        return;
      }
      if (!Number.isFinite(price) || price <= 0) {
        setReturnWhIntakeError('Nhập giá list hợp lệ (VNĐ).');
        return;
      }
    }
    const skuNorm = normalizeWarehouseSkuFromEmsLabel(returnWhSkuInput);
    const selectedColor = returnWhLookup.colors.find((c) => c.key === returnWhColor);
    const colorIdxFromUi =
      returnWhLookup.parsed_color_image_index ??
      selectedColor?.color_index ??
      (returnWhColor.startsWith('idx:')
        ? parseInt(returnWhColor.split(':')[1] || '', 10)
        : null);
    const colorIdxOk = colorIdxFromUi != null && Number.isFinite(colorIdxFromUi);
    let whProductId =
      (skuNorm.includes('/') ? skuNorm : '') ||
      returnWhLookup.warehouse_product_id?.trim() ||
      '';
    const noSizeOk =
      returnWhNoSize ||
      colorIdxOk ||
      Boolean(returnWhLookup.parsed_color_image_index != null);
    if (
      returnWhNoSize &&
      colorIdxOk &&
      !whProductId &&
      returnWhLookup.listing_source
    ) {
      whProductId = `${returnWhLookup.base_sku}/${colorIdxFromUi}`;
    }
    if (!whProductId && !returnWhSize.trim() && !noSizeOk) {
      setReturnWhIntakeError(
        'Chọn size, bật «Không có size», hoặc nhập mã kho đầy đủ (vd. A757876600366/4).',
      );
      return;
    }
    setReturnWhIntakeLoading(true);
    setReturnWhIntakeError(null);
    const colorImage =
      returnWhColorImage.trim() || selectedColor?.image?.trim() || null;
    const colorLabel = returnWhColorName.trim() || selectedColor?.name?.trim() || 'Như ảnh';
    try {
      const result = await adminShippingAPI.returnWarehouseIntake({
        sku: returnWhLookup.base_sku,
        warehouse_product_id: whProductId || null,
        color: returnWhColor || null,
        color_label: colorLabel,
        color_index: colorIdxOk ? Number(colorIdxFromUi) : null,
        color_image: colorImage,
        size: returnWhNoSize ? '' : returnWhSize.trim(),
        quantity: returnWhQty,
        chinese_name: needsPublish ? chinese : null,
        price: needsPublish ? price : null,
      });
      setReturnWhIntakeResult(result);
      const refreshed = await adminShippingAPI.returnWarehouseLookup(returnWhSkuInput.trim());
      setReturnWhLookup(refreshed);
    } catch (err) {
      setReturnWhIntakeError(err instanceof Error ? err.message : 'Nhập kho thất bại');
    } finally {
      setReturnWhIntakeLoading(false);
    }
  }, [
    returnWhLookup,
    returnWhSkuInput,
    returnWhColor,
    returnWhColorName,
    returnWhColorImage,
    returnWhChineseName,
    returnWhPrice,
    returnWhSize,
    returnWhQty,
    returnWhNoSize,
  ]);

  const runFreightImport = useCallback(async () => {
    if (!freightFile) {
      setFreightError('Chọn file đối soát cước trước.');
      return;
    }
    setFreightLoading(true);
    setFreightError(null);
    try {
      const data = await adminFreightSettlementAPI.importExcel(freightFile);
      setFreightResult(data);
      setSelectedFreightBatchId(data.import_batch?.id ?? latestSettlementBatchId(data.batches));
      setFreightFilter('all');
      setFreightListExpanded(true);
      await loadRecords();
      await loadOpsStats();
    } catch (err) {
      setFreightError(err instanceof Error ? err.message : 'Import đối soát cước thất bại');
    } finally {
      setFreightLoading(false);
    }
  }, [freightFile, loadRecords, loadOpsStats]);

  const toggleRow = (key: string, checked: boolean) => {
    setSelectedKeys((prev) => {
      const next = new Set(prev);
      if (checked) next.add(key);
      else next.delete(key);
      return next;
    });
  };

  const toggleAllFiltered = () => {
    setSelectedKeys((prev) => {
      const next = new Set(prev);
      if (allPageSelected) {
        pageKeyList.forEach((key) => next.delete(key));
      } else {
        pageKeyList.forEach((key) => next.add(key));
      }
      return next;
    });
  };

  const requestDelete = (keys: string[]) => {
    if (!keys.length) return;
    setDeleteConfirmKeys(keys);
  };

  const confirmDelete = async () => {
    if (!deleteConfirmKeys?.length) {
      setDeleteConfirmKeys(null);
      return;
    }
    const ids = deleteConfirmKeys
      .map((key) => Number(key))
      .filter((id) => Number.isFinite(id) && id > 0);
    if (!ids.length) {
      setError('Không xác định được dòng cần xóa. Tải lại trang và thử lại.');
      setDeleteConfirmKeys(null);
      return;
    }

    setDeleting(true);
    setError(null);
    try {
      await adminShippingAPI.deleteEmsRecords(ids);
      setDeleteConfirmKeys(null);
      setSelectedKeys(new Set());
      await loadRecords();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Xóa thất bại');
    } finally {
      setDeleting(false);
    }
  };

  const deletePreviewRows = useMemo(() => {
    if (!result || !deleteConfirmKeys?.length) return [];
    const keySet = new Set(deleteConfirmKeys);
    return result.rows.filter((row) => keySet.has(rowKey(row)));
  }, [result, deleteConfirmKeys]);

  const openOrderStatusModal = useCallback(async (row: EmsShippingImportRow) => {
    if (!row.order_id && !row.order_code?.trim()) {
      setOrderStatusModal({
        row,
        loading: false,
        error: 'Dòng này không có mã đơn shop (DHxxx).',
        order: null,
        timeline: null,
      });
      return;
    }

    setOrderStatusModal({ row, loading: true, error: null, order: null, timeline: null });
    try {
      let order: AdminOrder | null = null;
      let timeline: Awaited<ReturnType<typeof adminOrderAPI.getOrderShipmentTimeline>> | null = null;

      if (row.order_id) {
        timeline = await adminOrderAPI.getOrderShipmentTimeline(row.order_id);
        const code = (timeline.order_code || row.order_code || '').trim();
        if (code) {
          try {
            order = await adminOrderAPI.lookupOrderByCode(code);
          } catch {
            /* timeline vẫn hiển thị được */
          }
        }
      } else {
        order = await adminOrderAPI.lookupOrderByCode(row.order_code!);
        timeline = await adminOrderAPI.getOrderShipmentTimeline(order.id);
      }

      setOrderStatusModal({
        row,
        loading: false,
        error: null,
        order,
        timeline,
      });
    } catch (err) {
      const msg = err instanceof Error ? err.message : 'Không tải được trạng thái đơn';
      const code = row.order_code?.trim();
      const friendly =
        /404|không tìm thấy/i.test(msg) && code
          ? `Mã ${code} có trên file EMS nhưng không có đơn tương ứng trên 188.com.vn — kiểm tra import hoặc đơn đã bị xóa.`
          : msg;
      setOrderStatusModal({
        row,
        loading: false,
        error: friendly,
        order: null,
        timeline: null,
      });
    }
  }, []);

  const showTable = result != null;

  return (
    <div className="max-w-7xl mx-auto px-4 sm:px-6 py-6 space-y-6">
      <div>
        <p className="text-sm text-gray-500">
          <Link href="/admin/orders" className="text-emerald-700 hover:underline">
            ← Đơn hàng
          </Link>
        </p>
        <h1 className="text-2xl font-bold text-gray-900 mt-2">Quản lý vận chuyển EMS</h1>
        <p className="mt-1 text-sm text-gray-600">
          Import file <strong>gui ems.xlsx</strong>: cột <strong>D</strong> mã tham chiếu, cột <strong>J</strong> tên người nhận
          (tách <code>DHxxx</code>), cột <strong>P (TONG_TIEN_THU_HO)</strong> tổng tiền thu hộ.
          Khi khớp mã đơn shop, timeline cập nhật <strong>「Shop đã gửi EMS giao hàng」</strong>.
        </p>
      </div>

      <section className="bg-white border border-gray-200 rounded-xl p-4 sm:p-5 shadow-sm">
        <h2 className="text-base font-semibold text-gray-900">Tra cứu vận đơn</h2>
        <p className="mt-1 text-sm text-gray-500">
          Tìm theo <strong>mã đơn shop</strong> (DH/DC), <strong>số điện thoại</strong> (có hoặc không số 0 đầu),{' '}
          <strong>mã tham chiếu</strong> (cột A file EMS), <strong>mã EMS</strong> hoặc mã vận đơn đã lưu trên đơn shop.
          Nếu đơn <strong>chưa giao / chưa thu COD xong</strong>, hệ thống tự tra EMS ngay.
        </p>
        <form onSubmit={submitSearch} className="mt-3 flex flex-col sm:flex-row gap-2">
          <input
            type="search"
            value={searchInput}
            onChange={(e) => setSearchInput(e.target.value)}
            placeholder="VD: 0369597965, DH033, H19052609, EH044086535VN…"
            className="flex-1 rounded-lg border border-gray-300 px-3 py-2.5 text-sm focus:border-emerald-500 focus:ring-2 focus:ring-emerald-100"
            aria-label="Tra cứu mã đơn, số điện thoại hoặc mã EMS"
          />
          <div className="flex gap-2 shrink-0">
            <button
              type="submit"
              disabled={listLoading || refreshingEms}
              className="rounded-lg bg-emerald-600 px-4 py-2.5 text-sm font-medium text-white hover:bg-emerald-700 disabled:opacity-50"
            >
              {refreshingEms && appliedSearch === searchInput.trim() ? 'Đang tra EMS…' : 'Tra cứu'}
            </button>
            {appliedSearch ? (
              <button
                type="button"
                onClick={() => void runEmsTrackingRefresh({ q: appliedSearch })}
                disabled={refreshingEms || listLoading}
                className="rounded-lg border border-indigo-200 bg-indigo-50 px-4 py-2.5 text-sm font-medium text-indigo-800 hover:bg-indigo-100 disabled:opacity-50"
              >
                Tra lại EMS
              </button>
            ) : null}
            {appliedSearch ? (
              <button
                type="button"
                onClick={clearSearch}
                disabled={listLoading}
                className="rounded-lg border border-gray-300 bg-white px-4 py-2.5 text-sm font-medium text-gray-700 hover:bg-gray-50 disabled:opacity-50"
              >
                Xóa lọc
              </button>
            ) : null}
          </div>
        </form>
        {appliedSearch ? (
          <div className="mt-4 border-t border-gray-100 pt-4">
            {listLoading && !result ? (
              <p className="text-sm text-gray-500 py-2">
                Đang tra cứu «{appliedSearch}»{refreshingEms ? ' và kiểm tra EMS mới nhất…' : '…'}
              </p>
            ) : pageRows.length === 0 ? (
              <div className="rounded-lg bg-gray-50 border border-gray-200 px-4 py-3 text-sm text-gray-600">
                Không tìm thấy dòng nào khớp <strong className="font-mono text-gray-900">{appliedSearch}</strong>.
              </div>
            ) : (
              <div className="space-y-3">
                <p className="text-sm text-gray-700">
                  <strong>{filteredTotal}</strong> kết quả cho{' '}
                  <strong className="font-mono text-emerald-800">{appliedSearch}</strong>
                  {filteredTotal > EMS_SEARCH_PREVIEW_LIMIT
                    ? ` · hiển thị ${EMS_SEARCH_PREVIEW_LIMIT} dòng đầu`
                    : null}
                </p>
                {pageRows.slice(0, EMS_SEARCH_PREVIEW_LIMIT).map((row) => (
                  <EmsSearchResultCard
                    key={rowKey(row)}
                    row={row}
                    onViewStatus={(r) => void openOrderStatusModal(r)}
                    onRefresh={refreshEmsRow}
                    refreshing={refreshingEms}
                    onConfirmCodFull={(r) => {
                      setCodFullConfirmError(null);
                      setCodFullConfirm(r);
                    }}
                    onCodReasonSaved={patchShippingRow}
                    onConfirmCodManual={(r) => {
                      setCodManualConfirmError(null);
                      setCodManualConfirm(r);
                    }}
                    onEditCod={openCodEditModal}
                  />
                ))}
                {filteredTotal > EMS_SEARCH_PREVIEW_LIMIT ? (
                  <p className="text-sm text-gray-500">
                    Còn {filteredTotal - EMS_SEARCH_PREVIEW_LIMIT} dòng — xem trong{' '}
                    <a href="#ems-shipping-table" className="text-emerald-700 hover:underline font-medium">
                      bảng vận chuyển bên dưới
                    </a>
                    .
                  </p>
                ) : null}
              </div>
            )}
          </div>
        ) : null}
      </section>

      <section className="bg-white border border-gray-200 rounded-xl p-5 shadow-sm space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2 className="text-lg font-semibold text-gray-900">Tổng quan vận hành</h2>
          <button
            type="button"
            onClick={() => void loadOpsStats()}
            disabled={opsStatsLoading}
            className="text-sm text-emerald-700 hover:underline disabled:opacity-50"
          >
            Làm mới
          </button>
        </div>
        {opsStatsLoading && !opsStats ? (
          <p className="text-sm text-gray-500 py-4 text-center">Đang tải thống kê…</p>
        ) : opsStats ? (
          <div className="space-y-4">
            <p className="text-sm text-gray-600">
              Theo <strong>{opsStats.total_ems_records.toLocaleString('vi-VN')}</strong> dòng vận đơn EMS ·{' '}
              <strong>{opsStats.total_with_cod.toLocaleString('vi-VN')}</strong> dòng có thu hộ COD
            </p>

            <div>
              <h3 className="text-xs font-semibold uppercase tracking-wide text-gray-500 mb-2">
                Trạng thái vận chuyển (cộng = tổng dòng)
              </h3>
              <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-5 gap-3">
                {(
                  [
                    ['total', 'Tổng vận đơn', opsStats.total_ems_records, opsStats.total_cod_sum ?? 0, 'text-gray-900'],
                    ['in_transit', 'Đang giao', opsStats.in_transit_count, opsStats.in_transit_cod_total ?? 0, 'text-blue-800'],
                    ['delivered', 'Giao thành công', opsStats.delivered_count, opsStats.delivered_cod_total ?? 0, 'text-emerald-800'],
                    ['returned', 'Đơn hoàn chưa trả shop', opsStats.returned_count, opsStats.returned_cod_total ?? 0, 'text-orange-800'],
                    [
                      'shop_return_received',
                      'Đơn hoàn đã trả shop',
                      opsStats.shop_return_received_count,
                      opsStats.return_shop_received_cod_total ?? 0,
                      'text-orange-900',
                    ],
                    ['pending', 'Chưa rõ EMS', opsStats.pending_status_count, opsStats.pending_cod_total ?? 0, 'text-slate-600'],
                  ] as const
                ).map(([bucket, label, count, amount, color]) => (
                  <OpsStatCard
                    key={bucket}
                    label={label}
                    count={count}
                    amount={amount}
                    color={color}
                    active={activeOpsBucket === bucket}
                    onClick={() => openOpsBucket(bucket, label)}
                  />
                ))}
              </div>
              <p className="mt-1 text-xs text-orange-800">
                Ô «Đơn hoàn chưa trả shop» ở đây = <strong>tất cả</strong> đơn cần xác nhận (toàn hệ thống). Bấm số
                trong bảng <strong>Theo dõi theo đơn nhập</strong> / <strong>Thực nhận</strong> bên dưới để xem đúng từng tháng/tuần.
              </p>
              <p className="mt-1.5 text-xs text-gray-500 tabular-nums">
                {opsStats.in_transit_count +
                  opsStats.delivered_count +
                  opsStats.returned_count +
                  (opsStats.return_shop_received_count ?? opsStats.shop_return_received_count) +
                  opsStats.pending_status_count}{' '}
                = {opsStats.in_transit_count} + {opsStats.delivered_count} + {opsStats.returned_count} +{' '}
                {opsStats.return_shop_received_count ?? opsStats.shop_return_received_count} +{' '}
                {opsStats.pending_status_count}
                {opsStats.in_transit_count +
                  opsStats.delivered_count +
                  opsStats.returned_count +
                  (opsStats.return_shop_received_count ?? opsStats.shop_return_received_count) +
                  opsStats.pending_status_count ===
                opsStats.total_ems_records
                  ? ' ✓'
                  : ' (lệch — F5)'}
              </p>
            </div>

            <div>
              <h3 className="text-xs font-semibold uppercase tracking-wide text-gray-500 mb-2">
                Thu hộ COD (cộng = dòng có COD)
              </h3>
              <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-5 gap-3">
                {(
                  [
                    ['has_cod', 'Có COD', opsStats.total_with_cod, opsStats.total_cod_amount ?? 0, 'text-gray-900'],
                    [
                      'cod_in_transit_unpaid',
                      'Đang giao · chưa trả',
                      opsStats.cod_in_transit_unpaid_count,
                      opsStats.cod_in_transit_unpaid_total,
                      'text-indigo-800',
                    ],
                    [
                      'cod_delivered_unpaid',
                      'Giao OK · chưa trả',
                      opsStats.cod_delivered_unpaid_count,
                      opsStats.cod_delivered_unpaid_total,
                      'text-amber-800',
                    ],
                    ['cod_paid', 'COD EMS trả shop', opsStats.cod_paid_count, opsStats.cod_paid_total, 'text-emerald-800'],
                    [
                      'cod_returned_unpaid',
                      'Hoàn · chưa trả',
                      opsStats.cod_returned_unpaid_count,
                      opsStats.cod_returned_unpaid_total ?? 0,
                      'text-orange-800',
                    ],
                    ...(opsStats.cod_pending_unpaid_count > 0
                      ? ([
                          [
                            'cod_pending_unpaid',
                            'COD chưa rõ EMS',
                            opsStats.cod_pending_unpaid_count,
                            opsStats.cod_pending_unpaid_total ?? 0,
                            'text-slate-600',
                          ],
                        ] as const)
                      : []),
                  ] as const
                ).map(([bucket, label, count, amount, color]) => (
                  <OpsStatCard
                    key={bucket}
                    label={label}
                    count={count}
                    amount={amount}
                    color={color}
                    active={activeOpsBucket === bucket}
                    onClick={() => openOpsBucket(bucket, label)}
                  />
                ))}
              </div>
              <p className="mt-1.5 text-xs text-gray-500 tabular-nums">
                {opsStats.cod_in_transit_unpaid_count +
                  opsStats.cod_delivered_unpaid_count +
                  opsStats.cod_paid_count +
                  opsStats.cod_returned_unpaid_count +
                  opsStats.cod_pending_unpaid_count}{' '}
                = {opsStats.cod_in_transit_unpaid_count} + {opsStats.cod_delivered_unpaid_count} +{' '}
                {opsStats.cod_paid_count} + {opsStats.cod_returned_unpaid_count} +{' '}
                {opsStats.cod_pending_unpaid_count}
                {opsStats.cod_in_transit_unpaid_count +
                  opsStats.cod_delivered_unpaid_count +
                  opsStats.cod_paid_count +
                  opsStats.cod_returned_unpaid_count +
                  opsStats.cod_pending_unpaid_count ===
                opsStats.total_with_cod
                  ? ' ✓'
                  : ' (lệch — F5)'}
                {opsStats.cod_pending_unpaid_count > 0
                  ? ` · ${opsStats.cod_pending_unpaid_count} dòng COD chưa rõ trạng thái EMS`
                  : ''}
              </p>
            </div>

            <div className="grid grid-cols-2 sm:grid-cols-5 gap-3 pt-1 border-t border-gray-100">
              {(
                [
                  ['shop_linked', 'Ghép đơn shop', opsStats.shop_linked_count, 'text-emerald-800'],
                  ['freight_unsettled', 'Chưa đối soát cước', opsStats.freight_unsettled_count, 'text-violet-800'],
                  ['shop_shipping', 'Đơn shop đang giao', opsStats.shop_shipping_orders, 'text-blue-700'],
                ] as const
              ).map(([bucket, label, count, color]) => (
                <OpsStatCard
                  key={bucket}
                  label={label}
                  count={count}
                  color={color}
                  compact
                  active={activeOpsBucket === bucket}
                  onClick={() => openOpsBucket(bucket, label)}
                />
              ))}
              <OpsStatCard
                label="Sửa COD"
                count={opsStats.cod_edited_count ?? 0}
                amount={opsStats.cod_edited_total ?? 0}
                color="text-orange-800"
                compact
                active={activeOpsBucket === 'cod_edited'}
                onClick={() => openOpsBucket('cod_edited', 'Đơn sửa COD')}
              />
              <OpsStatCard
                label="Đơn duyệt thủ công"
                count={opsStats.cod_manual_confirmed_count ?? 0}
                amount={opsStats.cod_manual_confirmed_total ?? 0}
                color="text-amber-900"
                compact
                active={activeOpsBucket === 'cod_manual_confirmed'}
                onClick={() => openOpsBucket('cod_manual_confirmed', 'Đơn duyệt thủ công đã trả COD')}
              />
            </div>
            <p className="text-xs text-amber-900">
              Ô <strong>«Sửa COD»</strong> gom các vận đơn đã sửa tiền COD sau khi gửi (tự đồng bộ sang mục <strong>6 Sửa COD</strong> bên Quản lý đơn đặt và gửi). Ô «Đơn duyệt thủ công» là đơn giao OK quá 1 tháng đã duyệt tay.
            </p>

            <p className="text-xs text-gray-500 pt-1 border-t border-gray-100">
              Dòng dưới mỗi ô là tổng tiền thu hộ COD của nhóm đó (đồng).
            </p>
          </div>
        ) : null}
      </section>

      <section className="bg-white border border-gray-200 rounded-xl p-5 shadow-sm space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h2 className="text-lg font-semibold text-gray-900">Theo dõi theo đơn nhập</h2>
            <p className="text-sm text-gray-600 mt-1">
              Thống kê vận đơn EMS theo ngày import vào hệ thống (múi giờ Việt Nam). Các cột trạng thái cộng khớp tổng kỳ.
            </p>
            <button
              type="button"
              onClick={() => openOpsBucket('cod_manual_confirmed', 'Đơn duyệt thủ công đã trả COD')}
              className="mt-2 text-sm font-medium text-amber-800 hover:underline"
            >
              Danh sách đơn duyệt thủ công
              {opsStats ? ` (${(opsStats.cod_manual_confirmed_count ?? 0).toLocaleString('vi-VN')})` : ''}
            </button>
          </div>
          <div className="flex flex-wrap gap-2">
            {(Object.keys(TIMELINE_GRANULARITY_LABELS) as EmsShippingTimelineGranularity[]).map((key) => (
              <button
                key={key}
                type="button"
                onClick={() => selectTimelineGranularity(key)}
                className={`rounded-lg px-3 py-1.5 text-sm font-medium border transition-colors ${
                  timelineGranularity === key
                    ? 'bg-emerald-600 text-white border-emerald-600'
                    : 'bg-white text-gray-700 border-gray-200 hover:bg-gray-50'
                }`}
              >
                {TIMELINE_GRANULARITY_LABELS[key]}
              </button>
            ))}
          </div>
        </div>

        <div className="flex flex-wrap items-end gap-3 rounded-lg border border-gray-100 bg-gray-50/80 px-4 py-3">
          {timelineGranularity === 'day' ? (
            <>
              <label className="text-sm text-gray-700">
                Từ ngày
                <input
                  type="date"
                  value={timelineFilter.dateFrom}
                  onChange={(e) => setTimelineFilter((prev) => ({ ...prev, dateFrom: e.target.value, preset: null }))}
                  className="mt-1 block rounded-lg border border-gray-200 px-3 py-1.5 text-sm"
                />
              </label>
              <label className="text-sm text-gray-700">
                Đến ngày
                <input
                  type="date"
                  value={timelineFilter.dateTo}
                  onChange={(e) => setTimelineFilter((prev) => ({ ...prev, dateTo: e.target.value, preset: null }))}
                  className="mt-1 block rounded-lg border border-gray-200 px-3 py-1.5 text-sm"
                />
              </label>
              <button
                type="button"
                onClick={() => applyTimelineDateRange(timelineFilter.dateFrom, timelineFilter.dateTo || timelineFilter.dateFrom)}
                disabled={!timelineFilter.dateFrom || timelineLoading}
                className="rounded-lg bg-emerald-600 px-3 py-2 text-sm font-medium text-white hover:bg-emerald-700 disabled:opacity-50"
              >
                Xem theo ngày
              </button>
            </>
          ) : null}

          {timelineGranularity === 'week' ? (
            <>
              <button
                type="button"
                onClick={() => applyTimelinePreset('this_week')}
                className={`rounded-lg px-3 py-2 text-sm font-medium border ${
                  timelineFilter.preset === 'this_week'
                    ? 'bg-emerald-600 text-white border-emerald-600'
                    : 'bg-white text-gray-700 border-gray-200 hover:bg-gray-50'
                }`}
              >
                Tuần này
              </button>
              <button
                type="button"
                onClick={() => applyTimelinePreset('last_week')}
                className={`rounded-lg px-3 py-2 text-sm font-medium border ${
                  timelineFilter.preset === 'last_week'
                    ? 'bg-emerald-600 text-white border-emerald-600'
                    : 'bg-white text-gray-700 border-gray-200 hover:bg-gray-50'
                }`}
              >
                Tuần trước
              </button>
              <label className="text-sm text-gray-700">
                Từ
                <input
                  type="date"
                  value={timelineFilter.dateFrom}
                  onChange={(e) => setTimelineFilter((prev) => ({ ...prev, dateFrom: e.target.value, preset: null }))}
                  className="mt-1 block rounded-lg border border-gray-200 px-3 py-1.5 text-sm"
                />
              </label>
              <label className="text-sm text-gray-700">
                Đến
                <input
                  type="date"
                  value={timelineFilter.dateTo}
                  onChange={(e) => setTimelineFilter((prev) => ({ ...prev, dateTo: e.target.value, preset: null }))}
                  className="mt-1 block rounded-lg border border-gray-200 px-3 py-1.5 text-sm"
                />
              </label>
              <button
                type="button"
                onClick={() => applyTimelineDateRange(timelineFilter.dateFrom, timelineFilter.dateTo)}
                disabled={!timelineFilter.dateFrom || !timelineFilter.dateTo || timelineLoading}
                className="rounded-lg border border-gray-200 bg-white px-3 py-2 text-sm font-medium text-gray-700 hover:bg-gray-50 disabled:opacity-50"
              >
                Áp dụng khoảng
              </button>
            </>
          ) : null}

          {timelineGranularity === 'month' ? (
            <>
              <button
                type="button"
                onClick={() => applyTimelinePreset('this_month')}
                className={`rounded-lg px-3 py-2 text-sm font-medium border ${
                  timelineFilter.preset === 'this_month'
                    ? 'bg-emerald-600 text-white border-emerald-600'
                    : 'bg-white text-gray-700 border-gray-200 hover:bg-gray-50'
                }`}
              >
                Tháng này
              </button>
              <button
                type="button"
                onClick={() => applyTimelinePreset('last_month')}
                className={`rounded-lg px-3 py-2 text-sm font-medium border ${
                  timelineFilter.preset === 'last_month'
                    ? 'bg-emerald-600 text-white border-emerald-600'
                    : 'bg-white text-gray-700 border-gray-200 hover:bg-gray-50'
                }`}
              >
                Tháng trước
              </button>
              <label className="text-sm text-gray-700">
                Chọn tháng
                <input
                  type="month"
                  value={timelineMonthPick}
                  onChange={(e) => setTimelineMonthPick(e.target.value)}
                  className="mt-1 block rounded-lg border border-gray-200 px-3 py-1.5 text-sm"
                />
              </label>
              <button
                type="button"
                onClick={() => {
                  const range = monthInputToDateRange(timelineMonthPick);
                  if (!range) return;
                  applyTimelineDateRange(range.from, range.to);
                }}
                disabled={!timelineMonthPick || timelineLoading}
                className="rounded-lg border border-gray-200 bg-white px-3 py-2 text-sm font-medium text-gray-700 hover:bg-gray-50 disabled:opacity-50"
              >
                Xem tháng
              </button>
            </>
          ) : null}

          {timelineGranularity === 'year' ? (
            <label className="text-sm text-gray-700">
              Chọn năm
              <select
                value={timelineFilter.year}
                onChange={(e) => {
                  const value = e.target.value;
                  if (!value) {
                    clearTimelineFilter();
                    return;
                  }
                  applyTimelineYear(value);
                }}
                className="mt-1 block min-w-[140px] rounded-lg border border-gray-200 px-3 py-1.5 text-sm bg-white"
              >
                <option value="">Tất cả các năm</option>
                {(
                  Array.from(
                    new Set([
                      ...(timelineStats?.available_years ?? []),
                      ...(receivedTimelineStats?.available_years ?? []),
                    ]),
                  ).sort((a, b) => b - a)
                ).map((y) => (
                  <option key={y} value={String(y)}>
                    {y}
                  </option>
                ))}
              </select>
            </label>
          ) : null}

          {timelineFilter.preset || timelineFilter.dateFrom || timelineFilter.dateTo || timelineFilter.year ? (
            <button
              type="button"
              onClick={clearTimelineFilter}
              className="rounded-lg px-3 py-2 text-sm font-medium text-gray-600 hover:text-gray-900 hover:underline"
            >
              Xóa lọc
            </button>
          ) : null}
        </div>

        {timelineStats?.filter_label ? (
          <p className="text-sm text-emerald-800 bg-emerald-50 border border-emerald-100 rounded-lg px-3 py-2">
            Đang lọc: <strong>{timelineStats.filter_label}</strong>
          </p>
        ) : null}

        {timelineError ? (
          <div className="bg-red-50 border border-red-200 text-red-700 rounded-lg px-4 py-3 text-sm">
            {timelineError}{' '}
            <button
              type="button"
              onClick={() => void loadTimelineStats(timelineGranularity)}
              className="underline font-medium"
            >
              Thử lại
            </button>
          </div>
        ) : null}

        {timelineLoading && !timelineStats ? (
          <p className="text-sm text-gray-500 py-4 text-center">Đang tải thống kê theo thời gian…</p>
        ) : timelineStats?.items.length ? (
          <div className="space-y-3">
            <div className="overflow-x-auto rounded-lg border border-gray-200">
              <table className="min-w-full text-sm">
                <thead className="bg-gray-50 text-gray-600">
                  <tr>
                    <th className="px-3 py-2 text-left font-medium">
                      {TIMELINE_GRANULARITY_LABELS[timelineStats.granularity]}
                    </th>
                    <th className="px-3 py-2 text-right font-medium">Tổng</th>
                    <th className="px-3 py-2 text-right font-medium">Đang giao</th>
                    <th className="px-3 py-2 text-right font-medium">Giao OK</th>
                    <th className="px-3 py-2 text-right font-medium">Hoàn chưa trả shop</th>
                    <th className="px-3 py-2 text-right font-medium">Đã trả shop</th>
                    <th className="px-3 py-2 text-right font-medium">Chưa rõ</th>
                    <th className="px-3 py-2 text-right font-medium">Có COD</th>
                    <th className="px-3 py-2 text-right font-medium">Giao OK · chưa trả COD</th>
                    <th className="px-3 py-2 text-right font-medium">COD EMS trả shop</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-gray-100">
                  {timelineStats.items.map((item) => (
                    <tr key={item.period_key} className="hover:bg-gray-50/80">
                      <td className="px-3 py-2.5 text-gray-900">
                        <div className="font-medium">{item.period_label}</div>
                        {item.period_start !== item.period_end ? (
                          <div className="text-xs text-gray-500">
                            {item.period_start.slice(8, 10)}/{item.period_start.slice(5, 7)} –{' '}
                            {item.period_end.slice(8, 10)}/{item.period_end.slice(5, 7)}/{item.period_end.slice(0, 4)}
                          </div>
                        ) : null}
                      </td>
                      <td className="px-3 py-2.5 text-right font-medium">
                        <TimelineCodCountCell
                          count={item.total}
                          amount={item.total_cod_sum ?? 0}
                          onClick={() => openTimelineBucket(item, 'total')}
                          className="text-gray-900 hover:text-gray-950"
                          amountClassName="text-gray-600"
                        />
                      </td>
                      <td className="px-3 py-2.5 text-right text-blue-800">
                        <TimelineCodCountCell
                          count={item.in_transit_count}
                          amount={item.in_transit_cod_total ?? 0}
                          onClick={() => openTimelineBucket(item, 'in_transit')}
                          className="text-blue-800 hover:text-blue-950"
                          amountClassName="text-blue-700/90"
                        />
                      </td>
                      <td className="px-3 py-2.5 text-right text-emerald-800">
                        <TimelineCodCountCell
                          count={item.delivered_count}
                          amount={item.delivered_cod_total ?? 0}
                          onClick={() => openTimelineBucket(item, 'delivered')}
                          className="text-emerald-800 hover:text-emerald-950"
                          amountClassName="text-emerald-700/90"
                        />
                      </td>
                      <td className="px-3 py-2.5 text-right text-orange-800">
                        <TimelineCodCountCell
                          count={item.returned_count}
                          amount={item.returned_cod_total ?? 0}
                          onClick={() => openTimelineBucket(item, 'returned')}
                          className="text-orange-800 hover:text-orange-950"
                          amountClassName="text-orange-700/90"
                        />
                      </td>
                      <td className="px-3 py-2.5 text-right text-orange-900">
                        <TimelineCodCountCell
                          count={item.return_shop_received_count ?? 0}
                          amount={item.return_shop_received_cod_total ?? 0}
                          onClick={() => openTimelineBucket(item, 'shop_return_received')}
                          className="text-orange-900 hover:text-orange-950"
                          amountClassName="text-orange-800/90"
                        />
                      </td>
                      <td className="px-3 py-2.5 text-right text-slate-600">
                        <TimelineCodCountCell
                          count={item.pending_status_count}
                          amount={item.pending_cod_total ?? 0}
                          onClick={() => openTimelineBucket(item, 'pending')}
                          className="text-slate-600 hover:text-slate-900"
                          amountClassName="text-slate-500"
                        />
                      </td>
                      <td className="px-3 py-2.5 text-right">
                        <TimelineCodCountCell
                          count={item.total_with_cod}
                          amount={item.total_cod_amount}
                          onClick={() => openTimelineBucket(item, 'has_cod')}
                          className="text-gray-800 hover:text-gray-950"
                          amountClassName="text-gray-600"
                        />
                      </td>
                      <td className="px-3 py-2.5 text-right text-amber-800">
                        <TimelineCodCountCell
                          count={item.cod_delivered_unpaid_count ?? 0}
                          amount={item.cod_delivered_unpaid_total ?? 0}
                          onClick={() => openTimelineBucket(item, 'cod_delivered_unpaid')}
                          className="text-amber-800 hover:text-amber-950"
                          amountClassName="text-amber-700/90"
                        />
                      </td>
                      <td className="px-3 py-2.5 text-right text-emerald-700">
                        <TimelineCodCountCell
                          count={item.cod_paid_count}
                          amount={item.cod_paid_total ?? 0}
                          onClick={() => openTimelineBucket(item, 'cod_paid')}
                          className="text-emerald-700 hover:text-emerald-900"
                          amountClassName="text-emerald-700/90"
                        />
                      </td>
                    </tr>
                  ))}
                </tbody>
                {timelineStats.totals.total > 0 ? (
                  <tfoot className="bg-emerald-50/70 text-emerald-950">
                    <tr>
                      <td className="px-3 py-2.5 font-semibold">
                        Tổng ({timelineStats.items.length} kỳ hiển thị)
                      </td>
                      <td className="px-3 py-2.5 text-right font-semibold">
                        <TimelineCodCountCell
                          count={timelineStats.totals.total}
                          amount={timelineStats.totals.total_cod_sum ?? 0}
                          onClick={() => openTimelineBucketTotals('total')}
                          className="text-emerald-950 hover:text-emerald-900"
                          amountClassName="text-emerald-900"
                        />
                      </td>
                      <td className="px-3 py-2.5 text-right font-semibold">
                        <TimelineCodCountCell
                          count={timelineStats.totals.in_transit_count}
                          amount={timelineStats.totals.in_transit_cod_total ?? 0}
                          onClick={() => openTimelineBucketTotals('in_transit')}
                          className="text-blue-900 hover:text-blue-950"
                          amountClassName="text-blue-900"
                        />
                      </td>
                      <td className="px-3 py-2.5 text-right font-semibold">
                        <TimelineCodCountCell
                          count={timelineStats.totals.delivered_count}
                          amount={timelineStats.totals.delivered_cod_total ?? 0}
                          onClick={() => openTimelineBucketTotals('delivered')}
                          className="text-emerald-900 hover:text-emerald-950"
                          amountClassName="text-emerald-900"
                        />
                      </td>
                      <td className="px-3 py-2.5 text-right font-semibold">
                        <TimelineCodCountCell
                          count={timelineStats.totals.returned_count}
                          amount={timelineStats.totals.returned_cod_total ?? 0}
                          onClick={() => openTimelineBucketTotals('returned')}
                          className="text-orange-900 hover:text-orange-950"
                          amountClassName="text-orange-900"
                        />
                      </td>
                      <td className="px-3 py-2.5 text-right font-semibold">
                        <TimelineCodCountCell
                          count={timelineStats.totals.return_shop_received_count ?? 0}
                          amount={timelineStats.totals.return_shop_received_cod_total ?? 0}
                          onClick={() => openTimelineBucketTotals('shop_return_received')}
                          className="text-orange-950 hover:text-orange-900"
                          amountClassName="text-orange-900"
                        />
                      </td>
                      <td className="px-3 py-2.5 text-right font-semibold">
                        <TimelineCodCountCell
                          count={timelineStats.totals.pending_status_count}
                          amount={timelineStats.totals.pending_cod_total ?? 0}
                          onClick={() => openTimelineBucketTotals('pending')}
                          className="text-slate-700 hover:text-slate-900"
                          amountClassName="text-slate-600"
                        />
                      </td>
                      <td className="px-3 py-2.5 text-right font-semibold">
                        <TimelineCodCountCell
                          count={timelineStats.totals.total_with_cod}
                          amount={timelineStats.totals.total_cod_amount}
                          onClick={() => openTimelineBucketTotals('has_cod')}
                          className="text-emerald-950 hover:text-emerald-900"
                          amountClassName="text-emerald-900"
                        />
                      </td>
                      <td className="px-3 py-2.5 text-right font-semibold text-amber-900">
                        <TimelineCodCountCell
                          count={timelineStats.totals.cod_delivered_unpaid_count ?? 0}
                          amount={timelineStats.totals.cod_delivered_unpaid_total ?? 0}
                          onClick={() => openTimelineBucketTotals('cod_delivered_unpaid')}
                          className="text-amber-900 hover:text-amber-950"
                          amountClassName="text-amber-900"
                        />
                      </td>
                      <td className="px-3 py-2.5 text-right font-semibold">
                        <TimelineCodCountCell
                          count={timelineStats.totals.cod_paid_count}
                          amount={timelineStats.totals.cod_paid_total ?? 0}
                          onClick={() => openTimelineBucketTotals('cod_paid')}
                          className="text-emerald-800 hover:text-emerald-950"
                          amountClassName="text-emerald-800"
                        />
                      </td>
                    </tr>
                  </tfoot>
                ) : null}
              </table>
            </div>
            <p className="text-xs text-gray-500">
              Hiển thị tối đa {timelineStats.limit} kỳ gần nhất · múi giờ {timelineStats.timezone}
              {' · '}
              Bấm số để xem danh sách mã · Dòng dưới mỗi số là tổng tiền thu hộ COD của nhóm (đ)
              {' · '}
              Giao OK · chưa trả COD = đã giao, EMS chưa trả tiền thu hộ về shop
              {' · '}
              COD EMS trả shop = đơn import trong kỳ đã đối soát COD (có thể EMS trả ở tháng khác)
            </p>
          </div>
        ) : timelineError ? null : (
          <p className="text-sm text-gray-500 py-4 text-center">
            {timelineStats?.filter_label
              ? 'Không có vận đơn nào trong khoảng thời gian đã chọn.'
              : 'Chưa có dữ liệu vận đơn để thống kê.'}
          </p>
        )}

        <div className="pt-4 border-t border-gray-100 space-y-3">
          <div>
            <h3 className="text-base font-semibold text-gray-900">Theo dữ liệu thực nhận</h3>
            <p className="text-sm text-gray-600 mt-1">
              COD theo ngày EMS chuyển tiền về shop · Hoàn theo ngày admin xác nhận nhận đúng vận đơn EMS báo
              hoàn (không theo ngày import, không gồm vận đơn đã giao hoặc EMS đã trả COD cho shop).
            </p>
          </div>

          {receivedTimelineError ? (
            <div className="bg-red-50 border border-red-200 text-red-700 rounded-lg px-4 py-3 text-sm">
              {receivedTimelineError}{' '}
              <button
                type="button"
                onClick={() => void loadTimelineStats(timelineGranularity)}
                className="underline font-medium"
              >
                Thử lại
              </button>
            </div>
          ) : null}

          {timelineLoading && !receivedTimelineStats ? (
            <p className="text-sm text-gray-500 py-4 text-center">Đang tải thống kê thực nhận…</p>
          ) : receivedTimelineStats?.items.length ? (
            <div className="space-y-3">
              <div className="overflow-x-auto rounded-lg border border-gray-200">
                <table className="min-w-full text-sm">
                  <thead className="bg-teal-50/80 text-teal-900">
                    <tr>
                      <th className="px-3 py-2 text-left font-medium">
                        {TIMELINE_GRANULARITY_LABELS[receivedTimelineStats.granularity]}
                      </th>
                      <th className="px-3 py-2 text-right font-medium">COD nhận trong kỳ</th>
                      <th className="px-3 py-2 text-right font-medium">Hoàn admin nhận trong kỳ</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-gray-100">
                    {receivedTimelineStats.items.map((item) => (
                      <tr key={`recv-${item.period_key}`} className="hover:bg-gray-50/80">
                        <td className="px-3 py-2.5 text-gray-900">
                          <div className="font-medium">{item.period_label}</div>
                          {item.period_start !== item.period_end ? (
                            <div className="text-xs text-gray-500">
                              {item.period_start.slice(8, 10)}/{item.period_start.slice(5, 7)} –{' '}
                              {item.period_end.slice(8, 10)}/{item.period_end.slice(5, 7)}/
                              {item.period_end.slice(0, 4)}
                            </div>
                          ) : null}
                        </td>
                        <td className="px-3 py-2.5 text-right text-teal-800">
                          <TimelineCodCountCell
                            count={item.cod_received_count}
                            amount={item.cod_received_total}
                            onClick={() => openReceivedTimelineBucket(item, 'cod_received_in_period')}
                            className="text-teal-800 hover:text-teal-950"
                            amountClassName="text-teal-700/90"
                          />
                        </td>
                        <td className="px-3 py-2.5 text-right text-orange-900">
                          <TimelineCodCountCell
                            count={item.return_received_count}
                            amount={item.return_received_cod_total}
                            onClick={() => openReceivedTimelineBucket(item, 'shop_return_received')}
                            className="text-orange-900 hover:text-orange-950"
                            amountClassName="text-orange-800/90"
                          />
                        </td>
                      </tr>
                    ))}
                  </tbody>
                  {receivedTimelineStats.totals.cod_received_count > 0 ||
                  receivedTimelineStats.totals.return_received_count > 0 ? (
                    <tfoot className="bg-teal-50/70 text-teal-950">
                      <tr>
                        <td className="px-3 py-2.5 font-semibold">
                          Tổng ({receivedTimelineStats.items.length} kỳ hiển thị)
                        </td>
                        <td className="px-3 py-2.5 text-right font-semibold">
                          <TimelineCodCountCell
                            count={receivedTimelineStats.totals.cod_received_count}
                            amount={receivedTimelineStats.totals.cod_received_total}
                            onClick={() => openReceivedTimelineBucketTotals('cod_received_in_period')}
                            className="text-teal-900 hover:text-teal-950"
                            amountClassName="text-teal-800"
                          />
                        </td>
                        <td className="px-3 py-2.5 text-right font-semibold">
                          <TimelineCodCountCell
                            count={receivedTimelineStats.totals.return_received_count}
                            amount={receivedTimelineStats.totals.return_received_cod_total}
                            onClick={() => openReceivedTimelineBucketTotals('shop_return_received')}
                            className="text-orange-950 hover:text-orange-900"
                            amountClassName="text-orange-900"
                          />
                        </td>
                      </tr>
                    </tfoot>
                  ) : null}
                </table>
              </div>
              <p className="text-xs text-gray-500">
                Bấm số để xem danh sách · COD nhận = ngày EMS trả tiền (file đối soát) · Hoàn admin nhận = ngày
                xác nhận nhận hoàn trên vận đơn EMS báo hoàn, chưa trả COD.
              </p>
            </div>
          ) : receivedTimelineError ? null : (
            <p className="text-sm text-gray-500 py-4 text-center">
              {receivedTimelineStats?.filter_label
                ? 'Không có dữ liệu thực nhận trong khoảng đã chọn.'
                : 'Chưa có dữ liệu COD/hoàn thực nhận để thống kê.'}
            </p>
          )}
        </div>
      </section>

      <section className="bg-white border border-gray-200 rounded-xl p-5 shadow-sm space-y-4">
        <h2 className="text-lg font-semibold text-gray-900">1. Upload file Excel gửi EMS</h2>
        <p className="text-sm text-gray-600">
          File <strong>file gui ems.xlsx</strong>: cột <strong>A</strong> mã vận đơn, <strong>I</strong> mã đơn shop
          (DHxxx/DCxxx), <strong>G</strong> COD, <strong>D</strong> tên khách. Import lần 2: mã cột A đã có thì{' '}
          <strong>cập nhật</strong> COD/đơn/tên; mã mới thì <strong>thêm dòng</strong>. Tra EMS chạy{' '}
          <strong>nền trên server</strong> theo thứ tự (progress bar bên dưới). Cron hàng ngày cập nhật đơn đang giao.
        </p>
        <div className="flex flex-col sm:flex-row sm:items-center gap-3 flex-wrap">
          <input
            ref={fileRef}
            type="file"
            accept=".xlsx,.xlsm"
            className="block w-full sm:flex-1 min-w-[200px] text-sm text-gray-700 file:mr-3 file:py-2 file:px-4 file:rounded-lg file:border-0 file:bg-emerald-50 file:text-emerald-700 hover:file:bg-emerald-100"
            onChange={(e) => {
              setFile(e.target.files?.[0] ?? null);
              setError(null);
            }}
          />
          <ImportSampleDownloadButton
            onDownload={() => adminShippingAPI.downloadEmsImportSample()}
            onError={setError}
            className="inline-flex items-center justify-center rounded-lg border border-emerald-300 bg-emerald-50 px-4 py-2 text-sm font-medium text-emerald-800 hover:bg-emerald-100 disabled:opacity-50 shrink-0"
          />
          <button
            type="button"
            onClick={runImport}
            disabled={loading || !file || listLoading}
            className="inline-flex items-center justify-center rounded-lg bg-emerald-600 px-4 py-2 text-sm font-medium text-white hover:bg-emerald-700 disabled:opacity-50 shrink-0"
          >
            {loading ? 'Đang tra EMS…' : 'Import & đối chiếu'}
          </button>
        </div>
        {file ? <p className="text-xs text-gray-500">Đã chọn: {file.name}</p> : null}

        {emsImportBatchesLoading ? (
          <p className="text-sm text-gray-500">Đang tải lịch sử báo cáo import…</p>
        ) : emsImportBatches?.batches.length ? (
          <div className="space-y-3 border-t border-gray-100 pt-4">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <h3 className="text-sm font-semibold text-gray-900">
                Lịch sử báo cáo import ({emsImportBatches.batches.length})
              </h3>
              {emsImportBatches.batches.length > 1 ? (
                <label className="text-sm text-gray-600 flex items-center gap-2 min-w-0">
                  <span className="shrink-0">Mở báo cáo</span>
                  <select
                    value={selectedEmsImportBatchId ?? ''}
                    onChange={(e) => {
                      setSelectedEmsImportBatchId(Number(e.target.value));
                      setImportReportListExpanded(false);
                    }}
                    className="min-w-0 max-w-full rounded-lg border border-gray-300 px-2 py-1.5 text-sm"
                  >
                    {emsImportBatches.batches.map((batch) => (
                      <option key={batch.id} value={batch.id}>
                        {formatEmsImportBatchLabel(batch)}
                      </option>
                    ))}
                  </select>
                </label>
              ) : activeEmsImportBatch ? (
                <span className="text-xs text-gray-500 truncate max-w-md" title={formatEmsImportBatchLabel(activeEmsImportBatch)}>
                  {formatEmsImportBatchLabel(activeEmsImportBatch)}
                </span>
              ) : null}
            </div>
            {activeEmsImportReport && !loading ? (
              <EmsImportReportPanel
                report={activeEmsImportReport}
                listExpanded={importReportListExpanded}
                onToggleList={() => setImportReportListExpanded((v) => !v)}
                title={
                  selectedEmsImportBatchId === emsImportBatches.batches[0]?.id
                    ? 'Báo cáo import mới nhất'
                    : 'Báo cáo import đã lưu'
                }
              />
            ) : null}
          </div>
        ) : !loading ? (
          <p className="text-xs text-gray-500">
            Chưa có báo cáo import nào được lưu. Sau khi «Import & đối chiếu», báo cáo sẽ xuất hiện ở đây để mở lại.
          </p>
        ) : null}
      </section>

      <section className="bg-white border border-gray-200 rounded-xl p-5 shadow-sm space-y-4">
        <h2 className="text-lg font-semibold text-gray-900">2. Import đối soát COD EMS trả shop</h2>
        <p className="text-sm text-gray-600">
          File <strong>Doi soat cod (Shop 188).xls</strong>: cột <strong>C</strong> mã vận chuyển EMS, cột{' '}
          <strong>D</strong> số tiền EMS đã trả shop (vd. 5,200,000), ô <strong>E1</strong> ngày trả tiền (vd.{' '}
          <strong>Ngày trả tiền: 02/06/2026</strong>).
          Chỉ sau bước này hệ thống mới ghi <strong>COD EMS trả shop</strong> — hành trình «[COD]Đã thu tiền» là
          bưu tá thu khách, chưa phải trả shop. Mỗi lần import tạo một đợt mới và chỉ ghi các mã có trong
          file. Mã đã đối soát ở đợt trước được giữ, kể cả khi file mới tải về trùng tên.
        </p>
        <div className="flex flex-col sm:flex-row sm:items-center gap-3 flex-wrap">
          <input
            ref={codFileRef}
            type="file"
            accept=".xls,.xlsx,.xlsm"
            className="block w-full sm:flex-1 min-w-[200px] text-sm text-gray-700 file:mr-3 file:py-2 file:px-4 file:rounded-lg file:border-0 file:bg-blue-50 file:text-blue-700 hover:file:bg-blue-100"
            onChange={(e) => {
              setCodFile(e.target.files?.[0] ?? null);
              setCodError(null);
            }}
          />
          <ImportSampleDownloadButton
            onDownload={() => adminCodSettlementAPI.downloadImportSample()}
            onError={setCodError}
            className="inline-flex items-center justify-center rounded-lg border border-blue-300 bg-blue-50 px-4 py-2 text-sm font-medium text-blue-800 hover:bg-blue-100 disabled:opacity-50 shrink-0"
          />
          <button
            type="button"
            onClick={() => void runCodImport()}
            disabled={codLoading || !codFile || codListLoading}
            className="inline-flex items-center justify-center rounded-lg bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50 shrink-0"
          >
            {codLoading ? 'Đang đối chiếu COD…' : 'Import đối soát COD'}
          </button>
        </div>
        {codFile ? <p className="text-xs text-gray-500">Đã chọn: {codFile.name}</p> : null}

        {codError ? (
          <div className="bg-red-50 border border-red-200 text-red-700 rounded-lg px-4 py-3 text-sm">
            {codError}{' '}
            <button type="button" onClick={() => void loadCodSettlements()} className="underline font-medium">
              Thử lại
            </button>
          </div>
        ) : null}

        {codResult?.import_batch && !codLoading ? (
          <div className="bg-blue-50 border border-blue-200 text-blue-900 rounded-lg px-4 py-3 text-sm">
            <strong>{codBatchDateLabel(codResult.import_batch)}</strong>:{' '}
            <strong>{codResult.import_batch.matched_count}</strong> khớp ·{' '}
            <strong>{codResult.import_batch.amount_mismatch_count}</strong> lệch tiền ·{' '}
            <strong>{codResult.import_batch.record_not_found_count}</strong> không có trong DB · tổng trả{' '}
            <strong>{formatVnd(codResult.import_batch.total_paid_amount)}</strong>
            {codResult.import_batch.total_amount_difference !== 0 ? (
              <>
                {' '}
                · chênh lệch tổng{' '}
                <strong>{formatVnd(Math.abs(codResult.import_batch.total_amount_difference))}</strong>
              </>
            ) : null}
          </div>
        ) : null}

        {codResult?.warnings?.length ? (
          <div className="bg-amber-50 border border-amber-200 text-amber-900 rounded-lg px-4 py-3 text-sm space-y-1">
            {codResult.warnings.map((w) => (
              <p key={w}>{w}</p>
            ))}
          </div>
        ) : null}

        {codListLoading ? (
          <div className="bg-gray-50 border border-gray-200 rounded-xl px-4 py-8 text-center text-sm text-gray-500">
            Đang tải lịch sử đối soát COD…
          </div>
        ) : codResult?.batches.length ? (
          <>
          <SettlementBatchHistoryList
            countLabel="đợt đối soát COD đã lưu"
            batches={codResult.batches}
            selectedBatchId={selectedBatchId}
            onSelect={(id) => {
              setSelectedBatchId(id);
              setCodListExpanded(true);
            }}
            formatLine={formatCodBatchSummaryLine}
            accent="blue"
            kind="cod"
          />
          <CollapsibleListPanel
            title="Danh sách đối soát COD"
            summary={codListCollapseSummary}
            expanded={codListExpanded}
            onToggle={() => setCodListExpanded((v) => !v)}
          >
            <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-3">
              {[
                ['Tổng mã', codSummary?.total_rows ?? 0, 'all'],
                ['Khớp tiền', codSummary?.matched ?? 0, 'matched'],
                ['Lệch tiền', codSummary?.amount_mismatch ?? 0, 'amount_mismatch'],
                ['Không có DB', codSummary?.record_not_found ?? 0, 'record_not_found'],
                ['Lỗi parse', codSummary?.parse_error ?? 0, 'parse_error'],
              ].map(([label, count, key]) => (
                <button
                  key={String(key)}
                  type="button"
                  onClick={() => setCodFilter(key as CodFilterKey)}
                  className={`rounded-xl border px-3 py-3 text-left transition ${
                    codFilter === key ? 'border-blue-500 ring-2 ring-blue-100' : 'border-gray-200 bg-white'
                  }`}
                >
                  <div className="text-xs text-gray-500">{label}</div>
                  <div className="text-xl font-semibold text-gray-900">{count}</div>
                </button>
              ))}
              <div className="rounded-xl border border-gray-200 bg-white px-3 py-3">
                <div className="text-xs text-gray-500">Tổng đã trả</div>
                <div className="text-lg font-semibold text-blue-800">{formatVnd(codSummary?.total_paid_amount ?? 0)}</div>
                <div className="text-xs text-gray-500 mt-1">
                  DB thu hộ: {formatVnd(codSummary?.total_db_cod_amount ?? 0)}
                </div>
              </div>
            </div>

            <div className="bg-white border border-gray-200 rounded-xl overflow-hidden shadow-sm">
              <div className="px-4 py-3 border-b border-gray-100 flex flex-wrap items-center justify-between gap-3">
                <div>
                  <h3 className="text-base font-semibold text-gray-900">Bảng đối soát COD</h3>
                  <span className="text-sm text-gray-500">{filteredCodRows.length} dòng</span>
                </div>
                {activeCodBatch ? (
                  <span className="text-sm text-gray-600">
                    Đợt: <strong>{settlementBatchTitle(activeCodBatch, 'cod')}</strong>
                  </span>
                ) : null}
              </div>
              <div className="overflow-x-auto">
                <table className="min-w-full text-sm">
                  <thead className="bg-gray-50 text-gray-600">
                    <tr>
                      <th className="px-3 py-2 text-left font-medium">#</th>
                      <th className="px-3 py-2 text-left font-medium">Mã EMS</th>
                      <th className="px-3 py-2 text-left font-medium">Mã vận đơn</th>
                      <th className="px-3 py-2 text-right font-medium">Đã trả (file)</th>
                      <th className="px-3 py-2 text-right font-medium">Thu hộ (DB)</th>
                      <th className="px-3 py-2 text-right font-medium">Chênh</th>
                      <th className="px-3 py-2 text-left font-medium">Kết quả</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-gray-100">
                    {filteredCodRows.length === 0 ? (
                      <tr>
                        <td colSpan={7} className="px-4 py-8 text-center text-gray-500">
                          Không có dòng trong bộ lọc này.
                        </td>
                      </tr>
                    ) : (
                      filteredCodRows.map((row) => (
                        <tr key={row.id ?? `${row.row_number}:${row.ems_tracking_code}`} className="align-top">
                          <td className="px-3 py-3 text-gray-500">{row.row_number}</td>
                          <td className="px-3 py-3 font-medium text-gray-900">{row.ems_tracking_code || '—'}</td>
                          <td className="px-3 py-3 text-gray-700">{row.ems_reference_code || '—'}</td>
                          <td className="px-3 py-3 text-right tabular-nums">{formatVnd(row.paid_amount)}</td>
                          <td className="px-3 py-3 text-right tabular-nums">{formatCodAmount(row.db_cod_amount)}</td>
                          <td className="px-3 py-3 text-right tabular-nums">
                            {row.amount_difference != null && row.amount_difference !== 0 ? (
                              <span className="text-amber-800 font-medium">
                                {row.amount_difference > 0 ? '+' : ''}
                                {formatVnd(row.amount_difference)}
                              </span>
                            ) : (
                              '—'
                            )}
                          </td>
                          <td className="px-3 py-3">
                            <span
                              className={`inline-flex rounded-full border px-2 py-0.5 text-xs font-medium ${
                                COD_RECONCILE_BADGE[row.reconcile_status] || COD_RECONCILE_BADGE.parse_error
                              }`}
                            >
                              {COD_RECONCILE_LABELS[row.reconcile_status] || row.reconcile_status}
                            </span>
                            {row.reconcile_message ? (
                              <p className="text-xs text-gray-600 mt-2 max-w-sm">{row.reconcile_message}</p>
                            ) : null}
                          </td>
                        </tr>
                      ))
                    )}
                  </tbody>
                </table>
              </div>
            </div>
          </CollapsibleListPanel>
          </>
        ) : (
          <div className="bg-gray-50 border border-gray-200 rounded-xl px-4 py-8 text-center text-sm text-gray-500">
            Chưa có lần đối soát COD nào. Upload file <strong>Doi soat cod</strong> để bắt đầu.
          </div>
        )}
      </section>

      <section className="bg-white border border-gray-200 rounded-xl p-5 shadow-sm space-y-4">
        <h2 className="text-lg font-semibold text-gray-900">3. Xác nhận đơn hoàn đã trả shop</h2>
        <p className="text-sm text-gray-600">
          Shop xác nhận đã nhận hàng hoàn — ghi <strong>Đơn hoàn đã trả shop</strong> và hủy hoa hồng affiliate.
          Chỉ nhập <strong>mã vận chuyển EMS</strong> hoặc <strong>mã tham chiếu</strong> của shop. Mã đơn (DH/DC) chỉ
          hiện để xem, không dùng để tính đơn hoàn hay đơn nhận COD.
          Chỉ cần EMS đã báo <strong>đơn hoàn</strong> (phát hoàn / chuyển hoàn…) — không bắt buộc có đơn shop trên web; nếu có đơn sẽ cập nhật thêm trạng thái đơn và hủy affiliate.
        </p>
        <div className="space-y-3">
          <label className="block text-sm font-medium text-gray-700">
            Danh sách mã (EMS hoặc mã tham chiếu)
          </label>
          <textarea
            value={shopReturnText}
            onChange={(e) => {
              setShopReturnText(e.target.value);
              setShopReturnError(null);
              setShopReturnPreviewError(null);
              setShopReturnResult(null);
            }}
            rows={4}
            placeholder={'EE123456789VN\nH11022607'}
            className="w-full rounded-lg border border-gray-300 px-3 py-2 text-sm font-mono placeholder:text-gray-400 focus:border-orange-500 focus:ring-1 focus:ring-orange-500"
          />
          <p className="text-xs text-gray-500">
            Mỗi mã EMS hoặc mã tham chiếu tính một vận đơn. Mã đơn trong bảng kết quả chỉ để xem. Tự tra cứu sau
            ~0,4s khi ngừng gõ; đồng thời điền và tra SKU kho bên dưới. Hai trạng thái:{' '}
            <strong>Có thể xác nhận</strong> = EMS đã báo đơn hoàn · <strong>Đã xác nhận nhận hàng</strong> = shop đã
            ghi nhận trước.
          </p>
        </div>
        <div className="flex flex-col sm:flex-row sm:items-center gap-3 flex-wrap">
          <input
            ref={shopReturnFileRef}
            type="file"
            accept=".xls,.xlsx,.xlsm"
            className="block w-full sm:flex-1 min-w-[200px] text-sm text-gray-700 file:mr-3 file:py-2 file:px-4 file:rounded-lg file:border-0 file:bg-orange-50 file:text-orange-700 hover:file:bg-orange-100"
            onChange={(e) => {
              setShopReturnFile(e.target.files?.[0] ?? null);
              setShopReturnError(null);
            }}
          />
          <ImportSampleDownloadButton
            onDownload={() => adminShippingAPI.downloadShopReturnConfirmSample()}
            onError={setShopReturnError}
            className="inline-flex items-center justify-center rounded-lg border border-orange-300 bg-orange-50 px-4 py-2 text-sm font-medium text-orange-800 hover:bg-orange-100 disabled:opacity-50 shrink-0"
          />
          <button
            type="button"
            onClick={() => void runShopReturnConfirm()}
            disabled={
              shopReturnLoading ||
              shopReturnPreviewLoading ||
              (!shopReturnText.trim() && !shopReturnFile) ||
              (!shopReturnFile && (shopReturnPreview?.confirmable_count ?? 0) < 1)
            }
            className="inline-flex items-center justify-center rounded-lg bg-orange-600 px-4 py-2 text-sm font-medium text-white hover:bg-orange-700 disabled:opacity-50 shrink-0"
          >
            {shopReturnLoading ? 'Đang xử lý…' : 'Xác nhận đơn hoàn'}
          </button>
        </div>
        {shopReturnPreviewLoading ? (
          <p className="text-xs text-gray-500">Đang tra cứu trạng thái EMS…</p>
        ) : null}
        {shopReturnPreviewError ? (
          <div className="bg-red-50 border border-red-200 text-red-700 rounded-lg px-4 py-3 text-sm">
            {shopReturnPreviewError}{' '}
            <button
              type="button"
              className="underline font-medium"
              onClick={() => {
                const text = shopReturnText.trim();
                if (!text) return;
                void (async () => {
                  setShopReturnPreviewLoading(true);
                  setShopReturnPreviewError(null);
                  try {
                    const data = await adminShippingAPI.previewShopReturns({ text });
                    setShopReturnPreview(data);
                    await syncWarehouseFromShopReturnRef.current(lastShopReturnToken(text), data);
                  } catch (err) {
                    setShopReturnPreviewError(
                      err instanceof Error ? err.message : 'Không tra cứu được mã — thử lại',
                    );
                  } finally {
                    setShopReturnPreviewLoading(false);
                  }
                })();
              }}
            >
              Thử lại
            </button>
          </div>
        ) : null}
        {shopReturnFile ? <p className="text-xs text-gray-500">File Excel: {shopReturnFile.name}</p> : null}

        {shopReturnError ? (
          <div className="bg-red-50 border border-red-200 text-red-700 rounded-lg px-4 py-3 text-sm">
            {shopReturnError}
          </div>
        ) : null}

        {(shopReturnResult || shopReturnPreview) && !shopReturnLoading ? (
          <div className="space-y-3">
            {shopReturnResult ? (
              <div
                className={`rounded-lg border px-4 py-3 text-sm ${
                  shopReturnResult.error_count > 0
                    ? 'bg-amber-50 border-amber-200 text-amber-950'
                    : 'bg-emerald-50 border-emerald-200 text-emerald-950'
                }`}
              >
                <strong>{shopReturnResult.confirmed_count.toLocaleString('vi-VN')}</strong> đã xác nhận nhận hàng ·{' '}
                <strong>{shopReturnResult.error_count.toLocaleString('vi-VN')}</strong> chưa xác nhận / chưa đủ điều kiện
              </div>
            ) : shopReturnPreview ? (
              <div className="rounded-lg border border-slate-200 bg-slate-50 px-4 py-3 text-sm text-slate-800">
                <strong className="text-emerald-800">{shopReturnPreview.confirmable_count ?? 0}</strong> có thể
                xác nhận ·{' '}
                <strong className="text-amber-800">{shopReturnPreview.already_returned_count ?? 0}</strong> đã xác
                nhận trước · <strong>{shopReturnPreview.error_count ?? 0}</strong> chưa đủ điều kiện
              </div>
            ) : null}
            {(shopReturnResult?.warnings?.length ?? shopReturnPreview?.warnings?.length) ? (
              <div className="bg-amber-50 border border-amber-200 text-amber-900 rounded-lg px-4 py-3 text-sm space-y-1">
                {(shopReturnResult?.warnings ?? shopReturnPreview?.warnings ?? []).map((w) => (
                  <p key={w}>{w}</p>
                ))}
              </div>
            ) : null}
            {shopReturnDisplayRows.length > 0 ? (
              <CollapsibleListPanel
                title="Chi tiết từng mã"
                summary={`${shopReturnDisplayRows.length} dòng`}
                expanded={shopReturnListExpanded}
                onToggle={() => setShopReturnListExpanded((v) => !v)}
              >
                <div className="overflow-x-auto rounded-xl border border-gray-200">
                  <table className="min-w-full text-sm">
                    <thead className="bg-gray-50 text-gray-600">
                      <tr>
                        <th className="px-3 py-2 text-left font-medium">#</th>
                        <th className="px-3 py-2 text-left font-medium">Mã nhập</th>
                        <th className="px-3 py-2 text-left font-medium" title="Chỉ để xem — không dùng để đối chiếu">
                          Mã đơn
                        </th>
                        <th className="px-3 py-2 text-left font-medium">Trạng thái EMS</th>
                        <th className="px-3 py-2 text-left font-medium">Đơn shop</th>
                        <th className="px-3 py-2 text-left font-medium">Kết quả</th>
                        <th className="px-3 py-2 text-left font-medium">Ghi chú</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-gray-100">
                      {shopReturnDisplayRows.map((row: ShopReturnConfirmRow) => {
                        const st = shopReturnResultBadge(row.status);
                        return (
                          <tr key={`${row.row_number}:${row.raw}:${row.status}`} className="hover:bg-gray-50/80">
                            <td className="px-3 py-2 text-gray-500 tabular-nums">{row.row_number || '—'}</td>
                            <td className="px-3 py-2 text-gray-700 max-w-[140px] truncate" title={row.raw}>
                              {row.raw || '—'}
                            </td>
                            <td className="px-3 py-2 font-mono font-medium">
                              {row.order_code ? (
                                row.order_id ? (
                                  <Link
                                    href={adminOrderDetailHref(row.order_code)}
                                    className="text-orange-700 hover:underline"
                                  >
                                    {row.order_code}
                                  </Link>
                                ) : (
                                  <span className="text-orange-800">{row.order_code}</span>
                                )
                              ) : (
                                <span className="text-gray-400">—</span>
                              )}
                            </td>
                            <td className="px-3 py-2 text-gray-800 max-w-[200px]" title={row.ems_status ?? undefined}>
                              {row.ems_status?.trim() ? (
                                <span className="line-clamp-2">{row.ems_status}</span>
                              ) : (
                                <span className="text-gray-400">—</span>
                              )}
                            </td>
                            <td className="px-3 py-2 text-gray-700 whitespace-nowrap">
                              {formatShopOrderStatus(row.order_status)}
                            </td>
                            <td className="px-3 py-2">
                              <span
                                className={`inline-flex rounded-full border px-2 py-0.5 text-xs font-medium ${st.badge}`}
                              >
                                {st.label}
                              </span>
                            </td>
                            <td className="px-3 py-2 text-gray-600 max-w-xs">{row.message || '—'}</td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              </CollapsibleListPanel>
            ) : null}
          </div>
        ) : null}
      </section>

      <section className="bg-white border border-amber-200 rounded-xl p-5 shadow-sm space-y-4">
        <h2 className="text-lg font-semibold text-gray-900">Nhập hàng hoàn vào kho thanh lý</h2>
        <p className="text-sm text-gray-600">
          Nhập mã kho đầy đủ như import (vd. <strong>H9441/1/xl</strong>) hoặc mã gốc <strong>H9441</strong>.
          Mã nguồn <strong>A932203996836/40/1</strong> (1688) hoặc <strong>T932203996836/40/1</strong> (Tmall)
          — nếu chưa có SP gốc, đăng lên web rồi nhập kho thanh lý.
          Dán cả chuỗi cột H EMS cũng được — hệ thống chỉ giữ phần <strong>trước dấu «-»</strong> (vd.{' '}
          <span className="font-mono">L3712/M/1</span>).
        </p>
        <div className="flex flex-col sm:flex-row gap-3 sm:items-end">
          <div className="flex-1">
            <label className="block text-sm font-medium text-gray-700 mb-1">Mã SKU</label>
            <p className="text-xs text-gray-500 mb-1.5">
              Mã 1688/Tmall: <span className="font-mono">A…/4</span> = ô ảnh màu #4 (không phải size) ·{' '}
              <span className="font-mono">A…/45/4</span> = size 45, ô ảnh #4
            </p>
            <input
              type="text"
              value={returnWhSkuInput}
              onChange={(e) => {
                setReturnWhSkuInput(normalizeWarehouseSkuFromEmsLabel(e.target.value));
                setReturnWhLookupError(null);
              }}
              onPaste={(e) => {
                const pasted = e.clipboardData.getData('text');
                if (!pasted) return;
                e.preventDefault();
                setReturnWhSkuInput(normalizeWarehouseSkuFromEmsLabel(pasted));
                setReturnWhLookupError(null);
              }}
              onKeyDown={(e) => {
                if (e.key === 'Enter') {
                  e.preventDefault();
                  void runReturnWarehouseLookup();
                }
              }}
              placeholder="H0723, khH0723/40/3"
              className="w-full rounded-lg border border-gray-300 px-3 py-2 text-sm font-mono focus:border-amber-500 focus:ring-1 focus:ring-amber-500"
            />
          </div>
          <button
            type="button"
            onClick={() => void runReturnWarehouseLookup()}
            disabled={returnWhLookupLoading || !returnWhSkuInput.trim()}
            className="inline-flex items-center justify-center rounded-lg border border-amber-300 bg-amber-50 px-4 py-2 text-sm font-medium text-amber-900 hover:bg-amber-100 disabled:opacity-50"
          >
            {returnWhLookupLoading ? 'Đang tra…' : 'Tra cứu SKU'}
          </button>
        </div>

        {returnWhLookupError ? (
          <div className="bg-red-50 border border-red-200 text-red-700 rounded-lg px-4 py-3 text-sm">
            {returnWhLookupError}
          </div>
        ) : null}

        {returnWhLookup ? (
          <div className="space-y-4 border border-amber-100 rounded-lg p-4 bg-amber-50/40">
            <div className="text-sm text-gray-800">
              <span className="font-medium">SKU gốc:</span>{' '}
              <code className="font-mono text-amber-900">{returnWhLookup.base_sku}</code>
              {returnWhLookup.parent && !returnWhLookup.parent.listing_prefix_matched ? (
                <>
                  {' '}
                  · <span className="font-medium">SP gốc:</span> {returnWhLookup.parent.name} (
                  <code className="font-mono">{returnWhLookup.parent.product_id}</code>)
                </>
              ) : null}
              {!returnWhLookup.parent && returnWhLookup.needs_parent_publish && returnWhLookup.listing_source ? (
                <span className="text-blue-800">
                  {' '}
                  · Chưa có dòng sale kho — «Nhập kho» sẽ tạo SP sale độc lập (vd. A…/size/…)
                </span>
              ) : null}
              {!returnWhLookup.parent && !returnWhLookup.needs_parent_publish ? (
                <span className="text-amber-800"> · Chưa có SP gốc — sẽ dùng dòng kho mẫu nếu có</span>
              ) : null}
            </div>

            {returnWhLookup.parent?.listing_prefix_matched ? (
              <div className="rounded-lg border border-emerald-300 bg-emerald-50/80 p-4 space-y-3">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="inline-flex rounded-full bg-emerald-200 px-2.5 py-0.5 text-xs font-semibold text-emerald-950">
                    Đã có SP trên shop — trùng mã nguồn {returnWhLookup.listing_source?.listing_prefix}
                  </span>
                  {returnWhLookup.listing_source?.link_default ? (
                    <a
                      href={returnWhLookup.listing_source.link_default}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="inline-flex items-center rounded-lg border border-blue-300 bg-white px-2.5 py-1 text-xs font-medium text-blue-900 hover:bg-blue-50"
                    >
                      Mở {returnWhLookup.listing_source.platform === '1688' ? '1688' : 'Tmall'}
                    </a>
                  ) : null}
                  {returnWhLookup.parent.slug ? (
                    <Link
                      href={`/products/${returnWhLookup.parent.slug}`}
                      target="_blank"
                      className="inline-flex items-center rounded-lg border border-emerald-400 bg-white px-2.5 py-1 text-xs font-medium text-emerald-900 hover:bg-emerald-100/60"
                    >
                      Xem trên web
                    </Link>
                  ) : null}
                </div>
                <div className="flex flex-col sm:flex-row gap-4">
                  {resolveDisplayImageUrl(returnWhLookup.parent.main_image) ? (
                    // eslint-disable-next-line @next/next/no-img-element
                    <img
                      src={resolveDisplayImageUrl(returnWhLookup.parent.main_image)!}
                      alt=""
                      className="h-28 w-28 rounded-lg border border-emerald-200 object-cover shrink-0"
                      loading="lazy"
                      referrerPolicy="no-referrer"
                    />
                  ) : null}
                  <div className="min-w-0 space-y-1 text-sm">
                    <p className="font-semibold text-gray-900">{returnWhLookup.parent.name}</p>
                    <p className="text-gray-700">
                      Mã SP: <code className="font-mono text-xs">{returnWhLookup.parent.product_id}</code>
                    </p>
                    <p className="text-gray-700 tabular-nums">
                      Giá list: <strong>{formatVnd(returnWhLookup.parent.price)}</strong>
                    </p>
                    {returnWhLookup.parent.chinese_name ? (
                      <p className="text-gray-600">
                        Tên Trung: <span className="font-medium">{returnWhLookup.parent.chinese_name}</span>
                      </p>
                    ) : null}
                    {returnWhLookup.parent.category ? (
                      <p className="text-gray-600">
                        Danh mục: {returnWhLookup.parent.category}
                        {returnWhLookup.parent.subcategory ? ` › ${returnWhLookup.parent.subcategory}` : ''}
                        {returnWhLookup.parent.sub_subcategory
                          ? ` › ${returnWhLookup.parent.sub_subcategory}`
                          : ''}
                      </p>
                    ) : null}
                  </div>
                </div>
                <p className="text-xs text-emerald-900">
                  Dùng màu/size bên dưới từ SP gốc — bấm «Nhập kho» để cộng tồn thanh lý.
                </p>
              </div>
            ) : returnWhLookup.listing_source?.link_default ? (
              <div className="flex flex-wrap items-center gap-3 text-sm">
                <a
                  href={returnWhLookup.listing_source.link_default}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="inline-flex items-center rounded-lg border border-blue-300 bg-blue-50 px-3 py-1.5 font-medium text-blue-900 hover:bg-blue-100"
                >
                  Mở{' '}
                  {returnWhLookup.listing_source.platform === '1688'
                    ? '1688'
                    : 'Tmall'}{' '}
                  (id {returnWhLookup.listing_source.offer_id})
                </a>
                <span className="text-gray-600 font-mono text-xs break-all">
                  {returnWhLookup.listing_source.link_default}
                </span>
              </div>
            ) : null}

            {returnWhLookup.needs_parent_publish && !returnWhLookup.parent ? (
              <div className="space-y-3 rounded-lg border border-blue-200 bg-blue-50/60 p-4">
                <p className="text-sm font-medium text-blue-950">
                  Chưa có dòng sale kho — bấm «Nhập kho» sẽ tạo SP sale độc lập (DeepSeek dịch tên, tiền tố Sale
                  Sốc), không tạo SP gốc trên shop. Ảnh màu = ảnh đại diện + gallery; trường khác có thể để trống.
                </p>
                <div className="grid gap-3 sm:grid-cols-2">
                  <div className="sm:col-span-2">
                    <label className="block text-sm font-medium text-gray-700 mb-1">Tên tiếng Trung</label>
                    <input
                      type="text"
                      value={returnWhChineseName}
                      onChange={(e) => setReturnWhChineseName(e.target.value)}
                      placeholder="商品中文标题…"
                      className="w-full rounded-lg border border-gray-300 px-3 py-2 text-sm"
                    />
                  </div>
                  <div>
                    <label className="block text-sm font-medium text-gray-700 mb-1">Giá list (VNĐ)</label>
                    <input
                      type="text"
                      inputMode="numeric"
                      value={returnWhPrice}
                      onChange={(e) => setReturnWhPrice(e.target.value)}
                      placeholder="1350000"
                      className="w-full rounded-lg border border-gray-300 px-3 py-2 text-sm tabular-nums"
                    />
                  </div>
                  <div>
                    <label className="block text-sm font-medium text-gray-700 mb-1">Link ảnh màu</label>
                    <input
                      type="url"
                      value={returnWhColorImage}
                      onChange={(e) => setReturnWhColorImage(e.target.value)}
                      placeholder="https://…"
                      className="w-full rounded-lg border border-gray-300 px-3 py-2 text-sm"
                    />
                  </div>
                </div>
              </div>
            ) : null}

            <div>
              <p className="text-sm font-medium text-gray-700 mb-2">Màu sắc</p>
              <div className="flex flex-wrap gap-2 mb-2">
                {returnWhLookup.colors.map((c) => {
                  const active = returnWhColor === c.key;
                  return (
                    <button
                      key={c.key}
                      type="button"
                      onClick={() => {
                        setReturnWhColor(c.key);
                        setReturnWhColorName(c.name?.trim() || 'Như ảnh');
                        if (c.image) setReturnWhColorImage(c.image);
                      }}
                      className={`inline-flex items-center gap-2 rounded-lg border px-3 py-1.5 text-sm ${
                        active
                          ? 'border-amber-600 bg-amber-100 text-amber-950 ring-1 ring-amber-500'
                          : 'border-gray-200 bg-white text-gray-800 hover:border-amber-300'
                      }`}
                    >
                      {resolveDisplayImageUrl(c.image) ? (
                        // eslint-disable-next-line @next/next/no-img-element
                        <img
                          src={resolveDisplayImageUrl(c.image)!}
                          alt=""
                          className="h-8 w-8 rounded object-cover"
                          loading="lazy"
                          referrerPolicy="no-referrer"
                        />
                      ) : null}
                      {c.name}
                    </button>
                  );
                })}
              </div>
              <label className="block text-sm font-medium text-gray-700 mb-1">Tên màu (có thể sửa)</label>
              <input
                type="text"
                value={returnWhColorName}
                onChange={(e) => setReturnWhColorName(e.target.value)}
                placeholder="Như ảnh"
                className="w-full max-w-md rounded-lg border border-gray-300 px-3 py-2 text-sm"
              />
            </div>

            <div>
              <p className="text-sm font-medium text-gray-700 mb-2">Size</p>
              <label className="mb-2 flex items-center gap-2 text-sm text-gray-700">
                <input
                  type="checkbox"
                  checked={returnWhNoSize}
                  onChange={(e) => {
                    setReturnWhNoSize(e.target.checked);
                    if (e.target.checked) setReturnWhSize('');
                  }}
                  className="rounded border-gray-300 text-amber-600 focus:ring-amber-500"
                />
                Không có size (túi xách, đồng hồ, phụ kiện…)
              </label>
              {!returnWhNoSize ? (
                <>
                  <div className="flex flex-wrap gap-2">
                    {returnWhLookup.sizes.length ? (
                      returnWhLookup.sizes.map((s) => {
                        const active = returnWhSize === s;
                        return (
                          <button
                            key={s}
                            type="button"
                            onClick={() => setReturnWhSize(s)}
                            className={`min-w-[3rem] rounded-lg border px-3 py-1.5 text-sm font-medium ${
                              active
                                ? 'border-amber-600 bg-amber-100 text-amber-950'
                                : 'border-gray-200 bg-white text-gray-800 hover:border-amber-300'
                            }`}
                          >
                            {s}
                          </button>
                        );
                      })
                    ) : (
                      <p className="text-sm text-gray-500">
                        Chưa có size trên SP gốc — nhập size thủ công (nếu có):
                      </p>
                    )}
                  </div>
                  {!returnWhLookup.sizes.length || returnWhLookup.needs_parent_publish ? (
                    <input
                      type="text"
                      value={returnWhSize}
                      onChange={(e) => setReturnWhSize(e.target.value)}
                      placeholder="40 (bỏ trống nếu không có)"
                      className="mt-2 w-40 rounded-lg border border-gray-300 px-3 py-2 text-sm font-mono"
                    />
                  ) : null}
                </>
              ) : (
                <p className="text-sm text-amber-900">
                  Mã kho sẽ giữ dạng ô ảnh màu (vd.{' '}
                  <span className="font-mono">{returnWhLookup.base_sku}/4</span> — không thêm size vào mã.
                </p>
              )}
            </div>

            <div className="flex flex-wrap items-end gap-4">
              <div>
                <label className="block text-sm font-medium text-gray-700 mb-1">Số lượng nhập kho</label>
                <input
                  type="number"
                  min={1}
                  max={500}
                  value={returnWhQty}
                  onChange={(e) => setReturnWhQty(Math.max(1, parseInt(e.target.value, 10) || 1))}
                  disabled={Boolean(returnWhIntakeResult?.ok)}
                  className="w-28 rounded-lg border border-gray-300 px-3 py-2 text-sm tabular-nums disabled:bg-gray-100"
                />
              </div>
              {returnWhIntakeResult?.ok && returnWhIntakeResult.product_id ? (
                <div className="flex flex-wrap items-center gap-2">
                  {(() => {
                    const viewSlug = productPathSlugFromApi(
                      returnWhIntakeResult.slug,
                      returnWhIntakeResult.product_id,
                    );
                    return viewSlug ? (
                      <Link
                        href={`/products/${encodeURIComponent(viewSlug)}`}
                        target="_blank"
                        rel="noopener noreferrer"
                        className="inline-flex items-center justify-center rounded-lg bg-emerald-600 px-5 py-2 text-sm font-semibold text-white hover:bg-emerald-700"
                      >
                        Xem sản phẩm kho
                      </Link>
                    ) : (
                      <span className="text-sm text-gray-600">
                        Đã lưu <code className="font-mono">{returnWhIntakeResult.product_id}</code> — chưa có slug
                      </span>
                    );
                  })()}
                  <button
                    type="button"
                    onClick={() => {
                      setReturnWhIntakeResult(null);
                      setReturnWhIntakeError(null);
                    }}
                    className="inline-flex items-center justify-center rounded-lg border border-amber-300 bg-white px-4 py-2 text-sm font-medium text-amber-900 hover:bg-amber-50"
                  >
                    Nhập tiếp
                  </button>
                </div>
              ) : (
                <div className="flex flex-col gap-1">
                  <button
                    type="button"
                    onClick={() => void runReturnWarehouseIntake()}
                    disabled={returnWhIntakeLoading || !returnWhIntakeGate.can}
                    className="inline-flex items-center justify-center rounded-lg bg-amber-600 px-5 py-2 text-sm font-semibold text-white hover:bg-amber-700 disabled:opacity-50"
                  >
                    {returnWhIntakeLoading
                      ? returnWhLookup.needs_parent_publish && !returnWhLookup.parent
                        ? 'Đang tạo SP sale + nhập kho…'
                        : 'Đang nhập kho…'
                      : returnWhLookup.needs_parent_publish && !returnWhLookup.parent
                        ? 'Nhập kho (tạo SP sale kho)'
                        : 'Nhập kho'}
                  </button>
                  {!returnWhIntakeLoading && !returnWhIntakeGate.can && returnWhIntakeGate.reason ? (
                    <p className="text-xs text-amber-900">{returnWhIntakeGate.reason}</p>
                  ) : null}
                </div>
              )}
            </div>

            {returnWhIntakeResult ? (
              <div className="bg-emerald-50 border border-emerald-200 text-emerald-900 rounded-lg px-4 py-3 text-sm">
                {returnWhIntakeResult.message}
              </div>
            ) : null}
            {returnWhIntakeError ? (
              <div className="bg-red-50 border border-red-200 text-red-700 rounded-lg px-4 py-3 text-sm">
                {returnWhIntakeError}
              </div>
            ) : null}

            {returnWhLookup.variants.length > 0 ? (
              <div>
                <p className="text-xs font-medium text-gray-600 mb-2">Tồn kho thanh lý hiện có ({returnWhLookup.warehouse_row_count})</p>
                <div className="overflow-x-auto rounded-lg border border-gray-200 bg-white">
                  <table className="min-w-full text-xs">
                    <thead className="bg-gray-50 text-gray-600">
                      <tr>
                        <th className="px-2 py-1.5 text-left">Mã kho</th>
                        <th className="px-2 py-1.5 text-left">Màu</th>
                        <th className="px-2 py-1.5 text-left">Size</th>
                        <th className="px-2 py-1.5 text-right">Tồn</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-gray-100">
                      {returnWhLookup.variants.map((v) => (
                        <tr key={v.product_id}>
                          <td className="px-2 py-1.5 font-mono">{v.product_id}</td>
                          <td className="px-2 py-1.5">{v.color || '—'}</td>
                          <td className="px-2 py-1.5">{v.size || '—'}</td>
                          <td className="px-2 py-1.5 text-right tabular-nums">{v.available}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            ) : null}
          </div>
        ) : null}
      </section>

      <section className="bg-white border border-gray-200 rounded-xl p-5 shadow-sm space-y-4">
        <h2 className="text-lg font-semibold text-gray-900">4. Import đối soát cước</h2>
        <p className="text-sm text-gray-600">
          File cước shop (<strong>.xls</strong>): cột <strong>A</strong> mã đơn (Ma_E1), cột <strong>B</strong> ngày
          gửi hàng (ngày đối soát = ngày gửi gần nhất trong file), cột <strong>L</strong> cước, cột <strong>W</strong>{' '}
          mã tham chiếu. Khớp vận đơn theo mã đơn hoặc mã tham chiếu. Mã phải đã có trong bảng vận chuyển và{' '}
          <strong>chưa từng đối soát cước</strong>.
          Cước phí &gt; <strong>70.000 đ</strong> sẽ được cảnh báo để xem lại.
        </p>
        <div className="flex flex-col sm:flex-row sm:items-center gap-3 flex-wrap">
          <input
            ref={freightFileRef}
            type="file"
            accept=".xls,.xlsx,.xlsm"
            className="block w-full sm:flex-1 min-w-[200px] text-sm text-gray-700 file:mr-3 file:py-2 file:px-4 file:rounded-lg file:border-0 file:bg-violet-50 file:text-violet-700 hover:file:bg-violet-100"
            onChange={(e) => {
              setFreightFile(e.target.files?.[0] ?? null);
              setFreightError(null);
            }}
          />
          <ImportSampleDownloadButton
            onDownload={() => adminFreightSettlementAPI.downloadImportSample()}
            onError={setFreightError}
            className="inline-flex items-center justify-center rounded-lg border border-violet-300 bg-violet-50 px-4 py-2 text-sm font-medium text-violet-800 hover:bg-violet-100 disabled:opacity-50 shrink-0"
          />
          <button
            type="button"
            onClick={() => void runFreightImport()}
            disabled={freightLoading || !freightFile || freightListLoading}
            className="inline-flex items-center justify-center rounded-lg bg-violet-600 px-4 py-2 text-sm font-medium text-white hover:bg-violet-700 disabled:opacity-50 shrink-0"
          >
            {freightLoading ? 'Đang đối soát cước…' : 'Import đối soát cước'}
          </button>
        </div>
        {freightFile ? <p className="text-xs text-gray-500">Đã chọn: {freightFile.name}</p> : null}

        {freightError ? (
          <div className="bg-red-50 border border-red-200 text-red-700 rounded-lg px-4 py-3 text-sm">
            {freightError}{' '}
            <button type="button" onClick={() => void loadFreightSettlements()} className="underline font-medium">
              Thử lại
            </button>
          </div>
        ) : null}

        {freightResult?.import_batch && !freightLoading ? (
          <div className="bg-violet-50 border border-violet-200 text-violet-900 rounded-lg px-4 py-3 text-sm">
            <strong>{freightBatchDateLabel(freightResult.import_batch)}</strong> ·{' '}
            <strong>{freightResult.import_batch.settled_count}</strong> thành công ·{' '}
            <strong>{freightResult.import_batch.already_settled_count}</strong> đã đối soát trước ·{' '}
            <strong>{freightResult.import_batch.record_not_found_count}</strong> không có trong DB · tổng cước{' '}
            <strong>{formatVnd(freightResult.import_batch.total_freight_amount)}</strong>
            {freightResult.import_batch.high_fee_warning_count > 0 ? (
              <>
                {' '}
                · <strong className="text-amber-800">{freightResult.import_batch.high_fee_warning_count}</strong> mã cước
                &gt; 70.000 đ
              </>
            ) : null}
          </div>
        ) : null}

        {freightResult?.warnings?.length ? (
          <div className="bg-amber-50 border border-amber-200 text-amber-900 rounded-lg px-4 py-3 text-sm space-y-1">
            {freightResult.warnings.map((w) => (
              <p key={w}>{w}</p>
            ))}
          </div>
        ) : null}

        {freightListLoading ? (
          <div className="bg-gray-50 border border-gray-200 rounded-xl px-4 py-8 text-center text-sm text-gray-500">
            Đang tải lịch sử đối soát cước…
          </div>
        ) : freightResult?.batches.length ? (
          <>
          <SettlementBatchHistoryList
            countLabel="đợt đối soát cước đã lưu"
            batches={freightResult.batches}
            selectedBatchId={selectedFreightBatchId}
            onSelect={(id) => {
              setSelectedFreightBatchId(id);
              setFreightListExpanded(true);
            }}
            formatLine={formatFreightBatchSummaryLine}
            accent="violet"
            kind="freight"
          />
          <CollapsibleListPanel
            title="Danh sách đối soát cước"
            summary={freightListCollapseSummary}
            expanded={freightListExpanded}
            onToggle={() => setFreightListExpanded((v) => !v)}
          >
            <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-7 gap-3">
              {[
                ['Tổng mã', freightSummary?.total_rows ?? 0, 'all'],
                ['Đã đối soát', freightSummary?.settled ?? 0, 'settled'],
                ['Đã DS trước', freightSummary?.already_settled ?? 0, 'already_settled'],
                ['Không có DB', freightSummary?.record_not_found ?? 0, 'record_not_found'],
                ['Lỗi parse', freightSummary?.parse_error ?? 0, 'parse_error'],
              ].map(([label, count, key]) => (
                <button
                  key={String(key)}
                  type="button"
                  onClick={() => setFreightFilter(key as FreightFilterKey)}
                  className={`rounded-xl border px-3 py-3 text-left transition ${
                    freightFilter === key ? 'border-violet-500 ring-2 ring-violet-100' : 'border-gray-200 bg-white'
                  }`}
                >
                  <div className="text-xs text-gray-500">{label}</div>
                  <div className="text-xl font-semibold text-gray-900">{count}</div>
                </button>
              ))}
              <div className="rounded-xl border border-amber-200 bg-amber-50 px-3 py-3">
                <div className="text-xs text-amber-800">Cảnh báo &gt; 70k</div>
                <div className="text-xl font-semibold text-amber-900">
                  {freightSummary?.high_fee_warning_count ?? 0}
                </div>
              </div>
              <div className="rounded-xl border border-gray-200 bg-white px-3 py-3">
                <div className="text-xs text-gray-500">Tổng cước (OK)</div>
                <div className="text-lg font-semibold text-violet-800">
                  {formatVnd(freightSummary?.total_freight_amount ?? 0)}
                </div>
              </div>
            </div>

            <div className="bg-white border border-gray-200 rounded-xl overflow-hidden shadow-sm">
              <div className="px-4 py-3 border-b border-gray-100 flex flex-wrap items-center justify-between gap-3">
                <div>
                  <h3 className="text-base font-semibold text-gray-900">Bảng đối soát cước</h3>
                  <span className="text-sm text-gray-500">{filteredFreightRows.length} dòng</span>
                </div>
                {activeFreightBatch ? (
                  <span className="text-sm text-gray-600">
                    Đợt: <strong>{settlementBatchTitle(activeFreightBatch, 'freight')}</strong>
                  </span>
                ) : null}
              </div>
              <div className="overflow-x-auto">
                <table className="min-w-full text-sm">
                  <thead className="bg-gray-50 text-gray-600">
                    <tr>
                      <th className="px-3 py-2 text-left font-medium">#</th>
                      <th className="px-3 py-2 text-left font-medium">Mã đơn</th>
                      <th className="px-3 py-2 text-right font-medium">Cước</th>
                      <th className="px-3 py-2 text-left font-medium">Cảnh báo</th>
                      <th className="px-3 py-2 text-left font-medium">Kết quả</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-gray-100">
                    {filteredFreightRows.length === 0 ? (
                      <tr>
                        <td colSpan={5} className="px-4 py-8 text-center text-gray-500">
                          Không có dòng trong bộ lọc này.
                        </td>
                      </tr>
                    ) : (
                      filteredFreightRows.map((row) => (
                        <tr
                          key={row.id ?? `${row.row_number}:${row.ems_tracking_code}`}
                          className={`align-top ${row.high_fee_warning === 'yes' ? 'bg-amber-50/60' : ''}`}
                        >
                          <td className="px-3 py-3 text-gray-500">{row.row_number}</td>
                          <td className="px-3 py-3 font-medium text-gray-900">{row.ems_tracking_code || '—'}</td>
                          <td className="px-3 py-3 text-right tabular-nums">{formatVnd(row.freight_amount)}</td>
                          <td className="px-3 py-3">
                            {row.high_fee_warning === 'yes' ? (
                              <span className="inline-flex rounded-full border border-amber-300 bg-amber-100 px-2 py-0.5 text-xs font-medium text-amber-900">
                                Cước &gt; 70.000 đ — xem lại
                              </span>
                            ) : (
                              '—'
                            )}
                          </td>
                          <td className="px-3 py-3">
                            <span
                              className={`inline-flex rounded-full border px-2 py-0.5 text-xs font-medium ${
                                FREIGHT_RECONCILE_BADGE[row.reconcile_status] || FREIGHT_RECONCILE_BADGE.parse_error
                              }`}
                            >
                              {FREIGHT_RECONCILE_LABELS[row.reconcile_status] || row.reconcile_status}
                            </span>
                            {row.reconcile_message ? (
                              <p className="text-xs text-gray-600 mt-2 max-w-sm">{row.reconcile_message}</p>
                            ) : null}
                          </td>
                        </tr>
                      ))
                    )}
                  </tbody>
                </table>
              </div>
            </div>
          </CollapsibleListPanel>
          </>
        ) : (
          <div className="bg-gray-50 border border-gray-200 rounded-xl px-4 py-8 text-center text-sm text-gray-500">
            Chưa có lần đối soát cước nào. Upload file cước shop để bắt đầu.
          </div>
        )}
      </section>

      {error ? (
        <div className="bg-red-50 border border-red-200 text-red-700 rounded-lg px-4 py-3 text-sm">
          {error}{' '}
          <button type="button" onClick={() => void loadRecords()} className="underline font-medium">
            Thử lại
          </button>
        </div>
      ) : null}

      {trackingJob && ['queued', 'running'].includes(trackingJob.status) ? (
        <div
          className={`rounded-lg px-4 py-3 text-sm border ${
            trackingJob.is_stale
              ? 'bg-amber-50 border-amber-300 text-amber-950'
              : 'bg-indigo-50 border-indigo-200 text-indigo-900'
          }`}
        >
          <div className="font-medium">
            {trackingJob.is_stale
              ? 'Job tra EMS có thể đã dừng trên server'
              : 'Đang tra EMS nền trên server…'}
          </div>
          <div className="mt-1">
            {trackingJob.message || 'Đang xử lý…'} ({trackingJob.processed}/{trackingJob.total})
          </div>
          <div className="mt-1 text-xs opacity-80">
            Cập nhật gần nhất: {formatStaleSeconds(trackingJob.seconds_since_update)} trước
            {trackingJob.is_stale
              ? ' — số không đổi >2 phút thường do worker backend bị restart hoặc crash.'
              : ' — nếu số tăng đều ~ mỗi vài giây thì job vẫn đang chạy.'}
          </div>
          {trackingJob.is_stale ? (
            <button
              type="button"
              onClick={() => void resumeTrackingJob()}
              disabled={trackingResumeLoading}
              className="mt-2 inline-flex items-center rounded-md bg-amber-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-amber-700 disabled:opacity-60"
            >
              {trackingResumeLoading ? 'Đang khôi phục…' : 'Tiếp tục tra EMS'}
            </button>
          ) : null}
          <div className="mt-2 h-2 rounded-full bg-indigo-100 overflow-hidden">
            <div
              className={`h-full transition-all duration-500 ${
                trackingJob.is_stale ? 'bg-amber-500' : 'bg-indigo-500'
              }`}
              style={{
                width: trackingJob.total
                  ? `${Math.min(100, Math.round((trackingJob.processed / trackingJob.total) * 100))}%`
                  : '0%',
              }}
            />
          </div>
        </div>
      ) : null}

      {trackingJob && trackingJob.status === 'completed' ? (
        <div className="bg-emerald-50 border border-emerald-200 text-emerald-900 rounded-lg px-4 py-3 text-sm">
          {trackingJob.message || `Tra EMS xong: ${trackingJob.ok}/${trackingJob.total} thành công.`}
        </div>
      ) : null}

      {trackingJob && trackingJob.status === 'failed' ? (
        <div className="bg-red-50 border border-red-200 text-red-800 rounded-lg px-4 py-3 text-sm">
          {trackingJob.message || 'Job tra EMS thất bại.'}
        </div>
      ) : null}

      {result?.warnings?.length ? (
        <div className="bg-amber-50 border border-amber-200 text-amber-900 rounded-lg px-4 py-3 text-sm space-y-1">
          {result.warnings.map((w) => (
            <p key={w}>{w}</p>
          ))}
        </div>
      ) : null}

      {listLoading && !result ? (
        <section className="bg-gray-50 border border-gray-200 rounded-xl px-4 py-10 text-center text-sm text-gray-500">
          Đang tải bảng vận chuyển…
        </section>
      ) : showTable ? (
        <>
          <section className="grid grid-cols-2 sm:grid-cols-4 lg:grid-cols-7 gap-3">
            {[
              ['Tổng dòng', result.summary.total_rows, 'all'],
              ['Khớp', result.summary.matched, 'matched'],
              ['Đang xử lý', result.summary.in_progress, 'in_progress'],
              ['Lệch', result.summary.mismatch, 'mismatch'],
              ['Chưa ghép đơn', result.summary.unlinked ?? result.summary.order_not_found, 'unlinked'],
              ['Không tra EMS', result.summary.ems_not_found, 'ems_not_found'],
              ['Lỗi parse', result.summary.parse_error, 'parse_error'],
            ].map(([label, count, key]) => (
              <button
                key={String(key)}
                type="button"
                onClick={() => applyFilter(key as FilterKey)}
                className={`rounded-xl border px-3 py-3 text-left transition ${
                  filter === key ? 'border-emerald-500 ring-2 ring-emerald-100' : 'border-gray-200 bg-white'
                }`}
              >
                <div className="text-xs text-gray-500">{label}</div>
                <div className="text-xl font-semibold text-gray-900">{count}</div>
              </button>
            ))}
          </section>

          {result.summary.breakdown?.length ? (
            <section className="bg-white border border-gray-200 rounded-xl overflow-hidden shadow-sm">
              <div className="px-4 py-3 border-b border-gray-100">
                <h2 className="text-lg font-semibold text-gray-900">Thống kê theo trạng thái đối chiếu</h2>
                <p className="text-sm text-gray-500 mt-0.5">
                  Số đơn và tổng tiền thu hộ (cột P) theo từng trạng thái
                </p>
              </div>
              <div className="overflow-x-auto">
                <table className="min-w-full text-sm">
                  <thead className="bg-gray-50 text-gray-600">
                    <tr>
                      <th className="px-4 py-2 text-left font-medium">Trạng thái</th>
                      <th className="px-4 py-2 text-right font-medium">Số đơn</th>
                      <th className="px-4 py-2 text-right font-medium">Tổng thu hộ</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-gray-100">
                    {result.summary.breakdown.map((item) => (
                      <tr
                        key={item.key}
                        className={`cursor-pointer hover:bg-gray-50 ${filter === item.key ? 'bg-emerald-50/50' : ''}`}
                        onClick={() => applyFilter(item.key as FilterKey)}
                      >
                        <td className="px-4 py-2.5">
                          <span
                            className={`inline-flex rounded-full border px-2 py-0.5 text-xs font-medium ${
                              SYNC_BADGE[item.key] || SYNC_BADGE.parse_error
                            }`}
                          >
                            {SYNC_LABELS[item.key as EmsShippingImportRow['sync_status']] || item.key}
                          </span>
                        </td>
                        <td className="px-4 py-2.5 text-right tabular-nums font-medium text-gray-900">
                          {item.count}
                        </td>
                        <td className="px-4 py-2.5 text-right tabular-nums text-gray-900">
                          {formatVnd(item.cod_total)}
                        </td>
                      </tr>
                    ))}
                    <tr className="bg-gray-50 font-semibold">
                      <td className="px-4 py-3 text-gray-900">Tổng cộng</td>
                      <td className="px-4 py-3 text-right tabular-nums text-gray-900">
                        {result.summary.total_rows}
                      </td>
                      <td className="px-4 py-3 text-right tabular-nums text-emerald-800">
                        {formatVnd(result.summary.total_cod_amount ?? 0)}
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </section>
          ) : null}

          <section id="ems-shipping-table" className="bg-white border border-gray-200 rounded-xl overflow-hidden shadow-sm">
            <div className="px-4 py-3 border-b border-gray-100 flex flex-wrap items-center justify-between gap-3">
              <div className="min-w-0 flex-1">
                <button
                  type="button"
                  onClick={() => setEmsTableExpanded((v) => !v)}
                  aria-expanded={emsTableExpanded}
                  className="flex items-start sm:items-center gap-2 text-left hover:opacity-90"
                >
                  <span
                    className={`inline-flex h-5 w-5 shrink-0 items-center justify-center text-gray-500 transition-transform ${
                      emsTableExpanded ? 'rotate-90' : ''
                    }`}
                    aria-hidden
                  >
                    ▶
                  </span>
                  <div>
                    <h2 className="text-lg font-semibold text-gray-900">Bảng vận chuyển EMS</h2>
                    <span className="text-sm text-gray-500">
                      {appliedSearch ? (
                        <>
                          Tra «{appliedSearch}»: {filteredTotal} kết quả
                          {filter !== 'all' ? ' (đã lọc trạng thái)' : ''}
                        </>
                      ) : filter === 'all' ? (
                        `${totalRows} dòng`
                      ) : (
                        `${filteredTotal} / ${totalRows} dòng`
                      )}
                      {filteredTotal > 0 && emsTableExpanded
                        ? ` · hiển thị ${displayFrom}–${displayTo}`
                        : ''}
                      {selectedKeys.size > 0 ? ` · đã chọn ${selectedKeys.size}` : ''}
                    </span>
                  </div>
                </button>
              </div>
              <div className="flex flex-wrap items-center gap-2">
                <button
                  type="button"
                  onClick={() => setEmsTableExpanded((v) => !v)}
                  className="text-sm text-emerald-700 hover:underline font-medium whitespace-nowrap"
                >
                  {emsTableExpanded ? 'Thu gọn' : 'Mở rộng'}
                </button>
                {emsTableExpanded ? (
                  <>
                    <label className="text-sm text-gray-600 flex items-center gap-1.5">
                      <span className="whitespace-nowrap">Dòng/trang</span>
                      <select
                        value={listPageSize}
                        onChange={(e) => {
                          setListPageSize(Number(e.target.value));
                          setListPage(1);
                          setSelectedKeys(new Set());
                        }}
                        className="rounded-lg border border-gray-300 bg-white px-2 py-1 text-sm"
                      >
                        {EMS_LIST_PAGE_SIZES.map((size) => (
                          <option key={size} value={size}>
                            {size}
                          </option>
                        ))}
                      </select>
                    </label>
                    {selectedKeys.size > 0 ? (
                      <button
                        type="button"
                        onClick={() => void runEmsTrackingRefresh({ ids: selectedRecordIds })}
                        disabled={refreshingEms || selectedRecordIds.length === 0}
                        className="rounded-lg border border-indigo-200 bg-indigo-50 px-3 py-1.5 text-sm font-medium text-indigo-800 hover:bg-indigo-100 disabled:opacity-50"
                      >
                        Tra EMS đã chọn ({selectedRecordIds.length})
                      </button>
                    ) : null}
                    <button
                      type="button"
                      onClick={runManualEmsRefresh}
                      disabled={refreshingEms}
                      className="rounded-lg border border-indigo-200 bg-indigo-50 px-3 py-1.5 text-sm font-medium text-indigo-800 hover:bg-indigo-100 disabled:opacity-50"
                    >
                      {refreshingEms ? 'Đang tra EMS…' : 'Tra lại EMS'}
                    </button>
                    {selectedKeys.size > 0 ? (
                      <button
                        type="button"
                        onClick={() => requestDelete([...selectedKeys])}
                        disabled={deleting}
                        className="inline-flex items-center rounded-lg border border-red-200 bg-red-50 px-3 py-1.5 text-sm font-medium text-red-700 hover:bg-red-100 disabled:opacity-50"
                      >
                        Xóa đã chọn ({selectedKeys.size})
                      </button>
                    ) : null}
                  </>
                ) : null}
              </div>
            </div>
            {emsTableExpanded ? (
              <>
                <div className="overflow-x-auto max-h-[min(70vh,720px)] overflow-y-auto">
                  <table className="min-w-full text-sm">
                <thead className="bg-gray-50 text-gray-600 sticky top-0 z-10 shadow-[0_1px_0_0_rgb(229,231,235)]">
                  <tr>
                    <th className="px-3 py-2 w-10 bg-gray-50">
                      <input
                        type="checkbox"
                        checked={allPageSelected}
                        ref={(el) => {
                          if (el) el.indeterminate = !allPageSelected && somePageSelected;
                        }}
                        onChange={toggleAllFiltered}
                        aria-label="Chọn tất cả dòng trên trang này"
                        className="rounded border-gray-300 text-emerald-600 focus:ring-emerald-500"
                      />
                    </th>
                    <th className="px-3 py-2 text-left font-medium">#</th>
                    <th className="px-3 py-2 text-left font-medium">Mã vận đơn</th>
                    <th className="px-3 py-2 text-left font-medium">Đơn shop</th>
                    <th className="px-3 py-2 text-right font-medium">Thu hộ</th>
                    <th className="px-3 py-2 text-right font-medium">Đã trả COD</th>
                    <th className="px-3 py-2 text-right font-medium">Cước EMS</th>
                    <th className="px-3 py-2 text-left font-medium">Mã EMS</th>
                    <th className="px-3 py-2 text-left font-medium">Trạng thái EMS</th>
                    <th className="px-3 py-2 text-left font-medium">Trạng thái đơn shop</th>
                    <th className="px-3 py-2 text-left font-medium">Đối chiếu</th>
                    <th className="px-3 py-2 text-right font-medium min-w-[7rem]">Thao tác</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-gray-100">
                  {pageRows.length === 0 ? (
                    <tr>
                      <td colSpan={13} className="px-4 py-8 text-center text-gray-500">
                        {totalRows === 0
                          ? 'Chưa có dòng nào. Upload file Excel EMS để bắt đầu.'
                          : appliedSearch
                            ? `Không tìm thấy dòng nào khớp «${appliedSearch}».`
                            : 'Không có dòng nào trong bộ lọc này.'}
                      </td>
                    </tr>
                  ) : (
                    pageRows.map((row) => {
                      const key = rowKey(row);
                      const checked = selectedKeys.has(key);
                      return (
                        <tr key={key} className={`align-top ${checked ? 'bg-emerald-50/40' : ''}`}>
                          <td className="px-3 py-3">
                            <input
                              type="checkbox"
                              checked={checked}
                              onChange={(e) => toggleRow(key, e.target.checked)}
                              aria-label={`Chọn dòng ${row.reference_code || row.row_number}`}
                              className="rounded border-gray-300 text-emerald-600 focus:ring-emerald-500"
                            />
                          </td>
                          <td className="px-3 py-3 text-gray-500">{row.row_number}</td>
                          <td className="px-3 py-3">
                            <div className="font-medium text-gray-900">{row.reference_code || '—'}</div>
                            <div className="text-xs text-gray-500 mt-1 line-clamp-2">{row.recipient_label}</div>
                          </td>
                          <td className="px-3 py-3">
                            {row.order_code ? (
                              row.order_id ? (
                                <Link
                                  href={adminOrderDetailHref(row.order_code)}
                                  className="text-emerald-700 hover:underline font-medium"
                                >
                                  {row.order_code}
                                </Link>
                              ) : (
                                <span className="font-medium text-gray-900">{row.order_code}</span>
                              )
                            ) : (
                              '—'
                            )}
                            {row.tracking_number_saved ? (
                              <div className="text-xs text-gray-500 mt-1">Mã lưu: {row.tracking_number_saved}</div>
                            ) : null}
                          </td>
                          <td className="px-3 py-3 text-right tabular-nums whitespace-nowrap">
                            <div>{formatCodAmount(row.cod_amount)}</div>
                            {row.cod_edited_at ? (
                              <div className="mt-0.5 space-y-0.5 text-right">
                                {row.cod_original_amount != null && row.cod_original_amount !== row.cod_amount ? (
                                  <div className="text-[11px] text-gray-400 line-through">
                                    {formatCodAmount(row.cod_original_amount)}
                                  </div>
                                ) : null}
                                <span
                                  className="inline-flex rounded-full border border-orange-300 bg-orange-50 px-1.5 py-0.5 text-[10px] font-semibold text-orange-800"
                                  title={row.cod_edit_note || 'Đã sửa COD sau khi gửi'}
                                >
                                  Sửa COD
                                </span>
                              </div>
                            ) : null}
                            {row.id != null ? (
                              <button
                                type="button"
                                onClick={() => openCodEditModal(row)}
                                className="mt-1 block ml-auto text-[11px] font-medium text-orange-700 hover:text-orange-900 hover:underline"
                              >
                                Sửa COD
                              </button>
                            ) : null}
                          </td>
                          <td className="px-3 py-3 text-right tabular-nums whitespace-nowrap">
                            <div>{formatCodPaidDisplay(row)}</div>
                            {isCodMismatchStatus(row.cod_settlement_status) ? (
                              <div className="mt-0.5 max-w-[180px] text-[11px] font-medium text-amber-800">
                                Đã đối soát nhưng lệch
                              </div>
                            ) : (
                              formatCodCollectedHint(row)
                            )}
                            {row.cod_unpaid_reason && !isCodPaidStatus(row.cod_settlement_status) ? (
                              <div className="mt-0.5 max-w-[180px] text-[11px] text-amber-900 line-clamp-2">
                                Lý do: {row.cod_unpaid_reason}
                              </div>
                            ) : null}
                            {row.cod_settlement_status ? (
                              <span
                                className={`inline-flex mt-1 rounded-full border px-2 py-0.5 text-[10px] font-medium ${
                                  COD_RECONCILE_BADGE[row.cod_settlement_status] ||
                                  COD_RECONCILE_BADGE.parse_error
                                }`}
                              >
                                {codRecordStatusLabel(row.cod_settlement_status)}
                              </span>
                            ) : null}
                            {isCodMismatchStatus(row.cod_settlement_status) && row.id != null ? (
                              <button
                                type="button"
                                onClick={() => {
                                  setCodFullConfirmError(null);
                                  setCodFullConfirm(row);
                                }}
                                className="mt-1 block text-left text-[11px] font-medium text-amber-900 underline"
                              >
                                Xác nhận EMS đã trả đủ
                              </button>
                            ) : null}
                          </td>
                          <td className="px-3 py-3 text-right tabular-nums whitespace-nowrap">
                            <div>{formatVnd(row.freight_amount)}</div>
                            {row.freight_high_fee_warning === 'yes' ? (
                              <span className="inline-flex mt-1 rounded-full border border-amber-300 bg-amber-100 px-2 py-0.5 text-[10px] font-medium text-amber-900">
                                &gt; 70k
                              </span>
                            ) : null}
                            {row.freight_settlement_status === 'settled' ? (
                              <span className="inline-flex mt-1 rounded-full border border-violet-200 bg-violet-50 px-2 py-0.5 text-[10px] font-medium text-violet-800">
                                Đã DS cước
                              </span>
                            ) : null}
                          </td>
                          <td className="px-3 py-3">{row.ems_tracking_code || '—'}</td>
                          <td className="px-3 py-3">
                            <div className="text-gray-900">{row.ems_status || row.ems_error || '—'}</div>
                            {row.ems_phase ? <div className="text-xs text-gray-500 mt-1">{row.ems_phase}</div> : null}
                          </td>
                          <td className="px-3 py-3">
                            {row.order_status ? (
                              <span
                                className={`inline-flex rounded-full border px-2 py-0.5 text-xs font-medium ${
                                  ORDER_STATUS_BADGE[row.order_status] || 'bg-gray-100 text-gray-800 border-gray-200'
                                }`}
                              >
                                {emsShopOrderStatusLabel(row)}
                              </span>
                            ) : row.order_code ? (
                              <span className="text-xs text-amber-700">Không khớp đơn khách</span>
                            ) : (
                              '—'
                            )}
                            {row.current_step_key ? (
                              <div className="text-xs text-gray-500 mt-1.5">
                                {emsTimelineLabel(row.current_step_key)}
                              </div>
                            ) : null}
                          </td>
                          <td className="px-3 py-3">
                            <span
                              className={`inline-flex rounded-full border px-2 py-0.5 text-xs font-medium ${
                                SYNC_BADGE[row.sync_status] || SYNC_BADGE.parse_error
                              }`}
                            >
                              {SYNC_LABELS[row.sync_status] || row.sync_status}
                            </span>
                            {row.sync_message ? (
                              <p className="text-xs text-gray-600 mt-2 max-w-xs">{row.sync_message}</p>
                            ) : null}
                          </td>
                          <td className="px-3 py-3 text-right">
                            <div className="flex flex-col items-end gap-1.5">
                              {row.id != null ? (
                                <button
                                  type="button"
                                  onClick={() => refreshEmsRow(row)}
                                  disabled={refreshingEms}
                                  className="text-xs font-medium text-indigo-700 hover:text-indigo-900 hover:underline whitespace-nowrap disabled:opacity-50"
                                >
                                  Tra lại EMS
                                </button>
                              ) : null}
                              {row.id != null ? (
                                <button
                                  type="button"
                                  onClick={() => openCodEditModal(row)}
                                  className="text-xs font-medium text-orange-700 hover:text-orange-900 hover:underline whitespace-nowrap"
                                >
                                  Sửa COD
                                </button>
                              ) : null}
                              <button
                                type="button"
                                onClick={() => void openOrderStatusModal(row)}
                                className="text-xs font-medium text-emerald-700 hover:text-emerald-900 hover:underline whitespace-nowrap"
                              >
                                Xem trạng thái
                              </button>
                              <button
                                type="button"
                                onClick={() => requestDelete([key])}
                                disabled={deleting}
                                className="text-xs font-medium text-red-600 hover:text-red-800 hover:underline disabled:opacity-50"
                              >
                                Xóa
                              </button>
                            </div>
                          </td>
                        </tr>
                      );
                    })
                  )}
                </tbody>
                  </table>
                </div>
                {filteredTotal > 0 ? (
                  <div className="px-4 py-3 border-t border-gray-100 flex flex-wrap items-center justify-between gap-3 text-sm text-gray-600">
                    <span>
                      Trang {listPage} / {totalPages} · {filteredTotal} dòng
                      {filter !== 'all' ? ' (đã lọc trạng thái)' : ''}
                      {appliedSearch ? ` · tra «${appliedSearch}»` : ''}
                    </span>
                    <div className="flex items-center gap-2">
                      <button
                        type="button"
                        onClick={() => setListPage(1)}
                        disabled={listPage <= 1 || listLoading}
                        className="rounded-lg border border-gray-300 bg-white px-2.5 py-1.5 hover:bg-gray-50 disabled:opacity-40"
                      >
                        Đầu
                      </button>
                      <button
                        type="button"
                        onClick={() => setListPage((p) => Math.max(1, p - 1))}
                        disabled={listPage <= 1 || listLoading}
                        className="rounded-lg border border-gray-300 bg-white px-2.5 py-1.5 hover:bg-gray-50 disabled:opacity-40"
                      >
                        Trước
                      </button>
                      <button
                        type="button"
                        onClick={() => setListPage((p) => Math.min(totalPages, p + 1))}
                        disabled={listPage >= totalPages || listLoading}
                        className="rounded-lg border border-gray-300 bg-white px-2.5 py-1.5 hover:bg-gray-50 disabled:opacity-40"
                      >
                        Sau
                      </button>
                      <button
                        type="button"
                        onClick={() => setListPage(totalPages)}
                        disabled={listPage >= totalPages || listLoading}
                        className="rounded-lg border border-gray-300 bg-white px-2.5 py-1.5 hover:bg-gray-50 disabled:opacity-40"
                      >
                        Cuối
                      </button>
                    </div>
                  </div>
                ) : null}
              </>
            ) : (
              <div className="px-4 py-3 text-sm text-gray-500 border-b border-gray-50">
                Bấm <strong className="text-gray-700">Mở rộng</strong> để xem bảng chi tiết và phân trang.
              </div>
            )}
          </section>
        </>
      ) : null}

      {activeOpsBucket ? (
        <div
          className="fixed inset-0 z-[60] flex items-center justify-center bg-black/40 p-4"
          role="dialog"
          aria-modal="true"
          aria-labelledby="ops-bucket-title"
          onClick={() => closeOpsBucketModal()}
          onKeyDown={(e) => {
            if (e.key === 'Escape' && !opsBucketLoading) closeOpsBucketModal();
          }}
        >
          <div
            className="w-full max-w-3xl max-h-[90vh] overflow-hidden rounded-xl bg-white shadow-xl border border-gray-200 flex flex-col"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="px-5 py-4 border-b border-gray-100 flex items-start justify-between gap-3 shrink-0">
              <div>
                <h3 id="ops-bucket-title" className="text-lg font-semibold text-gray-900">
                  {opsBucketLabel}
                </h3>
                <p className="text-sm text-gray-500 mt-0.5">
                  {opsBucketTotal.toLocaleString('vi-VN')} vận đơn
                  {opsBucketTotal > 0
                    ? ` · trang ${opsBucketPage}/${opsBucketTotalPages}`
                    : ''}
                  {opsBucketFromTimeline ? ' · lọc theo kỳ bảng thời gian' : null}
                </p>
                {opsBucketLabel.includes('không lọc theo ngày') ? (
                  <p className="text-xs text-amber-800 mt-1">
                    Backend chưa cập nhật — restart FastAPI (port 8001) rồi bấm lại số trên bảng thời gian.
                  </p>
                ) : null}
              </div>
              <button
                type="button"
                onClick={() => closeOpsBucketModal()}
                disabled={opsBucketLoading}
                className="rounded-lg p-1.5 text-gray-500 hover:bg-gray-100 disabled:opacity-50"
                aria-label="Đóng"
              >
                ✕
              </button>
            </div>

            <div className="flex-1 overflow-y-auto px-5 py-4 space-y-3">
              {opsBucketError ? (
                <div className="bg-red-50 border border-red-200 text-red-700 rounded-lg px-4 py-3 text-sm">
                  {opsBucketError}{' '}
                  <button
                    type="button"
                    onClick={() => activeOpsBucket && void loadOpsBucketRecords(activeOpsBucket, opsBucketPage)}
                    className="underline font-medium"
                  >
                    Thử lại
                  </button>
                </div>
              ) : null}
              {!opsBucketLoading && opsBucketRows.length > 0 ? (
                <div className="rounded-lg border border-emerald-100 bg-emerald-50/70 px-4 py-3 text-sm text-emerald-950">
                  <p className="font-medium mb-2">
                    Danh sách mã ({opsBucketRows.length} / {opsBucketTotal.toLocaleString('vi-VN')})
                  </p>
                  <ul className="space-y-1 font-mono text-xs leading-relaxed max-h-40 overflow-y-auto">
                    {opsBucketRows.map((row) => (
                      <li key={rowKey(row)}>
                        {row.order_code && row.order_id ? (
                          <Link
                            href={adminOrderDetailHref(row.order_code)}
                            className="font-semibold text-emerald-800 hover:underline"
                          >
                            {row.order_code}
                          </Link>
                        ) : (
                          row.order_code || '—'
                        )}
                        {row.ems_tracking_code ? ` · ${row.ems_tracking_code}` : ''}
                        {row.reference_code ? ` · ${row.reference_code}` : ''}
                        {isCodMismatchStatus(row.cod_settlement_status) ? ' · Đã đối soát nhưng lệch' : ''}
                        {isManualCodConfirmed(row) ? ' · duyệt thủ công' : ''}
                        {(row.cod_unpaid_reason || '').trim() && !isManualCodConfirmed(row) ? ' · đã ghi lý do' : ''}
                      </li>
                    ))}
                  </ul>
                </div>
              ) : null}
              {opsBucketLoading ? (
                <p className="text-sm text-gray-500 py-10 text-center">Đang tải danh sách…</p>
              ) : opsBucketRows.length === 0 ? (
                <p className="text-sm text-gray-500 py-10 text-center">Không có dòng trong nhóm này.</p>
              ) : (
                opsBucketRows.map((row) => (
                  <EmsSearchResultCard
                    key={rowKey(row)}
                    row={row}
                    onViewStatus={(r) => void openOrderStatusModal(r)}
                    onConfirmCodFull={(r) => {
                      setCodFullConfirmError(null);
                      setCodFullConfirm(r);
                    }}
                    onCodReasonSaved={patchShippingRow}
                    onConfirmCodManual={(r) => {
                      setCodManualConfirmError(null);
                      setCodManualConfirm(r);
                    }}
                    onEditCod={openCodEditModal}
                  />
                ))
              )}
            </div>

            {opsBucketTotal > OPS_LIST_PAGE_SIZE ? (
              <div className="px-5 py-3 border-t border-gray-100 flex flex-wrap items-center justify-between gap-2 text-sm text-gray-600 shrink-0">
                <span>
                  {(opsBucketPage - 1) * OPS_LIST_PAGE_SIZE + 1}–
                  {Math.min(opsBucketPage * OPS_LIST_PAGE_SIZE, opsBucketTotal)} / {opsBucketTotal}
                </span>
                <div className="flex items-center gap-2">
                  <button
                    type="button"
                    disabled={opsBucketPage <= 1 || opsBucketLoading}
                    onClick={() => activeOpsBucket && void loadOpsBucketRecords(activeOpsBucket, opsBucketPage - 1)}
                    className="rounded-lg border border-gray-300 bg-white px-2.5 py-1.5 hover:bg-gray-50 disabled:opacity-40"
                  >
                    Trước
                  </button>
                  <button
                    type="button"
                    disabled={opsBucketPage >= opsBucketTotalPages || opsBucketLoading}
                    onClick={() => activeOpsBucket && void loadOpsBucketRecords(activeOpsBucket, opsBucketPage + 1)}
                    className="rounded-lg border border-gray-300 bg-white px-2.5 py-1.5 hover:bg-gray-50 disabled:opacity-40"
                  >
                    Sau
                  </button>
                </div>
              </div>
            ) : null}
          </div>
        </div>
      ) : null}

      {codEditTarget ? (
        <div
          className="fixed inset-0 z-[80] flex items-center justify-center bg-black/50 p-4"
          role="dialog"
          aria-modal="true"
          aria-labelledby="cod-edit-title"
          onClick={() => {
            if (!codEditBusy) setCodEditTarget(null);
          }}
        >
          <div
            className="w-full max-w-md rounded-xl bg-white shadow-xl border border-gray-200 p-5"
            onClick={(e) => e.stopPropagation()}
          >
            <h3 id="cod-edit-title" className="text-base font-semibold text-gray-900">
              Sửa tiền COD sau khi đã gửi
            </h3>
            <p className="mt-1.5 text-sm text-gray-600">
              Đơn{' '}
              <strong>
                {codEditTarget.order_code || codEditTarget.ems_tracking_code || codEditTarget.reference_code || '—'}
              </strong>{' '}
              · mã gửi <span className="font-mono">{codEditTarget.reference_code || '—'}</span>
            </p>
            <p className="mt-1 text-xs text-gray-500">
              COD hiện tại: <strong>{formatCodAmount(codEditTarget.cod_amount)}</strong>
              {codEditTarget.cod_original_amount != null &&
              codEditTarget.cod_original_amount !== codEditTarget.cod_amount
                ? ` · COD gốc ban đầu: ${formatCodAmount(codEditTarget.cod_original_amount)}`
                : ''}
            </p>
            <div className="mt-3 space-y-3">
              <label className="block">
                <span className="block text-xs font-medium text-gray-700 mb-1">Số tiền COD mới (đ)</span>
                <input
                  type="text"
                  inputMode="numeric"
                  value={codEditDraft}
                  onChange={(e) => setCodEditDraft(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter' && !codEditBusy) {
                      e.preventDefault();
                      void submitCodEdit();
                    }
                  }}
                  placeholder="vd: 760000 hoặc 760k"
                  autoFocus
                  className="w-full rounded-lg border border-gray-300 px-3 py-2 text-sm font-semibold tabular-nums text-gray-900 focus:border-[#ea580c] focus:outline-none focus:ring-2 focus:ring-orange-100"
                />
              </label>
              <label className="block">
                <span className="block text-xs font-medium text-gray-700 mb-1">Ghi chú / lý do sửa COD (tuỳ chọn)</span>
                <input
                  type="text"
                  value={codEditNote}
                  onChange={(e) => setCodEditNote(e.target.value)}
                  maxLength={500}
                  placeholder="VD: Khách chuyển thêm cọc, giảm phí ship, đổi sản phẩm…"
                  className="w-full rounded-lg border border-gray-300 px-3 py-2 text-sm text-gray-900 focus:border-[#ea580c] focus:outline-none focus:ring-2 focus:ring-orange-100"
                />
              </label>
            </div>
            <p className="mt-2 text-xs text-orange-800 bg-orange-50 border border-orange-200 rounded-lg px-2.5 py-1.5">
              Sau khi lưu, hệ thống sẽ cập nhật COD trên vận đơn + đơn hàng và tự động đồng bộ sang mục{' '}
              <strong>6 Sửa COD</strong> bên Quản lý đơn đặt và gửi.
            </p>
            {codEditError ? <p className="mt-2 text-sm text-red-700">{codEditError}</p> : null}
            <div className="mt-4 flex justify-end gap-2">
              <button
                type="button"
                disabled={codEditBusy}
                onClick={() => setCodEditTarget(null)}
                className="rounded-lg border border-gray-300 bg-white px-3 py-1.5 text-sm font-medium text-gray-800 hover:bg-gray-50 disabled:opacity-50"
              >
                Huỷ
              </button>
              <button
                type="button"
                disabled={codEditBusy}
                onClick={() => void submitCodEdit()}
                className="rounded-lg bg-[#ea580c] px-3 py-1.5 text-sm font-semibold text-white hover:bg-[#c2410c] disabled:opacity-50"
              >
                {codEditBusy ? 'Đang lưu…' : 'Lưu sửa COD'}
              </button>
            </div>
          </div>
        </div>
      ) : null}

      {codFullConfirm ? (
        <div
          className="fixed inset-0 z-[80] flex items-center justify-center bg-black/50 p-4"
          role="dialog"
          aria-modal="true"
          aria-labelledby="cod-full-confirm-title"
          onClick={() => {
            if (!codFullConfirmBusy) setCodFullConfirm(null);
          }}
        >
          <div
            className="w-full max-w-md rounded-xl bg-white shadow-xl border border-gray-200 p-5"
            onClick={(e) => e.stopPropagation()}
          >
            <h3 id="cod-full-confirm-title" className="text-lg font-semibold text-gray-900">
              Xác nhận EMS đã trả đủ
            </h3>
            <p className="mt-2 text-sm text-gray-600">
              Đơn{' '}
              <strong>
                {codFullConfirm.order_code || codFullConfirm.ems_tracking_code || codFullConfirm.reference_code || '—'}
              </strong>{' '}
              thu hộ <strong>{formatVnd(codFullConfirm.cod_amount)}</strong>. File đối soát đang lệch. Xác nhận EMS đã
              trả đủ số thu hộ cho shop?
            </p>
            {codFullConfirm.cod_settlement_message ? (
              <p className="mt-2 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-950">
                {codFullConfirm.cod_settlement_message}
              </p>
            ) : null}
            {codFullConfirmError ? <p className="mt-2 text-sm text-red-700">{codFullConfirmError}</p> : null}
            <div className="mt-4 flex justify-end gap-2">
              <button
                type="button"
                disabled={codFullConfirmBusy}
                onClick={() => setCodFullConfirm(null)}
                className="rounded-lg border border-gray-300 bg-white px-3 py-1.5 text-sm font-medium text-gray-800 hover:bg-gray-50 disabled:opacity-50"
              >
                Hủy
              </button>
              <button
                type="button"
                disabled={codFullConfirmBusy}
                onClick={() => void submitCodFullConfirm()}
                className="rounded-lg bg-amber-700 px-3 py-1.5 text-sm font-medium text-white hover:bg-amber-800 disabled:opacity-50"
              >
                {codFullConfirmBusy ? 'Đang ghi…' : 'Xác nhận'}
              </button>
            </div>
          </div>
        </div>
      ) : null}

      {codManualConfirm ? (
        <div
          className="fixed inset-0 z-[80] flex items-center justify-center bg-black/50 p-4"
          role="dialog"
          aria-modal="true"
          aria-labelledby="cod-manual-confirm-title"
          onClick={() => {
            if (!codManualConfirmBusy) setCodManualConfirm(null);
          }}
        >
          <div
            className="w-full max-w-md rounded-xl bg-white shadow-xl border border-gray-200 p-5"
            onClick={(e) => e.stopPropagation()}
          >
            <h3 id="cod-manual-confirm-title" className="text-lg font-semibold text-gray-900">
              Xác nhận thủ công đã trả COD
            </h3>
            <p className="mt-2 text-sm text-gray-600">
              Đơn{' '}
              <strong>
                {codManualConfirm.order_code ||
                  codManualConfirm.reference_code ||
                  codManualConfirm.ems_tracking_code ||
                  '—'}
              </strong>{' '}
              giao thành công đã quá 1 tháng, thu hộ <strong>{formatVnd(codManualConfirm.cod_amount)}</strong>. EMS
              chưa có file đối soát. Xác nhận đã trả COD cho shop? Đơn được đánh dấu để xem lại trong danh sách duyệt
              thủ công.
            </p>
            {codManualConfirm.cod_unpaid_reason ? (
              <p className="mt-2 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-950 whitespace-pre-wrap">
                Lý do: {codManualConfirm.cod_unpaid_reason}
              </p>
            ) : null}
            {codManualConfirmError ? <p className="mt-2 text-sm text-red-700">{codManualConfirmError}</p> : null}
            <div className="mt-4 flex justify-end gap-2">
              <button
                type="button"
                disabled={codManualConfirmBusy}
                onClick={() => setCodManualConfirm(null)}
                className="rounded-lg border border-gray-300 bg-white px-3 py-1.5 text-sm font-medium text-gray-800 hover:bg-gray-50 disabled:opacity-50"
              >
                Hủy
              </button>
              <button
                type="button"
                disabled={codManualConfirmBusy}
                onClick={() => void submitCodManualConfirm()}
                className="rounded-lg bg-amber-700 px-3 py-1.5 text-sm font-medium text-white hover:bg-amber-800 disabled:opacity-50"
              >
                {codManualConfirmBusy ? 'Đang ghi…' : 'Xác nhận đã trả COD'}
              </button>
            </div>
          </div>
        </div>
      ) : null}

      {orderStatusModal ? (
        <div
          className="fixed inset-0 z-[70] flex items-center justify-center bg-black/40 p-4"
          role="dialog"
          aria-modal="true"
          aria-labelledby="order-status-title"
          onKeyDown={(e) => {
            if (e.key === 'Escape' && !orderStatusModal.loading) setOrderStatusModal(null);
          }}
        >
          <div className="w-full max-w-lg max-h-[90vh] overflow-y-auto rounded-xl bg-white shadow-xl border border-gray-200 p-5 space-y-4">
            <div className="flex items-start justify-between gap-3">
              <div>
                <h3 id="order-status-title" className="text-lg font-semibold text-gray-900">
                  Trạng thái đơn shop
                </h3>
                <p className="text-sm text-gray-500 mt-0.5">
                  {orderStatusModal.row.order_code || '—'} · {orderStatusModal.row.reference_code || '—'}
                </p>
              </div>
              <button
                type="button"
                onClick={() => setOrderStatusModal(null)}
                disabled={orderStatusModal.loading}
                className="rounded-lg p-1.5 text-gray-500 hover:bg-gray-100 disabled:opacity-50"
                aria-label="Đóng"
              >
                ✕
              </button>
            </div>

            {orderStatusModal.loading ? (
              <p className="text-sm text-gray-500 py-6 text-center">Đang tải trạng thái đơn…</p>
            ) : orderStatusModal.error ? (
              <div className="bg-amber-50 border border-amber-200 text-amber-900 rounded-lg px-4 py-3 text-sm space-y-2">
                <p className="font-medium">Không khớp đơn của khách</p>
                <p>{orderStatusModal.error}</p>
                {orderStatusModal.row.ems_status ? (
                  <p className="text-xs text-amber-800/90 pt-1 border-t border-amber-200">
                    EMS: {orderStatusModal.row.ems_status}
                  </p>
                ) : null}
              </div>
            ) : (
              <>
                <div className="rounded-lg border border-gray-200 bg-gray-50 px-4 py-3 space-y-2">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-sm text-gray-600">Trạng thái hiện tại:</span>
                    <span
                      className={`inline-flex rounded-full border px-2.5 py-0.5 text-xs font-medium ${
                        ORDER_STATUS_BADGE[orderStatusModal.timeline?.order_status || ''] ||
                        'bg-gray-100 text-gray-800 border-gray-200'
                      }`}
                    >
                      {orderStatusLabel(orderStatusModal.timeline?.order_status)}
                    </span>
                  </div>
                  {orderStatusModal.timeline?.current_step_key ? (
                    <p className="text-sm text-gray-700">
                      Bước timeline:{' '}
                      <strong>
                        {TIMELINE_STEP_LABELS[orderStatusModal.timeline.current_step_key] ||
                          orderStatusModal.timeline.current_step_key}
                      </strong>
                    </p>
                  ) : null}
                  {orderStatusModal.timeline?.tracking_number ? (
                    <p className="text-xs text-gray-600">
                      Mã vận đơn: {orderStatusModal.timeline.tracking_number}
                      {orderStatusModal.timeline.shipping_provider
                        ? ` · ${orderStatusModal.timeline.shipping_provider}`
                        : ''}
                    </p>
                  ) : null}
                </div>

                {orderStatusModal.timeline?.events?.length ? (
                  <div>
                    <h4 className="text-sm font-semibold text-gray-900 mb-2">Lịch trình giao hàng (188.com.vn)</h4>
                    <ul className="space-y-2">
                      {orderStatusModal.timeline.events.map((ev) => (
                        <li key={ev.step_key} className="flex items-start gap-2 text-sm">
                          <span
                            className={`mt-1.5 h-2 w-2 shrink-0 rounded-full ${
                              ev.status === 'completed'
                                ? 'bg-emerald-500'
                                : ev.status === 'active'
                                  ? 'bg-emerald-600'
                                  : 'bg-gray-300'
                            }`}
                          />
                          <span className={ev.status === 'active' ? 'font-medium text-emerald-800' : 'text-gray-700'}>
                            {ev.title}
                          </span>
                        </li>
                      ))}
                    </ul>
                  </div>
                ) : null}

                {orderStatusModal.timeline?.ems_tracking?.available ? (
                  <div className="rounded-lg border border-indigo-100 bg-indigo-50/40 p-4">
                    <h4 className="text-sm font-semibold text-indigo-900 mb-2">Hành trình EMS</h4>
                    {orderStatusModal.timeline.ems_tracking.current_status_description ? (
                      <p className="text-xs text-indigo-700 mb-2">
                        Mới nhất:{' '}
                        <strong>{orderStatusModal.timeline.ems_tracking.current_status_description}</strong>
                      </p>
                    ) : null}
                    {orderStatusModal.timeline.ems_tracking.error ? (
                      <p className="text-xs text-amber-800">{orderStatusModal.timeline.ems_tracking.error}</p>
                    ) : orderStatusModal.timeline.ems_tracking.events.length ? (
                      <ul className="space-y-2">
                        {orderStatusModal.timeline.ems_tracking.events.map((ev, idx) => (
                          <li key={`${ev.description}-${ev.traced_at || idx}`} className="flex items-start gap-2 text-sm">
                            <span
                              className={`mt-1.5 h-2 w-2 shrink-0 rounded-full ${
                                idx === 0 ? 'bg-indigo-600' : 'bg-indigo-300'
                              }`}
                            />
                            <span className={idx === 0 ? 'font-medium text-indigo-800' : 'text-gray-700'}>
                              {ev.description}
                              {ev.traced_at ? (
                                <span className="block text-xs font-normal text-gray-500 mt-0.5">
                                  {new Date(ev.traced_at).toLocaleString('vi-VN')}
                                </span>
                              ) : null}
                              {ev.address ? (
                                <span className="block text-xs font-normal text-gray-400 mt-0.5">{ev.address}</span>
                              ) : null}
                            </span>
                          </li>
                        ))}
                      </ul>
                    ) : orderStatusModal.row.ems_status ? (
                      <p className="text-sm text-indigo-800">{orderStatusModal.row.ems_status}</p>
                    ) : (
                      <p className="text-sm text-gray-500">Chưa có cập nhật từ EMS.</p>
                    )}
                  </div>
                ) : orderStatusModal.row.ems_tracking_code || orderStatusModal.row.ems_status ? (
                  <div className="rounded-lg border border-indigo-100 bg-indigo-50/40 p-4">
                    <h4 className="text-sm font-semibold text-indigo-900 mb-2">Hành trình EMS</h4>
                    {orderStatusModal.row.ems_tracking_code ? (
                      <p className="text-xs text-gray-600 mb-2 font-mono">{orderStatusModal.row.ems_tracking_code}</p>
                    ) : null}
                    {orderStatusModal.row.ems_status ? (
                      <p className="text-sm text-indigo-800">{orderStatusModal.row.ems_status}</p>
                    ) : (
                      <p className="text-sm text-gray-500">Chưa có cập nhật từ EMS.</p>
                    )}
                  </div>
                ) : null}

                {orderStatusModal.order ? (
                  <div className="flex flex-wrap gap-2 pt-1">
                    <Link
                      href={adminOrderDetailHref(orderStatusModal.order.order_code)}
                      className="inline-flex rounded-lg border border-emerald-200 bg-emerald-50 px-3 py-1.5 text-sm font-medium text-emerald-800 hover:bg-emerald-100"
                    >
                      Mở trong quản lý đơn
                    </Link>
                  </div>
                ) : null}
              </>
            )}
          </div>
        </div>
      ) : null}

      {deleteConfirmKeys ? (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 p-4"
          role="dialog"
          aria-modal="true"
          aria-labelledby="delete-confirm-title"
          onKeyDown={(e) => {
            if (e.key === 'Escape' && !deleting) setDeleteConfirmKeys(null);
          }}
        >
          <div className="w-full max-w-md rounded-xl bg-white shadow-xl border border-gray-200 p-5 space-y-4">
            <h3 id="delete-confirm-title" className="text-lg font-semibold text-gray-900">
              Xóa khỏi bảng vận chuyển?
            </h3>
            <p className="text-sm text-gray-600">
              Bạn sắp xóa <strong>{deleteConfirmKeys.length}</strong> dòng khỏi bảng vận chuyển EMS.
              Thao tác này <strong>không thể hoàn tác</strong> — không xóa đơn hàng trên shop.
            </p>
            {deletePreviewRows.length > 0 ? (
              <ul className="max-h-32 overflow-y-auto rounded-lg border border-gray-100 bg-gray-50 px-3 py-2 text-xs text-gray-700 space-y-1">
                {deletePreviewRows.slice(0, 8).map((row) => (
                  <li key={rowKey(row)}>
                    {row.reference_code || '—'} · {row.order_code || '—'} · {row.ems_tracking_code || '—'}
                  </li>
                ))}
                {deletePreviewRows.length > 8 ? (
                  <li className="text-gray-500">… và {deletePreviewRows.length - 8} dòng khác</li>
                ) : null}
              </ul>
            ) : null}
            <div className="flex justify-end gap-2 pt-1">
              <button
                type="button"
                onClick={() => setDeleteConfirmKeys(null)}
                disabled={deleting}
                className="rounded-lg border border-gray-200 px-4 py-2 text-sm font-medium text-gray-700 hover:bg-gray-50 disabled:opacity-50"
              >
                Hủy
              </button>
              <button
                type="button"
                onClick={() => void confirmDelete()}
                disabled={deleting}
                className="rounded-lg bg-red-600 px-4 py-2 text-sm font-medium text-white hover:bg-red-700 disabled:opacity-50"
              >
                {deleting ? 'Đang xóa…' : 'Xóa vĩnh viễn'}
              </button>
            </div>
          </div>
        </div>
      ) : null}
    </div>
  );
}
