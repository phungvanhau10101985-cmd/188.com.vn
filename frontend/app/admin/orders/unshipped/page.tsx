'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import Link from 'next/link';
import AdminOrderDetailModal from '@/components/admin/AdminOrderDetailModal';
import EmsDispatchModal from '@/components/admin/EmsDispatchModal';
import ExternalOrderModal from '@/components/admin/ExternalOrderModal';
import PurchaseSheetTable, { type QuickStatusCode } from '@/components/admin/PurchaseSheetTable';
import PurchaseScanBar from '@/components/admin/PurchaseScanBar';
import OrderImageSearchButton from '@/components/admin/OrderImageSearchButton';
import OrderSourcesModal from '@/components/admin/OrderSourcesModal';
import {
  adminOrderAPI,
  type AdminOrder,
  type AdminOrderSearchMode,
  type DepositedNoEmsReceivable,
  type EmsDispatchDateGroup,
  type EmsDispatchResult,
  type ExternalOrderChannel,
  type ExternalOrderSource,
  type OrderTagUsage,
  type PurchaseGoogleSheetSyncStatus,
  type PurchaseStage,
} from '@/lib/admin-api';
import {
  DATE_BASIS_LABELS,
  dateBasisForFilterKey,
  dateBasisLabel,
  type DateBasisFilter,
} from '@/lib/purchase-date-basis';

const DEFAULT_PURCHASE_SHEET_URL =
  'https://docs.google.com/spreadsheets/d/1oO9uvoKKrD1jzvfCg9ZxxnoJT843lJ0oZM75077nQOI/edit?gid=1240407427#gid=1240407427';

const PAGE_SIZE = 25;

type OrderDateFilterMode = 'day' | 'week' | 'month' | 'range' | 'all';

const DATE_FILTER_OPTIONS: { key: OrderDateFilterMode; label: string; title: string }[] = [
  { key: 'day', label: 'Ngày', title: 'Chọn ngày cụ thể (bấm để mở danh sách ngày)' },
  { key: 'week', label: 'Tuần', title: 'Chọn tuần cụ thể (Thứ 2 – Chủ nhật)' },
  { key: 'month', label: 'Tháng', title: 'Chọn tháng cụ thể' },
  { key: 'range', label: 'Khoảng ngày', title: 'Chọn khoảng ngày tuỳ chỉnh' },
  { key: 'all', label: 'Tất cả', title: 'Không giới hạn ngày' },
];

const WEEKDAY_SHORT = ['CN', 'T2', 'T3', 'T4', 'T5', 'T6', 'T7'];

function formatYmd(d: Date): string {
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, '0');
  const day = String(d.getDate()).padStart(2, '0');
  return `${y}-${m}-${day}`;
}

function parseYmd(ymd: string): Date | null {
  const parts = (ymd || '').trim().split('-').map(Number);
  if (parts.length !== 3 || parts.some((n) => !Number.isFinite(n))) return null;
  const [y, m, d] = parts;
  if (y < 2000 || m < 1 || m > 12 || d < 1 || d > 31) return null;
  return new Date(y, m - 1, d);
}

function formatDm(ymd: string): string {
  const [, m, d] = ymd.split('-');
  return d && m ? `${d}/${m}` : ymd;
}

function formatYm(d: Date): string {
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}`;
}

function getWeekYmdForDate(anchor: Date): { fromYmd: string; toYmd: string } {
  const dayOfWeek = anchor.getDay();
  const diffToMonday = dayOfWeek === 0 ? -6 : 1 - dayOfWeek;
  const monday = new Date(anchor.getFullYear(), anchor.getMonth(), anchor.getDate() + diffToMonday);
  const sunday = new Date(monday.getFullYear(), monday.getMonth(), monday.getDate() + 6);
  return { fromYmd: formatYmd(monday), toYmd: formatYmd(sunday) };
}

function getCurrentWeekYmd(): { fromYmd: string; toYmd: string } {
  return getWeekYmdForDate(new Date());
}

function getRecentDayOptions(count = 14): { ymd: string; primary: string; secondary: string }[] {
  const now = new Date();
  const out: { ymd: string; primary: string; secondary: string }[] = [];
  for (let i = 0; i < count; i++) {
    const d = new Date(now.getFullYear(), now.getMonth(), now.getDate() - i);
    const ymd = formatYmd(d);
    const dm = formatDm(ymd);
    const primary = i === 0 ? 'Hôm nay' : i === 1 ? 'Hôm qua' : `${WEEKDAY_SHORT[d.getDay()]} · ${dm}`;
    const secondary = i <= 1 ? `${WEEKDAY_SHORT[d.getDay()]} ${dm}` : String(d.getFullYear());
    out.push({ ymd, primary, secondary });
  }
  return out;
}

function getRecentWeekOptions(count = 12): {
  mondayYmd: string;
  fromYmd: string;
  toYmd: string;
  primary: string;
  secondary: string;
}[] {
  const now = new Date();
  const curWeek = getWeekYmdForDate(now);
  const baseMonday = parseYmd(curWeek.fromYmd) || now;
  const out: {
    mondayYmd: string;
    fromYmd: string;
    toYmd: string;
    primary: string;
    secondary: string;
  }[] = [];
  for (let i = 0; i < count; i++) {
    const monday = new Date(baseMonday.getFullYear(), baseMonday.getMonth(), baseMonday.getDate() - i * 7);
    const sunday = new Date(monday.getFullYear(), monday.getMonth(), monday.getDate() + 6);
    const fromYmd = formatYmd(monday);
    const toYmd = formatYmd(sunday);
    const rangeLabel = `${formatDm(fromYmd)}–${formatDm(toYmd)}`;
    const primary = i === 0 ? 'Tuần này' : i === 1 ? 'Tuần trước' : `Cách ${i} tuần`;
    out.push({ mondayYmd: fromYmd, fromYmd, toYmd, primary, secondary: rangeLabel });
  }
  return out;
}

function getRecentMonthOptions(count = 12): { ym: string; primary: string; secondary: string }[] {
  const now = new Date();
  const out: { ym: string; primary: string; secondary: string }[] = [];
  for (let i = 0; i < count; i++) {
    const d = new Date(now.getFullYear(), now.getMonth() - i, 1);
    const ym = formatYm(d);
    const mmYyyy = `${String(d.getMonth() + 1).padStart(2, '0')}/${d.getFullYear()}`;
    const primary = i === 0 ? 'Tháng này' : i === 1 ? 'Tháng trước' : `Tháng ${mmYyyy}`;
    out.push({ ym, primary, secondary: i <= 1 ? mmYyyy : '' });
  }
  return out;
}

function getDateFilterBounds(
  mode: OrderDateFilterMode,
  selectedDayYmd: string,
  selectedWeekMondayYmd: string,
  selectedMonthYm: string,
  customFrom: string,
  customTo: string,
): { fromYmd: string; toYmd: string; label: string } | null {
  if (mode === 'all') return null;
  const now = new Date();
  if (mode === 'day') {
    const parsed = parseYmd(selectedDayYmd) || now;
    const ymd = formatYmd(parsed);
    const label = parsed.getFullYear() === now.getFullYear() ? formatDm(ymd) : `${formatDm(ymd)}/${parsed.getFullYear()}`;
    return { fromYmd: ymd, toYmd: ymd, label };
  }
  if (mode === 'week') {
    const anchor = parseYmd(selectedWeekMondayYmd) || now;
    const { fromYmd, toYmd } = getWeekYmdForDate(anchor);
    return { fromYmd, toYmd, label: `${formatDm(fromYmd)}–${formatDm(toYmd)}` };
  }
  if (mode === 'month') {
    const parts = (selectedMonthYm || '').split('-').map(Number);
    const year = parts.length === 2 && Number.isFinite(parts[0]) ? parts[0] : now.getFullYear();
    const monthIdx = parts.length === 2 && Number.isFinite(parts[1]) ? parts[1] - 1 : now.getMonth();
    const first = new Date(year, monthIdx, 1);
    const last = new Date(year, monthIdx + 1, 0);
    const fromYmd = formatYmd(first);
    const toYmd = formatYmd(last);
    return {
      fromYmd,
      toYmd,
      label: `${String(first.getMonth() + 1).padStart(2, '0')}/${first.getFullYear()}`,
    };
  }
  const rawFrom = customFrom.trim();
  const rawTo = customTo.trim();
  if (!rawFrom && !rawTo) return null;
  let fromYmd = rawFrom || rawTo;
  let toYmd = rawTo || rawFrom;
  if (fromYmd > toYmd) {
    [fromYmd, toYmd] = [toYmd, fromYmd];
  }
  return {
    fromYmd,
    toYmd,
    label: fromYmd === toYmd ? formatDm(fromYmd) : `${formatDm(fromYmd)}–${formatDm(toYmd)}`,
  };
}

type StageTab = 'all' | PurchaseStage;

const STAGE_TABS: { key: StageTab; label: string; hint: string }[] = [
  {
    key: 'all_orders',
    label: 'Tất cả đơn',
    hint: 'Toàn bộ đơn đã cọc hoặc không cần cọc (gồm cả đơn chưa gửi và đơn đã gửi), mới nhất lên trên.',
  },
  {
    key: 'all',
    label: 'Tất cả chưa gửi',
    hint: 'Đơn khách đã cọc hoặc sản phẩm không cần cọc, đã xác nhận, chưa có mã vận chuyển EMS.',
  },
  {
    key: 'need_purchase',
    label: 'Chưa đặt hàng',
    hint: 'Các sản phẩm TQ chưa đặt (ẩn các SP đã đặt trong cùng đơn ghép).',
  },
  {
    key: 'purchased',
    label: 'Đã đặt',
    hint: 'Các sản phẩm TQ đã đặt hàng, chưa gửi khách (ẩn các SP chưa đặt trong cùng đơn ghép).',
  },
  {
    key: 'has_tq_order',
    label: 'Có mã đơn TQ',
    hint: 'Đơn TQ chưa gửi có sản phẩm đã điền mã đơn đặt hàng (1688/Taobao).',
  },
  {
    key: 'no_tq_order',
    label: 'Chưa có mã đơn TQ',
    hint: 'Đơn TQ chưa gửi còn sản phẩm chưa điền mã đơn đặt hàng (1688/Taobao).',
  },
  {
    key: 'no_tracking',
    label: 'Chưa có mã VC',
    hint: 'Đơn có sản phẩm đã mua nhưng chưa có mã vận chuyển TQ (và chưa về kho).',
  },
  {
    key: 'has_tracking',
    label: 'Đã có mã VC',
    hint: 'Đơn TQ chưa gửi có sản phẩm đã điền mã vận chuyển TQ.',
  },
  { key: 'waiting_arrival', label: 'Chờ hàng về', hint: 'Đã mua đủ, chờ hàng về kho. Đặt quá 10 ngày chưa về hiện chữ đỏ.' },
  { key: 'ready_to_ship', label: 'Đủ hàng – chờ gửi', hint: 'Mọi sản phẩm đã về kho — ghép đơn và gửi khách.' },
  { key: 'shipped', label: 'Đã gửi', hint: 'Đơn đã gửi khách (có mã vận chuyển / EMS hoặc đã giao), gửi gần nhất lên trên.' },
  {
    key: 'out_of_stock',
    label: 'Hết hàng',
    hint: 'Đơn (chưa huỷ) có sản phẩm ở trạng thái «Hết hàng» — báo khách đổi mẫu hoặc hoàn cọc.',
  },
  {
    key: 'returned',
    label: 'Đơn hoàn',
    hint: 'Đơn đã chuyển «Đã hoàn», hoặc vận đơn EMS đang báo hoàn (chưa giao thành công, chưa trả COD). Mới nhất lên trên.',
  },
];

/** Các tag mặc định cũ đã trùng với trạng thái sẵn có — ẩn đi nếu không có đơn nào gắn. */
const STAGE_DUPLICATE_TAGS = new Set(['đã mua', 'đã gửi', 'hết hàng']);

/** Mục mặc định / tự động — chỉ dùng để lọc, không đánh số để gõ. */
const AUTO_ONLY_STAGES = new Set<PurchaseStage>([
  'all_orders',
  'need_purchase',
  'has_tq_order',
  'no_tq_order',
  'no_tracking',
  'has_tracking',
  'waiting_arrival',
]);

/** Mục luồng chưa gửi — không đứng cùng «Đã gửi». */
const CHINA_OPEN_STAGES: PurchaseStage[] = [
  'need_purchase',
  'purchased',
  'has_tq_order',
  'no_tq_order',
  'no_tracking',
  'has_tracking',
  'waiting_arrival',
  'ready_to_ship',
];

/** Cặp lọc đối lập: bấm mục sau cùng thì bỏ các mục mâu thuẫn. */
const EXCLUSIVE_STAGE_CONFLICTS: Partial<Record<PurchaseStage, PurchaseStage[]>> = {
  purchased: ['shipped'],
  has_tq_order: ['no_tq_order', 'shipped'],
  no_tq_order: ['has_tq_order', 'has_tracking', 'shipped'],
  has_tracking: ['no_tracking', 'no_tq_order', 'shipped'],
  no_tracking: ['has_tracking', 'ready_to_ship', 'shipped'],
  waiting_arrival: ['ready_to_ship', 'shipped'],
  ready_to_ship: ['waiting_arrival', 'no_tracking', 'shipped'],
  shipped: CHINA_OPEN_STAGES,
};

function togglePurchaseStage(prev: PurchaseStage[], key: PurchaseStage): PurchaseStage[] {
  const clean: PurchaseStage[] = prev.filter((x) => x !== 'all_orders');
  if (clean.includes(key)) return clean.filter((x) => x !== key);
  // Chưa đặt hàng: các mục sau (đã đặt, mã TQ, mã VC, chờ gửi…) không thể cùng tồn tại.
  if (key === 'need_purchase') return ['need_purchase'];
  const withoutNeedPurchase = clean.filter((x) => x !== 'need_purchase');
  const conflicts = new Set(EXCLUSIVE_STAGE_CONFLICTS[key] || []);
  const next = conflicts.size > 0 ? withoutNeedPurchase.filter((x) => !conflicts.has(x)) : withoutNeedPurchase;
  return [...next, key];
}

type PillPalette = {
  idle: string;
  solid: string;
};

const STAGE_PALETTE: Record<StageTab, PillPalette> = {
  all_orders: {
    idle: 'bg-slate-100 text-slate-800 ring-1 ring-slate-200 hover:bg-slate-200/70',
    solid: '#1e293b',
  },
  all: {
    idle: 'bg-amber-50 text-amber-800 ring-1 ring-amber-300 hover:bg-amber-100',
    solid: '#d97706',
  },
  need_purchase: {
    idle: 'bg-orange-50 text-orange-800 ring-1 ring-orange-200 hover:bg-orange-100',
    solid: '#ea580c',
  },
  purchased: {
    idle: 'bg-blue-50 text-blue-800 ring-1 ring-blue-200 hover:bg-blue-100',
    solid: '#2563eb',
  },
  has_tq_order: {
    idle: 'bg-sky-50 text-sky-800 ring-1 ring-sky-200 hover:bg-sky-100',
    solid: '#0284c7',
  },
  no_tq_order: {
    idle: 'bg-yellow-50 text-yellow-800 ring-1 ring-yellow-300 hover:bg-yellow-100',
    solid: '#ca8a04',
  },
  no_tracking: {
    idle: 'bg-amber-50 text-amber-800 ring-1 ring-amber-200 hover:bg-amber-100',
    solid: '#d97706',
  },
  has_tracking: {
    idle: 'bg-teal-50 text-teal-800 ring-1 ring-teal-200 hover:bg-teal-100',
    solid: '#0d9488',
  },
  waiting_arrival: {
    idle: 'bg-indigo-50 text-indigo-800 ring-1 ring-indigo-200 hover:bg-indigo-100',
    solid: '#4f46e5',
  },
  ready_to_ship: {
    idle: 'bg-emerald-50 text-emerald-800 ring-1 ring-emerald-200 hover:bg-emerald-100',
    solid: '#059669',
  },
  shipped: {
    idle: 'bg-green-50 text-green-800 ring-1 ring-green-200 hover:bg-green-100',
    solid: '#16a34a',
  },
  out_of_stock: {
    idle: 'bg-red-50 text-red-700 ring-1 ring-red-200 hover:bg-red-100',
    solid: '#dc2626',
  },
  returned: {
    idle: 'bg-rose-50 text-rose-700 ring-1 ring-rose-200 hover:bg-rose-100',
    solid: '#e11d48',
  },
};

function searchNeedles(tok: string): string[] {
  const raw = tok.trim().toLowerCase();
  if (!raw) return [];
  const needles = [raw];
  const compact = raw.replace(/-/g, '');
  if (compact && !needles.includes(compact)) needles.push(compact);
  for (const digits of raw.match(/\d{6,}/g) || []) {
    if (!needles.includes(digits)) needles.push(digits);
  }
  return needles;
}

function haystackMatchesToken(hay: string, hayCompact: string, tok: string): boolean {
  return searchNeedles(tok).some(
    (needle) => hay.includes(needle) || hayCompact.includes(needle.replace(/-/g, '')),
  );
}

function orderMatchesSearchInstant(order: AdminOrder, rawQuery: string): boolean {
  const q = rawQuery.trim().toLowerCase();
  if (!q) return true;
  const hayParts: string[] = [
    order.order_code || '',
    order.customer_name || '',
    order.customer_phone || '',
    order.tracking_number || '',
  ];
  for (const it of order.items || []) {
    if (it.tq_tracking_no) hayParts.push(it.tq_tracking_no);
    if (it.tq_order_no) hayParts.push(it.tq_order_no);
    if (it.product_sku) hayParts.push(it.product_sku);
    if (it.product_code) hayParts.push(it.product_code);
    if (it.product_id != null) hayParts.push(String(it.product_id));
    if (it.product_url) hayParts.push(it.product_url);
  }
  const hay = hayParts.join(' ').toLowerCase();
  const hayCompact = hay.replace(/\s+/g, '');
  return q
    .split(/\s+/)
    .filter(Boolean)
    .every((tok) => haystackMatchesToken(hay, hayCompact, tok));
}

type VisualMatch = {
  kind: 'image' | 'text';
  /** Tên ảnh hoặc câu mô tả đã gửi đi tìm. */
  label: string;
  previewUrl?: string;
  itemIds: number[];
  /** Số ảnh trong đơn đã có vector / tổng — chưa đủ thì báo để biết có thể sót. */
  imagesReady: number;
  imagesTotal: number;
};

/** Thu ảnh về tối đa 1280px trước khi gửi: ảnh điện thoại thường vượt giới hạn 5 MB. */
async function shrinkSearchImage(file: File): Promise<File> {
  try {
    const bitmap = await createImageBitmap(file);
    const scale = Math.min(1, 1280 / Math.max(bitmap.width, bitmap.height));
    if (scale === 1 && file.size < 1_500_000) return file;
    const canvas = document.createElement('canvas');
    canvas.width = Math.round(bitmap.width * scale);
    canvas.height = Math.round(bitmap.height * scale);
    const ctx = canvas.getContext('2d');
    if (!ctx) return file;
    ctx.fillStyle = '#fff';
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    ctx.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
    const blob = await new Promise<Blob | null>((resolve) => canvas.toBlob(resolve, 'image/jpeg', 0.88));
    return blob ? new File([blob], 'search.jpg', { type: 'image/jpeg' }) : file;
  } catch {
    return file;
  }
}

function tagPillPalette(tag: string): PillPalette {
  const k = tag.trim().toLowerCase();
  if (k === 'sửa cod') {
    return {
      idle: 'bg-amber-100 text-amber-900 ring-1 ring-amber-300 hover:bg-amber-200/70',
      solid: '#d97706',
    };
  }
  if (k === 'hết hàng' || k === 'chưa đủ thông tin') {
    return {
      idle: 'bg-red-100 text-red-800 ring-1 ring-red-200 hover:bg-red-200/70',
      solid: '#dc2626',
    };
  }
  if (k === 'đã gửi') {
    return {
      idle: 'bg-green-100 text-green-800 ring-1 ring-green-200 hover:bg-green-200/70',
      solid: '#16a34a',
    };
  }
  return {
    idle: 'bg-violet-100 text-violet-900 ring-1 ring-violet-200 hover:bg-violet-200/70',
    solid: '#7c3aed',
  };
}

const CHANNEL_LABEL: Record<string, string> = {
  zalo: 'Zalo',
  facebook: 'Facebook',
  other: 'Đơn ngoài',
  nanoai: 'NanoAI',
};

function formatVnd(n: number | string) {
  const x = typeof n === 'string' ? parseFloat(n) : n;
  const v = Number.isFinite(x) ? x : 0;
  return new Intl.NumberFormat('vi-VN', { style: 'currency', currency: 'VND' }).format(v);
}

export default function UnshippedReceivablePage() {
  const [initialLoading, setInitialLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [orders, setOrders] = useState<AdminOrder[]>([]);
  const [receivable, setReceivable] = useState<DepositedNoEmsReceivable | null>(null);
  const [filteredTotal, setFilteredTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [search, setSearch] = useState('');
  const [appliedSearch, setAppliedSearch] = useState('');
  const [searchMode, setSearchMode] = useState<AdminOrderSearchMode>('exact');
  const [matchedItemIds, setMatchedItemIds] = useState<ReadonlySet<number>>(new Set());
  const [visualMatch, setVisualMatch] = useState<VisualMatch | null>(null);
  const [visualBusy, setVisualBusy] = useState<'image' | 'text' | null>(null);
  const [dateFilterMode, setDateFilterMode] = useState<OrderDateFilterMode>('all');
  const [selectedDayYmd, setSelectedDayYmd] = useState<string>(() => formatYmd(new Date()));
  const [selectedWeekMondayYmd, setSelectedWeekMondayYmd] = useState<string>(() => getCurrentWeekYmd().fromYmd);
  const [selectedMonthYm, setSelectedMonthYm] = useState<string>(() => formatYm(new Date()));
  const [dateDropdownOpen, setDateDropdownOpen] = useState(false);
  const [customDateFrom, setCustomDateFrom] = useState<string>('');
  const [customDateTo, setCustomDateTo] = useState<string>('');
  const [scanOpen, setScanOpen] = useState(false);
  const [detailOrder, setDetailOrder] = useState<AdminOrder | null>(null);
  const [detailInitialEdit, setDetailInitialEdit] = useState(false);
  const [toast, setToast] = useState<{ type: 'ok' | 'err'; msg: string } | null>(null);
  const [selectedStages, setSelectedStages] = useState<PurchaseStage[]>(['all_orders']);
  const [stageCounts, setStageCounts] = useState<Record<PurchaseStage | 'awaiting_ship', number> | null>(null);
  const [externalOpen, setExternalOpen] = useState(false);
  const [sourcesOpen, setSourcesOpen] = useState(false);
  const [selectedTags, setSelectedTags] = useState<string[]>([]);
  /** Mục (giai đoạn / tag) bấm chọn sau cùng — mặc định lọc ngày theo mốc của mục này. */
  const [lastFilterKey, setLastFilterKey] = useState<string | null>(null);
  /** Admin tự đổi «Ngày theo» (null = tự động theo mục bấm sau cùng). */
  const [dateBasisOverride, setDateBasisOverride] = useState<string | null>(null);
  const [shopFilter, setShopFilter] = useState<string | null>(null);
  /** Lọc theo nền tảng: "" = tất cả, "channel:web|zalo|facebook|other", hoặc "source:<id>". */
  const [platformFilter, setPlatformFilter] = useState<string>('');
  const [orderSources, setOrderSources] = useState<ExternalOrderSource[]>([]);
  const [tagUsage, setTagUsage] = useState<OrderTagUsage[]>([]);
  const [newTag, setNewTag] = useState('');
  const [addingTag, setAddingTag] = useState(false);
  const [tagBusy, setTagBusy] = useState(false);
  const [exportTarget, setExportTarget] = useState<string>('current');
  const [exporting, setExporting] = useState(false);
  const [selectedOrderIds, setSelectedOrderIds] = useState<Set<number>>(new Set());
  const [selectedOrderCache, setSelectedOrderCache] = useState<Record<number, AdminOrder>>({});
  const [dispatchOpen, setDispatchOpen] = useState(false);
  const [dispatchOrders, setDispatchOrders] = useState<AdminOrder[]>([]);
  const [dispatchSourceLabel, setDispatchSourceLabel] = useState<string>('');
  const [dispatchSkippedWarnings, setDispatchSkippedWarnings] = useState<string[]>([]);
  const [dispatchLoading, setDispatchLoading] = useState(false);
  const [dispatchDates, setDispatchDates] = useState<EmsDispatchDateGroup[]>([]);
  const [selectedDispatchDate, setSelectedDispatchDate] = useState<string>('');
  const [selectedDispatchBatch, setSelectedDispatchBatch] = useState<string>('all');
  const [exportingEms, setExportingEms] = useState(false);
  const [lastDispatch, setLastDispatch] = useState<EmsDispatchResult | null>(null);
  const [sheetSyncStatus, setSheetSyncStatus] = useState<PurchaseGoogleSheetSyncStatus | null>(null);
  const [syncingSheet, setSyncingSheet] = useState(false);
  const loadSeqRef = useRef(0);
  const loadAbortRef = useRef<AbortController | null>(null);
  const lastSearchSyncRef = useRef(0);
  const visualAbortRef = useRef<AbortController | null>(null);
  const toastTimerRef = useRef<number | null>(null);
  const dateFilterRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!dateDropdownOpen) return;
    const onMouseDown = (e: MouseEvent) => {
      if (dateFilterRef.current && !dateFilterRef.current.contains(e.target as Node)) {
        setDateDropdownOpen(false);
      }
    };
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setDateDropdownOpen(false);
    };
    document.addEventListener('mousedown', onMouseDown);
    document.addEventListener('keydown', onKeyDown);
    return () => {
      document.removeEventListener('mousedown', onMouseDown);
      document.removeEventListener('keydown', onKeyDown);
    };
  }, [dateDropdownOpen]);

  const hasAnyFilter = selectedStages.length > 0 || selectedTags.length > 0 || !!shopFilter;
  const platformOrderChannel: 'web' | ExternalOrderChannel | undefined = platformFilter.startsWith('channel:')
    ? (platformFilter.slice('channel:'.length) as 'web' | ExternalOrderChannel)
    : undefined;
  const platformExternalSourceId: number | undefined = platformFilter.startsWith('source:')
    ? Number(platformFilter.slice('source:'.length)) || undefined
    : undefined;
  const dateBounds = getDateFilterBounds(
    dateFilterMode,
    selectedDayYmd,
    selectedWeekMondayYmd,
    selectedMonthYm,
    customDateFrom,
    customDateTo,
  );
  const dateFromParam = dateBounds ? `${dateBounds.fromYmd}T00:00:00+07:00` : undefined;
  const dateToParam = dateBounds ? `${dateBounds.toYmd}T23:59:59+07:00` : undefined;

  // Lọc ngày theo dữ liệu admin nhập: mặc định theo mục bấm sau cùng, có thể đổi ở ô «Ngày theo».
  const selectedFilterKeys = [
    ...selectedStages.map((s) => `stage:${s}`),
    ...selectedTags.map((t) => `tag:${t}`),
  ];
  const effectiveLastKey =
    (lastFilterKey && selectedFilterKeys.find((k) => k.toLowerCase() === lastFilterKey.toLowerCase())) ||
    selectedFilterKeys[selectedFilterKeys.length - 1] ||
    null;
  const autoDateBasis = dateBasisForFilterKey(effectiveLastKey || 'stage:all');
  const dateBasisOptions = Array.from(
    new Set([autoDateBasis, ...selectedFilterKeys.map(dateBasisForFilterKey), ...Object.keys(DATE_BASIS_LABELS)]),
  );
  const dateBasis =
    dateBasisOverride && dateBasisOptions.includes(dateBasisOverride) ? dateBasisOverride : autoDateBasis;
  const activeDateFilter: DateBasisFilter | null = dateBounds
    ? {
        basis: dateBasis,
        fromMs: Date.parse(`${dateBounds.fromYmd}T00:00:00+07:00`),
        toMs: Date.parse(`${dateBounds.toYmd}T23:59:59.999+07:00`),
      }
    : null;
  const noteFilterClicked = (key: string, selecting: boolean) => {
    setDateBasisOverride(null);
    if (selecting) setLastFilterKey(key);
  };
  const recentDayOptions = getRecentDayOptions(14);
  const recentWeekOptions = getRecentWeekOptions(12);
  const recentMonthOptions = getRecentMonthOptions(12);

  const visibleTags = tagUsage.filter(
    (t) =>
      t.count > 0 ||
      !STAGE_DUPLICATE_TAGS.has(t.tag.trim().toLowerCase()) ||
      selectedTags.some((x) => x.toLowerCase() === t.tag.toLowerCase()),
  );

  // Chỉ đánh số cho các mục thao tác được (bỏ «Tất cả chưa gửi» và các mục tự động như «Chưa có mã VC», «Chờ hàng về»).
  const stageCodeTabs = STAGE_TABS.filter(
    (t): t is { key: PurchaseStage; label: string; hint: string } =>
      t.key !== 'all' && !AUTO_ONLY_STAGES.has(t.key),
  );
  const stageCodeByKey = new Map<PurchaseStage, number>(stageCodeTabs.map((t, idx) => [t.key, idx + 1]));
  const quickCodes: QuickStatusCode[] = [
    ...stageCodeTabs.map((t, idx) => ({
      code: idx + 1,
      kind: 'stage' as const,
      stage: t.key,
      label: t.label,
    })),
    ...visibleTags.map((t, idx) => ({
      code: stageCodeTabs.length + idx + 1,
      kind: 'tag' as const,
      tag: t.tag,
      label: t.tag,
    })),
  ];

  const activeFilterLabels = [
    ...selectedStages.map((s) => STAGE_TABS.find((t) => t.key === s)?.label ?? s),
    ...selectedTags,
    ...(shopFilter ? [`Shop TQ: ${shopFilter}`] : []),
  ];

  const refreshOrderSources = useCallback(() => {
    adminOrderAPI
      .listOrderSources()
      .then((res) => setOrderSources(res.items || []))
      .catch(() => undefined);
  }, []);

  const refreshTags = useCallback(() => {
    adminOrderAPI
      .getOrderTags({
        date_from: dateFromParam,
        date_to: dateToParam,
        order_channel: platformOrderChannel,
        external_source_id: platformExternalSourceId,
      })
      .then(setTagUsage)
      .catch(() => undefined);
  }, [dateFromParam, dateToParam, platformOrderChannel, platformExternalSourceId]);

  const refreshDispatchBatches = useCallback((preferDate?: string, preferBatchId?: number) => {
    adminOrderAPI
      .listEmsDispatchBatches()
      .then((res) => {
        const dates = res.dates || [];
        setDispatchDates(dates);
        if (dates.length === 0) {
          setSelectedDispatchDate('');
          setSelectedDispatchBatch('all');
          return;
        }
        const targetDate =
          (preferDate && dates.some((d) => d.dispatch_date === preferDate) ? preferDate : null) ||
          dates[0].dispatch_date;
        setSelectedDispatchDate((cur) => {
          if (preferDate && dates.some((d) => d.dispatch_date === preferDate)) return preferDate;
          if (cur && dates.some((d) => d.dispatch_date === cur)) return cur;
          return targetDate;
        });
        if (preferBatchId != null) {
          setSelectedDispatchBatch(String(preferBatchId));
        }
      })
      .catch(() => undefined);
  }, []);

  const refreshCounts = useCallback(() => {
    adminOrderAPI
      .getPurchaseCounts({
        date_from: dateFromParam,
        date_to: dateToParam,
        order_channel: platformOrderChannel,
        external_source_id: platformExternalSourceId,
      })
      .then(setStageCounts)
      .catch(() => undefined);
  }, [dateFromParam, dateToParam, platformOrderChannel, platformExternalSourceId]);

  const refreshSheetSyncStatus = useCallback(() => {
    adminOrderAPI
      .getPurchaseSheetSyncStatus()
      .then(setSheetSyncStatus)
      .catch(() => undefined);
  }, []);

  useEffect(() => {
    refreshDispatchBatches();
    refreshSheetSyncStatus();
    refreshOrderSources();
  }, [refreshDispatchBatches, refreshSheetSyncStatus, refreshOrderSources]);

  // Số đếm trên các mục / tag đếm theo khoảng ngày đang chọn (theo ngày admin nhập của từng mục).
  useEffect(() => {
    refreshCounts();
    refreshTags();
  }, [refreshCounts, refreshTags]);

  const notify = (type: 'ok' | 'err', msg: string) => {
    if (toastTimerRef.current !== null) {
      window.clearTimeout(toastTimerRef.current);
    }
    setToast({ type, msg });
    toastTimerRef.current = window.setTimeout(() => {
      setToast(null);
      toastTimerRef.current = null;
    }, type === 'err' ? 7000 : 3000);
  };

  const load = useCallback(async () => {
    const seq = ++loadSeqRef.current;
    loadAbortRef.current?.abort();
    const ac = new AbortController();
    loadAbortRef.current = ac;
    setRefreshing(true);
    setError(null);
    try {
      const data = await adminOrderAPI.getAllOrders({
        ...(hasAnyFilter
          ? {
              purchase_stage: selectedStages.length > 0 ? selectedStages.join(',') : undefined,
              tag: selectedTags.length > 0 ? selectedTags.join(',') : undefined,
              shop_name_chinese: shopFilter || undefined,
            }
          : { preset: 'awaiting_ship' as const }),
        include_external_synced: true,
        order_channel: platformOrderChannel,
        external_source_id: platformExternalSourceId,
        date_from: dateFromParam,
        date_to: dateToParam,
        date_basis: dateBasis,
        q: appliedSearch || undefined,
        match_item_ids: visualMatch?.itemIds,
        skip: (page - 1) * PAGE_SIZE,
        limit: PAGE_SIZE,
        signal: ac.signal,
      });
      if (seq !== loadSeqRef.current || ac.signal.aborted) return;
      const total = data.pagination?.filtered_total ?? data.items.length;
      const maxPage = Math.max(1, Math.ceil(total / PAGE_SIZE));
      if (total > 0 && page > maxPage) {
        setPage(maxPage);
        return;
      }
      setOrders(data.items);
      setSearchMode(data.search?.mode ?? 'exact');
      setMatchedItemIds(new Set(data.search?.matched_item_ids ?? []));
      setSelectedOrderCache((prev) => {
        const next = { ...prev };
        for (const o of data.items) {
          if (next[o.id]) next[o.id] = o;
        }
        return next;
      });
      setFilteredTotal(total);
      if (data.receivable) setReceivable(data.receivable);
    } catch (err: unknown) {
      if (seq !== loadSeqRef.current || ac.signal.aborted) return;
      setError(err instanceof Error ? err.message : 'Không tải được danh sách đơn chưa gửi');
    } finally {
      if (seq === loadSeqRef.current) {
        setInitialLoading(false);
        setRefreshing(false);
      }
    }
  }, [
    appliedSearch,
    dateBasis,
    dateFromParam,
    dateToParam,
    hasAnyFilter,
    page,
    platformExternalSourceId,
    platformOrderChannel,
    selectedStages,
    selectedTags,
    shopFilter,
    visualMatch,
  ]);

  const handleSyncGoogleSheet = async () => {
    setSyncingSheet(true);
    try {
      const res = await adminOrderAPI.triggerPurchaseSheetSync();
      if (res.status) {
        setSheetSyncStatus(res.status);
      } else {
        refreshSheetSyncStatus();
      }
      notify(
        'ok',
        `Đã đồng bộ ${res.orders_count} đơn (${res.rows_count} dòng) lên Google Sheet «${res.sheet_title || 'Đồng bộ từ web'}»`,
      );
    } catch (err: unknown) {
      notify('err', err instanceof Error ? err.message : 'Đồng bộ Google Sheet thất bại');
      refreshSheetSyncStatus();
    } finally {
      setSyncingSheet(false);
    }
  };

  const openOrderByCode = async (code: string) => {
    try {
      setDetailInitialEdit(false);
      setDetailOrder(await adminOrderAPI.lookupOrderByCode(code));
    } catch (err: unknown) {
      notify('err', err instanceof Error ? err.message : `Không mở được đơn ${code}`);
    }
  };

  useEffect(() => {
    void load();
    return () => {
      loadAbortRef.current?.abort();
    };
  }, [load]);

  // Lọc trực tiếp không cần bấm Enter (debounce 180ms để không bắn dồn request lên DB trong lúc đang gõ;
  // danh sách đang mở vẫn lọc tức thì ở client).
  useEffect(() => {
    const trimmed = search.trim();
    if (trimmed === appliedSearch) return;
    const elapsed = Date.now() - lastSearchSyncRef.current;
    const delay = elapsed >= 180 ? 120 : 180 - elapsed;
    const timer = window.setTimeout(() => {
      lastSearchSyncRef.current = Date.now();
      setAppliedSearch(trimmed);
      setPage(1);
    }, delay);
    return () => window.clearTimeout(timer);
  }, [search, appliedSearch]);

  const clearVisualMatch = useCallback(() => {
    visualAbortRef.current?.abort();
    visualAbortRef.current = null;
    setVisualBusy(null);
    setVisualMatch(null);
    setPage(1);
  }, []);

  useEffect(() => () => visualAbortRef.current?.abort(), []);

  // Ảnh xem trước là blob URL: trả bộ nhớ khi đổi ảnh / bỏ tìm / rời trang.
  useEffect(() => {
    const url = visualMatch?.previewUrl;
    return () => {
      if (url) URL.revokeObjectURL(url);
    };
  }, [visualMatch]);

  const runVisualSearch = async (input: { file: File } | { q: string }) => {
    visualAbortRef.current?.abort();
    const ac = new AbortController();
    visualAbortRef.current = ac;
    const isImage = 'file' in input;
    setVisualBusy(isImage ? 'image' : 'text');
    try {
      const file = isImage ? await shrinkSearchImage(input.file) : undefined;
      if (ac.signal.aborted) return;
      const res = await adminOrderAPI.visualSearchPurchase({
        file,
        q: isImage ? undefined : input.q,
        signal: ac.signal,
      });
      if (ac.signal.aborted) return;
      if (res.item_ids.length === 0) {
        notify(
          'err',
          res.images_ready < res.images_total
            ? `Đang chuẩn bị ảnh trong đơn (${res.images_ready}/${res.images_total}), thử lại sau ít phút.`
            : 'Không tìm thấy sản phẩm giống.',
        );
        return;
      }
      setVisualMatch({
        kind: isImage ? 'image' : 'text',
        label: isImage ? 'Ảnh đã gửi' : input.q,
        previewUrl: file ? URL.createObjectURL(file) : undefined,
        itemIds: res.item_ids,
        imagesReady: res.images_ready,
        imagesTotal: res.images_total,
      });
      // Câu mô tả đã chuyển thành danh sách SP gần nghĩa; giữ lại chữ sẽ lọc về rỗng như cũ.
      if (!isImage) {
        setSearch('');
        setAppliedSearch('');
      }
      setPage(1);
    } catch (err: unknown) {
      if (ac.signal.aborted) return;
      notify('err', err instanceof Error ? err.message : 'Không tìm được sản phẩm giống');
    } finally {
      if (visualAbortRef.current === ac) {
        visualAbortRef.current = null;
        setVisualBusy(null);
      }
    }
  };

  const handleExportExcel = async () => {
    setExporting(true);
    try {
      if (exportTarget === 'current') {
        await adminOrderAPI.exportPurchaseExcel({
          ...(hasAnyFilter
            ? {
                purchase_stage: selectedStages.length > 0 ? selectedStages.join(',') : undefined,
                tag: selectedTags.length > 0 ? selectedTags.join(',') : undefined,
                shop_name_chinese: shopFilter || undefined,
              }
            : { preset: 'awaiting_ship' as const }),
          date_from: dateFromParam,
          date_to: dateToParam,
          date_basis: dateBasis,
          order_channel: platformOrderChannel,
          external_source_id: platformExternalSourceId,
          q: appliedSearch || undefined,
          match_item_ids: visualMatch?.itemIds,
        });
      } else if (exportTarget === 'preset:awaiting_ship') {
        await adminOrderAPI.exportPurchaseExcel({ preset: 'awaiting_ship' });
      } else if (exportTarget.startsWith('stage:')) {
        const st = exportTarget.slice('stage:'.length) as PurchaseStage;
        await adminOrderAPI.exportPurchaseExcel({ purchase_stage: st });
      } else if (exportTarget.startsWith('tag:')) {
        const t = exportTarget.slice('tag:'.length);
        await adminOrderAPI.exportPurchaseExcel({ tag: t });
      }
      notify('ok', 'Đã xuất file Excel');
    } catch (err: unknown) {
      notify('err', err instanceof Error ? err.message : 'Không xuất được file Excel');
    } finally {
      setExporting(false);
    }
  };

  const handleToggleOrderSelect = (orderId: number) => {
    const found = orders.find((o) => o.id === orderId);
    setSelectedOrderIds((prev) => {
      const n = new Set(prev);
      if (n.has(orderId)) n.delete(orderId);
      else n.add(orderId);
      return n;
    });
    if (found) {
      setSelectedOrderCache((prev) => ({ ...prev, [orderId]: found }));
    }
  };

  const handleToggleSelectAll = (visibleIds: number[]) => {
    const allIn = visibleIds.length > 0 && visibleIds.every((id) => selectedOrderIds.has(id));
    setSelectedOrderIds((prev) => {
      const n = new Set(prev);
      if (allIn) visibleIds.forEach((id) => n.delete(id));
      else visibleIds.forEach((id) => n.add(id));
      return n;
    });
    if (!allIn) {
      setSelectedOrderCache((prev) => {
        const next = { ...prev };
        for (const o of orders) next[o.id] = o;
        return next;
      });
    }
  };

  const selectedOrdersList: AdminOrder[] = [...selectedOrderIds]
    .map((id) => orders.find((o) => o.id === id) || selectedOrderCache[id])
    .filter((o): o is AdminOrder => Boolean(o));

  const packingTagCount =
    tagUsage.find((t) => t.tag.trim().toLowerCase() === 'đang đóng hàng')?.count ?? 0;

  const getOrderIncompletePackingMessage = (order: AdminOrder): string | null => {
    const allItems = order.items || [];
    if (allItems.length === 0) return null;
    const active = allItems.filter(
      (it) => !['out_of_stock', 'defect', 'cancelled'].includes(it.purchase_status || ''),
    );
    if (active.length === 0) {
      return `Đơn ${order.order_code} không còn sản phẩm hợp lệ để gửi (tất cả đã hết hàng/huỷ).`;
    }
    const packed = active.filter((it) => Boolean(it.packing_at));
    const unpacked = active.filter((it) => !it.packing_at);
    if ((active.length > 1 && unpacked.length > 0) || (packed.length > 0 && unpacked.length > 0)) {
      const missingNames = unpacked
        .slice(0, 3)
        .map((it) => (it.product_name || it.product_sku || `SP #${it.id}`).slice(0, 40))
        .join(', ');
      const extra = unpacked.length > 3 ? ` (+${unpacked.length - 3} SP)` : '';
      return `Không gửi được đơn ${order.order_code}: mới đóng ${packed.length}/${active.length} sản phẩm (chưa đóng: ${missingNames}${extra}). Hãy đánh dấu «8 Đang đóng hàng» hoặc «4 Hết hàng» cho sản phẩm còn lại.`;
    }
    return null;
  };

  const openDispatchWithValidation = (candidates: AdminOrder[], labelPrefix: string) => {
    const ready: AdminOrder[] = [];
    const blocked: string[] = [];
    for (const o of candidates) {
      const msg = getOrderIncompletePackingMessage(o);
      if (msg) blocked.push(msg);
      else ready.push(o);
    }
    if (ready.length === 0) {
      notify(
        'err',
        blocked[0] || 'Chưa có đơn nào đủ điều kiện đóng gói để gửi EMS',
      );
      return;
    }
    if (blocked.length > 0) {
      notify('err', blocked[0]);
    }
    // Danh sách gửi theo số gói đã đánh lúc đóng hàng (đơn chưa có số xếp cuối)
    ready.sort((a, b) => (a.packing_seq ?? Infinity) - (b.packing_seq ?? Infinity) || 0);
    setDispatchOrders(ready);
    setDispatchSkippedWarnings(blocked);
    setDispatchSourceLabel(`${ready.length} ${labelPrefix}`);
    setDispatchOpen(true);
  };

  const handleOpenDispatch = async () => {
    if (selectedOrdersList.length > 0) {
      openDispatchWithValidation(selectedOrdersList, 'đơn đã tích chọn');
      return;
    }
    setDispatchLoading(true);
    try {
      const first = await adminOrderAPI.getAllOrders({
        preset: 'awaiting_ship',
        tag: 'Đang đóng hàng',
        include_external_synced: true,
        skip: 0,
        limit: 200,
      });
      let items = [...first.items];
      const total = first.pagination?.filtered_total ?? items.length;
      while (items.length < total) {
        const next = await adminOrderAPI.getAllOrders({
          preset: 'awaiting_ship',
          tag: 'Đang đóng hàng',
          include_external_synced: true,
          skip: items.length,
          limit: 200,
        });
        if (!next.items.length) break;
        items = [...items, ...next.items];
      }
      if (items.length === 0) {
        notify('err', 'Chưa có đơn nào đang gắn tag «Đang đóng hàng» (hoặc tích chọn đơn để gửi EMS)');
        return;
      }
      openDispatchWithValidation(items, 'đơn «Đang đóng hàng»');
    } catch (err: unknown) {
      notify('err', err instanceof Error ? err.message : 'Không tải được danh sách đơn đang đóng hàng');
    } finally {
      setDispatchLoading(false);
    }
  };

  const activeDateGroup = dispatchDates.find((d) => d.dispatch_date === selectedDispatchDate) || dispatchDates[0] || null;

  const handleExportEmsExcel = async (override?: {
    batch_id?: number;
    dispatch_date?: string;
    format?: 'ems_16' | 'shipping_import';
  }) => {
    const fmt = override?.format ?? 'ems_16';
    setExportingEms(true);
    try {
      if (override && (override.batch_id != null || override.dispatch_date)) {
        await adminOrderAPI.exportEmsDispatchExcel({ ...override, format: fmt });
      } else if (!activeDateGroup) {
        notify('err', 'Chưa có đợt gửi hàng EMS nào để xuất');
        return;
      } else if (selectedDispatchBatch === 'all' || activeDateGroup.batches.length === 1) {
        if (activeDateGroup.batches.length === 1) {
          await adminOrderAPI.exportEmsDispatchExcel({ batch_id: activeDateGroup.batches[0].id, format: fmt });
        } else {
          await adminOrderAPI.exportEmsDispatchExcel({ dispatch_date: activeDateGroup.dispatch_date, format: fmt });
        }
      } else {
        await adminOrderAPI.exportEmsDispatchExcel({ batch_id: Number(selectedDispatchBatch), format: fmt });
      }
      notify(
        'ok',
        fmt === 'shipping_import'
          ? 'Đã xuất file Excel import sang Vận chuyển (9 cột Gui EMS)'
          : 'Đã xuất file Excel gửi EMS (16 cột chuẩn)',
      );
    } catch (err: unknown) {
      notify('err', err instanceof Error ? err.message : 'Không xuất được file Excel');
    } finally {
      setExportingEms(false);
    }
  };

  // Khi toàn bộ kết quả đã nằm trên trang hiện tại và người dùng đang gõ thêm ký tự, lọc tức thì 0ms trước khi server trả kết quả xác nhận.
  const trimmedSearch = search.trim();
  const canNarrow =
    trimmedSearch.length > 0 &&
    trimmedSearch !== appliedSearch &&
    searchMode === 'exact' &&
    filteredTotal <= orders.length &&
    (!appliedSearch || trimmedSearch.toLowerCase().includes(appliedSearch.toLowerCase()));
  const narrowedOrders = canNarrow ? orders.filter((o) => orderMatchesSearchInstant(o, trimmedSearch)) : [];
  // Ở đây chỉ so được mã / khách; không ra gì có thể là đang gõ mô tả → chờ server, đừng báo «không có».
  const useInstantNarrow = narrowedOrders.length > 0;
  const displayedOrders = useInstantNarrow ? narrowedOrders : orders;
  const displayedTotal = useInstantNarrow ? displayedOrders.length : filteredTotal;

  const totalPages = Math.max(1, Math.ceil(displayedTotal / PAGE_SIZE));
  const displayFrom = displayedTotal === 0 ? 0 : (page - 1) * PAGE_SIZE + 1;
  const displayTo = Math.min(page * PAGE_SIZE, displayedTotal);

  return (
    <div className="mx-auto max-w-[1700px] p-4 sm:p-6">
      {toast ? (
        <div
          className={`fixed top-24 right-4 z-[100] max-w-[min(20rem,calc(100vw-2rem))] rounded-lg px-4 py-2 shadow-lg sm:right-6 ${
            toast.type === 'ok' ? 'bg-green-600 text-white' : 'bg-red-600 text-white'
          }`}
          role="status"
          aria-live="polite"
        >
          {toast.msg}
        </div>
      ) : null}
      <ExternalOrderModal
        open={externalOpen}
        onClose={() => setExternalOpen(false)}
        onCreated={(order) => {
          setExternalOpen(false);
          notify('ok', `Đã tạo đơn ${order.order_code}`);
          // Đưa đơn vừa tạo nhảy ngay lên đầu danh sách (hàng #1)
          setOrders((prev) => [order, ...prev.filter((row) => row.id !== order.id)]);
          setFilteredTotal((n) => n + 1);
          const alreadyDefault =
            selectedStages.length === 0 &&
            selectedTags.length === 0 &&
            !shopFilter &&
            dateFilterMode !== 'range' &&
            !appliedSearch &&
            !visualMatch &&
            page === 1;
          setSelectedStages([]);
          setSelectedTags([]);
          setShopFilter(null);
          if (dateFilterMode === 'range') {
            setDateFilterMode('week');
          }
          setSearch('');
          setAppliedSearch('');
          clearVisualMatch();
          refreshCounts();
          refreshTags();
          if (alreadyDefault) {
            void load();
          }
        }}
      />
      <EmsDispatchModal
        open={dispatchOpen}
        orders={dispatchOrders}
        sourceLabel={dispatchSourceLabel}
        skippedWarnings={dispatchSkippedWarnings}
        onClose={() => {
          setDispatchOpen(false);
          setDispatchSkippedWarnings([]);
        }}
        onDispatched={(res) => {
          setDispatchOpen(false);
          setDispatchOrders([]);
          const notSentCount = dispatchSkippedWarnings.length;
          setDispatchSkippedWarnings([]);
          setSelectedOrderIds(new Set());
          setLastDispatch(res);
          const skippedMsg =
            res.skipped_already_sent.length > 0
              ? ` (bỏ qua ${res.skipped_already_sent.length} đơn đã gửi trước đó)`
              : '';
          notify(
            'ok',
            `Đã gửi ${res.parcel_count} gói sang Vận chuyển EMS (Đợt ${res.dispatch_seq} · ${res.reference_codes[0]}…)${skippedMsg}${
              notSentCount > 0 ? ` — ${notSentCount} đơn chưa đóng đủ nên chưa gửi` : ''
            }`,
          );
          refreshDispatchBatches(res.dispatch_date, res.batch_id);
          refreshCounts();
          refreshTags();
          void load();
        }}
      />

      <div className="mb-4 flex flex-wrap items-start justify-between gap-3">
        <div>
          <h1 className="text-xl font-bold text-gray-900 sm:text-2xl">Quản lý đơn đặt và gửi</h1>
          <p className="mt-1 text-sm text-gray-600">
            Lên đơn → đặt hàng TQ → nhập mã vận chuyển → hàng về ghép đúng khách → gửi. Đơn mới nhất xếp trên.
          </p>
        </div>
        <div className="flex flex-wrap gap-2">
          <div className="inline-flex items-center overflow-hidden rounded-lg border border-emerald-300 bg-emerald-50 text-xs font-medium text-emerald-800 sm:text-sm">
            <a
              href={sheetSyncStatus?.sheet_url || DEFAULT_PURCHASE_SHEET_URL}
              target="_blank"
              rel="noopener noreferrer"
              title={
                sheetSyncStatus?.last_synced_at
                  ? `Mở Google Sheet «${sheetSyncStatus.sheet_title || 'Đồng bộ từ web'}» · Đồng bộ gần nhất: ${new Date(sheetSyncStatus.last_synced_at).toLocaleString('vi-VN')} (${sheetSyncStatus.last_order_count} đơn / ${sheetSyncStatus.last_row_count} dòng)`
                  : 'Mở bảng tính Google Sheet «Đồng bộ từ web»'
              }
              className="inline-flex items-center gap-1.5 px-3 py-2 hover:bg-emerald-100"
            >
              <span
                className={`inline-block h-2 w-2 rounded-full ${
                  sheetSyncStatus?.last_error
                    ? 'bg-red-500'
                    : sheetSyncStatus?.enabled
                      ? 'bg-emerald-500'
                      : 'bg-gray-400'
                }`}
                title={
                  sheetSyncStatus?.last_error
                    ? `Lỗi gần nhất: ${sheetSyncStatus.last_error}`
                    : sheetSyncStatus?.enabled
                      ? 'Tự động đồng bộ thời gian thực đang BẬT'
                      : 'Tự động đồng bộ nền đang tắt (chỉ đồng bộ khi bấm tay)'
                }
              />
              <span>Google Sheet ↗</span>
            </a>
            <button
              type="button"
              disabled={syncingSheet}
              onClick={() => void handleSyncGoogleSheet()}
              title="Đồng bộ toàn bộ đơn đặt & gửi lên Google Sheet ngay lập tức"
              className="border-l border-emerald-200 bg-white px-2.5 py-2 text-xs font-semibold text-emerald-700 hover:bg-emerald-100 disabled:opacity-50"
            >
              {syncingSheet ? 'Đang đồng bộ…' : 'Đồng bộ ngay'}
            </button>
          </div>
          <button
            type="button"
            onClick={() => setSourcesOpen(true)}
            className="rounded-lg border border-gray-300 bg-white px-4 py-2 text-sm font-medium text-gray-700 hover:bg-gray-50"
          >
            Kết nối nguồn đơn
          </button>
          <button
            type="button"
            onClick={() => setExternalOpen(true)}
            className="rounded-lg bg-[#ea580c] px-4 py-2 text-sm font-medium text-white hover:bg-[#c2410c]"
          >
            + Thêm đơn Zalo / FB
          </button>
        </div>
      </div>

      <OrderSourcesModal
        open={sourcesOpen}
        onClose={() => {
          setSourcesOpen(false);
          refreshOrderSources();
        }}
        onSynced={() => {
          void load();
          refreshCounts();
          refreshOrderSources();
        }}
      />

      <div className="flex flex-wrap items-center gap-1.5" role="toolbar" aria-label="Lọc trạng thái và tag đơn">
        {STAGE_TABS.map((t) => {
          const count =
            t.key === 'all' ? stageCounts?.awaiting_ship ?? receivable?.order_count : stageCounts?.[t.key as PurchaseStage];
          const selected =
            t.key === 'all' ? !hasAnyFilter : selectedStages.includes(t.key as PurchaseStage);
          const code = t.key === 'all' ? null : stageCodeByKey.get(t.key) ?? null;
          const pal = STAGE_PALETTE[t.key];
          return (
            <button
              key={t.key}
              type="button"
              aria-pressed={selected}
              onClick={() => {
                if (t.key === 'all') {
                  setSelectedStages([]);
                  setSelectedTags([]);
                  setShopFilter(null);
                  setLastFilterKey(null);
                  setDateBasisOverride(null);
                } else if (t.key === 'all_orders') {
                  noteFilterClicked('stage:all_orders', !selectedStages.includes('all_orders'));
                  setSelectedStages((prev) => (prev.includes('all_orders') ? [] : ['all_orders']));
                } else {
                  const key = t.key as PurchaseStage;
                  const selecting = !selectedStages.includes(key);
                  noteFilterClicked(`stage:${key}`, selecting);
                  setSelectedStages((prev) => togglePurchaseStage(prev, key));
                  if (key === 'need_purchase' && selecting) setSelectedTags([]);
                }
                setPage(1);
              }}
              style={selected ? { backgroundColor: pal.solid, color: '#ffffff' } : undefined}
              className={`inline-flex items-center gap-1.5 rounded-lg px-2.5 py-1.5 text-xs font-medium transition-colors sm:text-sm ${
                selected ? 'shadow-sm' : pal.idle
              }`}
              title={
                t.key === 'all'
                  ? 'Bỏ toàn bộ bộ lọc'
                  : t.key === 'need_purchase'
                    ? 'Bấm để chọn / bỏ chọn. Chưa đặt hàng thì bỏ hết các mục và tag khác.'
                    : t.key === 'shipped'
                      ? 'Bấm để chọn / bỏ chọn. Đã gửi thì bỏ các mục luồng chưa gửi.'
                      : EXCLUSIVE_STAGE_CONFLICTS[t.key as PurchaseStage]
                        ? 'Bấm để chọn / bỏ chọn. Mục này thay các mục mâu thuẫn đang bật.'
                        : 'Bấm để chọn / bỏ chọn (có thể chọn nhiều mục cùng lúc)'
              }
            >
              {code != null ? (
                <span
                  style={
                    selected
                      ? { backgroundColor: '#ffffff', color: pal.solid }
                      : { backgroundColor: pal.solid, color: '#ffffff' }
                  }
                  className="inline-flex h-4 min-w-[1.15rem] items-center justify-center rounded px-1 font-mono text-[10px] font-bold"
                >
                  {code}
                </span>
              ) : null}
              <span>
                {t.label} ({count ?? '—'})
              </span>
            </button>
          );
        })}

        {visibleTags.length > 0 ? (
          <span className="mx-0.5 hidden h-5 w-px bg-gray-300 sm:inline-block" aria-hidden="true" />
        ) : null}

        {visibleTags.map((t, idx) => {
          const selected = selectedTags.some((x) => x.toLowerCase() === t.tag.toLowerCase());
          const code = stageCodeTabs.length + idx + 1;
          const pal = tagPillPalette(t.tag);
          return (
            <span
              key={t.id}
              style={selected ? { backgroundColor: pal.solid, color: '#ffffff' } : undefined}
              className={`inline-flex items-center rounded-lg text-xs font-medium transition-colors ${
                selected ? 'shadow-sm' : pal.idle
              }`}
            >
              <button
                type="button"
                aria-pressed={selected}
                onClick={() => {
                  noteFilterClicked(`tag:${t.tag}`, !selected);
                  setSelectedTags((prev) =>
                    selected
                      ? prev.filter((x) => x.toLowerCase() !== t.tag.toLowerCase())
                      : [...prev, t.tag],
                  );
                  if (!selected) {
                    setSelectedStages((prev) => prev.filter((x) => x !== 'need_purchase'));
                  }
                  setPage(1);
                }}
                className="inline-flex items-center gap-1.5 py-1.5 pl-2 pr-2.5"
                title={`Mã ${code} — Bấm để chọn / bỏ chọn tag «${t.tag}» (có thể chọn nhiều mục & tag cùng lúc)`}
              >
                <span
                  style={
                    selected
                      ? { backgroundColor: '#ffffff', color: pal.solid }
                      : { backgroundColor: pal.solid, color: '#ffffff' }
                  }
                  className="inline-flex h-4 min-w-[1.15rem] items-center justify-center rounded px-1 font-mono text-[10px] font-bold"
                >
                  {code}
                </span>
                <span>
                  {t.tag} ({t.count})
                </span>
              </button>
            </span>
          );
        })}

        {addingTag ? (
          <form
            className="inline-flex items-center gap-1"
            onSubmit={async (e) => {
              e.preventDefault();
              const name = newTag.trim();
              if (!name) return;
              setTagBusy(true);
              try {
                await adminOrderAPI.addOrderTagOption(name);
                setNewTag('');
                setAddingTag(false);
                refreshTags();
                notify('ok', `Đã thêm tag «${name}»`);
              } catch (err: unknown) {
                notify('err', err instanceof Error ? err.message : 'Không thêm được tag');
              } finally {
                setTagBusy(false);
              }
            }}
          >
            <input
              autoFocus
              value={newTag}
              onChange={(e) => setNewTag(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Escape') {
                  setAddingTag(false);
                  setNewTag('');
                }
              }}
              maxLength={30}
              placeholder="Tên tag…"
              className="w-28 rounded-lg border border-violet-300 bg-white px-2 py-1 text-xs focus:border-violet-500 focus:outline-none"
              aria-label="Tên tag mới"
            />
            <button
              type="submit"
              disabled={tagBusy || !newTag.trim()}
              className="rounded-lg bg-violet-600 px-2 py-1 text-xs font-medium text-white hover:bg-violet-700 disabled:opacity-40"
            >
              Lưu
            </button>
            <button
              type="button"
              onClick={() => {
                setAddingTag(false);
                setNewTag('');
              }}
              className="rounded-lg px-1.5 py-1 text-xs text-gray-500 hover:bg-gray-100"
              aria-label="Huỷ thêm tag"
            >
              ×
            </button>
          </form>
        ) : (
          <button
            type="button"
            onClick={() => setAddingTag(true)}
            title="Tag đã thêm là cố định, không xoá khỏi danh sách được"
            className="rounded-lg border border-dashed border-gray-300 bg-white px-2.5 py-1.5 text-xs font-medium text-gray-600 hover:border-violet-400 hover:text-violet-700"
          >
            + Thêm tag
          </button>
        )}
      </div>
      <div className="mt-2 flex flex-wrap items-center justify-between gap-2">
        <p className="min-h-[1rem] text-xs text-gray-500">
          {!hasAnyFilter
            ? STAGE_TABS.find((t) => t.key === 'all')?.hint
            : selectedStages.length === 1 && selectedTags.length === 0 && !shopFilter
              ? STAGE_TABS.find((t) => t.key === selectedStages[0])?.hint
              : `Đang lọc kết hợp: ${activeFilterLabels.join(' + ')} (bấm lại mục đang chọn để bỏ).`}
        </p>
        <div className="flex flex-wrap items-center gap-2">
          {/* Xuất Excel file gửi EMS 16 cột theo ngày & đợt gửi */}
          <div className="flex flex-wrap items-center gap-1 rounded-lg border border-blue-200 bg-blue-50/70 px-2 py-1">
            <span className="text-[11px] font-semibold text-blue-800">File gửi EMS:</span>
            {dispatchDates.length > 0 ? (
              <>
                <select
                  value={activeDateGroup?.dispatch_date || ''}
                  onChange={(e) => {
                    setSelectedDispatchDate(e.target.value);
                    setSelectedDispatchBatch('all');
                  }}
                  disabled={exportingEms}
                  aria-label="Chọn ngày gửi EMS"
                  className="rounded border border-blue-200 bg-white px-2 py-1 text-xs text-gray-800 focus:border-blue-500 focus:outline-none"
                >
                  {dispatchDates.map((d) => (
                    <option key={d.dispatch_date} value={d.dispatch_date}>
                      {d.label} ({d.parcel_count} gói)
                    </option>
                  ))}
                </select>
                {activeDateGroup && activeDateGroup.batches.length >= 1 ? (
                  <select
                    value={activeDateGroup.batches.length === 1 ? String(activeDateGroup.batches[0].id) : selectedDispatchBatch}
                    onChange={(e) => setSelectedDispatchBatch(e.target.value)}
                    disabled={exportingEms}
                    aria-label="Chọn đợt gửi EMS trong ngày"
                    className="rounded border border-blue-200 bg-white px-2 py-1 text-xs text-gray-800 focus:border-blue-500 focus:outline-none"
                  >
                    {activeDateGroup.batches.length > 1 ? (
                      <option value="all">Cả ngày ({activeDateGroup.parcel_count} gói)</option>
                    ) : null}
                    {activeDateGroup.batches.map((b) => (
                      <option key={b.id} value={String(b.id)}>
                        Đợt {b.dispatch_seq}
                        {b.time_label ? ` (${b.time_label})` : ''} · {b.parcel_count} gói
                      </option>
                    ))}
                  </select>
                ) : null}
                <button
                  type="button"
                  onClick={() => void handleExportEmsExcel({ format: 'ems_16' })}
                  disabled={exportingEms}
                  title="Xuất file 16 cột nạp cổng EMS theo đợt hoặc cả ngày đang chọn"
                  className="inline-flex items-center gap-1 rounded-md bg-blue-600 px-2.5 py-1 text-xs font-semibold text-white hover:bg-blue-700 disabled:opacity-50"
                >
                  <svg viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeWidth="1.8" className="h-3.5 w-3.5" aria-hidden="true">
                    <path d="M10 3v9m0 0l-3.5-3.5M10 12l3.5-3.5M4 15.5h12" strokeLinecap="round" strokeLinejoin="round" />
                  </svg>
                  <span>{exportingEms ? 'Đang xuất…' : 'Xuất file gửi EMS'}</span>
                </button>
                <button
                  type="button"
                  onClick={() => void handleExportEmsExcel({ format: 'shipping_import' })}
                  disabled={exportingEms}
                  title="Xuất đúng file 9 cột (Gui EMS) dùng để lưu trữ hoặc import trực tiếp sang trang Vận chuyển EMS theo từng đợt gửi"
                  className="inline-flex items-center gap-1 rounded-md bg-teal-600 px-2.5 py-1 text-xs font-semibold text-white hover:bg-teal-700 disabled:opacity-50"
                >
                  <svg viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeWidth="1.8" className="h-3.5 w-3.5" aria-hidden="true">
                    <path d="M10 3v9m0 0l-3.5-3.5M10 12l3.5-3.5M4 15.5h12" strokeLinecap="round" strokeLinejoin="round" />
                  </svg>
                  <span>{exportingEms ? 'Đang xuất…' : 'Export file import vận chuyển'}</span>
                </button>
              </>
            ) : (
              <span className="text-[11px] text-blue-700/70">Chưa có đợt gửi nào</span>
            )}
          </div>

          {/* Xuất Excel danh sách quản lý theo trạng thái */}
          <div className="flex flex-wrap items-center gap-1.5">
            <select
              value={exportTarget}
              onChange={(e) => setExportTarget(e.target.value)}
              disabled={exporting}
              aria-label="Chọn trạng thái đơn cần xuất Excel"
              className="rounded-lg border border-gray-300 bg-white px-2.5 py-1.5 text-xs text-gray-700 focus:border-emerald-600 focus:outline-none focus:ring-1 focus:ring-emerald-600 disabled:opacity-50"
            >
              <option value="current">Theo bộ lọc đang xem</option>
              <optgroup label="Theo trạng thái đơn">
                {STAGE_TABS.map((t) => (
                  <option key={t.key} value={t.key === 'all' ? 'preset:awaiting_ship' : `stage:${t.key}`}>
                    {t.label}
                  </option>
                ))}
              </optgroup>
              {visibleTags.length > 0 ? (
                <optgroup label="Theo tag">
                  {visibleTags.map((t) => (
                    <option key={t.id} value={`tag:${t.tag}`}>
                      Tag: {t.tag}
                    </option>
                  ))}
                </optgroup>
              ) : null}
            </select>
            <button
              type="button"
              onClick={() => void handleExportExcel()}
              disabled={exporting}
              className="inline-flex items-center gap-1.5 rounded-lg bg-emerald-600 px-3 py-1.5 text-xs font-semibold text-white shadow-sm transition-colors hover:bg-emerald-700 disabled:opacity-60"
            >
              <svg viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeWidth="1.8" className="h-3.5 w-3.5" aria-hidden="true">
                <path d="M10 3v9m0 0l-3.5-3.5M10 12l3.5-3.5M4 15.5h12" strokeLinecap="round" strokeLinejoin="round" />
              </svg>
              <span>{exporting ? 'Đang xuất…' : 'Xuất Excel'}</span>
            </button>
          </div>
        </div>
      </div>

      <div className="mt-3">
        <label htmlFor="unshipped-search" className="sr-only">
          Tìm theo mô tả sản phẩm, màu, size, mã vận chuyển, mã đơn, mã sản phẩm, mã Taobao hoặc 1688, tên hoặc số điện thoại
        </label>
        <div className="flex items-stretch gap-2">
        <div className="relative min-w-0 flex-1">
          <input
            id="unshipped-search"
            type="text"
            inputMode="search"
            autoComplete="off"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Escape' && search) {
                e.preventDefault();
                setSearch('');
                setAppliedSearch('');
                setPage(1);
              }
            }}
            onPaste={(e) => {
              const image = Array.from(e.clipboardData.files).find((f) => f.type.startsWith('image/'));
              if (!image) return;
              e.preventDefault();
              void runVisualSearch({ file: image });
            }}
            placeholder="Gõ mô tả (áo khoác nữ, size xl, màu đen) hoặc mã VC, mã đơn, mã SP, tên, SĐT"
            className="w-full rounded-lg border border-gray-300 bg-white py-2 pl-3 pr-36 text-sm focus:border-[#ea580c] focus:outline-none focus:ring-1 focus:ring-[#ea580c]"
          />
          {search.trim() ? (
            <div className="absolute inset-y-0 right-2 flex items-center gap-1.5">
              <span
                className={`rounded-full px-2 py-0.5 text-xs font-semibold tabular-nums ${
                  refreshing && !useInstantNarrow
                    ? 'bg-gray-100 text-gray-500'
                    : displayedTotal === 0
                      ? 'bg-amber-100 text-amber-800'
                      : 'bg-orange-100 text-[#ea580c]'
                }`}
              >
                {refreshing && !useInstantNarrow ? 'Đang lọc…' : `${displayedTotal} đơn khớp`}
              </span>
              <button
                type="button"
                onClick={() => {
                  setSearch('');
                  setAppliedSearch('');
                  setPage(1);
                }}
                className="flex h-5 w-5 items-center justify-center rounded-full text-gray-400 hover:bg-gray-100 hover:text-gray-700"
                aria-label="Xoá từ khoá tìm kiếm"
                title="Xoá tìm kiếm (Esc)"
              >
                ×
              </button>
            </div>
          ) : null}
        </div>
        <OrderImageSearchButton
          busy={visualBusy === 'image'}
          onImage={(file) => void runVisualSearch({ file })}
        />
        </div>

        {visualMatch ? (
          <div className="mt-1.5 flex flex-wrap items-center gap-2 rounded-lg border border-orange-200 bg-orange-50 px-2.5 py-1.5 text-xs text-gray-700">
            {visualMatch.previewUrl ? (
              // eslint-disable-next-line @next/next/no-img-element
              <img src={visualMatch.previewUrl} alt="Ảnh đang tìm" className="h-9 w-9 rounded object-cover" />
            ) : null}
            <span>
              {visualMatch.kind === 'image' ? 'Đơn có sản phẩm giống ảnh' : `Đơn có sản phẩm gần nghĩa «${visualMatch.label}»`}
              , giống nhất ở trên. Gõ thêm màu, size để lọc tiếp.
              {visualMatch.imagesReady < visualMatch.imagesTotal
                ? ` Mới chuẩn bị xong ${visualMatch.imagesReady}/${visualMatch.imagesTotal} ảnh trong đơn, có thể còn sót.`
                : ''}
            </span>
            <button type="button" onClick={clearVisualMatch} className="font-semibold text-[#ea580c] hover:underline">
              {visualMatch.kind === 'image' ? 'Bỏ tìm theo ảnh' : 'Bỏ tìm theo nghĩa'}
            </button>
          </div>
        ) : null}

        {appliedSearch && !refreshing && !visualMatch && (searchMode !== 'exact' || filteredTotal === 0) ? (
          <div className="mt-1.5 flex flex-wrap items-center gap-2 text-xs text-gray-600">
            {filteredTotal > 0 ? (
              <span>
                {searchMode === 'partial'
                  ? 'Không có đơn khớp hết mô tả. Đang hiện các đơn khớp nhiều ý nhất.'
                  : 'Không có đơn khớp đúng dấu. Đang hiện kết quả khi bỏ qua dấu.'}
              </span>
            ) : null}
            {/\p{L}{2,}/u.test(appliedSearch) ? (
              <button
                type="button"
                onClick={() => void runVisualSearch({ q: appliedSearch })}
                disabled={visualBusy !== null}
                className="font-semibold text-[#ea580c] hover:underline disabled:opacity-60"
              >
                {visualBusy === 'text' ? 'Đang tìm theo nghĩa…' : 'Tìm theo nghĩa bằng AI'}
              </button>
            ) : null}
          </div>
        ) : null}
      </div>

      <section className="mt-3" aria-label="Danh sách đơn chưa gửi">
        <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-2">
            <h2 className="text-sm font-semibold text-gray-800">
              {hasAnyFilter ? activeFilterLabels.join(' + ') : STAGE_TABS.find((t) => t.key === 'all')?.label}
            </h2>
            {shopFilter ? (
              <span className="inline-flex items-center gap-1 rounded-full bg-orange-100 px-2.5 py-0.5 text-xs font-medium text-[#ea580c]">
                <span className="max-w-[16rem] truncate" title={shopFilter}>
                  Shop TQ: {shopFilter}
                </span>
                <button
                  type="button"
                  onClick={() => {
                    setShopFilter(null);
                    setPage(1);
                  }}
                  className="opacity-70 hover:text-red-600 hover:opacity-100"
                  aria-label="Bỏ lọc shop Trung Quốc"
                >
                  ×
                </button>
              </span>
            ) : null}
            {!(
              selectedStages.length === 1 &&
              selectedStages[0] === 'all_orders' &&
              selectedTags.length === 0 &&
              !shopFilter &&
              !visualMatch &&
              !platformFilter &&
              dateFilterMode === 'all'
            ) ? (
              <button
                type="button"
                onClick={() => {
                  setSelectedStages(['all_orders']);
                  setSelectedTags([]);
                  setShopFilter(null);
                  clearVisualMatch();
                  setPlatformFilter('');
                  setDateFilterMode('all');
                  setDateBasisOverride(null);
                  setLastFilterKey(null);
                  setPage(1);
                }}
                className="text-xs font-medium text-gray-500 hover:text-[#ea580c] hover:underline"
              >
                Xoá lọc
              </button>
            ) : null}

            {/* Bộ lọc đơn gọn theo ngày / tuần / tháng / khoảng ngày */}
            <div ref={dateFilterRef} className="relative flex flex-wrap items-center gap-1.5" role="group" aria-label="Lọc đơn theo thời gian">
              <div className="inline-flex items-center rounded-lg border border-gray-200 bg-gray-100/90 p-0.5 text-xs">
                {DATE_FILTER_OPTIONS.map((opt) => {
                  const active = dateFilterMode === opt.key;
                  const hasPicker = opt.key === 'day' || opt.key === 'week' || opt.key === 'month';
                  return (
                    <button
                      key={opt.key}
                      type="button"
                      aria-pressed={active}
                      title={opt.title}
                      onClick={() => {
                        if (opt.key === 'range') {
                          if (!customDateFrom && !customDateTo) {
                            const wk = getCurrentWeekYmd();
                            setCustomDateFrom(wk.fromYmd);
                            setCustomDateTo(formatYmd(new Date()));
                          }
                          setDateFilterMode('range');
                          setDateDropdownOpen(false);
                          setPage(1);
                          return;
                        }
                        if (opt.key === 'all') {
                          setDateFilterMode('all');
                          setDateDropdownOpen(false);
                          setPage(1);
                          return;
                        }
                        if (active) {
                          setDateDropdownOpen((v) => !v);
                        } else {
                          setDateFilterMode(opt.key);
                          setDateDropdownOpen(true);
                          setPage(1);
                        }
                      }}
                      className={`inline-flex items-center gap-0.5 rounded-md px-2 py-1 transition-colors ${
                        active
                          ? 'bg-white font-semibold text-[#ea580c] shadow-sm ring-1 ring-orange-200/80'
                          : 'font-medium text-gray-600 hover:text-gray-900'
                      }`}
                    >
                      <span>{opt.label}</span>
                      {hasPicker ? (
                        <svg
                          viewBox="0 0 16 16"
                          fill="none"
                          stroke="currentColor"
                          strokeWidth="2"
                          className={`h-3 w-3 transition-transform ${
                            active && dateDropdownOpen ? 'rotate-180 text-[#ea580c]' : 'opacity-60'
                          }`}
                          aria-hidden="true"
                        >
                          <path d="M4.5 6.5L8 10l3.5-3.5" strokeLinecap="round" strokeLinejoin="round" />
                        </svg>
                      ) : null}
                    </button>
                  );
                })}
              </div>

              {dateFilterMode === 'range' ? (
                <div className="inline-flex items-center gap-1 rounded-lg border border-orange-200 bg-orange-50/60 px-2 py-0.5 text-xs">
                  <input
                    type="date"
                    value={customDateFrom}
                    onChange={(e) => {
                      setCustomDateFrom(e.target.value);
                      setPage(1);
                    }}
                    aria-label="Từ ngày"
                    className="bg-transparent py-0.5 text-xs text-gray-800 focus:outline-none"
                  />
                  <span className="text-gray-400">–</span>
                  <input
                    type="date"
                    value={customDateTo}
                    onChange={(e) => {
                      setCustomDateTo(e.target.value);
                      setPage(1);
                    }}
                    aria-label="Đến ngày"
                    className="bg-transparent py-0.5 text-xs text-gray-800 focus:outline-none"
                  />
                </div>
              ) : dateBounds ? (
                <div className="relative">
                  <button
                    type="button"
                    onClick={() => setDateDropdownOpen((v) => !v)}
                    aria-expanded={dateDropdownOpen}
                    aria-haspopup="listbox"
                    title={
                      dateFilterMode === 'day'
                        ? 'Bấm để chọn ngày khác'
                        : dateFilterMode === 'week'
                          ? 'Bấm để chọn tuần khác'
                          : 'Bấm để chọn tháng khác'
                    }
                    className="inline-flex items-center gap-1 rounded-lg border border-orange-200 bg-orange-50/80 px-2 py-1 text-xs font-semibold tabular-nums text-[#ea580c] transition-colors hover:bg-orange-100/80"
                  >
                    <span>{dateBounds.label}</span>
                    <svg
                      viewBox="0 0 16 16"
                      fill="none"
                      stroke="currentColor"
                      strokeWidth="2"
                      className={`h-3 w-3 transition-transform ${dateDropdownOpen ? 'rotate-180' : ''}`}
                      aria-hidden="true"
                    >
                      <path d="M4.5 6.5L8 10l3.5-3.5" strokeLinecap="round" strokeLinejoin="round" />
                    </svg>
                  </button>

                  {dateDropdownOpen ? (
                    <div
                      role="listbox"
                      aria-label={
                        dateFilterMode === 'day'
                          ? 'Chọn ngày'
                          : dateFilterMode === 'week'
                            ? 'Chọn tuần'
                            : 'Chọn tháng'
                      }
                      className="absolute left-0 top-full z-30 mt-1 w-60 rounded-xl border border-gray-200 bg-white p-1.5 shadow-lg"
                    >
                      {dateFilterMode === 'day' ? (
                        <>
                          <div className="mb-1.5 flex items-center gap-1 border-b border-gray-100 pb-1.5">
                            <input
                              type="date"
                              value={selectedDayYmd}
                              onChange={(e) => {
                                if (!e.target.value) return;
                                setSelectedDayYmd(e.target.value);
                                setDateDropdownOpen(false);
                                setPage(1);
                              }}
                              aria-label="Chọn ngày bất kỳ trên lịch"
                              className="min-w-0 flex-1 rounded-md border border-gray-200 bg-gray-50 px-2 py-1 text-xs text-gray-800 focus:border-[#ea580c] focus:bg-white focus:outline-none"
                            />
                            {selectedDayYmd !== formatYmd(new Date()) ? (
                              <button
                                type="button"
                                onClick={() => {
                                  setSelectedDayYmd(formatYmd(new Date()));
                                  setDateDropdownOpen(false);
                                  setPage(1);
                                }}
                                className="shrink-0 rounded-md bg-orange-50 px-2 py-1 text-[11px] font-semibold text-[#ea580c] hover:bg-orange-100"
                              >
                                Hôm nay
                              </button>
                            ) : null}
                          </div>
                          <div className="max-h-56 space-y-0.5 overflow-y-auto">
                            {recentDayOptions.map((opt) => {
                              const isSel = opt.ymd === selectedDayYmd;
                              return (
                                <button
                                  key={opt.ymd}
                                  type="button"
                                  role="option"
                                  aria-selected={isSel}
                                  onClick={() => {
                                    setSelectedDayYmd(opt.ymd);
                                    setDateDropdownOpen(false);
                                    setPage(1);
                                  }}
                                  className={`flex w-full items-center justify-between rounded-lg px-2 py-1.5 text-left text-xs transition-colors ${
                                    isSel
                                      ? 'bg-orange-50 font-semibold text-[#ea580c]'
                                      : 'text-gray-700 hover:bg-gray-100'
                                  }`}
                                >
                                  <span>{opt.primary}</span>
                                  <span className="text-[11px] tabular-nums text-gray-400">{opt.secondary}</span>
                                </button>
                              );
                            })}
                          </div>
                        </>
                      ) : dateFilterMode === 'week' ? (
                        <>
                          <div className="mb-1.5 border-b border-gray-100 pb-1.5">
                            <label className="mb-0.5 block px-1 text-[10px] font-medium text-gray-500">
                              Chọn ngày bất kỳ để nhảy tới tuần đó
                            </label>
                            <input
                              type="date"
                              value={selectedWeekMondayYmd}
                              onChange={(e) => {
                                const d = parseYmd(e.target.value);
                                if (!d) return;
                                setSelectedWeekMondayYmd(getWeekYmdForDate(d).fromYmd);
                                setDateDropdownOpen(false);
                                setPage(1);
                              }}
                              aria-label="Chọn ngày thuộc tuần cần xem"
                              className="w-full rounded-md border border-gray-200 bg-gray-50 px-2 py-1 text-xs text-gray-800 focus:border-[#ea580c] focus:bg-white focus:outline-none"
                            />
                          </div>
                          <div className="max-h-56 space-y-0.5 overflow-y-auto">
                            {recentWeekOptions.map((opt) => {
                              const isSel = opt.mondayYmd === selectedWeekMondayYmd;
                              return (
                                <button
                                  key={opt.mondayYmd}
                                  type="button"
                                  role="option"
                                  aria-selected={isSel}
                                  onClick={() => {
                                    setSelectedWeekMondayYmd(opt.mondayYmd);
                                    setDateDropdownOpen(false);
                                    setPage(1);
                                  }}
                                  className={`flex w-full items-center justify-between rounded-lg px-2 py-1.5 text-left text-xs transition-colors ${
                                    isSel
                                      ? 'bg-orange-50 font-semibold text-[#ea580c]'
                                      : 'text-gray-700 hover:bg-gray-100'
                                  }`}
                                >
                                  <span>{opt.primary}</span>
                                  <span className="text-[11px] tabular-nums text-gray-500">{opt.secondary}</span>
                                </button>
                              );
                            })}
                          </div>
                        </>
                      ) : (
                        <div className="max-h-56 space-y-0.5 overflow-y-auto">
                          {recentMonthOptions.map((opt) => {
                            const isSel = opt.ym === selectedMonthYm;
                            return (
                              <button
                                key={opt.ym}
                                type="button"
                                role="option"
                                aria-selected={isSel}
                                onClick={() => {
                                  setSelectedMonthYm(opt.ym);
                                  setDateDropdownOpen(false);
                                  setPage(1);
                                }}
                                className={`flex w-full items-center justify-between rounded-lg px-2 py-1.5 text-left text-xs transition-colors ${
                                  isSel
                                    ? 'bg-orange-50 font-semibold text-[#ea580c]'
                                    : 'text-gray-700 hover:bg-gray-100'
                                }`}
                              >
                                <span>{opt.primary}</span>
                                {opt.secondary ? (
                                  <span className="text-[11px] tabular-nums text-gray-400">{opt.secondary}</span>
                                ) : null}
                              </button>
                            );
                          })}
                        </div>
                      )}
                    </div>
                  ) : null}
                </div>
              ) : null}
            </div>

            {/* Mốc ngày: lọc theo ngày admin nhập dữ liệu (không theo ngày khách đặt) */}
            {dateBounds ? (
              <label
                className="inline-flex items-center gap-1 rounded-lg border border-gray-200 bg-white px-2 py-0.5 text-xs text-gray-600"
                title="Bảng này lọc theo ngày admin nhập dữ liệu. Mặc định theo mục/tag bấm chọn sau cùng — có thể đổi tại đây."
              >
                <span className="whitespace-nowrap">Ngày theo:</span>
                <select
                  value={dateBasis}
                  onChange={(e) => {
                    setDateBasisOverride(e.target.value === autoDateBasis ? null : e.target.value);
                    setPage(1);
                  }}
                  className="max-w-[15rem] bg-transparent py-0.5 text-xs font-semibold text-[#ea580c] focus:outline-none"
                  aria-label="Lọc ngày theo mốc"
                >
                  {dateBasisOptions.map((b) => (
                    <option key={b} value={b}>
                      {dateBasisLabel(b)}
                      {b === autoDateBasis ? ' (tự động)' : ''}
                    </option>
                  ))}
                </select>
              </label>
            ) : null}

            {/* Tóm tắt tiền cần thu chưa gửi dạng gọn */}
            <span
              className="inline-flex items-center gap-1.5 rounded-lg border border-amber-200 bg-amber-50 px-2.5 py-1 text-xs text-amber-950"
              title={
                receivable
                  ? `Cần thu chưa gửi: ${formatVnd(receivable.amount_due)} · ${receivable.order_count} đơn · Đã thu cọc ${formatVnd(receivable.deposit_collected)} · Tổng đơn ${formatVnd(receivable.order_total)}`
                  : 'Tổng tiền cần thu chưa gửi'
              }
            >
              <span className="text-amber-800">Cần thu:</span>
              <strong className="tabular-nums">
                {receivable ? formatVnd(receivable.amount_due) : initialLoading ? '…' : formatVnd(0)}
              </strong>
              {receivable ? (
                <span className="text-[11px] tabular-nums text-amber-800/80">
                  ({receivable.order_count} đơn)
                </span>
              ) : null}
            </span>

            {/* Nút mở gọn thanh quét mã vận chuyển TQ / dán hàng loạt */}
            <button
              type="button"
              aria-expanded={scanOpen}
              onClick={() => setScanOpen((v) => !v)}
              className={`inline-flex items-center gap-1 rounded-lg border px-2.5 py-1 text-xs font-medium transition-colors ${
                scanOpen
                  ? 'border-[#ea580c] bg-orange-50 text-[#ea580c]'
                  : 'border-gray-300 bg-white text-gray-700 hover:bg-gray-50'
              }`}
              title="Quét / gõ mã vận chuyển TQ nhận hàng về hoặc dán mã VC hàng loạt"
            >
              <span>{scanOpen ? 'Ẩn quét hàng về' : 'Quét hàng về'}</span>
            </button>

            {/* Ô sổ xuống lọc đơn theo nền tảng / nguồn đơn */}
            <label
              className={`inline-flex items-center gap-1 rounded-lg border px-2 py-1 text-xs transition-colors ${
                platformFilter
                  ? 'border-[#ea580c] bg-orange-50 text-[#ea580c]'
                  : 'border-gray-300 bg-white text-gray-700 hover:border-gray-400'
              }`}
              title="Lọc đơn theo nền tảng / nguồn đơn"
            >
              <span className="whitespace-nowrap text-gray-500">Nền tảng:</span>
              <select
                value={platformFilter}
                onChange={(e) => {
                  setPlatformFilter(e.target.value);
                  setPage(1);
                }}
                className="max-w-[11rem] bg-transparent py-0 text-xs font-semibold text-gray-800 focus:outline-none"
                aria-label="Lọc đơn theo nền tảng"
              >
                <option value="">Tất cả nền tảng</option>
                <option value="channel:web">Web 188.com.vn</option>
                <option value="channel:zalo">Zalo</option>
                <option value="channel:facebook">Facebook</option>
                <option value="channel:other">Đơn ngoài</option>
                {orderSources.map((src) => {
                  const label = (src.shop_name || src.name || '').trim() || `Nguồn #${src.id}`;
                  return (
                    <option key={src.id} value={`source:${src.id}`}>
                      {label}
                    </option>
                  );
                })}
              </select>
            </label>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            {refreshing && !initialLoading ? (
              <span className="text-xs text-gray-400">Đang cập nhật…</span>
            ) : null}
            <button
              type="button"
              disabled={dispatchLoading}
              onClick={() => void handleOpenDispatch()}
              title={
                selectedOrdersList.length > 0
                  ? `Gửi ${selectedOrdersList.length} đơn đã tích chọn sang Vận chuyển EMS`
                  : 'Tự động lấy toàn bộ đơn đang gắn tag «Đang đóng hàng» để gửi sang Vận chuyển EMS'
              }
              className={`rounded-lg px-3 py-1 text-xs font-semibold shadow-sm transition-colors disabled:opacity-60 ${
                selectedOrdersList.length > 0 || packingTagCount > 0
                  ? 'bg-blue-600 text-white hover:bg-blue-700'
                  : 'border border-blue-300 bg-blue-50 text-blue-700 hover:bg-blue-100'
              }`}
            >
              {dispatchLoading
                ? 'Đang lấy đơn đóng hàng…'
                : selectedOrdersList.length > 0
                  ? `Gửi hàng EMS (${selectedOrdersList.length} đã chọn)`
                  : packingTagCount > 0
                    ? `Gửi hàng EMS (${packingTagCount} đang đóng)`
                    : 'Gửi hàng EMS'}
            </button>
            {selectedOrdersList.length > 0 ? (
              <button
                type="button"
                onClick={() => setSelectedOrderIds(new Set())}
                className="text-xs text-gray-500 hover:text-gray-800 hover:underline"
              >
                Bỏ chọn
              </button>
            ) : null}
            <button
              type="button"
              onClick={() => setExternalOpen(true)}
              className="rounded-lg border border-[#ea580c] bg-orange-50 px-2.5 py-1 text-xs font-semibold text-[#ea580c] hover:bg-[#ea580c] hover:text-white"
            >
              + Thêm đơn Zalo
            </button>
            <button
              type="button"
              onClick={() => {
                refreshCounts();
                refreshTags();
                void load();
              }}
              className="text-sm font-medium text-[#ea580c] hover:underline"
            >
              Làm mới
            </button>
          </div>
        </div>

        {scanOpen ? (
          <div className="mb-2">
            <PurchaseScanBar
              onChanged={() => {
                void load();
                refreshCounts();
              }}
              onOpenOrder={(code) => void openOrderByCode(code)}
            />
          </div>
        ) : null}

        {lastDispatch ? (
          <div className="mb-2 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-emerald-200 bg-emerald-50 px-3 py-2 text-xs text-emerald-900">
            <div>
              <strong>Đã đồng bộ {lastDispatch.parcel_count} gói sang Vận chuyển EMS</strong>{' '}
              (Đợt {lastDispatch.dispatch_seq} ngày {lastDispatch.dispatch_date.split('-').reverse().join('/')} · mã{' '}
              <span className="font-mono font-semibold">{lastDispatch.reference_codes[0]}</span>
              {lastDispatch.reference_codes.length > 1
                ? ` – ${lastDispatch.reference_codes[lastDispatch.reference_codes.length - 1]}`
                : ''}
              {' · '}Tổng COD {formatVnd(lastDispatch.total_cod_amount)}).
            </div>
            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={() => void handleExportEmsExcel({ batch_id: lastDispatch.batch_id, format: 'ems_16' })}
                disabled={exportingEms}
                className="rounded-md bg-emerald-600 px-2.5 py-1 font-semibold text-white hover:bg-emerald-700 disabled:opacity-50"
              >
                Tải file Excel gửi EMS
              </button>
              <button
                type="button"
                onClick={() => void handleExportEmsExcel({ batch_id: lastDispatch.batch_id, format: 'shipping_import' })}
                disabled={exportingEms}
                className="rounded-md bg-teal-600 px-2.5 py-1 font-semibold text-white hover:bg-teal-700 disabled:opacity-50"
              >
                Tải file import vận chuyển
              </button>
              <Link
                href="/admin/orders/shipping"
                className="rounded-md border border-emerald-300 bg-white px-2.5 py-1 font-medium text-emerald-800 hover:bg-emerald-100"
              >
                Mở Vận chuyển EMS ↗
              </Link>
              <button
                type="button"
                onClick={() => setLastDispatch(null)}
                className="px-1 text-emerald-700/70 hover:text-emerald-950"
                aria-label="Đóng thông báo"
              >
                ×
              </button>
            </div>
          </div>
        ) : null}

        {error ? (
          <div className="mb-2 rounded-lg border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700">
            {error}{' '}
            <button type="button" onClick={() => void load()} className="font-medium underline">
              Thử lại
            </button>
          </div>
        ) : null}

        {initialLoading ? (
          <p className="rounded-lg border border-gray-200 bg-white px-4 py-8 text-center text-sm text-gray-500">
            Đang tải danh sách…
          </p>
        ) : displayedOrders.length === 0 ? (
          <div className="rounded-lg border border-dashed border-gray-300 bg-white px-4 py-8 text-center text-sm text-gray-500">
            <p>
              {trimmedSearch || appliedSearch
                ? `Không có đơn khớp «${trimmedSearch || appliedSearch}» trong mục đang xem${
                    dateBounds ? ` (${dateBounds.label})` : ''
                  }.`
                : hasAnyFilter
                  ? `Không có đơn nào khớp bộ lọc: ${activeFilterLabels.join(' + ')}${
                      dateBounds ? ` (${dateBounds.label})` : ''
                    }.`
                  : dateBounds
                    ? `Không có đơn nào trong khoảng thời gian ${dateBounds.label}.`
                    : 'Không có đơn nào đang chờ gửi.'}
            </p>
            {((trimmedSearch || appliedSearch) && !selectedStages.includes('all_orders')) ||
            dateFilterMode !== 'all' ? (
              <div className="mt-2.5 flex flex-wrap items-center justify-center gap-2">
                {(trimmedSearch || appliedSearch) && !selectedStages.includes('all_orders') ? (
                  <button
                    type="button"
                    onClick={() => {
                      setSelectedStages(['all_orders']);
                      setSelectedTags([]);
                      setShopFilter(null);
                      setPage(1);
                    }}
                    className="inline-flex items-center rounded-lg border border-[#ea580c] bg-orange-50 px-3 py-1.5 text-xs font-semibold text-[#ea580c] hover:bg-orange-100"
                  >
                    Tìm trong «Tất cả đơn» (gồm cả đơn đã gửi)
                  </button>
                ) : null}
                {dateFilterMode !== 'all' ? (
                  <button
                    type="button"
                    onClick={() => {
                      setDateFilterMode('all');
                      setPage(1);
                    }}
                    className="inline-flex items-center rounded-lg border border-gray-300 bg-white px-3 py-1.5 text-xs font-semibold text-gray-700 hover:bg-gray-50"
                  >
                    Xem tất cả thời gian
                  </button>
                ) : null}
              </div>
            ) : null}
          </div>
        ) : (
          <div>
            <PurchaseSheetTable
              orders={displayedOrders}
              startIndex={displayFrom}
              channelLabel={CHANNEL_LABEL}
              quickCodes={quickCodes}
              activeStages={selectedStages}
              activeTags={selectedTags}
              activeShopFilter={shopFilter}
              activeDateFilter={activeDateFilter}
              searchQuery={trimmedSearch || appliedSearch}
              matchedItemIds={matchedItemIds}
              onFilterShop={(shopName) => {
                setShopFilter((cur) => (cur?.toLowerCase() === shopName.toLowerCase() ? null : shopName));
                setPage(1);
              }}
              onSearchCode={(code) => {
                setSearch((cur) => (cur.trim().toLowerCase() === code.toLowerCase() ? '' : code));
                setPage(1);
              }}
              selectedOrderIds={selectedOrderIds}
              onToggleOrderSelect={handleToggleOrderSelect}
              onToggleSelectAll={handleToggleSelectAll}
              onTagsChanged={refreshTags}
              onOpenOrder={(order) => {
                setDetailInitialEdit(false);
                setDetailOrder(order);
              }}
              onOpenOrderEdit={(order) => {
                setDetailInitialEdit(true);
                setDetailOrder(order);
              }}
              onChanged={(next) => {
                setOrders((prev) =>
                  prev.map((row) =>
                    row.id === next.id
                      ? {
                          ...row,
                          ...next,
                          external_source_name: next.external_source_name ?? row.external_source_name,
                        }
                      : row
                  )
                );
                refreshCounts();
              }}
              onCopied={(msg) => notify('ok', msg)}
              onError={(msg) => notify('err', msg)}
            />
          </div>
        )}

        {!initialLoading && filteredTotal > 0 ? (
          <div className="mt-3 flex flex-wrap items-center justify-between gap-2 text-sm text-gray-600">
            <span>
              {displayFrom}–{displayTo} / {filteredTotal}
              {appliedSearch ? ` · «${appliedSearch}»` : ''}
            </span>
            <div className="flex gap-2">
              <button
                type="button"
                onClick={() => setPage((p) => Math.max(1, p - 1))}
                disabled={page <= 1 || refreshing}
                className="rounded-lg border border-gray-300 bg-white px-3 py-1.5 hover:bg-gray-50 disabled:opacity-40"
              >
                Trước
              </button>
              <span className="self-center tabular-nums">
                {page}/{totalPages}
              </span>
              <button
                type="button"
                onClick={() => setPage((p) => Math.min(totalPages, p + 1))}
                disabled={page >= totalPages || refreshing}
                className="rounded-lg border border-gray-300 bg-white px-3 py-1.5 hover:bg-gray-50 disabled:opacity-40"
              >
                Sau
              </button>
            </div>
          </div>
        ) : null}
      </section>

      {detailOrder ? (
        <AdminOrderDetailModal
          order={detailOrder}
          initialEdit={detailInitialEdit}
          onClose={() => {
            setDetailOrder(null);
            setDetailInitialEdit(false);
          }}
          onOrderChange={(next) => {
            setDetailOrder(next);
            setOrders((prev) => prev.map((row) => (row.id === next.id ? { ...row, ...next } : row)));
          }}
          onRefresh={() => {
            void load();
            refreshCounts();
            refreshTags();
          }}
          notify={notify}
        />
      ) : null}
    </div>
  );
}
