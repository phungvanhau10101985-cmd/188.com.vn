/**
 * Luật chặn gõ mã số chồng chéo trên bảng «Quản lý đơn đặt và gửi»:
 * trạng thái đang có mâu thuẫn với mã vừa gõ → trả về lý do, hợp lệ → null.
 */
import type { AdminOrder, AdminOrderItem, PurchaseStage } from './admin-api';

export const PACKING_TAG_NAME = 'Đang đóng hàng';
export const PACKING_TAG_KEY = PACKING_TAG_NAME.toLowerCase();

type QuickEntry =
  | { kind: 'stage'; stage: PurchaseStage; label: string }
  | { kind: 'tag'; tag: string; label: string };

type OrderState = Pick<
  AdminOrder,
  'order_code' | 'status' | 'shipped_at' | 'tracking_number' | 'admin_tags'
> & { items: Pick<AdminOrderItem, 'purchase_status' | 'packing_at'>[] };

type ItemState = Pick<AdminOrderItem, 'purchase_status' | 'packing_at'>;

const ITEM_STATUS_LABELS: Record<string, string> = {
  out_of_stock: 'Hết hàng',
  defect: 'Hàng lỗi',
  cancelled: 'Khách huỷ',
};

/** Các mã không đi chung với «Đang đóng hàng» trong cùng một lần gõ. */
const STAGES_AGAINST_PACKING: ReadonlySet<PurchaseStage> = new Set<PurchaseStage>([
  'need_purchase',
  'shipped',
  'out_of_stock',
  'returned',
]);

/** Các mã kéo dòng đang đóng gói lùi về trước bước hàng về. */
const STAGES_BEFORE_ARRIVAL: ReadonlySet<PurchaseStage> = new Set<PurchaseStage>([
  'purchased',
  'no_tracking',
  'waiting_arrival',
]);

/** Đơn đang hiện nhãn «Đã gửi» (đơn hoàn không tính). */
export function isOrderShipped(order: Pick<AdminOrder, 'status' | 'shipped_at' | 'tracking_number'>): boolean {
  if (order.status === 'returned') return false;
  return (
    ['shipping', 'delivered', 'completed'].includes(order.status) ||
    Boolean(order.shipped_at) ||
    Boolean(order.tracking_number)
  );
}

export function getQuickCodeConflict(
  order: OrderState,
  item: ItemState | null,
  entries: QuickEntry[],
  resetToUnpurchased: boolean,
): string | null {
  // Mã 0 = về «Chưa đặt»
  const stages = new Map<PurchaseStage, string>();
  if (resetToUnpurchased) stages.set('need_purchase', 'Chưa đặt');
  let packing = false;
  for (const e of entries) {
    if (e.kind === 'stage') {
      if (!stages.has(e.stage)) stages.set(e.stage, e.label);
    } else if (e.tag.trim().toLowerCase() === PACKING_TAG_KEY) {
      packing = true;
    }
  }

  const stageLabels = [...stages.values()];
  if (stageLabels.length > 1) {
    return `Không gõ chung «${stageLabels[0]}» với «${stageLabels[1]}» — mỗi lần chỉ một trạng thái`;
  }
  const [stage, stageLabel] = [...stages.entries()][0] ?? [null, ''];
  if (packing && stage && STAGES_AGAINST_PACKING.has(stage)) {
    return `Không gõ chung «${PACKING_TAG_NAME}» với «${stageLabel}»`;
  }

  if (isOrderShipped(order)) {
    if (packing) return `Đơn ${order.order_code} đã gửi — không gõ «${PACKING_TAG_NAME}» được`;
    if (stage && stage !== 'shipped' && stage !== 'returned') {
      return `Đơn ${order.order_code} đã gửi — không chuyển về «${stageLabel}» được`;
    }
    return null;
  }

  if (order.status === 'returned') {
    return packing ? `Đơn ${order.order_code} đã hoàn — không gõ «${PACKING_TAG_NAME}» được` : null;
  }
  if (stage === 'returned') {
    return `Đơn ${order.order_code} chưa gửi — không gõ «${stageLabel}» được`;
  }

  const itemStatusLabel = ITEM_STATUS_LABELS[item?.purchase_status || ''];
  if (packing && itemStatusLabel) {
    return `Sản phẩm đang là «${itemStatusLabel}» — không gõ «${PACKING_TAG_NAME}» được`;
  }
  if (
    stage === 'shipped' &&
    order.items.length > 0 &&
    order.items.every((x) => Boolean(ITEM_STATUS_LABELS[x.purchase_status || '']))
  ) {
    return `Đơn ${order.order_code} không còn sản phẩm nào để gửi — không gõ «${stageLabel}» được`;
  }
  if (stage && STAGES_BEFORE_ARRIVAL.has(stage) && item?.packing_at) {
    return `Sản phẩm đang đóng hàng — bấm × gỡ «${PACKING_TAG_NAME}» trước khi gõ «${stageLabel}»`;
  }
  return null;
}
