'use client';

import { Fragment, useEffect, useRef, useState, type KeyboardEvent } from 'react';
import { adminOrderAPI, type AdminOrder, type AdminOrderItem, type PurchaseStage } from '@/lib/admin-api';
import { resolveDisplayImageUrl } from '@/lib/cdn-url';
import { isItemLevelDateBasis, itemMatchesDateBasis, type DateBasisFilter } from '@/lib/purchase-date-basis';
import {
  getCodeFieldConfirmPrompt,
  getQuickCodeConfirmPrompt,
  getQuickCodeConflict,
  getVietnamChinaFlowStageLabel,
  isOrderShipped,
  isVietnamOrder,
  orderHasChinaSignals,
  PACKING_TAG_KEY,
  PACKING_TAG_NAME,
  type StatusConfirmPrompt,
} from '@/lib/purchase-quick-codes';
import TypedConfirmModal from '@/components/admin/TypedConfirmModal';
import { truncateWords } from '@/lib/purchase-text-utils';

export type QuickStatusCode =
  | { code: number; kind: 'stage'; stage: PurchaseStage; label: string }
  | { code: number; kind: 'tag'; tag: string; label: string };

type Props = {
  orders: AdminOrder[];
  /** Số thứ tự dòng đầu (theo trang). */
  startIndex: number;
  onOpenOrder: (order: AdminOrder) => void;
  /** Mở thẳng hộp thoại Sửa đơn (vd khi cần đổi nguồn Kho VN → Đặt TQ). */
  onOpenOrderEdit?: (order: AdminOrder) => void;
  onChanged: (order: AdminOrder) => void;
  onError: (msg: string) => void;
  onCopied?: (msg: string) => void;
  channelLabel: Record<string, string>;
  /** Danh sách mã số tương ứng với các mục giai đoạn & tag phía trên. */
  quickCodes: QuickStatusCode[];
  /** Các bộ lọc giai đoạn đang bật (dùng ẩn bớt dòng SP không khớp trong đơn ghép). */
  activeStages?: PurchaseStage[];
  /** Các bộ lọc tag đang bật (vd «Đang đóng hàng» chỉ hiện đúng SP đang đóng). */
  activeTags?: string[];
  /** Tên shop TQ đang lọc (nếu có). */
  activeShopFilter?: string | null;
  /** Lọc ngày theo dữ liệu admin nhập: mốc theo từng SP (đã đặt, mã đơn TQ, mã VC, hết hàng) thì ẩn SP ngoài khoảng ngày. */
  activeDateFilter?: DateBasisFilter | null;
  /** Từ khóa đang tìm (dùng highlight ô Mã VC TQ / Mã đơn TQ khớp). */
  searchQuery?: string;
  /** Dòng hàng khớp mô tả / ảnh đang tìm — tô nổi để nhận ra ngay trong đơn nhiều SP. */
  matchedItemIds?: ReadonlySet<number>;
  /** Bấm kính lúp cạnh tên shop TQ để lọc toàn bộ đơn của shop đó. */
  onFilterShop?: (shopName: string) => void;
  /** Bấm kính lúp ở ô Mã đơn TQ / Mã VC TQ để tìm các đơn có cùng mã. */
  onSearchCode?: (code: string) => void;
  /** Các đơn đang được tích chọn để gửi hàng EMS. */
  selectedOrderIds?: Set<number>;
  /** Bật/tắt tích chọn 1 đơn. */
  onToggleOrderSelect?: (orderId: number) => void;
  /** Bật/tắt chọn tất cả các đơn đang hiển thị trên trang. */
  onToggleSelectAll?: (orderIds: number[]) => void;
  /** Gọi sau khi đổi tag của một đơn (để trang cập nhật danh sách tag). */
  onTagsChanged: () => void;
};

type Field = 'product_sku' | 'tq_order_no' | 'tq_tracking_no';
type SheetCol = Field | 'status_code' | 'weight_grams' | 'cod_amount';

const LATE_DAYS = 10;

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

function matchesSearchCell(value: string | null | undefined, query?: string): boolean {
  const q = (query || '').trim().toLowerCase();
  if (!q) return false;
  const hay = (value || '').toLowerCase();
  if (!hay) return false;
  const hayCompact = hay.replace(/\s+/g, '');
  return q
    .split(/\s+/)
    .filter(Boolean)
    .every((tok) =>
      searchNeedles(tok).some(
        (needle) => hay.includes(needle) || hayCompact.includes(needle.replace(/-/g, '')),
      ),
    );
}

function itemMatchesSearchHighlight(it: AdminOrderItem, skuDraft: string | undefined, query?: string): boolean {
  return (
    matchesSearchCell(skuDraft, query) ||
    matchesSearchCell(it.product_sku, query) ||
    matchesSearchCell(it.product_code, query) ||
    matchesSearchCell(it.product_id != null ? String(it.product_id) : '', query) ||
    matchesSearchCell(it.product_url, query)
  );
}

function getStatusBadge(
  order: AdminOrder,
  it: AdminOrderItem | null,
  stageCodeMap: Map<PurchaseStage, number>,
): { code: number | null; label: string; cls: string; numCls: string } {
  // Dòng đã đánh dấu Hết hàng / Hàng lỗi / Khách huỷ không gửi theo đơn → luôn giữ đúng nhãn dòng đó kể cả khi đơn đã gửi các SP còn lại.
  if (it?.purchase_status === 'out_of_stock') {
    return {
      code: stageCodeMap.get('out_of_stock') ?? null,
      label: 'Hết hàng',
      cls: 'border-red-200 bg-red-50 font-medium text-red-700',
      numCls: 'bg-red-600 text-white',
    };
  }
  if (it?.purchase_status === 'defect') {
    return {
      code: null,
      label: 'Hàng lỗi',
      cls: 'border-amber-200 bg-amber-50 font-medium text-amber-800',
      numCls: 'bg-amber-600 text-white',
    };
  }
  if (it?.purchase_status === 'cancelled') {
    return {
      code: null,
      label: 'Khách huỷ',
      cls: 'border-slate-200 bg-slate-100 text-slate-500',
      numCls: 'bg-slate-500 text-white',
    };
  }
  if (order.status === 'returned') {
    return {
      code: stageCodeMap.get('returned') ?? null,
      label: 'Đơn hoàn',
      cls: 'border-rose-200 bg-rose-50 font-medium text-rose-700',
      numCls: 'bg-rose-600 text-white',
    };
  }
  if (isOrderShipped(order)) {
    return {
      code: stageCodeMap.get('shipped') ?? null,
      label: 'Đã gửi',
      cls: 'border-green-200 bg-green-50 font-medium text-green-800',
      numCls: 'bg-green-600 text-white',
    };
  }
  if (!it) {
    return {
      code: null,
      label: 'Chưa gửi',
      cls: 'border-amber-200 bg-amber-50 text-amber-800',
      numCls: 'bg-amber-600 text-white',
    };
  }
  if (it.received_at) {
    return {
      code: stageCodeMap.get('ready_to_ship') ?? null,
      label: 'Về kho',
      cls: 'border-emerald-200 bg-emerald-50 font-medium text-emerald-800',
      numCls: 'bg-emerald-600 text-white',
    };
  }
  if (it.purchased_at || it.tq_order_no) {
    return {
      code: stageCodeMap.get('purchased') ?? null,
      label: 'Đã đặt',
      cls: 'border-blue-200 bg-blue-50 font-medium text-blue-800',
      numCls: 'bg-blue-600 text-white',
    };
  }
  if (isVietnamOrder(order)) {
    return {
      code: null,
      label: 'Kho VN',
      cls: 'border-emerald-200 bg-emerald-50 font-medium text-emerald-800',
      numCls: 'bg-emerald-600 text-white',
    };
  }
  return {
    code: null,
    label: 'Chưa đặt',
    cls: 'border-amber-200 bg-amber-50 text-amber-800',
    numCls: 'bg-amber-600 text-white',
  };
}

async function copyText(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // Fallback cho ngữ cảnh không phải HTTPS
  }
  try {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', '');
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand('copy');
    document.body.removeChild(ta);
    return ok;
  } catch {
    return false;
  }
}

function daysSince(iso?: string | null): number | null {
  if (!iso) return null;
  const t = Date.parse(iso);
  if (!Number.isFinite(t)) return null;
  return Math.max(0, Math.floor((Date.now() - t) / 86_400_000));
}

function formatVnd(n: number | string) {
  const x = typeof n === 'string' ? parseFloat(n) : n;
  return new Intl.NumberFormat('vi-VN').format(Number.isFinite(x) ? Math.round(x) : 0);
}

/** «450k» → 450000 ; «1.250.000» → 1250000 */
function parseMoneyInput(raw: string): number | null {
  const s = (raw || '').trim().toLowerCase().replace(/\s/g, '');
  if (!s) return null;
  const k = s.endsWith('k');
  const digits = s.replace(/[^0-9]/g, '');
  if (!digits) return null;
  const n = parseInt(digits, 10);
  if (!Number.isFinite(n)) return null;
  return k ? n * 1000 : n;
}

function isInactive(it: AdminOrderItem) {
  return ['out_of_stock', 'cancelled'].includes(it.purchase_status || '');
}

const PACKED_BADGE_CLS = 'border-violet-700 bg-violet-700 font-semibold text-white';
const PACKED_BADGE_NUM_CLS = 'bg-white text-violet-800';

/** Màu nhóm cho đơn nhiều sản phẩm đang đóng hàng: mọi dòng của một đơn dùng chung một màu. */
const PACKING_GROUP_COLORS = [
  { row: 'bg-sky-50', bar: 'border-l-4 border-l-sky-500', chip: 'bg-sky-100 text-sky-900', num: 'bg-sky-600 text-white', todo: 'border-sky-400 text-sky-800' },
  { row: 'bg-lime-50', bar: 'border-l-4 border-l-lime-600', chip: 'bg-lime-100 text-lime-900', num: 'bg-lime-700 text-white', todo: 'border-lime-500 text-lime-800' },
  { row: 'bg-pink-50', bar: 'border-l-4 border-l-pink-500', chip: 'bg-pink-100 text-pink-900', num: 'bg-pink-600 text-white', todo: 'border-pink-400 text-pink-800' },
  { row: 'bg-yellow-50', bar: 'border-l-4 border-l-yellow-500', chip: 'bg-yellow-100 text-yellow-900', num: 'bg-yellow-700 text-white', todo: 'border-yellow-500 text-yellow-800' },
  { row: 'bg-indigo-50', bar: 'border-l-4 border-l-indigo-500', chip: 'bg-indigo-100 text-indigo-900', num: 'bg-indigo-600 text-white', todo: 'border-indigo-400 text-indigo-800' },
  { row: 'bg-teal-50', bar: 'border-l-4 border-l-teal-500', chip: 'bg-teal-100 text-teal-900', num: 'bg-teal-600 text-white', todo: 'border-teal-400 text-teal-800' },
] as const;

/** Nhóm đóng hàng của đơn nhiều sản phẩm; null nếu đơn 1 sản phẩm hoặc không «Đang đóng hàng». */
function getPackingGroup(order: AdminOrder) {
  if (order.items.length < 2) return null;
  if (!(order.admin_tags ?? []).some((t) => t.trim().toLowerCase() === PACKING_TAG_KEY)) return null;
  // Các dòng hết hàng / lỗi / huỷ không phải đóng (cùng luật với lúc gửi EMS)
  const toPack = order.items.filter((x) => !['out_of_stock', 'defect', 'cancelled'].includes(x.purchase_status || ''));
  return {
    // Theo số gói → hai gói liền nhau luôn khác màu
    color: PACKING_GROUP_COLORS[(order.packing_seq ?? order.id) % PACKING_GROUP_COLORS.length],
    packed: toPack.filter((x) => Boolean(x.packing_at)).length,
    total: toPack.length,
  };
}

function orderCodDue(order: AdminOrder): number {
  return Math.max(0, Math.round(Number(order.total_amount || 0) - Number(order.deposit_paid || 0)));
}

const ITEM_LEVEL_STAGES: ReadonlySet<PurchaseStage> = new Set<PurchaseStage>([
  'need_purchase',
  'purchased',
  'has_tq_order',
  'no_tq_order',
  'no_tracking',
  'has_tracking',
  'waiting_arrival',
  'out_of_stock',
]);

function itemMatchesStage(it: AdminOrderItem, stage: PurchaseStage): boolean {
  const inactive = isInactive(it);
  const hasTqOrder = Boolean((it.tq_order_no || '').trim());
  const isPurchased = Boolean(it.purchased_at) || hasTqOrder;
  const hasTracking = Boolean((it.tq_tracking_no || '').trim());
  switch (stage) {
    case 'need_purchase':
      return !inactive && !isPurchased;
    case 'purchased':
      return !inactive && isPurchased;
    case 'has_tq_order':
      return !inactive && hasTqOrder;
    case 'no_tq_order':
      return !inactive && !hasTqOrder;
    case 'no_tracking':
      return !inactive && isPurchased && !it.received_at && !hasTracking;
    case 'has_tracking':
      return !inactive && hasTracking;
    case 'waiting_arrival':
      return !inactive && isPurchased && !it.received_at;
    case 'out_of_stock':
      return it.purchase_status === 'out_of_stock';
    default:
      return true;
  }
}

/**
 * Khi đang bật bộ lọc theo từng sản phẩm (Đã đặt, Chưa đặt hàng, Có/Chưa mã đơn TQ,
 * Có/Chưa mã VC, Chờ hàng về, Hết hàng, Đang đóng hàng, Shop TQ), chỉ hiện đúng
 * các dòng sản phẩm khớp bộ lọc — ẩn các dòng không liên quan trong cùng đơn ghép.
 */
function selectVisibleOrderItems(
  order: AdminOrder,
  activeStages?: PurchaseStage[],
  activeTags?: string[],
  activeShopFilter?: string | null,
  activeDateFilter?: DateBasisFilter | null,
): { items: AdminOrderItem[]; filtered: boolean } {
  const allItems = order.items || [];
  if (allItems.length === 0) return { items: [], filtered: false };

  const itemStages = (activeStages || []).filter((s) => ITEM_LEVEL_STAGES.has(s));
  const filterPacking =
    (activeTags || []).some((t) => t.trim().toLowerCase() === PACKING_TAG_KEY) &&
    allItems.some((x) => Boolean(x.packing_at));
  const shopKey = (activeShopFilter || '').trim().toLowerCase();
  const filterDate = !!activeDateFilter && isItemLevelDateBasis(activeDateFilter.basis);
  const hasItemFilter = itemStages.length > 0 || filterPacking || Boolean(shopKey) || filterDate;
  if (!hasItemFilter) {
    return { items: allItems, filtered: false };
  }

  let matched = allItems;
  if (filterDate && activeDateFilter) {
    matched = matched.filter((it) => itemMatchesDateBasis(it, activeDateFilter));
  }
  if (itemStages.length > 0) {
    const strict = matched.filter((it) => itemStages.every((st) => itemMatchesStage(it, st)));
    matched =
      strict.length > 0 || itemStages.length === 1
        ? strict
        : matched.filter((it) => itemStages.some((st) => itemMatchesStage(it, st)));
  }
  if (filterPacking) {
    matched = matched.filter((it) => Boolean(it.packing_at));
  }
  if (shopKey) {
    const shopMatched = matched.filter(
      (it) => (it.shop_name_chinese || '').trim().toLowerCase() === shopKey,
    );
    if (shopMatched.length > 0) {
      matched = shopMatched;
    }
  }
  return { items: matched, filtered: true };
}

const th = 'sticky top-0 z-10 border border-gray-300 bg-gray-100 px-1.5 py-1.5 text-left font-semibold text-gray-700';
const td = 'border border-gray-200 px-1.5 py-1 align-top';
const cellInput =
  'w-full min-w-[6rem] border-0 bg-transparent px-1 py-0.5 font-mono text-[11px] focus:bg-white focus:outline-none focus:ring-2 focus:ring-[#ea580c] disabled:opacity-60';

/** Kính lúp trong ô: lọc các đơn cùng shop / mã đơn TQ / mã VC, bấm lần nữa để bỏ lọc. Mờ khi ô chưa có mã. */
function FilterIconButton({
  active = false,
  disabled = false,
  what,
  onClick,
}: {
  active?: boolean;
  disabled?: boolean;
  what: string;
  onClick: () => void;
}) {
  const label = disabled ? `Chưa có ${what} để lọc` : active ? `Đang lọc ${what} — bấm để bỏ lọc` : `Xem các đơn của ${what}`;
  return (
    <button
      type="button"
      onClick={onClick}
      disabled={disabled}
      className={`inline-flex h-5 w-5 shrink-0 items-center justify-center rounded transition-colors ${
        active ? 'bg-[#ea580c] text-white' : disabled ? 'text-gray-300' : 'text-gray-400 hover:bg-orange-50 hover:text-[#ea580c]'
      }`}
      title={label}
      aria-label={label}
    >
      <svg viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeWidth="2" className="h-3.5 w-3.5" aria-hidden="true">
        <circle cx="9" cy="9" r="5.5" />
        <path d="M13.5 13.5L17 17" strokeLinecap="round" />
      </svg>
    </button>
  );
}

/**
 * Bảng dạng Google Sheet: mỗi dòng một sản phẩm; ô mã SP / mã đơn TQ / mã vận chuyển / số trạng thái gõ là lưu
 * (rời ô hoặc Enter — Enter nhảy xuống dòng dưới cùng cột, như sheet).
 */
export default function PurchaseSheetTable({
  orders,
  startIndex,
  onOpenOrder,
  onOpenOrderEdit,
  onChanged,
  onError,
  onCopied,
  channelLabel,
  quickCodes,
  activeStages,
  activeTags,
  activeShopFilter,
  activeDateFilter,
  searchQuery,
  matchedItemIds,
  onFilterShop,
  onSearchCode,
  selectedOrderIds,
  onToggleOrderSelect,
  onToggleSelectAll,
  onTagsChanged,
}: Props) {
  const [draft, setDraft] = useState<Record<number, Record<Field, string>>>({});
  const isSearchingCode = (code?: string | null) =>
    Boolean(code?.trim()) && code?.trim().toLowerCase() === searchQuery?.trim().toLowerCase();
  const [codeDraft, setCodeDraft] = useState<Record<number, string>>({});
  const [weightDraft, setWeightDraft] = useState<Record<number, string>>({});
  const [codDraft, setCodDraft] = useState<Record<number, string>>({});
  const [busyIds, setBusyIds] = useState<Set<number>>(new Set());
  const [busyOrderIds, setBusyOrderIds] = useState<Set<number>>(new Set());
  const [copiedShopItemId, setCopiedShopItemId] = useState<number | null>(null);
  const [copiedCodeKey, setCopiedCodeKey] = useState<string | null>(null);
  const [copiedCustomerField, setCopiedCustomerField] = useState<string | null>(null);
  const [hoveredCustomer, setHoveredCustomer] = useState<{
    order: AdminOrder;
    top: number;
    left: number;
  } | null>(null);
  const [hoveredDetail, setHoveredDetail] = useState<{
    kind: 'product' | 'note';
    title: string;
    subtitle?: string;
    text: string;
    copyKey: string;
    copyLabel: string;
    top: number;
    left: number;
  } | null>(null);
  const [editingNote, setEditingNote] = useState<{
    order: AdminOrder;
    value: string;
    top: number;
    left: number;
  } | null>(null);
  const [hoveredSize, setHoveredSize] = useState<{
    text: string;
    top: number;
    left: number;
    above: boolean;
  } | null>(null);
  const [sourceSwitchPrompt, setSourceSwitchPrompt] = useState<{
    order: AdminOrder;
    action:
      | {
          kind: 'quick_code';
          label: string;
          item: AdminOrderItem | null;
          itemPatch: {
            purchase_status?: string;
            purchased?: boolean;
            received?: boolean;
            packing?: boolean;
            tq_tracking_no?: string;
          } | null;
          orderStatusTarget: string | null;
          nextTags: string[];
          tagsChanged: boolean;
          packingTouched: boolean;
          appliedLabels: string[];
        }
      | {
          kind: 'field';
          label: string;
          item: AdminOrderItem;
          field: 'tq_order_no' | 'tq_tracking_no';
          value: string;
        }
      | {
          kind: 'manual_switch';
          targetSource: 'china' | 'vietnam';
        };
  } | null>(null);
  const [sourceSwitchBusy, setSourceSwitchBusy] = useState(false);
  const [typedConfirm, setTypedConfirm] = useState<{
    prompt: StatusConfirmPrompt;
    orderCode: string;
    itemLabel?: string;
    confirmButtonLabel?: string;
    onConfirm: () => Promise<void>;
    onCancel?: () => void;
  } | null>(null);
  const [typedConfirmBusy, setTypedConfirmBusy] = useState(false);
  const hideCustomerTimerRef = useRef<number | null>(null);
  const hideDetailTimerRef = useRef<number | null>(null);
  const inFlightCodeKeysRef = useRef<Set<number>>(new Set());
  const inFlightNoteOrderIdsRef = useRef<Set<number>>(new Set());
  const noteEditorRef = useRef<HTMLDivElement | null>(null);
  const noteTextareaRef = useRef<HTMLTextAreaElement | null>(null);
  const editingNoteRef = useRef<{
    order: AdminOrder;
    value: string;
    top: number;
    left: number;
  } | null>(null);
  editingNoteRef.current = editingNote;

  const codeMap = new Map<number, QuickStatusCode>();
  const stageCodeMap = new Map<PurchaseStage, number>();
  const tagCodeMap = new Map<string, number>();
  for (const qc of quickCodes) {
    codeMap.set(qc.code, qc);
    if (qc.kind === 'stage') stageCodeMap.set(qc.stage, qc.code);
    else tagCodeMap.set(qc.tag.trim().toLowerCase(), qc.code);
  }
  const maxCode = quickCodes.length;
  const codeLegend =
    quickCodes.length > 0
      ? `Nhập số rồi Enter (gõ 0 để về Chưa đặt; nhiều số cách nhau dấu cách, VD: 1 6):\n${quickCodes.map((c) => `${c.code} = ${c.label}`).join(' · ')}`
      : 'Nhập mã trạng thái / tag';

  useEffect(() => {
    return () => {
      if (hideCustomerTimerRef.current !== null) {
        window.clearTimeout(hideCustomerTimerRef.current);
      }
      if (hideDetailTimerRef.current !== null) {
        window.clearTimeout(hideDetailTimerRef.current);
      }
    };
  }, []);

  const cancelHideCustomer = () => {
    if (hideCustomerTimerRef.current !== null) {
      window.clearTimeout(hideCustomerTimerRef.current);
      hideCustomerTimerRef.current = null;
    }
  };

  const scheduleHideCustomer = () => {
    cancelHideCustomer();
    hideCustomerTimerRef.current = window.setTimeout(() => {
      setHoveredCustomer(null);
      hideCustomerTimerRef.current = null;
    }, 300);
  };

  const cancelHideDetail = () => {
    if (hideDetailTimerRef.current !== null) {
      window.clearTimeout(hideDetailTimerRef.current);
      hideDetailTimerRef.current = null;
    }
  };

  const scheduleHideDetail = () => {
    cancelHideDetail();
    hideDetailTimerRef.current = window.setTimeout(() => {
      setHoveredDetail(null);
      hideDetailTimerRef.current = null;
    }, 300);
  };

  useEffect(() => {
    const next: Record<number, Record<Field, string>> = {};
    const nextWeight: Record<number, string> = {};
    const nextCod: Record<number, string> = {};
    for (const o of orders) {
      nextWeight[o.id] = o.shipping_weight_grams ? String(o.shipping_weight_grams) : '';
      const due = orderCodDue(o);
      nextCod[o.id] = formatVnd(due);
      for (const it of o.items) {
        next[it.id] = {
          product_sku: it.product_sku || '',
          tq_order_no: it.tq_order_no || '',
          tq_tracking_no: it.tq_tracking_no || '',
        };
      }
    }
    setDraft(next);
    setWeightDraft(nextWeight);
    setCodDraft(nextCod);
    setHoveredSize(null);
    cancelHideDetail();
    setHoveredDetail(null);
  }, [orders]);

  useEffect(() => {
    if (!hoveredSize && !hoveredDetail && !sourceSwitchPrompt) return;
    const onKeyDown = (e: globalThis.KeyboardEvent) => {
      if (e.key === 'Escape') {
        setHoveredSize(null);
        cancelHideDetail();
        setHoveredDetail(null);
        if (!sourceSwitchBusy) setSourceSwitchPrompt(null);
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [hoveredSize, hoveredDetail, sourceSwitchPrompt, sourceSwitchBusy]);

  const editingNoteOrderId = editingNote?.order.id ?? null;
  useEffect(() => {
    if (editingNoteOrderId === null) return;
    const ta = noteTextareaRef.current;
    if (ta) {
      ta.focus();
      const len = ta.value.length;
      ta.setSelectionRange(len, len);
    }
  }, [editingNoteOrderId]);

  const closeNoteEditor = () => {
    editingNoteRef.current = null;
    setEditingNote(null);
  };

  const saveEditingNote = async (overrideValue?: string) => {
    const current = editingNoteRef.current;
    if (!current) return;
    const targetOrder = current.order;
    const nextVal = (overrideValue !== undefined ? overrideValue : current.value).trim();
    const prevVal = (targetOrder.purchase_note || '').trim();
    closeNoteEditor();
    if (nextVal === prevVal) return;
    if (inFlightNoteOrderIdsRef.current.has(targetOrder.id)) return;
    inFlightNoteOrderIdsRef.current.add(targetOrder.id);
    setOrderBusy(targetOrder.id, true);
    try {
      const updated = await adminOrderAPI.updateOrderPacking(targetOrder.id, {
        purchase_note: nextVal,
      });
      onChanged(updated);
      onCopied?.(
        nextVal
          ? `Đã lưu ghi chú đơn ${targetOrder.order_code}`
          : `Đã xoá ghi chú đơn ${targetOrder.order_code}`,
      );
    } catch (err) {
      onError(err instanceof Error ? err.message : 'Không lưu được ghi chú');
    } finally {
      inFlightNoteOrderIdsRef.current.delete(targetOrder.id);
      setOrderBusy(targetOrder.id, false);
    }
  };

  useEffect(() => {
    if (editingNoteOrderId === null) return;
    const onDocMouseDown = (e: MouseEvent) => {
      if (noteEditorRef.current && !noteEditorRef.current.contains(e.target as Node)) {
        void saveEditingNote();
      }
    };
    document.addEventListener('mousedown', onDocMouseDown);
    return () => document.removeEventListener('mousedown', onDocMouseDown);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [editingNoteOrderId]);

  const openNoteEditor = (order: AdminOrder, el: HTMLElement) => {
    cancelHideDetail();
    setHoveredDetail(null);
    cancelHideCustomer();
    setHoveredCustomer(null);
    const rect = el.getBoundingClientRect();
    const editorWidth = 288;
    const editorHeight = 168;
    const left = Math.max(8, Math.min(rect.left, window.innerWidth - editorWidth - 8));
    const top = Math.max(8, Math.min(rect.top - 4, window.innerHeight - editorHeight - 8));
    setEditingNote({
      order,
      value: order.purchase_note || '',
      top,
      left,
    });
  };

  const setOrderBusy = (orderId: number, on: boolean) => {
    setBusyOrderIds((s) => {
      const n = new Set(s);
      if (on) n.add(orderId);
      else n.delete(orderId);
      return n;
    });
  };

  const saveWeight = async (order: AdminOrder) => {
    const raw = (weightDraft[order.id] ?? '').trim();
    const current = order.shipping_weight_grams ? String(order.shipping_weight_grams) : '';
    if (raw === current) return;
    if (!raw) {
      setOrderBusy(order.id, true);
      try {
        onChanged(await adminOrderAPI.updateOrderPacking(order.id, { clear_weight: true }));
      } catch (err) {
        onError(err instanceof Error ? err.message : 'Không lưu được trọng lượng');
      } finally {
        setOrderBusy(order.id, false);
      }
      return;
    }
    const digits = raw.replace(/[^0-9]/g, '');
    const grams = digits ? parseInt(digits, 10) : NaN;
    if (!Number.isFinite(grams) || grams <= 0 || grams > 100_000) {
      onError('Trọng lượng phải là số gram từ 1 đến 100.000');
      setWeightDraft((d) => ({ ...d, [order.id]: current }));
      return;
    }
    setOrderBusy(order.id, true);
    try {
      onChanged(await adminOrderAPI.updateOrderPacking(order.id, { shipping_weight_grams: grams }));
    } catch (err) {
      onError(err instanceof Error ? err.message : 'Không lưu được trọng lượng');
      setWeightDraft((d) => ({ ...d, [order.id]: current }));
    } finally {
      setOrderBusy(order.id, false);
    }
  };

  const saveCod = async (order: AdminOrder) => {
    const due = orderCodDue(order);
    const raw = (codDraft[order.id] ?? '').trim();
    const parsed = parseMoneyInput(raw);
    if (parsed === null || parsed === due) {
      setCodDraft((d) => ({ ...d, [order.id]: formatVnd(due) }));
      return;
    }
    setOrderBusy(order.id, true);
    try {
      const updated = await adminOrderAPI.updateOrderPacking(order.id, { cod_amount: parsed });
      onChanged(updated);
      onCopied?.(`Đã cập nhật COD đơn ${order.order_code}: ${formatVnd(parsed)} đ`);
    } catch (err) {
      onError(err instanceof Error ? err.message : 'Không lưu được số tiền COD');
      setCodDraft((d) => ({ ...d, [order.id]: formatVnd(due) }));
    } finally {
      setOrderBusy(order.id, false);
    }
  };

  const setBusy = (ids: number[], on: boolean) => {
    setBusyIds((s) => {
      const n = new Set(s);
      ids.forEach((id) => (on ? n.add(id) : n.delete(id)));
      return n;
    });
  };

  const save = async (
    order: AdminOrder,
    itemIds: number[],
    patch: {
      product_sku?: string;
      tq_order_no?: string;
      tq_tracking_no?: string;
      purchase_status?: string;
      received?: boolean;
      purchased?: boolean;
    },
  ) => {
    setBusy(itemIds, true);
    try {
      const updated = await adminOrderAPI.updateItemsPurchase({ item_ids: itemIds, ...patch });
      const mine = updated.find((o) => o.id === order.id);
      if (mine) onChanged(mine);
    } catch (err) {
      onError(err instanceof Error ? err.message : 'Không lưu được');
    } finally {
      setBusy(itemIds, false);
    }
  };

  const formatItemLabel = (it: AdminOrderItem | null) => {
    if (!it) return undefined;
    const variant = [it.selected_color_name || it.selected_color, it.selected_size]
      .filter(Boolean)
      .join(' · ');
    const name = truncateWords(it.product_name, 8).display;
    return [name, variant].filter(Boolean).join(' — ') || undefined;
  };

  const handleRunTypedConfirm = async () => {
    if (!typedConfirm || typedConfirmBusy) return;
    setTypedConfirmBusy(true);
    try {
      await typedConfirm.onConfirm();
      setTypedConfirm(null);
    } finally {
      setTypedConfirmBusy(false);
    }
  };

  const handleCancelTypedConfirm = () => {
    if (typedConfirmBusy) return;
    const cb = typedConfirm?.onCancel;
    setTypedConfirm(null);
    cb?.();
  };

  const saveField = (order: AdminOrder, it: AdminOrderItem, field: Field) => {
    const val = (draft[it.id]?.[field] || '').trim();
    const prev = (it[field] || '').trim();
    if (val === prev) return;
    if (field === 'tq_order_no' || field === 'tq_tracking_no') {
      const codeConfirm = getCodeFieldConfirmPrompt(field, prev, val);
      if (codeConfirm) {
        setTypedConfirm({
          prompt: codeConfirm,
          orderCode: order.order_code,
          itemLabel: formatItemLabel(it),
          confirmButtonLabel: val ? 'Xác nhận sửa mã' : 'Xác nhận xoá mã',
          onConfirm: async () => {
            await save(order, [it.id], { [field]: val });
          },
          onCancel: () => {
            setDraft((d) => ({
              ...d,
              [it.id]: { ...d[it.id], [field]: it[field] || '' },
            }));
          },
        });
        return;
      }
    }
    if (
      (field === 'tq_order_no' || field === 'tq_tracking_no') &&
      val &&
      isVietnamOrder(order) &&
      !isOrderShipped(order) &&
      order.status !== 'returned' &&
      order.status !== 'cancelled'
    ) {
      setDraft((d) => ({
        ...d,
        [it.id]: { ...d[it.id], [field]: it[field] || '' },
      }));
      setSourceSwitchPrompt({
        order,
        action: {
          kind: 'field',
          label: field === 'tq_order_no' ? 'mã đơn TQ' : 'mã VC TQ',
          item: it,
          field,
          value: val,
        },
      });
      return;
    }
    void save(order, [it.id], { [field]: val });
  };

  const handleConfirmSourceSwitch = async () => {
    if (!sourceSwitchPrompt || sourceSwitchBusy) return;
    const { order, action } = sourceSwitchPrompt;
    const targetSource: 'china' | 'vietnam' =
      action.kind === 'manual_switch' ? action.targetSource : 'china';
    const reason =
      action.kind === 'manual_switch'
        ? `Đổi nguồn kho sang ${targetSource === 'china' ? 'Đặt TQ' : 'Kho VN'} trên bảng quản lý đơn`
        : `Đổi nguồn kho sang Đặt TQ để cập nhật ${action.label}`;

    setSourceSwitchBusy(true);
    try {
      let latest = await adminOrderAPI.editOrder(order.id, {
        fulfillment_source: targetSource,
        reason,
      });
      if (action.kind === 'field') {
        const updated = await adminOrderAPI.updateItemsPurchase({
          item_ids: [action.item.id],
          [action.field]: action.value,
        });
        latest = updated.find((o) => o.id === order.id) ?? latest;
        onChanged(latest);
        onCopied?.(`Đã đổi ${order.order_code} sang «Đặt TQ» và lưu ${action.label}`);
      } else if (action.kind === 'quick_code') {
        if (action.itemPatch && action.item) {
          let targetIds = [action.item.id];
          if (action.itemPatch.packing === true && latest.items.length > 1) {
            const hadOrderPackingTag = (latest.admin_tags ?? []).some(
              (t) => t.trim().toLowerCase() === PACKING_TAG_KEY,
            );
            const anyItemPacking = latest.items.some((x) => Boolean(x.packing_at));
            if (
              hadOrderPackingTag &&
              !anyItemPacking &&
              latest.items[0].id !== action.item.id &&
              !latest.items[0].purchase_status
            ) {
              targetIds = [latest.items[0].id, action.item.id];
            }
          }
          const updated = await adminOrderAPI.updateItemsPurchase({
            item_ids: targetIds,
            ...action.itemPatch,
          });
          latest = updated.find((o) => o.id === order.id) ?? latest;
          if (action.packingTouched) onTagsChanged();
        }
        if (action.orderStatusTarget && action.orderStatusTarget !== latest.status) {
          latest = await adminOrderAPI.updateOrder(order.id, {
            status: action.orderStatusTarget,
            override_reason: 'Cập nhật nhanh bằng mã số trên bảng đặt hàng',
          });
        }
        if (action.tagsChanged) {
          latest = await adminOrderAPI.setOrderTags(order.id, action.nextTags);
          onTagsChanged();
        }
        onChanged(latest);
        onCopied?.(
          `Đã đổi ${order.order_code} sang «Đặt TQ» → ${action.appliedLabels.join(', ')}`,
        );
      } else {
        onChanged(latest);
        onCopied?.(
          `Đã đổi nguồn kho ${order.order_code} sang «${targetSource === 'china' ? 'Đặt TQ' : 'Kho VN'}»`,
        );
      }
      setSourceSwitchPrompt(null);
    } catch (err) {
      onError(err instanceof Error ? err.message : 'Không đổi được nguồn kho');
    } finally {
      setSourceSwitchBusy(false);
    }
  };

  const onCellKey = (e: KeyboardEvent<HTMLInputElement>, col: SheetCol, row: number) => {
    if (e.key !== 'Enter') return;
    e.preventDefault();
    // Ô nhập mã số trạng thái (vd 4 = Hết hàng, 1 = Đã đặt): chỉ lưu dòng đang nhập rồi rời ô,
    // KHÔNG tự nhảy con trỏ sang dòng dưới để tránh bấm nhầm sang SP tiếp theo khi dòng vừa đổi trạng thái bị ẩn theo bộ lọc.
    if (col === 'status_code') {
      (e.target as HTMLInputElement).blur();
      return;
    }
    const nextEl = document.querySelector<HTMLInputElement>(
      `input[data-sheet-col="${col}"][data-sheet-row="${row + (e.shiftKey ? -1 : 1)}"]`,
    );
    if (nextEl) nextEl.focus();
    else (e.target as HTMLInputElement).blur();
  };

  const removeTag = (order: AdminOrder, tagToRemove: string, busyKey: number) => {
    setTypedConfirm({
      prompt: {
        title: `Xác nhận gỡ tag «${tagToRemove}»`,
        summary: `Bạn muốn gỡ bỏ tag «${tagToRemove}» đã gắn trên đơn ${order.order_code}?`,
      },
      orderCode: order.order_code,
      confirmButtonLabel: 'Xác nhận gỡ tag',
      onConfirm: async () => {
        setBusy([busyKey], true);
        try {
          const nextTags = (order.admin_tags ?? []).filter((t) => t !== tagToRemove);
          const updated = await adminOrderAPI.setOrderTags(order.id, nextTags);
          onChanged(updated);
          onTagsChanged();
        } catch (err) {
          onError(err instanceof Error ? err.message : 'Không gỡ được tag');
        } finally {
          setBusy([busyKey], false);
        }
      },
    });
  };

  const removeItemPacking = (order: AdminOrder, it: AdminOrderItem, busyKey: number) => {
    setTypedConfirm({
      prompt: {
        title: `Xác nhận gỡ trạng thái «${PACKING_TAG_NAME}»`,
        summary: `Bạn muốn gỡ bỏ trạng thái «${PACKING_TAG_NAME}» đã đánh dấu trên sản phẩm này?`,
        warning:
          order.packing_seq != null
            ? `Lưu ý: Đơn đang mang gói số ${String(order.packing_seq).padStart(2, '0')} — nếu gỡ hết sản phẩm đang đóng, số gói sẽ bị xoá.`
            : undefined,
      },
      orderCode: order.order_code,
      itemLabel: formatItemLabel(it),
      confirmButtonLabel: 'Xác nhận gỡ',
      onConfirm: async () => {
        setBusy([busyKey], true);
        try {
          if (it.packing_at) {
            const updated = await adminOrderAPI.updateItemsPurchase({
              item_ids: [it.id],
              packing: false,
            });
            const next = updated.find((o) => o.id === order.id);
            if (next) onChanged(next);
            onTagsChanged();
          } else {
            const nextTags = (order.admin_tags ?? []).filter(
              (t) => t.trim().toLowerCase() !== PACKING_TAG_KEY,
            );
            const updated = await adminOrderAPI.setOrderTags(order.id, nextTags);
            onChanged(updated);
            onTagsChanged();
          }
        } catch (err) {
          onError(err instanceof Error ? err.message : 'Không gỡ được trạng thái đang đóng hàng');
        } finally {
          setBusy([busyKey], false);
        }
      },
    });
  };

  const applyQuickCodes = async (order: AdminOrder, it: AdminOrderItem | null, isFirstRow = false) => {
    const key = it ? it.id : -order.id;
    const raw = (codeDraft[key] || '').trim();
    if (!raw || inFlightCodeKeysRef.current.has(key)) return;
    inFlightCodeKeysRef.current.add(key);
    setCodeDraft((d) => ({ ...d, [key]: '' }));

    const tokens = raw.split(/[\s,;/]+/).filter(Boolean);
    const matched: QuickStatusCode[] = [];
    let resetToUnpurchased = false;
    for (const tok of tokens) {
      if (tok === '0') {
        resetToUnpurchased = true;
        continue;
      }
      const num = /^\d+$/.test(tok) ? Number(tok) : NaN;
      const entry = Number.isFinite(num) ? codeMap.get(num) : undefined;
      if (!entry) {
        inFlightCodeKeysRef.current.delete(key);
        onError(maxCode > 0 ? `Không có mã «${tok}» (nhập 0 hoặc 1–${maxCode})` : `Không có mã «${tok}»`);
        return;
      }
      matched.push(entry);
    }

    const vnChinaStageLabel =
      !isOrderShipped(order) && order.status !== 'returned' && order.status !== 'cancelled'
        ? getVietnamChinaFlowStageLabel(order, matched, resetToUnpurchased)
        : null;
    const conflict = vnChinaStageLabel
      ? getQuickCodeConflict({ ...order, fulfillment_source: 'china' }, it, matched, resetToUnpurchased)
      : getQuickCodeConflict(order, it, matched, resetToUnpurchased);
    if (conflict) {
      inFlightCodeKeysRef.current.delete(key);
      onError(conflict);
      return;
    }

    let itemPatch: {
      purchase_status?: string;
      purchased?: boolean;
      received?: boolean;
      packing?: boolean;
      tq_tracking_no?: string;
    } | null = null;
    let orderStatusTarget: string | null = null;
    const nextTags = [...(order.admin_tags ?? [])];
    let tagsChanged = false;
    let packingTouched = false;

    if (resetToUnpurchased) {
      if (it?.tq_order_no) {
        inFlightCodeKeysRef.current.delete(key);
        onError('Dòng đã có mã đơn TQ — xoá mã đơn TQ trước khi chuyển về «Chưa đặt»');
        return;
      }
      itemPatch = { purchase_status: '', purchased: false, received: false, packing: false };
      packingTouched = true;
      if (order.status === 'returned') orderStatusTarget = 'processing';
    }

    for (const entry of matched) {
      if (entry.kind === 'stage') {
        switch (entry.stage) {
          case 'need_purchase':
            if (it?.tq_order_no) {
              inFlightCodeKeysRef.current.delete(key);
              onError('Dòng đã có mã đơn TQ — xoá mã đơn TQ trước khi chuyển về «Chưa đặt»');
              return;
            }
            itemPatch = { ...(itemPatch || {}), purchase_status: '', purchased: false, received: false, packing: false };
            packingTouched = true;
            if (order.status === 'returned') orderStatusTarget = 'processing';
            break;
          case 'purchased':
            itemPatch = { ...(itemPatch || {}), purchase_status: '', purchased: true, received: false };
            if (order.status === 'returned') orderStatusTarget = 'processing';
            break;
          case 'no_tracking':
            itemPatch = { ...(itemPatch || {}), purchase_status: '', purchased: true, received: false, tq_tracking_no: '' };
            if (order.status === 'returned') orderStatusTarget = 'processing';
            break;
          case 'waiting_arrival':
            itemPatch = { ...(itemPatch || {}), purchase_status: '', purchased: true, received: false };
            if (order.status === 'returned') orderStatusTarget = 'processing';
            break;
          case 'ready_to_ship':
            itemPatch = { ...(itemPatch || {}), purchase_status: '', purchased: true, received: true };
            if (order.status === 'returned') orderStatusTarget = 'processing';
            break;
          case 'shipped':
            orderStatusTarget = 'shipping';
            break;
          case 'out_of_stock':
            itemPatch = { ...(itemPatch || {}), purchase_status: 'out_of_stock', received: false, packing: false };
            packingTouched = true;
            if (order.status === 'returned') orderStatusTarget = 'processing';
            break;
          case 'returned':
            orderStatusTarget = 'returned';
            break;
        }
      } else {
        const lower = entry.tag.trim().toLowerCase();
        if (lower === PACKING_TAG_KEY && it) {
          // Đánh số 8 trên từng dòng sản phẩm: chỉ đánh dấu thêm cho dòng đó, không tự gỡ dòng khác.
          itemPatch = { ...(itemPatch || {}), packing: true };
          packingTouched = true;
        } else {
          // Tag mức đơn: gõ số chỉ gắn thêm (không tự gỡ khi gõ lại ở dòng khác; muốn gỡ bấm × trên nhãn).
          const existsIdx = nextTags.findIndex((t) => t.trim().toLowerCase() === lower);
          if (existsIdx < 0) {
            nextTags.push(entry.tag);
            tagsChanged = true;
          }
        }
      }
    }

    if (vnChinaStageLabel) {
      const appliedLabels = [
        ...(resetToUnpurchased ? ['Chưa đặt'] : []),
        ...matched.map((m) => m.label),
      ];
      inFlightCodeKeysRef.current.delete(key);
      setSourceSwitchPrompt({
        order,
        action: {
          kind: 'quick_code',
          label: `«${vnChinaStageLabel}»`,
          item: it,
          itemPatch,
          orderStatusTarget,
          nextTags,
          tagsChanged,
          packingTouched,
          appliedLabels,
        },
      });
      return;
    }

    const executeApply = async () => {
      inFlightCodeKeysRef.current.add(key);
      setBusy([key], true);
      try {
        let latest: AdminOrder | null = null;
        if (itemPatch && it) {
          let targetIds = [it.id];
          if (itemPatch.packing === true && order.items.length > 1) {
            const hadOrderPackingTag = (order.admin_tags ?? []).some(
              (t) => t.trim().toLowerCase() === PACKING_TAG_KEY,
            );
            const anyItemPacking = order.items.some((x) => Boolean(x.packing_at));
            // Đơn cũ đang hiện [8] Đang đóng hàng ở dòng đầu (chưa có packing_at) → giữ lại dòng đầu khi đánh 8 dòng khác.
            if (hadOrderPackingTag && !anyItemPacking && order.items[0].id !== it.id && !order.items[0].purchase_status) {
              targetIds = [order.items[0].id, it.id];
            }
          }
          const updated = await adminOrderAPI.updateItemsPurchase({ item_ids: targetIds, ...itemPatch });
          latest = updated.find((o) => o.id === order.id) ?? latest;
          if (packingTouched) onTagsChanged();
        }
        if (orderStatusTarget && orderStatusTarget !== order.status) {
          latest = await adminOrderAPI.updateOrder(order.id, {
            status: orderStatusTarget,
            override_reason: 'Cập nhật nhanh bằng mã số trên bảng đặt hàng',
          });
        }
        if (tagsChanged) {
          latest = await adminOrderAPI.setOrderTags(order.id, nextTags);
          onTagsChanged();
        }
        if (latest) {
          onChanged(latest);
          const appliedLabels = [
            ...(resetToUnpurchased ? ['Chưa đặt'] : []),
            ...matched.map((m) => m.label),
          ];
          if (appliedLabels.length > 0) {
            const variantHint = it
              ? [it.selected_color_name || it.selected_color, it.selected_size].filter(Boolean).join(' · ')
              : '';
            onCopied?.(
              `Đã cập nhật ${order.order_code}${variantHint ? ` (${variantHint})` : ''} → ${appliedLabels.join(', ')}`,
            );
          }
        }
      } catch (err) {
        onError(err instanceof Error ? err.message : 'Không cập nhật được trạng thái');
      } finally {
        inFlightCodeKeysRef.current.delete(key);
        setBusy([key], false);
      }
    };

    const anyOrderItemPackingAt = order.items.some((x) => Boolean(x.packing_at));
    const orderHasPackingTagNow = (order.admin_tags ?? []).some(
      (t) => t.trim().toLowerCase() === PACKING_TAG_KEY,
    );
    const isCurrentlyPacking = Boolean(
      it && (it.packing_at || (!anyOrderItemPackingAt && orderHasPackingTagNow && isFirstRow)),
    );
    const confirmPrompt = getQuickCodeConfirmPrompt(
      order,
      it,
      matched,
      resetToUnpurchased,
      isCurrentlyPacking,
    );
    if (confirmPrompt) {
      inFlightCodeKeysRef.current.delete(key);
      setTypedConfirm({
        prompt: confirmPrompt,
        orderCode: order.order_code,
        itemLabel: formatItemLabel(it),
        confirmButtonLabel: 'Xác nhận cập nhật',
        onConfirm: executeApply,
      });
      return;
    }

    await executeApply();
  };

  const handleCopyShop = async (itemId: number, shopName: string) => {
    const ok = await copyText(shopName);
    if (!ok) {
      onError('Không copy được tên shop TQ');
      return;
    }
    setCopiedShopItemId(itemId);
    window.setTimeout(() => {
      setCopiedShopItemId((cur) => (cur === itemId ? null : cur));
    }, 1500);
    onCopied?.(`Đã copy shop TQ: ${shopName}`);
  };

  const handleCopyCode = async (itemId: number, field: 'tq_order_no' | 'tq_tracking_no', value: string, label: string) => {
    const code = value.trim();
    if (!code) return;
    const ok = await copyText(code);
    if (!ok) {
      onError(`Không copy được ${label}`);
      return;
    }
    const key = `${field}-${itemId}`;
    setCopiedCodeKey(key);
    window.setTimeout(() => {
      setCopiedCodeKey((cur) => (cur === key ? null : cur));
    }, 1500);
    onCopied?.(`Đã copy ${label}: ${code}`);
  };

  const copyCodeIfFilled = (
    e: { currentTarget: HTMLInputElement },
    itemId: number,
    field: 'tq_order_no' | 'tq_tracking_no',
    label: string,
  ) => {
    const input = e.currentTarget;
    if (document.activeElement === input) return;
    const code = (input.value || '').trim();
    if (!code) return;
    void handleCopyCode(itemId, field, code, label);
  };

  const handleCopyCustomer = async (fieldKey: string, value: string, label: string) => {
    const ok = await copyText(value);
    if (!ok) {
      onError(`Không copy được ${label}`);
      return;
    }
    setCopiedCustomerField(fieldKey);
    window.setTimeout(() => {
      setCopiedCustomerField((cur) => (cur === fieldKey ? null : cur));
    }, 1500);
    onCopied?.(`Đã copy ${label}`);
  };

  const showCustomerPopover = (order: AdminOrder, el: HTMLElement) => {
    if (editingNoteRef.current) return;
    cancelHideCustomer();
    cancelHideDetail();
    setHoveredDetail(null);
    const rect = el.getBoundingClientRect();
    const top = Math.max(8, Math.min(rect.top - 4, window.innerHeight - 180));
    const left = Math.max(8, Math.min(rect.right + 8, window.innerWidth - 320));
    setHoveredCustomer({ order, top, left });
  };

  const showDetailPopover = (
    payload: {
      kind: 'product' | 'note';
      title: string;
      subtitle?: string;
      text: string;
      copyKey: string;
      copyLabel: string;
    },
    el: HTMLElement,
  ) => {
    if (editingNoteRef.current) return;
    cancelHideDetail();
    cancelHideCustomer();
    setHoveredCustomer(null);
    const rect = el.getBoundingClientRect();
    const top = Math.max(8, Math.min(rect.top - 4, window.innerHeight - 200));
    const left = Math.max(8, Math.min(rect.right + 8, window.innerWidth - 320));
    setHoveredDetail({ ...payload, top, left });
  };

  const showSizeTooltip = (text: string, el: HTMLElement) => {
    const rect = el.getBoundingClientRect();
    const halfMax = Math.min(140, Math.floor(window.innerWidth / 2) - 8);
    const left = Math.max(halfMax + 8, Math.min(rect.left + rect.width / 2, window.innerWidth - halfMax - 8));
    const above = rect.top > 90;
    const top = above ? rect.top - 6 : rect.bottom + 6;
    setHoveredSize({ text, top, left, above });
  };

  if (orders.length === 0) return null;

  const renderedEntries = orders
    .map((order) => {
      const { items, filtered } = selectVisibleOrderItems(
        order,
        activeStages,
        activeTags,
        activeShopFilter,
        activeDateFilter,
      );
      return { order, items, filtered };
    })
    .filter((entry) => !entry.filtered || entry.items.length > 0);

  if (renderedEntries.length === 0) {
    return (
      <div className="rounded-lg border border-dashed border-gray-300 bg-white px-4 py-8 text-center text-sm text-gray-500">
        Không còn sản phẩm nào khớp bộ lọc đang chọn trên trang này.
      </div>
    );
  }

  const visibleOrderIds = renderedEntries.map((e) => e.order.id);
  const allSelected =
    !!selectedOrderIds && visibleOrderIds.length > 0 && visibleOrderIds.every((id) => selectedOrderIds.has(id));

  let row = 0;
  return (
    <div
      className="max-h-[75vh] overflow-auto rounded-lg border border-gray-300 bg-white"
      onScroll={(e) => {
        if (e.target !== e.currentTarget) return;
        if (hoveredCustomer) {
          cancelHideCustomer();
          setHoveredCustomer(null);
        }
        if (hoveredDetail) {
          cancelHideDetail();
          setHoveredDetail(null);
        }
        if (hoveredSize) {
          setHoveredSize(null);
        }
        if (editingNoteRef.current) {
          void saveEditingNote();
        }
      }}
    >
      <table className="w-full min-w-[93rem] table-fixed border-collapse text-xs">
        {/* «Mã đơn TQ» và «Mã VC TQ» không đặt độ rộng để nhận hết phần thừa; các cột khác (kể cả «Sản phẩm», «Ghi chú») cố định cho gọn. */}
        <colgroup>
          <col className="w-7" />{/* chọn / số thứ tự */}
          <col className="w-[6.2rem]" />{/* Mã đơn */}
          <col className="w-[9rem]" />{/* Sản phẩm */}
          <col className="w-[9rem]" />{/* Ghi chú */}
          <col className="w-[5.2rem]" />{/* Màu */}
          <col className="w-[2.8rem]" />{/* Size */}
          <col className="w-[1.8rem]" />{/* SL */}
          <col className="w-[5.6rem]" />{/* Mã SP */}
          <col className="w-[2.8rem]" />{/* Link */}
          <col className="w-[6.2rem]" />{/* Shop TQ */}
          <col />{/* Mã đơn TQ — tối thiểu ~11.8rem, đủ 19 số + kính lúp */}
          <col />{/* Mã VC TQ */}
          <col className="w-[8.4rem]" />{/* Trạng thái */}
          <col className="w-[3.6rem]" />{/* KL (g) */}
          <col className="w-[7rem]" />{/* Số tiền */}
        </colgroup>
        <thead>
          <tr>
            <th className={`${th} px-1 text-center`}>
              {onToggleSelectAll ? (
                <input
                  type="checkbox"
                  checked={allSelected}
                  onChange={() => onToggleSelectAll(visibleOrderIds)}
                  className="h-3.5 w-3.5 cursor-pointer accent-[#ea580c]"
                  title="Chọn / bỏ chọn tất cả đơn trên trang này"
                  aria-label="Chọn tất cả đơn đang hiển thị"
                />
              ) : (
                '#'
              )}
            </th>
            <th className={`${th} whitespace-nowrap`}>Mã đơn</th>
            <th className={th}>Sản phẩm</th>
            <th
              className={th}
              title="Ghi chú / chú ý nội bộ của admin cho đơn này (bấm vào ô để nhập hoặc sửa)"
            >
              Ghi chú
            </th>
            <th className={th}>Màu</th>
            <th className={`${th} px-1 text-center`}>Size</th>
            <th className={`${th} px-1 text-center`}>SL</th>
            <th className={`${th} whitespace-nowrap`}>Mã SP</th>
            <th className={`${th} whitespace-nowrap`}>Link</th>
            <th className={`${th} whitespace-nowrap`}>Shop TQ</th>
            <th className={`${th} whitespace-nowrap`}>Mã đơn TQ</th>
            <th className={`${th} whitespace-nowrap`}>Mã VC TQ</th>
            <th className={`${th} whitespace-nowrap`}>Trạng thái</th>
            <th className={`${th} whitespace-nowrap text-center`} title="Trọng lượng đóng gói (gram) — ưu tiên số nhập tay, để trống tự lấy theo DB sản phẩm">
              KL (g)
            </th>
            <th
              className={`${th} whitespace-nowrap text-right`}
              title="Từ trên xuống: Tổng tiền · Đã cọc · Cần thu COD (bấm vào số Cần thu để sửa)"
            >
              Số tiền
            </th>
          </tr>
        </thead>
        <tbody>
          {renderedEntries.map(({ order, items }, oi) => {
            const totalOrderItems = order.items.length;
            const hiddenItemCount = Math.max(0, totalOrderItems - items.length);
            const span = Math.max(1, items.length);
            const days = daysSince(order.deposit_paid_at || order.created_at);
            const due = orderCodDue(order);
            const channel =
              (order.external_source_name || '').trim() ||
              (order.order_channel ? channelLabel[order.order_channel] : '');
            const packingGroup = getPackingGroup(order);
            const zebra = packingGroup ? packingGroup.color.row : oi % 2 === 1 ? 'bg-gray-50/70' : 'bg-white';
            const isVnOrder = isVietnamOrder(order);
            const canSwitchSource =
              !isOrderShipped(order) && order.status !== 'returned' && order.status !== 'cancelled';
            const orderCells = (
              <td
                className={`${td} w-[5.8rem] max-w-[6.2rem] whitespace-nowrap ${packingGroup ? packingGroup.color.bar : ''}`}
                rowSpan={span}
              >
                <button
                  type="button"
                  onClick={() => onOpenOrder(order)}
                  onMouseEnter={(e) => showCustomerPopover(order, e.currentTarget)}
                  onMouseLeave={scheduleHideCustomer}
                  onFocus={(e) => showCustomerPopover(order, e.currentTarget)}
                  onBlur={scheduleHideCustomer}
                  className="font-mono font-semibold text-[#ea580c] hover:underline"
                  aria-label={`Đơn ${order.order_code} — ${order.customer_name} (${order.customer_phone})`}
                >
                  {order.order_code}
                </button>
                <div className="mt-0.5 flex flex-wrap gap-0.5">
                  {canSwitchSource ? (
                    <button
                      type="button"
                      onClick={() =>
                        setSourceSwitchPrompt({
                          order,
                          action: {
                            kind: 'manual_switch',
                            targetSource: isVnOrder ? 'china' : 'vietnam',
                          },
                        })
                      }
                      title={
                        isVnOrder
                          ? 'Nguồn: Kho VN — bấm để đổi sang Đặt TQ'
                          : 'Nguồn: Đặt TQ — bấm để đổi sang Kho VN'
                      }
                      aria-label={`Đổi nguồn kho đơn ${order.order_code} (hiện tại ${isVnOrder ? 'Kho VN' : 'Đặt TQ'})`}
                      className={`rounded px-1 text-[10px] font-medium transition-colors ${
                        isVnOrder
                          ? 'bg-emerald-50 text-emerald-700 ring-1 ring-inset ring-emerald-200 hover:bg-emerald-100'
                          : 'bg-red-50 text-red-700 hover:bg-red-100'
                      }`}
                    >
                      {isVnOrder ? 'VN' : 'TQ'}
                    </button>
                  ) : (
                    <span
                      className={`rounded px-1 text-[10px] ${
                        isVnOrder ? 'bg-emerald-50 text-emerald-700' : 'bg-red-50 text-red-700'
                      }`}
                    >
                      {isVnOrder ? 'VN' : 'TQ'}
                    </span>
                  )}
                  {channel ? (
                    <span
                      className="max-w-[4.5rem] truncate rounded bg-blue-50 px-1 text-[10px] text-blue-700"
                      title={channel}
                    >
                      {channel}
                    </span>
                  ) : null}
                  {hiddenItemCount > 0 ? (
                    <span
                      className="rounded bg-gray-100 px-1 text-[10px] text-gray-600"
                      title={`Đơn ghép có ${totalOrderItems} SP — đang hiện ${items.length} SP khớp bộ lọc (ẩn ${hiddenItemCount} SP khác). Bấm mã đơn để xem đủ.`}
                    >
                      {items.length}/{totalOrderItems} SP
                    </span>
                  ) : null}
                </div>
                {packingGroup ? (
                  <p
                    className={`mt-0.5 inline-block rounded px-1 text-[10px] font-bold ${packingGroup.color.num}`}
                    title={`Đã đóng ${packingGroup.packed}/${packingGroup.total} sản phẩm của đơn ${order.order_code}`}
                  >
                    {order.packing_seq != null ? `Gói ${String(order.packing_seq).padStart(2, '0')} · ` : 'Đóng '}
                    {packingGroup.packed}/{packingGroup.total}
                    {packingGroup.total > 0 && packingGroup.packed === packingGroup.total ? ' ✓' : ''}
                  </p>
                ) : null}
                {days != null ? (
                  <p className={`mt-0.5 ${days >= LATE_DAYS ? 'font-semibold text-red-600' : 'text-amber-700'}`}>
                    {days} ngày
                  </p>
                ) : null}
              </td>
            );
            const orderBusy = busyOrderIds.has(order.id);
            const isChecked = !!selectedOrderIds?.has(order.id);
            const autoWeight = order.auto_weight_grams;
            const savedNote = (order.purchase_note || '').trim();
            const noteLineClamp = span >= 3 ? 'line-clamp-4' : span === 2 ? 'line-clamp-3' : 'line-clamp-2';
            const noteCell = (
              <td
                className={`${td} w-[6.75rem] p-1 align-top`}
                rowSpan={span}
                onMouseEnter={
                  savedNote && editingNote?.order.id !== order.id
                    ? (e) =>
                        showDetailPopover(
                          {
                            kind: 'note',
                            title: 'Ghi chú đơn',
                            subtitle: order.order_code,
                            text: savedNote,
                            copyKey: `note-${order.id}`,
                            copyLabel: 'ghi chú đơn',
                          },
                          e.currentTarget,
                        )
                    : undefined
                }
                onMouseLeave={savedNote ? scheduleHideDetail : undefined}
              >
                <button
                  type="button"
                  disabled={orderBusy}
                  onClick={(e) => openNoteEditor(order, e.currentTarget)}
                  onFocus={
                    savedNote && editingNote?.order.id !== order.id
                      ? (e) =>
                          showDetailPopover(
                            {
                              kind: 'note',
                              title: 'Ghi chú đơn',
                              subtitle: order.order_code,
                              text: savedNote,
                              copyKey: `note-${order.id}`,
                              copyLabel: 'ghi chú đơn',
                            },
                            e.currentTarget,
                          )
                      : undefined
                  }
                  onBlur={savedNote ? scheduleHideDetail : undefined}
                  aria-label={
                    savedNote
                      ? `Ghi chú đơn ${order.order_code}: ${savedNote} — bấm để sửa`
                      : `Thêm ghi chú admin cho đơn ${order.order_code}`
                  }
                  className={`block w-full min-h-[1.75rem] rounded px-1 py-0.5 text-left text-[11px] leading-tight transition-colors focus:outline-none focus:ring-2 focus:ring-[#ea580c] disabled:opacity-50 ${
                    savedNote
                      ? 'border border-amber-200/90 bg-amber-50/80 font-medium text-amber-950 hover:border-amber-400 hover:bg-amber-100/70'
                      : 'border border-transparent text-gray-300 hover:border-gray-300 hover:bg-white hover:text-gray-500'
                  }`}
                >
                  {savedNote ? (
                    <span className={`${noteLineClamp} break-words`}>{savedNote}</span>
                  ) : (
                    <span className="block truncate">Ghi chú…</span>
                  )}
                </button>
              </td>
            );
            const checkAndIndexCell = (
              <td className={`${td} px-1 text-center`} rowSpan={span}>
                <div className="flex flex-col items-center gap-0.5">
                  {onToggleOrderSelect ? (
                    <input
                      type="checkbox"
                      checked={isChecked}
                      onChange={() => onToggleOrderSelect(order.id)}
                      className="h-3.5 w-3.5 cursor-pointer accent-[#ea580c]"
                      aria-label={`Chọn đơn ${order.order_code} để gửi hàng EMS`}
                    />
                  ) : null}
                  <span className="text-[10px] text-gray-400">{startIndex + oi}</span>
                </div>
              </td>
            );
            const weightCell = (
              <td className={`${td} p-0.5 text-center`} rowSpan={span}>
                <input
                  type="text"
                  inputMode="numeric"
                  value={weightDraft[order.id] ?? ''}
                  onChange={(e) => setWeightDraft((d) => ({ ...d, [order.id]: e.target.value }))}
                  onBlur={() => void saveWeight(order)}
                  onKeyDown={(e) => onCellKey(e, 'weight_grams', oi)}
                  data-sheet-col="weight_grams"
                  data-sheet-row={oi}
                  disabled={orderBusy}
                  placeholder={autoWeight ? String(autoWeight) : '500'}
                  title={
                    order.shipping_weight_grams
                      ? `Người đóng nhập: ${order.shipping_weight_grams}g (xoá trắng để dùng DB${autoWeight ? `: ${autoWeight}g` : ''})`
                      : autoWeight
                        ? `Tự lấy từ DB sản phẩm: ${autoWeight}g — nhập số để ghi đè`
                        : 'Nhập trọng lượng gói (gram) — mặc định 500g/SP'
                  }
                  aria-label={`Trọng lượng (gram) — ${order.order_code}`}
                  className="w-full rounded border border-transparent bg-transparent px-1 py-0.5 text-center font-mono text-[11px] text-gray-800 hover:border-gray-300 focus:border-[#ea580c] focus:bg-white focus:outline-none disabled:opacity-50"
                />
              </td>
            );
            const dueCell = (
              <td className={`${td} whitespace-nowrap p-0.5 text-right`} rowSpan={span}>
                <div
                  className="flex items-center justify-between gap-1 px-1 text-[10px] leading-tight text-gray-500"
                  title="Tổng tiền đơn hàng"
                >
                  <span>Tổng</span>
                  <span className="font-medium tabular-nums text-gray-700">{formatVnd(order.total_amount)}</span>
                </div>
                <div
                  className="mt-0.5 flex items-center justify-between gap-1 px-1 text-[10px] leading-tight text-emerald-700"
                  title="Tiền khách đã đặt cọc"
                >
                  <span>Cọc</span>
                  <span className="font-medium tabular-nums">{formatVnd(order.deposit_paid || 0)}</span>
                </div>
                <div
                  className="mt-0.5 flex items-center justify-between border-t border-gray-100 pt-0.5"
                  title="Cần thu COD (bấm vào số để sửa)"
                >
                  <span className="pl-1 text-[10px] font-semibold text-[#ea580c]">Thu</span>
                  <input
                    type="text"
                    inputMode="numeric"
                    value={codDraft[order.id] ?? formatVnd(due)}
                    onChange={(e) => setCodDraft((d) => ({ ...d, [order.id]: e.target.value }))}
                    onFocus={(e) => {
                      setCodDraft((d) => ({ ...d, [order.id]: String(Math.round(due)) }));
                      window.setTimeout(() => e.target.select(), 0);
                    }}
                    onBlur={() => void saveCod(order)}
                    onKeyDown={(e) => onCellKey(e, 'cod_amount', oi)}
                    data-sheet-col="cod_amount"
                    data-sheet-row={oi}
                    disabled={orderBusy}
                    title="Bấm để sửa số tiền COD thu khi giao (VD: 450k hoặc 450000)"
                    aria-label={`Số tiền COD cần thu — ${order.order_code}`}
                    className="w-full min-w-0 flex-1 rounded border border-transparent bg-transparent px-0.5 py-0 text-right text-[11px] font-bold tabular-nums text-gray-900 hover:border-gray-300 focus:border-[#ea580c] focus:bg-white focus:outline-none disabled:opacity-50"
                  />
                </div>
              </td>
            );

            const anyItemHasPackingAt = items.some((x) => Boolean(x.packing_at));
            const orderHasPackingTag = (order.admin_tags ?? []).some(
              (t) => t.trim().toLowerCase() === PACKING_TAG_KEY,
            );
            const packingCode = tagCodeMap.get(PACKING_TAG_KEY);

            // Dòng đang đóng hàng; đơn cũ chỉ có tag cấp đơn thì tính ở dòng đầu
            const isItemPacking = (item: AdminOrderItem, isFirstRow: boolean) =>
              Boolean(item.packing_at) || (!anyItemHasPackingAt && orderHasPackingTag && isFirstRow);

            const renderTagChips = (busyKey: number, item?: AdminOrderItem, isFirstRow = true) => {
              const allOrderTags = order.admin_tags ?? [];
              const otherOrderTags = item
                ? isFirstRow
                  ? allOrderTags.filter((t) => t.trim().toLowerCase() !== PACKING_TAG_KEY)
                  : []
                : allOrderTags;
              const showItemPacking = Boolean(item && isItemPacking(item, isFirstRow));
              const showNotPacked = Boolean(packingGroup && item && !showItemPacking && !item.purchase_status);
              if (!showItemPacking && !showNotPacked && otherOrderTags.length === 0) return null;
              return (
                <div className="mt-1 flex flex-wrap items-center gap-1">
                  {showNotPacked && packingGroup ? (
                    <span
                      className={`inline-flex items-center gap-1 rounded border border-dashed bg-white px-1.5 py-0.5 text-[10px] font-medium ${packingGroup.color.todo}`}
                      title={`Sản phẩm này của đơn ${order.order_code} chưa đóng — gõ ${packingCode ?? 'mã đóng hàng'} khi đóng xong`}
                    >
                      Chưa đóng · <span className="font-mono font-bold">{order.order_code}</span>
                    </span>
                  ) : null}
                  {showItemPacking && item ? (
                    <span
                      key={`packing-${item.id}`}
                      className={`inline-flex items-center rounded py-0.5 text-[10px] font-medium ${packingGroup ? 'gap-0.5 px-1' : 'gap-1 px-1.5'} ${packingGroup ? packingGroup.color.chip : tagColorClass(PACKING_TAG_NAME)}`}
                    >
                      {packingCode != null ? (
                        <span
                          className={`inline-flex h-3.5 min-w-[0.9rem] items-center justify-center rounded px-0.5 font-mono text-[9px] font-bold ${packingGroup ? packingGroup.color.num : tagNumColorClass(PACKING_TAG_NAME)}`}
                        >
                          {packingCode}
                        </span>
                      ) : null}
                      {packingGroup ? (
                        <span className="whitespace-nowrap" title={PACKING_TAG_NAME}>
                          Đóng · <span className="font-mono font-bold">{order.order_code}</span>
                        </span>
                      ) : (
                        <span>{PACKING_TAG_NAME}</span>
                      )}
                      {order.packing_seq != null ? (
                        <span
                          className={`inline-flex h-3.5 min-w-[1.2rem] items-center justify-center rounded px-1 font-mono text-[10px] font-bold ${
                            packingGroup ? packingGroup.color.num : 'bg-violet-700 text-white'
                          }`}
                          title={`Gói số ${order.packing_seq} — giữ nguyên tới khi gửi`}
                        >
                          {String(order.packing_seq).padStart(2, '0')}
                        </span>
                      ) : null}
                      <button
                        type="button"
                        disabled={busyIds.has(busyKey)}
                        onClick={() => void removeItemPacking(order, item, busyKey)}
                        className="ml-0.5 opacity-60 hover:text-red-600 hover:opacity-100"
                        aria-label={`Gỡ ${PACKING_TAG_NAME} khỏi ${item.product_name}`}
                      >
                        ×
                      </button>
                    </span>
                  ) : null}
                  {otherOrderTags.map((t) => {
                    const tc = tagCodeMap.get(t.trim().toLowerCase());
                    return (
                      <span
                        key={t}
                        className={`inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[10px] font-medium ${tagColorClass(t)}`}
                      >
                        {tc != null ? (
                          <span className={`inline-flex h-3.5 min-w-[0.9rem] items-center justify-center rounded px-0.5 font-mono text-[9px] font-bold ${tagNumColorClass(t)}`}>
                            {tc}
                          </span>
                        ) : null}
                        <span>{t}</span>
                        <button
                          type="button"
                          disabled={busyIds.has(busyKey)}
                          onClick={() => void removeTag(order, t, busyKey)}
                          className="ml-0.5 opacity-60 hover:text-red-600 hover:opacity-100"
                          aria-label={`Gỡ tag ${t} khỏi ${order.order_code}`}
                        >
                          ×
                        </button>
                      </span>
                    );
                  })}
                </div>
              );
            };

            if (items.length === 0) {
              const r = row++;
              const busyKey = -order.id;
              const badge = getStatusBadge(order, null, stageCodeMap);
              return (
                <tr key={order.id} className={`${zebra} ${isChecked ? 'bg-orange-50/60' : ''}`}>
                  {checkAndIndexCell}
                  {orderCells}
                  <td className={`${td} w-[6.75rem] text-gray-400`}>Không có SP</td>
                  {noteCell}
                  <td className={`${td} text-gray-400`} colSpan={8}>
                    Đơn không có sản phẩm
                  </td>
                  <td className={`${td} w-[8.2rem]`}>
                    <div className="flex items-center gap-1">
                      <span className={`inline-flex shrink-0 items-center gap-1 rounded border px-1 py-0.5 text-[11px] leading-tight ${badge.cls}`}>
                        {badge.code != null ? (
                          <span className={`inline-flex h-4 min-w-[1rem] items-center justify-center rounded px-1 font-mono text-[10px] font-bold ${badge.numCls}`}>
                            {badge.code}
                          </span>
                        ) : null}
                        <span>{badge.label}</span>
                      </span>
                      <input
                        type="text"
                        inputMode="numeric"
                        value={codeDraft[busyKey] ?? ''}
                        onChange={(e) => setCodeDraft((d) => ({ ...d, [busyKey]: e.target.value }))}
                        onBlur={() => void applyQuickCodes(order, null, true)}
                        onKeyDown={(e) => onCellKey(e, 'status_code', r)}
                        data-sheet-col="status_code"
                        data-sheet-row={r}
                        placeholder="Số"
                        disabled={busyIds.has(busyKey)}
                        title={codeLegend}
                        aria-label={`Nhập mã trạng thái/tag — ${order.order_code}`}
                        className="w-8 rounded border border-gray-300 bg-white px-1 py-0.5 text-center font-mono text-[11px] focus:border-[#ea580c] focus:outline-none focus:ring-1 focus:ring-[#ea580c] disabled:opacity-50"
                      />
                    </div>
                    {renderTagChips(busyKey)}
                  </td>
                  {weightCell}
                  {dueCell}
                </tr>
              );
            }

            const unpurchased = items.filter((it) => !it.tq_order_no && !isInactive(it));
            return (
              <Fragment key={order.id}>
                {items.map((it, ii) => {
                  const r = row++;
                  const busy = busyIds.has(it.id);
                  const inactive = isInactive(it);
                  const inactiveCls = inactive ? 'text-gray-400 line-through decoration-gray-300' : '';
                  const color = it.selected_color_name || it.selected_color || '';
                  const sizeText = (it.selected_size || '').trim();
                  const waitDays = it.tq_order_no && !it.received_at ? daysSince(it.purchased_at) : null;
                  const typedOrderNo = (draft[it.id]?.tq_order_no || '').trim();
                  const siblingsToFill = typedOrderNo
                    ? unpurchased.filter((x) => x.id !== it.id && !(draft[x.id]?.tq_order_no || '').trim())
                    : [];
                  const stageBadge = getStatusBadge(order, it, stageCodeMap);
                  // Dòng đã đóng: nhãn trạng thái nền tím đậm để khác hẳn dòng chưa đóng
                  const badge =
                    isItemPacking(it, ii === 0) && !inactive && !isOrderShipped(order) && order.status !== 'returned'
                      ? { ...stageBadge, cls: PACKED_BADGE_CLS, numCls: PACKED_BADGE_NUM_CLS }
                      : stageBadge;
                  const shopCn = (it.shop_name_chinese || '').trim();
                  const isShopCopied = copiedShopItemId === it.id;
                  const tqOrderNo = (draft[it.id]?.tq_order_no || '').trim();
                  const tqTrackingNo = (draft[it.id]?.tq_tracking_no || '').trim();
                  const isTqOrderCopied = copiedCodeKey === `tq_order_no-${it.id}`;
                  const isTqTrackingCopied = copiedCodeKey === `tq_tracking_no-${it.id}`;
                  const productImageUrl = resolveDisplayImageUrl(it.product_image);
                  const shortName = truncateWords(it.product_name, 3);

                  return (
                    <tr key={it.id} className={`${zebra} ${isChecked ? 'bg-orange-50/60' : ''}`}>
                      {ii === 0 ? (
                        <>
                          {checkAndIndexCell}
                          {orderCells}
                        </>
                      ) : null}
                      <td
                        className={`${td} w-[6.75rem] ${inactiveCls}${
                          matchedItemIds?.has(it.id) ? ' bg-amber-50 ring-1 ring-inset ring-amber-400' : ''
                        }`}
                        onMouseEnter={
                          shortName.full
                            ? (e) =>
                                showDetailPopover(
                                  {
                                    kind: 'product',
                                    title: 'Tên sản phẩm',
                                    subtitle: order.order_code,
                                    text: shortName.full,
                                    copyKey: `prod-${it.id}`,
                                    copyLabel: 'tên sản phẩm',
                                  },
                                  e.currentTarget,
                                )
                            : undefined
                        }
                        onMouseLeave={shortName.full ? scheduleHideDetail : undefined}
                      >
                        <div className="flex items-start gap-1">
                          {productImageUrl ? (
                            // eslint-disable-next-line @next/next/no-img-element
                            <img
                              src={productImageUrl}
                              alt=""
                              className="h-7 w-7 shrink-0 rounded object-cover"
                              loading="lazy"
                              referrerPolicy="no-referrer"
                            />
                          ) : null}
                          <span
                            tabIndex={shortName.full ? 0 : undefined}
                            onFocus={
                              shortName.full
                                ? (e) =>
                                    showDetailPopover(
                                      {
                                        kind: 'product',
                                        title: 'Tên sản phẩm',
                                        subtitle: order.order_code,
                                        text: shortName.full,
                                        copyKey: `prod-${it.id}`,
                                        copyLabel: 'tên sản phẩm',
                                      },
                                      e.currentTarget,
                                    )
                                : undefined
                            }
                            onBlur={shortName.full ? scheduleHideDetail : undefined}
                            aria-label={shortName.full || undefined}
                            className="min-w-0 flex-1 cursor-default line-clamp-2 break-words rounded text-[11px] leading-tight focus:outline-none focus:ring-1 focus:ring-[#ea580c]"
                          >
                            {shortName.display || '—'}
                          </span>
                        </div>
                      </td>
                      {ii === 0 ? noteCell : null}
                      <td className={`${td} break-words text-[11px] ${inactiveCls}`}>{color || '—'}</td>
                      <td
                        className={`${td} w-[2.7rem] min-w-[2.7rem] max-w-[2.7rem] px-1 text-center text-[11px] ${inactiveCls}`}
                        onMouseEnter={sizeText ? (e) => showSizeTooltip(sizeText, e.currentTarget) : undefined}
                        onMouseLeave={sizeText ? () => setHoveredSize(null) : undefined}
                      >
                        {sizeText ? (
                          <span
                            tabIndex={0}
                            onFocus={(e) => showSizeTooltip(sizeText, e.currentTarget)}
                            onBlur={() => setHoveredSize(null)}
                            aria-label={`Size: ${sizeText}`}
                            className={`mx-auto block w-[2.05rem] truncate rounded focus:outline-none focus:ring-1 focus:ring-[#ea580c] ${
                              sizeText.length > 3
                                ? 'cursor-help underline decoration-dotted decoration-gray-400 underline-offset-2'
                                : ''
                            }`}
                          >
                            {sizeText}
                          </span>
                        ) : (
                          '—'
                        )}
                      </td>
                      <td className={`${td} px-1 text-center tabular-nums ${inactiveCls}`}>{it.quantity}</td>
                      <td className={`${td} p-0`}>
                        <input
                          className={`w-full min-w-0 border-0 bg-transparent px-1 py-1 font-mono text-[11px] focus:bg-white focus:outline-none focus:ring-2 focus:ring-[#ea580c] disabled:opacity-60 ${inactiveCls}${
                            itemMatchesSearchHighlight(it, draft[it.id]?.product_sku, searchQuery)
                              ? ' bg-amber-50 font-semibold text-amber-950 ring-1 ring-inset ring-amber-400'
                              : ''
                          }`}
                          value={draft[it.id]?.product_sku ?? ''}
                          onChange={(e) =>
                            setDraft((d) => ({ ...d, [it.id]: { ...d[it.id], product_sku: e.target.value } }))
                          }
                          onBlur={() => saveField(order, it, 'product_sku')}
                          onKeyDown={(e) => onCellKey(e, 'product_sku', r)}
                          data-sheet-col="product_sku"
                          data-sheet-row={r}
                          maxLength={100}
                          placeholder="Q0140/37/1"
                          disabled={busy}
                          title="Sửa mã SP riêng cho đơn này (thêm ký hiệu màu, vị trí...) — không đổi mã gốc sản phẩm"
                          aria-label={`Mã SP — ${order.order_code} — ${it.product_name}`}
                        />
                      </td>
                      <td className={`${td} whitespace-nowrap text-[11px]`}>
                        {it.product_url ? (
                          <a
                            href={it.product_url}
                            target="_blank"
                            rel="noopener noreferrer"
                            referrerPolicy="no-referrer"
                            className="font-medium text-[#1a73e8] hover:underline"
                            title={it.product_url}
                          >
                            Mở ↗
                          </a>
                        ) : (
                          <span className="text-amber-700">—</span>
                        )}
                      </td>
                      <td className={`${td} w-[6.2rem]`}>
                        {shopCn ? (
                          <div className="flex items-start gap-0.5">
                            <button
                              type="button"
                              onClick={() => void handleCopyShop(it.id, shopCn)}
                              className={`min-w-0 flex-1 cursor-pointer break-all text-left text-[11px] leading-tight line-clamp-2 transition-colors ${
                                isShopCopied
                                  ? 'font-medium text-emerald-600'
                                  : 'text-gray-800 hover:text-[#ea580c]'
                              }`}
                              title={`Bấm để copy: ${shopCn}`}
                              aria-label={`Copy tên shop TQ ${shopCn}`}
                            >
                              {isShopCopied ? '✓ Copy' : shopCn}
                            </button>
                            {onFilterShop ? (
                              <FilterIconButton
                                active={activeShopFilter?.toLowerCase() === shopCn.toLowerCase()}
                                what={`shop «${shopCn}»`}
                                onClick={() => onFilterShop(shopCn)}
                              />
                            ) : null}
                          </div>
                        ) : (
                          <span className="text-gray-400">—</span>
                        )}
                      </td>
                      <td className={`${td} p-0`}>
                        <div className="flex items-center pr-0.5">
                        <input
                          className={`${cellInput}${
                            isTqOrderCopied
                              ? ' bg-emerald-50 font-semibold text-emerald-800 ring-1 ring-inset ring-emerald-400'
                              : matchesSearchCell(draft[it.id]?.tq_order_no, searchQuery)
                                ? ' bg-amber-50 font-semibold text-amber-950 ring-1 ring-inset ring-amber-400'
                                : ''
                          }${tqOrderNo ? ' cursor-pointer focus:cursor-text' : ''}`}
                          value={draft[it.id]?.tq_order_no ?? ''}
                          onChange={(e) =>
                            setDraft((d) => ({ ...d, [it.id]: { ...d[it.id], tq_order_no: e.target.value } }))
                          }
                          onMouseDown={(e) => copyCodeIfFilled(e, it.id, 'tq_order_no', 'mã đơn TQ')}
                          onBlur={() => saveField(order, it, 'tq_order_no')}
                          onKeyDown={(e) => onCellKey(e, 'tq_order_no', r)}
                          data-sheet-col="tq_order_no"
                          data-sheet-row={r}
                          placeholder={isVnOrder ? 'Kho VN' : 'Mã đơn 1688'}
                          disabled={busy}
                          title={
                            isTqOrderCopied
                              ? 'Đã copy mã đơn TQ'
                              : tqOrderNo
                                ? `Bấm để copy: ${tqOrderNo}`
                                : isVnOrder
                                  ? 'Đơn đang ở Kho VN — nhập mã sẽ hỏi chuyển sang Đặt TQ trước'
                                  : undefined
                          }
                          aria-label={`Mã đơn TQ — ${order.order_code} — ${it.product_name}${tqOrderNo ? ' — bấm để copy' : ''}`}
                        />
                          {onSearchCode ? (
                            <FilterIconButton
                              active={isSearchingCode(it.tq_order_no)}
                              disabled={!(it.tq_order_no || '').trim()}
                              what={`mã đơn TQ${(it.tq_order_no || '').trim() ? ` «${(it.tq_order_no || '').trim()}»` : ''}`}
                              onClick={() => onSearchCode((it.tq_order_no || '').trim())}
                            />
                          ) : null}
                        </div>
                        {!isVnOrder && siblingsToFill.length > 0 ? (
                          <button
                            type="button"
                            className="mx-1 mb-1 text-[10px] font-medium text-[#ea580c] hover:underline"
                            onMouseDown={(e) => e.preventDefault()}
                            onClick={() =>
                              void save(order, [it.id, ...siblingsToFill.map((x) => x.id)], {
                                tq_order_no: typedOrderNo,
                              })
                            }
                          >
                            ↓ Dùng cho {siblingsToFill.length} SP còn lại
                          </button>
                        ) : null}
                        {waitDays != null ? (
                          <p className={`px-1 pb-0.5 text-[10px] ${waitDays >= LATE_DAYS ? 'font-semibold text-red-600' : 'text-gray-500'}`}>
                            Đặt {waitDays} ngày{waitDays >= LATE_DAYS ? ' — chậm' : ''}
                          </p>
                        ) : null}
                      </td>
                      <td className={`${td} p-0`}>
                        <div className="flex items-center pr-0.5">
                        <input
                          className={`${cellInput}${
                            isTqTrackingCopied
                              ? ' bg-emerald-50 font-semibold text-emerald-800 ring-1 ring-inset ring-emerald-400'
                              : matchesSearchCell(draft[it.id]?.tq_tracking_no, searchQuery)
                                ? ' bg-amber-50 font-semibold text-amber-950 ring-1 ring-inset ring-amber-400'
                                : ''
                          }${tqTrackingNo ? ' cursor-pointer focus:cursor-text' : ''}`}
                          value={draft[it.id]?.tq_tracking_no ?? ''}
                          onChange={(e) =>
                            setDraft((d) => ({ ...d, [it.id]: { ...d[it.id], tq_tracking_no: e.target.value } }))
                          }
                          onMouseDown={(e) => copyCodeIfFilled(e, it.id, 'tq_tracking_no', 'mã VC TQ')}
                          onBlur={() => saveField(order, it, 'tq_tracking_no')}
                          onKeyDown={(e) => onCellKey(e, 'tq_tracking_no', r)}
                          data-sheet-col="tq_tracking_no"
                          data-sheet-row={r}
                          placeholder={isVnOrder ? 'Kho VN' : 'YT…, SF…'}
                          disabled={busy}
                          title={
                            isTqTrackingCopied
                              ? 'Đã copy mã VC TQ'
                              : tqTrackingNo
                                ? `Bấm để copy: ${tqTrackingNo}`
                                : isVnOrder
                                  ? 'Đơn đang ở Kho VN — nhập mã sẽ hỏi chuyển sang Đặt TQ trước'
                                  : undefined
                          }
                          aria-label={`Mã vận chuyển TQ — ${order.order_code} — ${it.product_name}${tqTrackingNo ? ' — bấm để copy' : ''}`}
                        />
                          {onSearchCode ? (
                            <FilterIconButton
                              active={isSearchingCode(it.tq_tracking_no)}
                              disabled={!(it.tq_tracking_no || '').trim()}
                              what={`mã VC${(it.tq_tracking_no || '').trim() ? ` «${(it.tq_tracking_no || '').trim()}»` : ''}`}
                              onClick={() => onSearchCode((it.tq_tracking_no || '').trim())}
                            />
                          ) : null}
                        </div>
                      </td>
                      <td className={`${td} w-[8.2rem] ${packingGroup ? packingGroup.color.bar : ''}`}>
                        <div className="flex items-center gap-1">
                          <span
                            className={`inline-flex shrink-0 items-center gap-1 rounded border px-1 py-0.5 text-[11px] leading-tight ${badge.cls}`}
                          >
                            {badge.code != null ? (
                              <span className={`inline-flex h-4 min-w-[1rem] items-center justify-center rounded px-1 font-mono text-[10px] font-bold ${badge.numCls}`}>
                                {badge.code}
                              </span>
                            ) : null}
                            <span>{badge.label}</span>
                          </span>
                          <input
                            type="text"
                            inputMode="numeric"
                            value={codeDraft[it.id] ?? ''}
                            onChange={(e) => setCodeDraft((d) => ({ ...d, [it.id]: e.target.value }))}
                            onBlur={() => void applyQuickCodes(order, it, ii === 0)}
                            onKeyDown={(e) => onCellKey(e, 'status_code', r)}
                            data-sheet-col="status_code"
                            data-sheet-row={r}
                            placeholder="Số"
                            disabled={busy}
                            title={codeLegend}
                            aria-label={`Nhập mã trạng thái/tag — ${order.order_code} — ${it.product_name}`}
                            className="w-8 rounded border border-gray-300 bg-white px-1 py-0.5 text-center font-mono text-[11px] focus:border-[#ea580c] focus:outline-none focus:ring-1 focus:ring-[#ea580c] disabled:opacity-50"
                          />
                        </div>
                        {renderTagChips(it.id, it, ii === 0)}
                      </td>
                      {ii === 0 ? (
                        <>
                          {weightCell}
                          {dueCell}
                        </>
                      ) : null}
                    </tr>
                  );
                })}
              </Fragment>
            );
          })}
        </tbody>
      </table>
      {hoveredCustomer ? (
        <div
          role="dialog"
          aria-label={`Thông tin khách đơn ${hoveredCustomer.order.order_code}`}
          style={{ top: hoveredCustomer.top, left: hoveredCustomer.left }}
          onMouseEnter={cancelHideCustomer}
          onMouseLeave={scheduleHideCustomer}
          className="fixed z-50 w-72 select-text rounded-lg border border-gray-700 bg-gray-900 px-3 py-2.5 text-xs text-white shadow-xl"
        >
          <div className="flex items-start justify-between gap-2">
            <p className="font-semibold text-white">{hoveredCustomer.order.customer_name}</p>
            <button
              type="button"
              onClick={() =>
                void handleCopyCustomer(
                  `name-${hoveredCustomer.order.id}`,
                  hoveredCustomer.order.customer_name,
                  'tên khách',
                )
              }
              className="shrink-0 rounded px-1.5 py-0.5 text-[10px] text-gray-300 hover:bg-gray-800 hover:text-white"
            >
              {copiedCustomerField === `name-${hoveredCustomer.order.id}` ? '✓ Đã copy' : 'Copy'}
            </button>
          </div>
          <div className="mt-1 flex items-center justify-between gap-2">
            <p className="font-mono text-amber-300">{hoveredCustomer.order.customer_phone}</p>
            <button
              type="button"
              onClick={() =>
                void handleCopyCustomer(
                  `phone-${hoveredCustomer.order.id}`,
                  hoveredCustomer.order.customer_phone,
                  'SĐT khách',
                )
              }
              className="shrink-0 rounded px-1.5 py-0.5 text-[10px] text-amber-200 hover:bg-gray-800 hover:text-amber-100"
            >
              {copiedCustomerField === `phone-${hoveredCustomer.order.id}` ? '✓ Đã copy' : 'Copy SĐT'}
            </button>
          </div>
          {hoveredCustomer.order.customer_address ? (
            <div className="mt-1.5 flex items-start justify-between gap-2">
              <p className="text-[11px] leading-snug text-gray-300">
                {hoveredCustomer.order.customer_address}
              </p>
              <button
                type="button"
                onClick={() =>
                  void handleCopyCustomer(
                    `addr-${hoveredCustomer.order.id}`,
                    hoveredCustomer.order.customer_address || '',
                    'địa chỉ',
                  )
                }
                className="shrink-0 rounded px-1.5 py-0.5 text-[10px] text-gray-300 hover:bg-gray-800 hover:text-white"
              >
                {copiedCustomerField === `addr-${hoveredCustomer.order.id}` ? '✓ Đã copy' : 'Copy'}
              </button>
            </div>
          ) : null}
          <div className="mt-2 flex items-center justify-between gap-2 border-t border-gray-700 pt-1.5 text-[10px]">
            <span className="text-gray-400">Bấm mã đơn mở chi tiết</span>
            <button
              type="button"
              onClick={() => {
                const full = [
                  hoveredCustomer.order.customer_name,
                  hoveredCustomer.order.customer_phone,
                  hoveredCustomer.order.customer_address,
                ]
                  .filter(Boolean)
                  .join('\n');
                void handleCopyCustomer(`all-${hoveredCustomer.order.id}`, full, 'toàn bộ thông tin khách');
              }}
              className="rounded bg-gray-800 px-2 py-0.5 font-medium text-white hover:bg-[#ea580c]"
            >
              {copiedCustomerField === `all-${hoveredCustomer.order.id}` ? '✓ Đã copy hết' : 'Copy tất cả'}
            </button>
          </div>
        </div>
      ) : null}
      {hoveredDetail ? (
        <div
          role="dialog"
          aria-label={hoveredDetail.title}
          style={{ top: hoveredDetail.top, left: hoveredDetail.left }}
          onMouseEnter={cancelHideDetail}
          onMouseLeave={scheduleHideDetail}
          className="fixed z-50 w-72 select-text rounded-lg border border-gray-700 bg-gray-900 px-3 py-2.5 text-xs text-white shadow-xl"
        >
          <div className="flex items-start justify-between gap-2">
            <p className="text-[11px] font-semibold text-amber-300">
              {hoveredDetail.title}
              {hoveredDetail.subtitle ? (
                <span className="ml-1 font-mono text-[10px] font-normal text-gray-400">
                  {hoveredDetail.subtitle}
                </span>
              ) : null}
            </p>
            <button
              type="button"
              onClick={() =>
                void handleCopyCustomer(
                  hoveredDetail.copyKey,
                  hoveredDetail.text,
                  hoveredDetail.copyLabel,
                )
              }
              className="shrink-0 rounded px-1.5 py-0.5 text-[10px] text-gray-300 hover:bg-gray-800 hover:text-white"
            >
              {copiedCustomerField === hoveredDetail.copyKey ? '✓ Đã copy' : 'Copy'}
            </button>
          </div>
          <p className="mt-1.5 max-h-60 overflow-y-auto whitespace-pre-wrap break-words text-xs leading-relaxed text-gray-100">
            {hoveredDetail.text}
          </p>
          {hoveredDetail.kind === 'note' ? (
            <div className="mt-2 border-t border-gray-700 pt-1.5 text-[10px] text-gray-400">
              Bấm vào ô ghi chú để chỉnh sửa
            </div>
          ) : null}
        </div>
      ) : null}
      {editingNote ? (
        <div
          ref={noteEditorRef}
          role="dialog"
          aria-label={`Ghi chú admin đơn ${editingNote.order.order_code}`}
          style={{ top: editingNote.top, left: editingNote.left }}
          className="fixed z-50 w-72 rounded-lg border-2 border-[#ea580c] bg-white p-2.5 text-xs shadow-2xl"
        >
          <div className="mb-1.5 flex items-center justify-between gap-2">
            <span className="font-semibold text-gray-800">
              Ghi chú đơn{' '}
              <span className="font-mono text-[#ea580c]">{editingNote.order.order_code}</span>
            </span>
            <span className="text-[10px] text-gray-400">Admin nội bộ</span>
          </div>
          <textarea
            ref={noteTextareaRef}
            rows={3}
            maxLength={2000}
            value={editingNote.value}
            onChange={(e) =>
              setEditingNote((cur) => (cur ? { ...cur, value: e.target.value } : null))
            }
            onKeyDown={(e) => {
              if (e.key === 'Escape') {
                e.preventDefault();
                closeNoteEditor();
                return;
              }
              if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
                e.preventDefault();
                void saveEditingNote();
              }
            }}
            placeholder="Nhập nội dung chú ý của admin cho đơn này…"
            className="w-full resize-y rounded border border-gray-300 bg-amber-50/40 px-2 py-1.5 text-xs leading-relaxed text-gray-900 focus:border-[#ea580c] focus:bg-white focus:outline-none focus:ring-1 focus:ring-[#ea580c]"
          />
          <div className="mt-1.5 flex items-center justify-between gap-2">
            <span className="text-[10px] text-gray-400">Enter lưu · Shift+Enter xuống dòng</span>
            <div className="flex items-center gap-1">
              {(editingNote.order.purchase_note || '').trim() ? (
                <button
                  type="button"
                  onMouseDown={(e) => e.preventDefault()}
                  onClick={() => void saveEditingNote('')}
                  className="rounded px-2 py-1 text-[11px] font-medium text-red-600 hover:bg-red-50"
                >
                  Xoá
                </button>
              ) : null}
              <button
                type="button"
                onMouseDown={(e) => e.preventDefault()}
                onClick={closeNoteEditor}
                className="rounded px-2 py-1 text-[11px] text-gray-600 hover:bg-gray-100"
              >
                Huỷ
              </button>
              <button
                type="button"
                onMouseDown={(e) => e.preventDefault()}
                onClick={() => void saveEditingNote()}
                className="rounded bg-[#ea580c] px-2.5 py-1 text-[11px] font-semibold text-white hover:bg-[#c2410c]"
              >
                Lưu
              </button>
            </div>
          </div>
        </div>
      ) : null}
      {hoveredSize ? (
        <div
          role="tooltip"
          style={{
            top: hoveredSize.top,
            left: hoveredSize.left,
            transform: hoveredSize.above ? 'translate(-50%, -100%)' : 'translate(-50%, 0)',
          }}
          className="pointer-events-none fixed z-50 max-w-[280px] break-words rounded-md border border-gray-700 bg-gray-900 px-2.5 py-1.5 text-xs leading-snug text-white shadow-lg"
        >
          {hoveredSize.text}
        </div>
      ) : null}
      {sourceSwitchPrompt ? (
        <div
          role="presentation"
          className="fixed inset-0 z-[80] flex items-center justify-center bg-black/45 p-3"
          onClick={() => {
            if (!sourceSwitchBusy) setSourceSwitchPrompt(null);
          }}
        >
          <div
            role="dialog"
            aria-modal="true"
            aria-labelledby="source-switch-title"
            onClick={(e) => e.stopPropagation()}
            className="w-full max-w-md rounded-xl border border-gray-200 bg-white p-4 shadow-2xl"
          >
            {(() => {
              const { order, action } = sourceSwitchPrompt;
              const isManual = action.kind === 'manual_switch';
              const targetIsChina = isManual ? action.targetSource === 'china' : true;
              const hasChina = orderHasChinaSignals(order);
              return (
                <>
                  <div className="flex items-start justify-between gap-2">
                    <h3 id="source-switch-title" className="text-sm font-bold text-gray-900">
                      {isManual
                        ? `Đổi nguồn kho đơn ${order.order_code}`
                        : `Đơn ${order.order_code} đang ở «Kho VN»`}
                    </h3>
                    <button
                      type="button"
                      disabled={sourceSwitchBusy}
                      onClick={() => setSourceSwitchPrompt(null)}
                      aria-label="Đóng"
                      className="rounded px-1.5 text-lg leading-none text-gray-400 hover:bg-gray-100 hover:text-gray-700 disabled:opacity-40"
                    >
                      ×
                    </button>
                  </div>

                  {isManual ? (
                    <p className="mt-2 text-xs leading-relaxed text-gray-700">
                      Chuyển đơn <strong className="font-mono">{order.order_code}</strong> từ{' '}
                      <strong>{targetIsChina ? 'Kho VN' : 'Đặt TQ'}</strong> sang{' '}
                      <strong>{targetIsChina ? 'Đặt TQ' : 'Kho VN'}</strong>? Lịch trình vận chuyển sẽ
                      được đồng bộ lại và lưu vào lịch sử sửa đơn.
                    </p>
                  ) : (
                    <p className="mt-2 text-xs leading-relaxed text-gray-700">
                      Đơn đang ở nguồn <strong>Kho VN</strong> nên không thể cập nhật{' '}
                      <strong>{action.label}</strong> (thuộc luồng đặt hàng TQ). Bạn cần đổi nguồn
                      đơn sang <strong>Đặt TQ</strong> trước để đơn hiện đúng trong các mục đặt hàng
                      TQ và bộ lọc ngày.
                    </p>
                  )}

                  {targetIsChina && hasChina ? (
                    <p className="mt-2 rounded-md border border-amber-200 bg-amber-50 px-2.5 py-1.5 text-[11px] text-amber-900">
                      Phát hiện đơn có sản phẩm link 1688/Taobao hoặc Shop TQ — chuyển sang{' '}
                      <strong>Đặt TQ</strong> để quản lý đúng luồng.
                    </p>
                  ) : null}

                  {!targetIsChina && hasChina ? (
                    <p className="mt-2 rounded-md border border-amber-200 bg-amber-50 px-2.5 py-1.5 text-[11px] text-amber-900">
                      Lưu ý: Đơn này đang có sản phẩm link 1688/Taobao hoặc Shop TQ. Nếu chuyển sang{' '}
                      <strong>Kho VN</strong>, đơn sẽ rời khỏi mục «Chưa đặt hàng» / «Đã đặt».
                    </p>
                  ) : null}

                  <div className="mt-4 flex flex-wrap items-center justify-end gap-2">
                    <button
                      type="button"
                      disabled={sourceSwitchBusy}
                      onClick={() => setSourceSwitchPrompt(null)}
                      className="rounded-lg border border-gray-300 bg-white px-3 py-1.5 text-xs font-medium text-gray-700 hover:bg-gray-50 disabled:opacity-50"
                    >
                      Huỷ
                    </button>
                    <button
                      type="button"
                      disabled={sourceSwitchBusy}
                      onClick={() => {
                        setSourceSwitchPrompt(null);
                        (onOpenOrderEdit ?? onOpenOrder)(order);
                      }}
                      className="rounded-lg border border-gray-300 bg-white px-3 py-1.5 text-xs font-medium text-gray-800 hover:bg-gray-50 disabled:opacity-50"
                    >
                      Mở Sửa đơn
                    </button>
                    <button
                      type="button"
                      disabled={sourceSwitchBusy}
                      onClick={() => void handleConfirmSourceSwitch()}
                      className="rounded-lg bg-[#ea580c] px-3 py-1.5 text-xs font-semibold text-white hover:bg-[#c2410c] disabled:opacity-50"
                    >
                      {sourceSwitchBusy
                        ? 'Đang xử lý…'
                        : action.kind === 'quick_code'
                          ? `Đổi sang Đặt TQ & cập nhật`
                          : action.kind === 'field'
                            ? `Đổi sang Đặt TQ & lưu`
                            : targetIsChina
                              ? 'Đổi sang Đặt TQ'
                              : 'Đổi sang Kho VN'}
                    </button>
                  </div>
                </>
              );
            })()}
          </div>
        </div>
      ) : null}
      {typedConfirm ? (
        <TypedConfirmModal
          title={typedConfirm.prompt.title}
          orderCode={typedConfirm.orderCode}
          itemLabel={typedConfirm.itemLabel}
          summary={typedConfirm.prompt.summary}
          warning={typedConfirm.prompt.warning}
          confirmButtonLabel={typedConfirm.confirmButtonLabel}
          busy={typedConfirmBusy}
          onConfirm={handleRunTypedConfirm}
          onCancel={handleCancelTypedConfirm}
        />
      ) : null}
    </div>
  );
}

/** Màu tag: tag mặc định có màu riêng, tag tự thêm màu tím. */
export function tagColorClass(tag: string): string {
  const k = tag.trim().toLowerCase();
  if (k === 'đã mua') return 'bg-blue-100 text-blue-800';
  if (k === 'đã gửi') return 'bg-green-100 text-green-800';
  if (k === 'hết hàng' || k === 'chưa đủ thông tin') return 'bg-red-100 text-red-700';
  if (k === 'sửa cod') return 'bg-amber-100 text-amber-800';
  return 'bg-violet-100 text-violet-800';
}

function tagNumColorClass(tag: string): string {
  const k = tag.trim().toLowerCase();
  if (k === 'đã mua') return 'bg-blue-600 text-white';
  if (k === 'đã gửi') return 'bg-green-600 text-white';
  if (k === 'hết hàng' || k === 'chưa đủ thông tin') return 'bg-red-600 text-white';
  if (k === 'sửa cod') return 'bg-amber-600 text-white';
  return 'bg-violet-600 text-white';
}
