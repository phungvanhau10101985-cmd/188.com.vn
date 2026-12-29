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
> & {
  fulfillment_source?: string | null;
  items: Pick<AdminOrderItem, 'purchase_status' | 'packing_at'>[];
};

type ItemState = Pick<AdminOrderItem, 'purchase_status' | 'packing_at'>;

export type ItemConfirmState = Pick<
  AdminOrderItem,
  'purchase_status' | 'packing_at' | 'purchased_at' | 'received_at' | 'tq_order_no' | 'tq_tracking_no'
>;

export type StatusConfirmPrompt = {
  title: string;
  summary: string;
  warning?: string;
};

/** Từ khoá bắt buộc gõ đầy đủ trong popup xác nhận khi sửa/xoá trạng thái đã nhập. */
export const TYPED_CONFIRM_PHRASE = 'xác nhận';

/** Chuẩn hoá chuỗi người dùng gõ trong popup xác nhận (không phân biệt hoa/thường, gộp khoảng trắng). */
export function isTypedConfirmationValid(input: string): boolean {
  return (input || '').trim().replace(/\s+/g, ' ').toLowerCase() === TYPED_CONFIRM_PHRASE;
}

const ITEM_STATUS_LABELS: Record<string, string> = {
  out_of_stock: 'Hết hàng',
  defect: 'Hàng lỗi',
  cancelled: 'Khách huỷ',
};

/** Các giai đoạn chỉ dành cho đơn Đặt TQ — đơn Kho VN phải đổi nguồn sang Đặt TQ trước. */
export const CHINA_ONLY_STAGES: ReadonlySet<PurchaseStage> = new Set<PurchaseStage>([
  'need_purchase',
  'purchased',
  'no_tracking',
  'waiting_arrival',
  'ready_to_ship',
]);

const CHINA_URL_RE = /(?:^|[./])(1688|taobao|tmall)\.com\b/i;

export function isVietnamOrder(order: { fulfillment_source?: string | null }): boolean {
  return (order.fulfillment_source || '').trim().toLowerCase() === 'vietnam';
}

export function isChinaSourceUrl(url?: string | null): boolean {
  return Boolean(url && CHINA_URL_RE.test(url.trim()));
}

export function orderHasChinaSignals(
  order: { items?: Pick<AdminOrderItem, 'product_url' | 'shop_name_chinese' | 'is_warehouse_item'>[] },
): boolean {
  return (order.items || []).some(
    (it) =>
      !it.is_warehouse_item &&
      (isChinaSourceUrl(it.product_url) || Boolean((it.shop_name_chinese || '').trim())),
  );
}

/** Nếu đơn Kho VN đang bị gõ mã thuộc luồng đặt hàng TQ → trả về nhãn giai đoạn đó, ngược lại null. */
export function getVietnamChinaFlowStageLabel(
  order: { fulfillment_source?: string | null },
  entries: QuickEntry[],
  resetToUnpurchased: boolean,
): string | null {
  if (!isVietnamOrder(order)) return null;
  if (resetToUnpurchased) return 'Chưa đặt';
  for (const e of entries) {
    if (e.kind === 'stage' && CHINA_ONLY_STAGES.has(e.stage)) {
      return e.label;
    }
  }
  return null;
}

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

  if (isVietnamOrder(order) && stage && CHINA_ONLY_STAGES.has(stage)) {
    return `Đơn ${order.order_code} đang ở nguồn «Kho VN» — không bấm «${stageLabel}» được. Hãy sửa nguồn kho đơn sang «Đặt TQ» trước.`;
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

/**
 * Kiểm tra thao tác bấm số trạng thái/tag có đang gỡ bỏ, sửa đổi hoặc nhập lại trạng thái đã có không.
 * - Trả về null nếu là đánh dấu mới / tiến tới bước tiếp theo bình thường (lưu ngay, không làm phiền).
 * - Trả về nội dung popup yêu cầu gõ «xác nhận» nếu đang gỡ bỏ, lùi, đổi chéo hoặc nhập lại số đã bấm.
 */
export function getQuickCodeConfirmPrompt(
  order: OrderState,
  item: ItemConfirmState | null,
  entries: QuickEntry[],
  resetToUnpurchased: boolean,
  isItemCurrentlyPacking = Boolean(item?.packing_at),
): StatusConfirmPrompt | null {
  const itemStatus = (item?.purchase_status || '').trim();
  const itemStatusLabel = ITEM_STATUS_LABELS[itemStatus] || '';
  const hasPurchased = Boolean(item?.purchased_at || (item?.tq_order_no || '').trim());
  const hasReceived = Boolean(item?.received_at);
  const isShipped = isOrderShipped(order);
  const isReturned = order.status === 'returned';

  const currentStageLabel =
    itemStatusLabel ||
    (isReturned ? 'Đơn hoàn' : null) ||
    (isShipped ? 'Đã gửi' : null) ||
    (hasReceived ? 'Về kho' : null) ||
    (hasPurchased ? 'Đã đặt' : null);

  const stageEntry = entries.find((e): e is Extract<QuickEntry, { kind: 'stage' }> => e.kind === 'stage');
  const stage: PurchaseStage | null = resetToUnpurchased ? 'need_purchase' : stageEntry?.stage ?? null;
  const targetLabel = resetToUnpurchased ? 'Chưa đặt' : stageEntry?.label ?? '';

  if (stage === 'need_purchase') {
    if (currentStageLabel || isItemCurrentlyPacking) {
      const fromText = [currentStageLabel, isItemCurrentlyPacking ? PACKING_TAG_NAME : null]
        .filter(Boolean)
        .join(' + ');
      return {
        title: 'Xác nhận gỡ trạng thái về «Chưa đặt»',
        summary: `Dòng này đang ở trạng thái «${fromText}». Bạn muốn gỡ bỏ và đưa về «Chưa đặt»?`,
        warning: hasPurchased
          ? 'Cảnh báo: Gỡ trạng thái «Đã đặt» sẽ xoá mốc ngày đặt gốc. Nếu bạn bấm lại số «Đã đặt» sau đó, ngày đặt sẽ bị nhảy sang ngày hôm nay.'
          : undefined,
      };
    }
  } else if (stage === 'purchased' || stage === 'waiting_arrival' || stage === 'no_tracking') {
    if (currentStageLabel) {
      const clearTrackingWarn =
        stage === 'no_tracking' && (item?.tq_tracking_no || '').trim()
          ? ` Mã vận chuyển TQ hiện tại («${(item?.tq_tracking_no || '').trim()}») sẽ bị xoá.`
          : '';
      if (hasPurchased && !hasReceived && !itemStatus && !isReturned) {
        return {
          title: `Xác nhận nhập lại trạng thái «${targetLabel}»`,
          summary: `Sản phẩm này đã được đánh dấu «Đã đặt» trước đó. Bạn có chắc muốn nhập lại mã «${targetLabel}»?`,
          warning: clearTrackingWarn ? clearTrackingWarn.trim() : undefined,
        };
      }
      if (hasReceived && !itemStatus && !isReturned) {
        return {
          title: `Xác nhận lùi trạng thái từ «Về kho» về «${targetLabel}»`,
          summary: `Sản phẩm đang ở trạng thái «Về kho». Đổi sang «${targetLabel}» sẽ gỡ dấu đã về kho.`,
          warning: `Mốc «Về kho» hiện tại sẽ bị xoá.${clearTrackingWarn}`,
        };
      }
      return {
        title: `Xác nhận sửa trạng thái sang «${targetLabel}»`,
        summary: `Sản phẩm đang ở trạng thái «${currentStageLabel}». Bạn có chắc muốn đổi sang «${targetLabel}»?`,
        warning: clearTrackingWarn ? clearTrackingWarn.trim() : undefined,
      };
    }
  } else if (stage === 'ready_to_ship') {
    if (hasReceived && !itemStatus && !isReturned) {
      return {
        title: `Xác nhận nhập lại trạng thái «${targetLabel}»`,
        summary: `Sản phẩm này đã được đánh dấu «Về kho» trước đó. Bạn có chắc muốn nhập lại mã «${targetLabel}»?`,
      };
    }
    if (itemStatusLabel || isReturned) {
      return {
        title: `Xác nhận sửa trạng thái sang «${targetLabel}»`,
        summary: `Sản phẩm đang ở trạng thái «${currentStageLabel}». Bạn có chắc muốn đổi sang «${targetLabel}»?`,
      };
    }
  } else if (stage === 'out_of_stock') {
    if (currentStageLabel || isItemCurrentlyPacking) {
      const fromText = [currentStageLabel, isItemCurrentlyPacking ? PACKING_TAG_NAME : null]
        .filter(Boolean)
        .join(' + ');
      const isSame = itemStatus === 'out_of_stock' && !isItemCurrentlyPacking;
      return {
        title: isSame
          ? `Xác nhận nhập lại trạng thái «${targetLabel}»`
          : `Xác nhận đổi trạng thái sang «${targetLabel}»`,
        summary: isSame
          ? `Sản phẩm này đã ở trạng thái «Hết hàng». Bạn có chắc muốn nhập lại mã «${targetLabel}»?`
          : `Sản phẩm đang ở trạng thái «${fromText}». Bạn có chắc muốn chuyển sang «${targetLabel}»?`,
        warning:
          hasReceived || isItemCurrentlyPacking
            ? 'Lưu ý: Chuyển sang «Hết hàng» sẽ gỡ trạng thái đã về kho / đang đóng hàng và tính lại tổng tiền đơn.'
            : !isSame
              ? 'Lưu ý: Chuyển sang «Hết hàng» sẽ loại sản phẩm này khỏi tổng tiền đơn hàng.'
              : undefined,
      };
    }
  } else if (stage === 'shipped') {
    if (isShipped || isReturned) {
      return {
        title: isShipped
          ? `Xác nhận nhập lại trạng thái «${targetLabel}»`
          : `Xác nhận sửa trạng thái sang «${targetLabel}»`,
        summary: `Đơn ${order.order_code} đang ở trạng thái «${currentStageLabel}». Bạn có chắc muốn chuyển sang «${targetLabel}»?`,
      };
    }
  } else if (stage === 'returned') {
    if (isReturned || isShipped) {
      return {
        title: isReturned
          ? `Xác nhận nhập lại trạng thái «${targetLabel}»`
          : `Xác nhận chuyển đơn sang «${targetLabel}»`,
        summary: `Đơn ${order.order_code} đang ở trạng thái «${currentStageLabel}». Bạn có chắc muốn cập nhật sang «${targetLabel}»?`,
      };
    }
  }

  // Kiểm tra gõ lại mã tag đã gắn sẵn trên dòng / đơn
  const existingTagsLower = new Set((order.admin_tags || []).map((t) => t.trim().toLowerCase()));
  const duplicateTags: string[] = [];
  for (const e of entries) {
    if (e.kind !== 'tag') continue;
    const lower = e.tag.trim().toLowerCase();
    if (lower === PACKING_TAG_KEY) {
      if (isItemCurrentlyPacking) duplicateTags.push(PACKING_TAG_NAME);
    } else if (existingTagsLower.has(lower)) {
      duplicateTags.push(e.tag);
    }
  }
  if (duplicateTags.length > 0) {
    const labelList = duplicateTags.map((t) => `«${t}»`).join(', ');
    return {
      title: `Xác nhận nhập lại trạng thái ${labelList}`,
      summary: `Đơn ${order.order_code} đã có ${labelList} trước đó. Bạn có chắc muốn nhập lại không?`,
    };
  }

  return null;
}

/**
 * Kiểm tra khi sửa hoặc xoá ô Mã đơn TQ / Mã vận chuyển TQ đã có giá trị trước đó.
 * Ô đang trống mà nhập mới → null (lưu ngay). Ô đã có giá trị mà sửa hoặc xoá → yêu cầu gõ «xác nhận».
 */
export function getCodeFieldConfirmPrompt(
  field: 'tq_order_no' | 'tq_tracking_no',
  currentValue: string | null | undefined,
  nextValue: string | null | undefined,
): StatusConfirmPrompt | null {
  const prev = (currentValue || '').trim();
  const next = (nextValue || '').trim();
  if (!prev || prev === next) return null;

  const label = field === 'tq_order_no' ? 'Mã đơn TQ' : 'Mã vận chuyển TQ';
  if (!next) {
    return {
      title: `Xác nhận xoá ${label}`,
      summary: `Bạn đang xoá trắng ${label} đã lưu («${prev}»).`,
      warning:
        field === 'tq_order_no'
          ? 'Cảnh báo: Xoá Mã đơn TQ sẽ đồng thời xoá trạng thái & mốc ngày «Đã đặt» gốc. Nếu nhập lại sau này, ngày đặt sẽ nhảy sang ngày hôm nay!'
          : undefined,
    };
  }
  return {
    title: `Xác nhận sửa ${label}`,
    summary: `Đổi ${label} từ «${prev}» sang «${next}».`,
  };
}
