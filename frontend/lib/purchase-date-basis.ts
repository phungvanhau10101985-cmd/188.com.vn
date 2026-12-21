import type { AdminOrderItem, PurchaseStage } from '@/lib/admin-api';

/**
 * Quản lý đơn đặt & gửi: bộ lọc ngày lọc theo NGÀY ADMIN NHẬP DỮ LIỆU của từng mục
 * (bấm «Đã đặt», nhập mã VC, gắn tag…), không theo ngày khách đặt đơn.
 * Giữ khớp với backend `purchase_flow.DATE_BASIS_LABELS` / `STAGE_DATE_BASIS`.
 */
export const DATE_BASIS_LABELS: Record<string, string> = {
  confirmed: 'Ngày vào hàng chờ (xác nhận cọc / đơn)',
  purchased: 'Ngày bấm «Đã đặt»',
  tq_order: 'Ngày nhập mã đơn TQ',
  tq_tracking: 'Ngày nhập mã VC TQ',
  received_full: 'Ngày hàng về đủ',
  shipped: 'Ngày gửi EMS',
  out_of_stock: 'Ngày báo hết hàng',
  returned: 'Ngày xác nhận hoàn',
};

export const DEFAULT_DATE_BASIS = 'confirmed';

export const STAGE_DATE_BASIS: Record<PurchaseStage | 'all', string> = {
  all: 'confirmed',
  all_orders: 'confirmed',
  need_purchase: 'confirmed',
  no_tq_order: 'purchased',
  purchased: 'purchased',
  no_tracking: 'purchased',
  waiting_arrival: 'purchased',
  has_tq_order: 'tq_order',
  has_tracking: 'tq_tracking',
  ready_to_ship: 'received_full',
  shipped: 'shipped',
  out_of_stock: 'out_of_stock',
  returned: 'returned',
};

/** Mốc theo từng dòng sản phẩm → chỉ hiện các SP có thao tác trong khoảng ngày. */
const ITEM_DATE_BASIS_FIELDS: Record<string, keyof AdminOrderItem> = {
  purchased: 'purchased_at',
  tq_order: 'tq_order_at',
  tq_tracking: 'tq_tracking_at',
  out_of_stock: 'out_of_stock_at',
};

const TAG_PREFIX = 'tag:';

export function tagDateBasis(tag: string): string {
  return `${TAG_PREFIX}${tag}`;
}

/** Khoá bộ lọc dạng `stage:<key>` hoặc `tag:<tên>` → mốc ngày tương ứng. */
export function dateBasisForFilterKey(key: string): string {
  if (key.startsWith('stage:')) {
    const stage = key.slice('stage:'.length) as PurchaseStage;
    return STAGE_DATE_BASIS[stage] ?? DEFAULT_DATE_BASIS;
  }
  if (key.startsWith(TAG_PREFIX)) return key;
  return DEFAULT_DATE_BASIS;
}

export function dateBasisLabel(basis: string): string {
  if (basis.startsWith(TAG_PREFIX)) return `Ngày gắn tag «${basis.slice(TAG_PREFIX.length)}»`;
  return DATE_BASIS_LABELS[basis] ?? basis;
}

export function isItemLevelDateBasis(basis?: string | null): boolean {
  return !!basis && basis in ITEM_DATE_BASIS_FIELDS;
}

export type DateBasisFilter = { basis: string; fromMs: number | null; toMs: number | null };

export function itemMatchesDateBasis(it: AdminOrderItem, filter: DateBasisFilter): boolean {
  const field = ITEM_DATE_BASIS_FIELDS[filter.basis];
  if (!field) return true;
  const raw = it[field];
  if (typeof raw !== 'string' || !raw) return false;
  const t = Date.parse(raw);
  if (!Number.isFinite(t)) return false;
  if (filter.fromMs != null && t < filter.fromMs) return false;
  if (filter.toMs != null && t > filter.toMs) return false;
  return true;
}
