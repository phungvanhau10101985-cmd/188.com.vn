'use client';

import { useEffect, useState } from 'react';
import { adminOrderAPI, type AdminOrder, type AdminOrderItem } from '@/lib/admin-api';
import { resolveDisplayImageUrl } from '@/lib/cdn-url';
import { getCodeFieldConfirmPrompt, type StatusConfirmPrompt } from '@/lib/purchase-quick-codes';
import TypedConfirmModal from '@/components/admin/TypedConfirmModal';

type Props = {
  order: AdminOrder;
  /** Sau khi lưu: đơn đã cập nhật (để trang cha thay dòng / tải lại số đếm). */
  onChanged: (order: AdminOrder) => void;
  onError: (msg: string) => void;
};

const STATUS_OPTIONS: { value: string; label: string }[] = [
  { value: '', label: 'Bình thường' },
  { value: 'out_of_stock', label: 'Hết hàng' },
  { value: 'defect', label: 'Hàng lỗi' },
  { value: 'cancelled', label: 'Khách huỷ' },
];

const LATE_DAYS = 10;

function daysSince(iso?: string | null): number | null {
  if (!iso) return null;
  const t = Date.parse(iso);
  if (!Number.isFinite(t)) return null;
  return Math.max(0, Math.floor((Date.now() - t) / 86_400_000));
}

const cellInput =
  'w-full min-w-[9rem] rounded border border-gray-300 px-2 py-1 font-mono text-xs focus:border-[#ea580c] focus:outline-none focus:ring-1 focus:ring-[#ea580c]';

/**
 * Mua hàng TQ cho từng dòng của đơn: mã đơn 1688/Taobao, mã vận chuyển, trạng thái, đã về kho.
 * Lưu ngay khi rời ô / đổi lựa chọn — không cần bấm nút Lưu.
 */
export default function PurchaseItemsPanel({ order, onChanged, onError }: Props) {
  const [draft, setDraft] = useState<Record<number, { tq_order_no: string; tq_tracking_no: string }>>({});
  const [savingId, setSavingId] = useState<number | null>(null);
  const [bulkOrderNo, setBulkOrderNo] = useState('');
  const [typedConfirm, setTypedConfirm] = useState<{
    prompt: StatusConfirmPrompt;
    itemLabel?: string;
    confirmButtonLabel?: string;
    onConfirm: () => Promise<void>;
    onCancel?: () => void;
  } | null>(null);
  const [typedConfirmBusy, setTypedConfirmBusy] = useState(false);

  const itemLabel = (it: AdminOrderItem) => {
    const variant = [it.selected_color_name || it.selected_color, it.selected_size].filter(Boolean).join(' · ');
    return [it.product_name, variant].filter(Boolean).join(' — ');
  };

  const statusLabel = (val: string) =>
    STATUS_OPTIONS.find((o) => o.value === val)?.label || (val || 'Bình thường');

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

  useEffect(() => {
    const next: Record<number, { tq_order_no: string; tq_tracking_no: string }> = {};
    for (const it of order.items) {
      next[it.id] = { tq_order_no: it.tq_order_no || '', tq_tracking_no: it.tq_tracking_no || '' };
    }
    setDraft(next);
  }, [order]);

  const save = async (
    itemIds: number[],
    patch: { tq_order_no?: string; tq_tracking_no?: string; purchase_status?: string; received?: boolean },
  ) => {
    setSavingId(itemIds.length === 1 ? itemIds[0] : -1);
    try {
      const updated = await adminOrderAPI.updateItemsPurchase({ item_ids: itemIds, ...patch });
      const mine = updated.find((o) => o.id === order.id);
      if (mine) onChanged(mine);
    } catch (err) {
      onError(err instanceof Error ? err.message : 'Không lưu được');
    } finally {
      setSavingId(null);
    }
  };

  const saveField = (it: AdminOrderItem, field: 'tq_order_no' | 'tq_tracking_no') => {
    const val = (draft[it.id]?.[field] || '').trim();
    const prev = (it[field] || '').trim();
    if (val === prev) return;
    const confirmPrompt = getCodeFieldConfirmPrompt(field, prev, val);
    if (confirmPrompt) {
      setTypedConfirm({
        prompt: confirmPrompt,
        itemLabel: itemLabel(it),
        confirmButtonLabel: val ? 'Xác nhận sửa mã' : 'Xác nhận xoá mã',
        onConfirm: async () => {
          await save([it.id], { [field]: val });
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
    void save([it.id], { [field]: val });
  };

  const handleStatusChange = (it: AdminOrderItem, nextStatus: string) => {
    const prevStatus = (it.purchase_status || '').trim();
    if (nextStatus === prevStatus) return;
    const hasExistingState = Boolean(
      prevStatus || it.purchased_at || (it.tq_order_no || '').trim() || it.received_at || it.packing_at,
    );
    if (hasExistingState) {
      setTypedConfirm({
        prompt: {
          title: `Xác nhận đổi tình trạng sang «${statusLabel(nextStatus)}»`,
          summary: `Sản phẩm đang có trạng thái đã nhập (${prevStatus ? `«${statusLabel(prevStatus)}»` : it.received_at ? '«Về kho»' : '«Đã đặt»'}). Bạn có chắc muốn đổi sang «${statusLabel(nextStatus)}»?`,
          warning: ['out_of_stock', 'cancelled'].includes(nextStatus)
            ? 'Lưu ý: Chuyển sang trạng thái này sẽ gỡ trạng thái đang đóng hàng và tính lại tổng tiền đơn.'
            : undefined,
        },
        itemLabel: itemLabel(it),
        confirmButtonLabel: 'Xác nhận đổi',
        onConfirm: async () => {
          await save([it.id], { purchase_status: nextStatus });
        },
      });
      return;
    }
    void save([it.id], { purchase_status: nextStatus });
  };

  const handleReceivedToggle = (it: AdminOrderItem, nextReceived: boolean) => {
    if (!nextReceived && it.received_at) {
      setTypedConfirm({
        prompt: {
          title: 'Xác nhận bỏ đánh dấu «Đã về kho»',
          summary: 'Sản phẩm này đã được đánh dấu «Đã về kho». Bạn có chắc muốn gỡ bỏ không?',
          warning: 'Mốc ngày hàng về kho sẽ bị xoá.',
        },
        itemLabel: itemLabel(it),
        confirmButtonLabel: 'Xác nhận gỡ',
        onConfirm: async () => {
          await save([it.id], { received: false });
        },
      });
      return;
    }
    void save([it.id], { received: nextReceived });
  };

  const unpurchased = order.items.filter(
    (it) => !it.tq_order_no && !['out_of_stock', 'cancelled'].includes(it.purchase_status || ''),
  );

  return (
    <div className="rounded-lg border border-orange-200 bg-orange-50/40 p-3">
      {unpurchased.length > 1 ? (
        <div className="mb-2 flex flex-wrap items-center gap-2 text-xs">
          <span className="text-gray-700">Cùng 1 đơn 1688 cho {unpurchased.length} dòng chưa đặt:</span>
          <input
            className={`${cellInput} max-w-[16rem]`}
            value={bulkOrderNo}
            onChange={(e) => setBulkOrderNo(e.target.value)}
            placeholder="Mã đơn TQ"
          />
          <button
            type="button"
            disabled={!bulkOrderNo.trim() || savingId !== null}
            onClick={() => {
              void save(
                unpurchased.map((it) => it.id),
                { tq_order_no: bulkOrderNo.trim() },
              );
              setBulkOrderNo('');
            }}
            className="rounded bg-[#ea580c] px-2.5 py-1 font-medium text-white hover:bg-[#c2410c] disabled:opacity-50"
          >
            Áp dụng
          </button>
        </div>
      ) : null}
      <div className="overflow-x-auto">
        <table className="w-full text-left text-xs">
          <thead className="text-gray-500">
            <tr>
              <th className="py-1 pr-2 font-medium">Sản phẩm</th>
              <th className="py-1 pr-2 font-medium">Mã đơn TQ</th>
              <th className="py-1 pr-2 font-medium">Mã vận chuyển TQ</th>
              <th className="py-1 pr-2 font-medium">Tình trạng</th>
              <th className="py-1 font-medium">Đã về kho</th>
            </tr>
          </thead>
          <tbody>
            {order.items.map((it) => {
              const inactive = ['out_of_stock', 'cancelled'].includes(it.purchase_status || '');
              const waitDays = it.tq_order_no && !it.received_at ? daysSince(it.purchased_at) : null;
              const busy = savingId === it.id || savingId === -1;
              const productImageUrl = resolveDisplayImageUrl(it.product_image);
              return (
                <tr key={it.id} className={`border-t border-orange-100 align-top ${inactive ? 'opacity-50' : ''}`}>
                  <td className="py-1.5 pr-2">
                    <div className="flex gap-2">
                      {productImageUrl ? (
                        // eslint-disable-next-line @next/next/no-img-element
                        <img
                          src={productImageUrl}
                          alt=""
                          className="h-10 w-10 shrink-0 rounded object-cover"
                          loading="lazy"
                          referrerPolicy="no-referrer"
                        />
                      ) : null}
                      <div className="min-w-0">
                        <p className="line-clamp-2 max-w-[18rem] font-medium text-gray-900">{it.product_name}</p>
                        <p className="text-gray-600">
                          {[it.product_sku, it.selected_color_name || it.selected_color, it.selected_size]
                            .filter(Boolean)
                            .join(' · ')}{' '}
                          · SL {it.quantity}
                        </p>
                        {it.product_url ? (
                          <a
                            href={it.product_url}
                            target="_blank"
                            rel="noopener noreferrer"
                            className="text-[#ea580c] hover:underline"
                          >
                            Mở link TQ ↗
                          </a>
                        ) : (
                          <span className="text-amber-700">Chưa có link TQ</span>
                        )}
                      </div>
                    </div>
                  </td>
                  <td className="py-1.5 pr-2">
                    <input
                      className={cellInput}
                      value={draft[it.id]?.tq_order_no ?? ''}
                      onChange={(e) =>
                        setDraft((d) => ({ ...d, [it.id]: { ...d[it.id], tq_order_no: e.target.value } }))
                      }
                      onBlur={() => saveField(it, 'tq_order_no')}
                      onKeyDown={(e) => e.key === 'Enter' && (e.target as HTMLInputElement).blur()}
                      placeholder="Dán mã đơn 1688"
                      disabled={busy}
                      aria-label={`Mã đơn TQ — ${it.product_name}`}
                    />
                    {waitDays != null ? (
                      <p className={`mt-0.5 ${waitDays >= LATE_DAYS ? 'font-semibold text-red-600' : 'text-gray-500'}`}>
                        Đặt {waitDays} ngày trước{waitDays >= LATE_DAYS ? ' — chậm' : ''}
                      </p>
                    ) : null}
                  </td>
                  <td className="py-1.5 pr-2">
                    <input
                      className={cellInput}
                      value={draft[it.id]?.tq_tracking_no ?? ''}
                      onChange={(e) =>
                        setDraft((d) => ({ ...d, [it.id]: { ...d[it.id], tq_tracking_no: e.target.value } }))
                      }
                      onBlur={() => saveField(it, 'tq_tracking_no')}
                      onKeyDown={(e) => e.key === 'Enter' && (e.target as HTMLInputElement).blur()}
                      placeholder="YT…, SF…"
                      disabled={busy}
                      aria-label={`Mã vận chuyển TQ — ${it.product_name}`}
                    />
                  </td>
                  <td className="py-1.5 pr-2">
                    <select
                      className="rounded border border-gray-300 px-1.5 py-1 text-xs"
                      value={it.purchase_status || ''}
                      disabled={busy}
                      onChange={(e) => handleStatusChange(it, e.target.value)}
                      aria-label={`Tình trạng — ${it.product_name}`}
                    >
                      {STATUS_OPTIONS.map((o) => (
                        <option key={o.value} value={o.value}>
                          {o.label}
                        </option>
                      ))}
                    </select>
                  </td>
                  <td className="py-1.5">
                    <label className="inline-flex cursor-pointer items-center gap-1.5">
                      <input
                        type="checkbox"
                        className="h-4 w-4 accent-[#16a34a]"
                        checked={!!it.received_at}
                        disabled={busy || inactive}
                        onChange={(e) => handleReceivedToggle(it, e.target.checked)}
                      />
                      <span className={it.received_at ? 'font-medium text-green-700' : 'text-gray-500'}>
                        {it.received_at ? 'Đã về' : 'Chưa'}
                      </span>
                    </label>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      {typedConfirm ? (
        <TypedConfirmModal
          title={typedConfirm.prompt.title}
          orderCode={order.order_code}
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
