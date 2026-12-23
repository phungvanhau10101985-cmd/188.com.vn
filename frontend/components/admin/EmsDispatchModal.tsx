'use client';

import { useEffect, useMemo, useState } from 'react';
import {
  adminOrderAPI,
  type AdminOrder,
  type EmsDispatchParcelInput,
  type EmsDispatchResult,
} from '@/lib/admin-api';

const NOTE_HAS_DEPOSIT = 'Cho khách xem hàng khách đã cọc 30% đơn hàng';
const NOTE_NO_DEPOSIT = 'Cho kiểm hàng. Khách chưa cọc thu phí vận chuyển 30k';

type ParcelDraft = {
  key: string;
  orders: AdminOrder[];
  product_name: string;
  weight_grams: string;
  quantity: string;
  goods_total: string;
  cod_amount: string;
  note: string;
  recipient_name: string;
  phone: string;
  address: string;
};

function todayYmd(): string {
  const d = new Date();
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, '0');
  const day = String(d.getDate()).padStart(2, '0');
  return `${y}-${m}-${day}`;
}

function formatEmsPhone(raw?: string | null): string {
  let digits = String(raw || '').replace(/\D/g, '');
  if (digits.startsWith('84') && digits.length >= 10) digits = digits.slice(2);
  return digits.replace(/^0+/, '');
}

function phoneMatchKey(raw?: string | null): string {
  const digits = String(raw || '').replace(/\D/g, '');
  return digits.length >= 9 ? digits.slice(-9) : digits;
}

function buildRecipientName(customerName: string, orderCodes: string[]): string {
  const base = (customerName || '').trim();
  const lower = base.toLowerCase();
  const parts = base ? [base] : [];
  if (!lower.includes('shop188')) parts.push('shop188');
  for (const code of orderCodes) {
    const c = (code || '').trim().toUpperCase();
    if (c && !lower.includes(c.toLowerCase())) parts.push(c);
  }
  return parts.join(' ').trim();
}

function activeItemsOf(order: AdminOrder) {
  return (order.items || []).filter((it) => !['out_of_stock', 'defect', 'cancelled'].includes(it.purchase_status || ''));
}

function buildProductSummary(orders: AdminOrder[]): string {
  const names: string[] = [];
  const seen = new Set<string>();
  for (const o of orders) {
    for (const it of activeItemsOf(o)) {
      const raw = (it.short_ems_name || it.product_name || '')
        .replace(/\s*\(đồng\s*kiểm\)\s*$/i, '')
        .trim();
      if (!raw) continue;
      const k = raw.toLowerCase();
      if (!seen.has(k)) {
        seen.add(k);
        names.push(raw);
      }
    }
  }
  return `${names.length ? names.join(', ') : 'Quần Áo / Giày Dép'} (Đồng Kiểm)`;
}

function effectiveOrderWeight(order: AdminOrder): number {
  if (order.shipping_weight_grams && order.shipping_weight_grams > 0) return order.shipping_weight_grams;
  if (order.auto_weight_grams && order.auto_weight_grams > 0) return order.auto_weight_grams;
  const qty = activeItemsOf(order).reduce((s, it) => s + Math.max(1, it.quantity || 1), 0) || 1;
  return qty * 500;
}

function buildParcelDraft(orders: AdminOrder[]): ParcelDraft {
  const primary = orders[0];
  const orderCodes = orders.map((o) => o.order_code);
  const qty = Math.max(
    1,
    orders.reduce(
      (sum, o) => sum + activeItemsOf(o).reduce((s, it) => s + Math.max(1, it.quantity || 1), 0),
      0,
    ),
  );
  const weight = orders.reduce((sum, o) => sum + effectiveOrderWeight(o), 0);
  const goodsTotal = orders.reduce((sum, o) => sum + Math.round(Number(o.total_amount || 0)), 0);
  const cod = orders.reduce(
    (sum, o) => sum + Math.max(0, Math.round(Number(o.total_amount || 0) - Number(o.deposit_paid || 0))),
    0,
  );
  const hasDeposit = orders.some((o) => Number(o.deposit_paid || 0) > 0);
  return {
    key: orders.map((o) => o.id).join('-'),
    orders,
    product_name: buildProductSummary(orders),
    weight_grams: String(weight),
    quantity: String(qty),
    goods_total: String(goodsTotal),
    cod_amount: String(cod),
    note: hasDeposit ? NOTE_HAS_DEPOSIT : NOTE_NO_DEPOSIT,
    recipient_name: buildRecipientName(primary.customer_name, orderCodes),
    phone: formatEmsPhone(primary.customer_phone),
    address: (primary.customer_address || '').trim(),
  };
}

function parseIntSafe(raw: string, fallback = 0): number {
  const s = (raw || '').trim().toLowerCase().replace(/\s/g, '');
  if (!s) return fallback;
  const k = s.endsWith('k');
  const digits = s.replace(/[^0-9]/g, '');
  if (!digits) return fallback;
  const n = parseInt(digits, 10);
  return Number.isFinite(n) ? (k ? n * 1000 : n) : fallback;
}

function formatVnd(n: number) {
  return new Intl.NumberFormat('vi-VN').format(Math.round(n)) + ' đ';
}

const cellInput =
  'w-full rounded border border-gray-300 bg-white px-1.5 py-1 text-xs text-gray-900 focus:border-[#ea580c] focus:outline-none focus:ring-1 focus:ring-[#ea580c]';

type Props = {
  open: boolean;
  orders: AdminOrder[];
  /** Nhãn nguồn danh sách gửi (VD: «2 đơn Đang đóng hàng» hoặc «3 đơn đã chọn»). */
  sourceLabel?: string;
  /** Các đơn bị chặn vì chưa đóng gói đủ sản phẩm. */
  skippedWarnings?: string[];
  onClose: () => void;
  onDispatched: (result: EmsDispatchResult) => void;
};

/** Modal xác nhận gửi hàng EMS — hỗ trợ ghép đơn, sửa trọng lượng/COD/tên SP trước khi đồng bộ sang Vận chuyển EMS. */
export default function EmsDispatchModal({ open, orders, sourceLabel, skippedWarnings, onClose, onDispatched }: Props) {
  const [dispatchDate, setDispatchDate] = useState<string>(todayYmd);
  const [parcels, setParcels] = useState<ParcelDraft[]>([]);
  const [mergeSelected, setMergeSelected] = useState<Set<string>>(new Set());
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!open) return;
    setDispatchDate(todayYmd());
    setParcels(orders.map((o) => buildParcelDraft([o])));
    setMergeSelected(new Set());
    setError(null);
  }, [open, orders]);

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !saving) onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [open, saving, onClose]);

  const samePhoneGroupsCount = useMemo(() => {
    const counts = new Map<string, number>();
    for (const p of parcels) {
      const k = phoneMatchKey(p.phone || p.orders[0]?.customer_phone);
      if (!k) continue;
      counts.set(k, (counts.get(k) || 0) + 1);
    }
    return [...counts.values()].filter((c) => c > 1).length;
  }, [parcels]);

  const totalCod = useMemo(
    () => parcels.reduce((sum, p) => sum + Math.max(0, parseIntSafe(p.cod_amount, 0)), 0),
    [parcels],
  );
  const totalOrders = useMemo(() => parcels.reduce((sum, p) => sum + p.orders.length, 0), [parcels]);

  const refPrefix = useMemo(() => {
    const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(dispatchDate);
    return m ? `H${m[3]}${m[2]}${m[1].slice(2)}` : 'H...';
  }, [dispatchDate]);

  const updateParcel = (key: string, patch: Partial<ParcelDraft>) =>
    setParcels((rows) => rows.map((r) => (r.key === key ? { ...r, ...patch } : r)));

  const mergeSelectedParcels = () => {
    const chosen = parcels.filter((p) => mergeSelected.has(p.key));
    if (chosen.length < 2) return;
    const mergedOrders = chosen.flatMap((p) => p.orders);
    const merged = buildParcelDraft(mergedOrders);
    const firstKey = chosen[0].key;
    const chosenKeys = new Set(chosen.map((p) => p.key));
    setParcels((prev) => {
      const out: ParcelDraft[] = [];
      for (const p of prev) {
        if (p.key === firstKey) out.push(merged);
        else if (!chosenKeys.has(p.key)) out.push(p);
      }
      return out;
    });
    setMergeSelected(new Set());
  };

  const mergeBySamePhone = () => {
    const grouped = new Map<string, ParcelDraft[]>();
    const orderKeys: string[] = [];
    for (const p of parcels) {
      const pk = phoneMatchKey(p.phone || p.orders[0]?.customer_phone);
      const gk = pk || `single-${p.key}`;
      if (!grouped.has(gk)) {
        grouped.set(gk, []);
        orderKeys.push(gk);
      }
      grouped.get(gk)!.push(p);
    }
    const next: ParcelDraft[] = [];
    for (const gk of orderKeys) {
      const list = grouped.get(gk)!;
      if (list.length === 1) next.push(list[0]);
      else next.push(buildParcelDraft(list.flatMap((x) => x.orders)));
    }
    setParcels(next);
    setMergeSelected(new Set());
  };

  const splitParcel = (key: string) => {
    setParcels((prev) =>
      prev.flatMap((p) => (p.key === key && p.orders.length > 1 ? p.orders.map((o) => buildParcelDraft([o])) : [p])),
    );
    setMergeSelected(new Set());
  };

  const removeParcel = (key: string) => {
    setParcels((prev) => prev.filter((p) => p.key !== key));
    setMergeSelected((prev) => {
      const n = new Set(prev);
      n.delete(key);
      return n;
    });
  };

  const submit = async () => {
    if (!parcels.length) {
      setError('Không còn đơn hàng nào để gửi.');
      return;
    }
    setError(null);
    setSaving(true);
    try {
      const payloadParcels: EmsDispatchParcelInput[] = parcels.map((p) => ({
        order_ids: p.orders.map((o) => o.id),
        product_name: p.product_name.trim() || undefined,
        weight_grams: Math.max(1, parseIntSafe(p.weight_grams, 500)),
        quantity: Math.max(1, parseIntSafe(p.quantity, 1)),
        goods_total: Math.max(0, parseIntSafe(p.goods_total, 0)),
        cod_amount: Math.max(0, parseIntSafe(p.cod_amount, 0)),
        note: p.note.trim() || undefined,
        recipient_name: p.recipient_name.trim() || undefined,
        phone: p.phone.trim() || undefined,
        address: p.address.trim() || undefined,
      }));
      const res = await adminOrderAPI.dispatchOrdersToEms({
        dispatch_date: dispatchDate || undefined,
        parcels: payloadParcels,
      });
      onDispatched(res);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Không gửi được sang Vận chuyển EMS');
    } finally {
      setSaving(false);
    }
  };

  if (!open) return null;

  return (
    <div
      className="fixed inset-0 z-[95] flex items-center justify-center bg-black/45 p-2 sm:p-3"
      role="dialog"
      aria-modal="true"
      aria-labelledby="ems-dispatch-title"
    >
      <div className="flex max-h-[94vh] w-full max-w-[1300px] flex-col overflow-hidden rounded-xl bg-white shadow-2xl">
        {/* Header */}
        <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-gray-200 bg-gray-50 px-4 py-2.5">
          <div className="flex flex-wrap items-center gap-3">
            <h2 id="ems-dispatch-title" className="text-sm font-bold text-gray-900 sm:text-base">
              Gửi hàng &amp; đồng bộ Vận chuyển EMS
            </h2>
            {sourceLabel ? (
              <span className="rounded-full bg-purple-100 px-2.5 py-0.5 text-[11px] font-semibold text-purple-800">
                {sourceLabel}
              </span>
            ) : null}
            <label className="inline-flex items-center gap-1.5 text-xs text-gray-600">
              <span>Ngày gửi:</span>
              <input
                type="date"
                value={dispatchDate}
                onChange={(e) => setDispatchDate(e.target.value)}
                className="rounded-md border border-gray-300 bg-white px-2 py-1 font-mono text-xs text-gray-800 focus:border-[#ea580c] focus:outline-none"
              />
            </label>
            <span className="rounded bg-blue-50 px-2 py-0.5 font-mono text-[11px] font-medium text-blue-700">
              Mã EMS: {refPrefix} + số gói
            </span>
          </div>
          <div className="flex items-center gap-2">
            {samePhoneGroupsCount > 0 ? (
              <button
                type="button"
                onClick={mergeBySamePhone}
                className="rounded-md border border-violet-300 bg-violet-50 px-2.5 py-1 text-xs font-medium text-violet-700 hover:bg-violet-100"
              >
                Ghép nhanh cùng SĐT ({samePhoneGroupsCount} nhóm)
              </button>
            ) : null}
            {mergeSelected.size >= 2 ? (
              <button
                type="button"
                onClick={mergeSelectedParcels}
                className="rounded-md bg-violet-600 px-2.5 py-1 text-xs font-medium text-white hover:bg-violet-700"
              >
                Ghép {mergeSelected.size} dòng thành 1 gói
              </button>
            ) : null}
            <button
              type="button"
              onClick={onClose}
              disabled={saving}
              className="rounded-md px-2 py-0.5 text-xl leading-none text-gray-500 hover:bg-gray-200"
              aria-label="Đóng"
            >
              ×
            </button>
          </div>
        </div>

        {error ? (
          <div className="mx-4 mt-2 shrink-0 rounded-md border border-red-200 bg-red-50 px-3 py-1.5 text-xs text-red-700" role="alert">
            {error}
          </div>
        ) : null}

        {skippedWarnings && skippedWarnings.length > 0 ? (
          <div className="mx-4 mt-2 shrink-0 rounded-md border border-amber-300 bg-amber-50 px-3 py-2 text-xs text-amber-900" role="status">
            <p className="font-semibold">
              {skippedWarnings.length} đơn dưới đây KHÔNG gửi lần này vì chưa đóng đủ sản phẩm (đơn vẫn ở lại bảng, chưa chuyển «Đã gửi»):
            </p>
            <ul className="mt-1 list-disc space-y-0.5 pl-4">
              {skippedWarnings.map((msg, i) => (
                <li key={i}>{msg}</li>
              ))}
            </ul>
            {parcels.length > 0 ? (
              <p className="mt-1">
                <strong>{parcels.length} gói trong danh sách bên dưới đã đóng đủ</strong> — bấm xác nhận thì chỉ các gói này được gửi.
              </p>
            ) : null}
          </div>
        ) : null}

        <p className="shrink-0 px-4 pt-2 text-[11px] text-gray-500">
          Tích chọn 2+ dòng bên dưới rồi bấm <strong>Ghép thành 1 gói</strong> nếu muốn gửi chung 1 kiện (tự cộng SL, khối lượng &amp; COD). Có thể sửa trực tiếp mọi ô trước khi xác nhận gửi.
        </p>

        {/* Bảng các gói hàng sẽ gửi */}
        <div className="flex-1 overflow-auto px-4 py-2">
          <table className="w-full border-collapse text-xs">
            <thead>
              <tr className="bg-gray-100 text-left text-[11px] text-gray-700">
                <th className="w-7 border border-gray-200 px-1 py-1.5 text-center">Ghép</th>
                <th className="border border-gray-200 px-1.5 py-1.5">Đơn hàng</th>
                <th className="min-w-[11rem] border border-gray-200 px-1.5 py-1.5">TEN_SAN_PHAM</th>
                <th className="w-16 border border-gray-200 px-1.5 py-1.5 text-center">KL (g)</th>
                <th className="w-12 border border-gray-200 px-1.5 py-1.5 text-center">SL</th>
                <th className="w-24 border border-gray-200 px-1.5 py-1.5 text-right">Tổng tiền</th>
                <th className="w-24 border border-gray-200 px-1.5 py-1.5 text-right">COD thu hộ</th>
                <th className="min-w-[12rem] border border-gray-200 px-1.5 py-1.5">Người nhận &amp; SĐT</th>
                <th className="min-w-[12rem] border border-gray-200 px-1.5 py-1.5">Ghi chú &amp; Địa chỉ</th>
                <th className="w-10 border border-gray-200 px-1 py-1.5 text-center" />
              </tr>
            </thead>
            <tbody>
              {parcels.map((p) => {
                const isMerged = p.orders.length > 1;
                const checked = mergeSelected.has(p.key);
                // Chọn ngày gửi khác hôm nay thì số có thể đã dùng nên không hiện; gói ghép dùng số nhỏ nhất
                const packingNumbers = p.orders.flatMap((o) => (o.packing_seq != null ? [o.packing_seq] : []));
                const packageNumber =
                  dispatchDate === todayYmd() && packingNumbers.length > 0 ? Math.min(...packingNumbers) : null;
                return (
                  <tr key={p.key} className={isMerged ? 'bg-violet-50/40' : 'bg-white'}>
                    <td className="border border-gray-200 px-1 py-1.5 text-center align-top">
                      <input
                        type="checkbox"
                        checked={checked}
                        onChange={() =>
                          setMergeSelected((prev) => {
                            const n = new Set(prev);
                            if (n.has(p.key)) n.delete(p.key);
                            else n.add(p.key);
                            return n;
                          })
                        }
                        className="mt-1 h-3.5 w-3.5 cursor-pointer accent-violet-600"
                        aria-label={`Chọn ghép gói ${p.orders.map((o) => o.order_code).join('+')}`}
                      />
                    </td>
                    <td className="whitespace-nowrap border border-gray-200 px-1.5 py-1.5 align-top">
                      <div className="flex flex-wrap items-center gap-1">
                        {p.orders.map((o) => (
                          <span key={o.id} className="font-mono font-semibold text-[#ea580c]">
                            {o.order_code}
                          </span>
                        ))}
                      </div>
                      {packageNumber != null ? (
                        <span className="mt-1 inline-block rounded bg-violet-700 px-1.5 py-0.5 font-mono text-[10px] font-bold text-white">
                          Gói {String(packageNumber).padStart(2, '0')}
                        </span>
                      ) : null}
                      {isMerged ? (
                        <div className="mt-1 flex items-center gap-1.5">
                          <span className="rounded bg-violet-100 px-1 py-0.5 text-[10px] font-medium text-violet-700">
                            Ghép {p.orders.length} đơn
                          </span>
                          <button
                            type="button"
                            onClick={() => splitParcel(p.key)}
                            className="text-[10px] text-gray-500 underline hover:text-red-600"
                          >
                            Tách
                          </button>
                        </div>
                      ) : null}
                    </td>
                    <td className="border border-gray-200 p-1 align-top">
                      <input
                        className={cellInput}
                        value={p.product_name}
                        onChange={(e) => updateParcel(p.key, { product_name: e.target.value })}
                      />
                    </td>
                    <td className="border border-gray-200 p-1 align-top">
                      <input
                        className={`${cellInput} text-center font-mono`}
                        inputMode="numeric"
                        value={p.weight_grams}
                        onChange={(e) => updateParcel(p.key, { weight_grams: e.target.value })}
                      />
                    </td>
                    <td className="border border-gray-200 p-1 align-top">
                      <input
                        className={`${cellInput} text-center font-mono`}
                        inputMode="numeric"
                        value={p.quantity}
                        onChange={(e) => updateParcel(p.key, { quantity: e.target.value })}
                      />
                    </td>
                    <td className="border border-gray-200 p-1 align-top">
                      <input
                        className={`${cellInput} text-right font-mono`}
                        inputMode="numeric"
                        value={p.goods_total}
                        onChange={(e) => updateParcel(p.key, { goods_total: e.target.value })}
                      />
                    </td>
                    <td className="border border-gray-200 p-1 align-top">
                      <input
                        className={`${cellInput} text-right font-mono font-semibold text-amber-950`}
                        inputMode="numeric"
                        value={p.cod_amount}
                        onChange={(e) => updateParcel(p.key, { cod_amount: e.target.value })}
                      />
                    </td>
                    <td className="border border-gray-200 p-1 align-top">
                      <input
                        className={cellInput}
                        value={p.recipient_name}
                        onChange={(e) => updateParcel(p.key, { recipient_name: e.target.value })}
                        placeholder="Tên người nhận"
                      />
                      <input
                        className={`${cellInput} mt-1 font-mono`}
                        value={p.phone}
                        onChange={(e) => updateParcel(p.key, { phone: e.target.value })}
                        placeholder="SĐT (bỏ 0 đầu)"
                      />
                    </td>
                    <td className="border border-gray-200 p-1 align-top">
                      <input
                        className={cellInput}
                        value={p.note}
                        onChange={(e) => updateParcel(p.key, { note: e.target.value })}
                        placeholder="Ghi chú gửi EMS"
                      />
                      <input
                        className={`${cellInput} mt-1 text-[11px]`}
                        value={p.address}
                        onChange={(e) => updateParcel(p.key, { address: e.target.value })}
                        placeholder="Địa chỉ nhận hàng"
                      />
                    </td>
                    <td className="border border-gray-200 px-1 py-1.5 text-center align-top">
                      <button
                        type="button"
                        onClick={() => removeParcel(p.key)}
                        className="rounded px-1.5 py-0.5 text-gray-400 hover:bg-red-50 hover:text-red-600"
                        title="Bỏ khỏi đợt gửi này"
                        aria-label="Bỏ gói khỏi đợt gửi"
                      >
                        ×
                      </button>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>

        {/* Footer */}
        <div className="flex shrink-0 flex-wrap items-center justify-between gap-3 border-t border-gray-200 bg-amber-50/70 px-4 py-2.5">
          <div className="text-xs text-gray-700">
            <strong>{parcels.length}</strong> gói hàng ({totalOrders} đơn) · Tổng COD thu hộ:{' '}
            <strong className="text-sm tabular-nums text-[#c2410c]">{formatVnd(totalCod)}</strong>
          </div>
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={onClose}
              disabled={saving}
              className="rounded-lg border border-gray-300 bg-white px-3.5 py-1.5 text-xs font-medium text-gray-700 hover:bg-gray-50"
            >
              Huỷ
            </button>
            <button
              type="button"
              onClick={() => void submit()}
              disabled={saving || parcels.length === 0}
              className="rounded-lg bg-[#ea580c] px-4 py-1.5 text-xs font-semibold text-white shadow-sm hover:bg-[#c2410c] disabled:opacity-50"
            >
              {saving ? 'Đang gửi & đồng bộ EMS…' : `Xác nhận gửi hàng (${parcels.length} gói)`}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
