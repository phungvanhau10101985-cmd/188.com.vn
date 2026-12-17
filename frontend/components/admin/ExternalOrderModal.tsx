'use client';

import { useEffect, useMemo, useState } from 'react';
import {
  adminOrderAPI,
  type AdminOrder,
  type ExternalOrderChannel,
  type ExternalOrderCreateInput,
} from '@/lib/admin-api';

type ItemRow = {
  key: number;
  sku: string;
  product_name: string;
  source_url: string;
  color: string;
  size: string;
  quantity: string;
  unit_price: string;
  lookup: 'idle' | 'loading' | 'found' | 'none';
};

const CHANNELS: { key: ExternalOrderChannel; label: string }[] = [
  { key: 'zalo', label: 'Zalo' },
  { key: 'facebook', label: 'Facebook' },
  { key: 'other', label: 'Khác' },
];

let rowSeq = 1;
function emptyRow(): ItemRow {
  return {
    key: rowSeq++,
    sku: '',
    product_name: '',
    source_url: '',
    color: '',
    size: '',
    quantity: '1',
    unit_price: '',
    lookup: 'idle',
  };
}

/** «100k» → 100000 ; «1.250.000» → 1250000 */
function parseMoney(raw: string): number {
  const s = (raw || '').trim().toLowerCase().replace(/\s/g, '');
  if (!s) return 0;
  const k = s.endsWith('k');
  const digits = s.replace(/[^0-9]/g, '');
  const n = digits ? parseInt(digits, 10) : 0;
  return k ? n * 1000 : n;
}

function formatVnd(n: number) {
  return new Intl.NumberFormat('vi-VN', { style: 'currency', currency: 'VND' }).format(
    Number.isFinite(n) ? n : 0,
  );
}

const inputCls =
  'w-full rounded-lg border border-gray-300 bg-white px-3 py-2 text-sm focus:border-[#ea580c] focus:outline-none focus:ring-1 focus:ring-[#ea580c]';

type Props = {
  open: boolean;
  onClose: () => void;
  /** Gọi sau khi tạo xong — trang cha báo toast, tải lại danh sách. */
  onCreated: (order: AdminOrder) => void;
};

/** Hộp thoại tạo đơn ngoài (Zalo / Facebook) ngay trong trang Đơn hàng. */
export default function ExternalOrderModal({ open, onClose, onCreated }: Props) {
  const [channel, setChannel] = useState<ExternalOrderChannel>('zalo');
  const [source, setSource] = useState<'china' | 'vietnam'>('china');
  const [name, setName] = useState('');
  const [phone, setPhone] = useState('');
  const [address, setAddress] = useState('');
  const [customerNote, setCustomerNote] = useState('');
  const [adminNote, setAdminNote] = useState('');
  const [shippingFee, setShippingFee] = useState('');
  const [paid, setPaid] = useState('');
  const [items, setItems] = useState<ItemRow[]>([emptyRow()]);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const subtotal = useMemo(
    () =>
      items.reduce(
        (sum, it) => sum + parseMoney(it.unit_price) * Math.max(1, parseInt(it.quantity || '1', 10) || 1),
        0,
      ),
    [items],
  );
  const total = subtotal + parseMoney(shippingFee);
  const paidNum = parseMoney(paid);
  const remaining = Math.max(0, total - paidNum);

  const updateItem = (key: number, patch: Partial<ItemRow>) =>
    setItems((rows) => rows.map((r) => (r.key === key ? { ...r, ...patch } : r)));

  const lookupSku = async (row: ItemRow) => {
    const sku = row.sku.trim();
    if (!sku) return;
    updateItem(row.key, { lookup: 'loading' });
    try {
      const p = await adminOrderAPI.lookupExternalProduct(sku);
      if (!p) {
        updateItem(row.key, { lookup: 'none' });
        return;
      }
      setItems((rows) =>
        rows.map((r) =>
          r.key === row.key
            ? {
                ...r,
                lookup: 'found',
                product_name: r.product_name.trim() ? r.product_name : p.name,
                unit_price: r.unit_price.trim() ? r.unit_price : String(Math.round(p.price || 0)),
                source_url: r.source_url.trim() ? r.source_url : p.source_url || '',
              }
            : r,
        ),
      );
    } catch {
      updateItem(row.key, { lookup: 'none' });
    }
  };

  const resetForm = () => {
    setName('');
    setPhone('');
    setAddress('');
    setCustomerNote('');
    setAdminNote('');
    setShippingFee('');
    setPaid('');
    setItems([emptyRow()]);
    setError(null);
  };

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !saving) onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [open, saving, onClose]);

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);
    const cleanItems = items.filter(
      (it) => it.sku.trim() || it.product_name.trim() || it.source_url.trim(),
    );
    if (!cleanItems.length) {
      setError('Thêm ít nhất 1 sản phẩm.');
      return;
    }
    if (paidNum > total) {
      setError('Số tiền đã cọc / đã trả lớn hơn tổng đơn.');
      return;
    }
    const payload: ExternalOrderCreateInput = {
      channel,
      customer_name: name.trim(),
      customer_phone: phone.trim(),
      customer_address: address.trim(),
      customer_note: customerNote.trim() || undefined,
      fulfillment_source: source,
      shipping_fee: parseMoney(shippingFee),
      paid_amount: paidNum,
      admin_note: adminNote.trim() || undefined,
      items: cleanItems.map((it) => ({
        sku: it.sku.trim() || undefined,
        product_name: it.product_name.trim() || undefined,
        source_url: it.source_url.trim() || undefined,
        color: it.color.trim() || undefined,
        size: it.size.trim() || undefined,
        quantity: Math.max(1, parseInt(it.quantity || '1', 10) || 1),
        unit_price: parseMoney(it.unit_price),
      })),
    };
    setSaving(true);
    try {
      const order = await adminOrderAPI.createExternalOrder(payload);
      resetForm();
      onCreated(order);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Không tạo được đơn.');
    } finally {
      setSaving(false);
    }
  };

  if (!open) return null;

  return (
    <div
      className="fixed inset-0 z-[90] flex items-start justify-center overflow-y-auto bg-black/40 p-2 sm:p-6"
      role="dialog"
      aria-modal="true"
      aria-labelledby="external-order-title"
    >
    <form onSubmit={submit} className="w-full max-w-5xl rounded-2xl bg-gray-50 p-4 shadow-xl sm:p-6">
      <div className="mb-4 flex items-start justify-between gap-3">
        <div>
          <h2 id="external-order-title" className="text-xl font-bold text-gray-900">
            Tạo đơn ngoài (Zalo / Facebook)
          </h2>
          <p className="mt-1 text-sm text-gray-600">
            Đơn được cấp mã DH và vào chung danh sách: cần đặt TQ → chờ hàng về → đủ hàng chờ gửi.
          </p>
        </div>
        <button
          type="button"
          onClick={onClose}
          disabled={saving}
          className="rounded-lg px-2 py-1 text-2xl leading-none text-gray-500 hover:bg-gray-200"
          aria-label="Đóng"
        >
          ×
        </button>
      </div>

      {error ? (
        <div className="mb-4 rounded-lg border border-red-200 bg-red-50 px-4 py-2 text-sm text-red-700" role="alert">
          {error}
        </div>
      ) : null}

      <section className="rounded-xl border border-gray-200 bg-white p-4 sm:p-5">
        <div className="flex flex-wrap gap-6">
          <fieldset>
            <legend className="mb-1.5 text-sm font-medium text-gray-700">Khách đặt qua</legend>
            <div className="flex gap-2">
              {CHANNELS.map((c) => (
                <button
                  key={c.key}
                  type="button"
                  onClick={() => setChannel(c.key)}
                  aria-pressed={channel === c.key}
                  className={`rounded-lg border px-4 py-1.5 text-sm ${
                    channel === c.key
                      ? 'border-[#ea580c] bg-orange-50 font-medium text-[#c2410c]'
                      : 'border-gray-300 bg-white text-gray-700 hover:bg-gray-50'
                  }`}
                >
                  {c.label}
                </button>
              ))}
            </div>
          </fieldset>
          <fieldset>
            <legend className="mb-1.5 text-sm font-medium text-gray-700">Nguồn hàng</legend>
            <div className="flex gap-2">
              {(
                [
                  ['china', 'Đặt hàng Trung Quốc'],
                  ['vietnam', 'Có sẵn kho VN'],
                ] as const
              ).map(([k, label]) => (
                <button
                  key={k}
                  type="button"
                  onClick={() => setSource(k)}
                  aria-pressed={source === k}
                  className={`rounded-lg border px-4 py-1.5 text-sm ${
                    source === k
                      ? 'border-[#ea580c] bg-orange-50 font-medium text-[#c2410c]'
                      : 'border-gray-300 bg-white text-gray-700 hover:bg-gray-50'
                  }`}
                >
                  {label}
                </button>
              ))}
            </div>
          </fieldset>
        </div>

        <div className="mt-5 grid gap-3 sm:grid-cols-2">
          <label className="block text-sm">
            <span className="mb-1 block font-medium text-gray-700">Tên khách *</span>
            <input className={inputCls} value={name} onChange={(e) => setName(e.target.value)} required />
          </label>
          <label className="block text-sm">
            <span className="mb-1 block font-medium text-gray-700">Số điện thoại *</span>
            <input
              className={inputCls}
              value={phone}
              onChange={(e) => setPhone(e.target.value)}
              inputMode="tel"
              placeholder="0913 284 582"
              required
            />
          </label>
          <label className="block text-sm sm:col-span-2">
            <span className="mb-1 block font-medium text-gray-700">Địa chỉ giao hàng *</span>
            <textarea
              className={inputCls}
              rows={2}
              value={address}
              onChange={(e) => setAddress(e.target.value)}
              required
            />
          </label>
          <label className="block text-sm sm:col-span-2">
            <span className="mb-1 block font-medium text-gray-700">Ghi chú của khách</span>
            <input className={inputCls} value={customerNote} onChange={(e) => setCustomerNote(e.target.value)} />
          </label>
        </div>
      </section>

      <section className="mt-4 rounded-xl border border-gray-200 bg-white p-4 sm:p-5" aria-label="Sản phẩm">
        <div className="mb-3 flex items-baseline justify-between">
          <h2 className="text-base font-semibold text-gray-900">Sản phẩm</h2>
          <p className="text-xs text-gray-500">
            Gõ mã đặt (vd C0156/XL/1) rồi rời ô để tự điền tên, giá, link nếu SP có trên web.
          </p>
        </div>
        <div className="space-y-3">
          {items.map((it, idx) => {
            const qty = Math.max(1, parseInt(it.quantity || '1', 10) || 1);
            return (
              <div key={it.key} className="rounded-lg border border-gray-200 p-3">
                <div className="mb-2 flex items-center justify-between">
                  <span className="text-xs font-semibold text-gray-500">#{idx + 1}</span>
                  {items.length > 1 ? (
                    <button
                      type="button"
                      onClick={() => setItems((rows) => rows.filter((r) => r.key !== it.key))}
                      className="text-xs text-red-600 hover:underline"
                    >
                      Xoá dòng
                    </button>
                  ) : null}
                </div>
                <div className="grid gap-2 sm:grid-cols-12">
                  <label className="block text-xs sm:col-span-3">
                    <span className="mb-1 block text-gray-600">Mã đặt / SKU</span>
                    <input
                      className={inputCls}
                      value={it.sku}
                      onChange={(e) => updateItem(it.key, { sku: e.target.value, lookup: 'idle' })}
                      onBlur={() => void lookupSku(it)}
                      placeholder="C0156/XL/1"
                    />
                    <span className="mt-0.5 block min-h-[1rem] text-[11px]">
                      {it.lookup === 'loading' ? <span className="text-gray-500">Đang tra…</span> : null}
                      {it.lookup === 'found' ? <span className="text-green-700">Có trên web</span> : null}
                      {it.lookup === 'none' ? (
                        <span className="text-amber-700">Không có trên web — nhập tay</span>
                      ) : null}
                    </span>
                  </label>
                  <label className="block text-xs sm:col-span-5">
                    <span className="mb-1 block text-gray-600">Tên sản phẩm *</span>
                    <input
                      className={inputCls}
                      value={it.product_name}
                      onChange={(e) => updateItem(it.key, { product_name: e.target.value })}
                    />
                  </label>
                  <label className="block text-xs sm:col-span-2">
                    <span className="mb-1 block text-gray-600">Màu</span>
                    <input
                      className={inputCls}
                      value={it.color}
                      onChange={(e) => updateItem(it.key, { color: e.target.value })}
                    />
                  </label>
                  <label className="block text-xs sm:col-span-2">
                    <span className="mb-1 block text-gray-600">Size</span>
                    <input
                      className={inputCls}
                      value={it.size}
                      onChange={(e) => updateItem(it.key, { size: e.target.value })}
                    />
                  </label>
                  <label className="block text-xs sm:col-span-6">
                    <span className="mb-1 block text-gray-600">Link TQ (1688 / Taobao)</span>
                    <input
                      className={inputCls}
                      value={it.source_url}
                      onChange={(e) => updateItem(it.key, { source_url: e.target.value })}
                      placeholder="https://detail.1688.com/offer/…"
                    />
                  </label>
                  <label className="block text-xs sm:col-span-2">
                    <span className="mb-1 block text-gray-600">Số lượng</span>
                    <input
                      className={inputCls}
                      type="number"
                      min={1}
                      value={it.quantity}
                      onChange={(e) => updateItem(it.key, { quantity: e.target.value })}
                    />
                  </label>
                  <label className="block text-xs sm:col-span-2">
                    <span className="mb-1 block text-gray-600">Đơn giá</span>
                    <input
                      className={inputCls}
                      inputMode="numeric"
                      value={it.unit_price}
                      onChange={(e) => updateItem(it.key, { unit_price: e.target.value })}
                      placeholder="610000"
                    />
                  </label>
                  <div className="text-xs sm:col-span-2">
                    <span className="mb-1 block text-gray-600">Thành tiền</span>
                    <p className="py-2 text-sm font-semibold tabular-nums text-gray-900">
                      {formatVnd(parseMoney(it.unit_price) * qty)}
                    </p>
                  </div>
                </div>
              </div>
            );
          })}
        </div>
        <button
          type="button"
          onClick={() => setItems((rows) => [...rows, emptyRow()])}
          className="mt-3 rounded-lg border border-dashed border-gray-400 px-4 py-2 text-sm text-gray-700 hover:bg-gray-50"
        >
          + Thêm sản phẩm
        </button>
      </section>

      <section className="mt-4 grid gap-4 sm:grid-cols-2">
        <div className="rounded-xl border border-gray-200 bg-white p-4 sm:p-5">
          <label className="block text-sm">
            <span className="mb-1 block font-medium text-gray-700">Phí ship</span>
            <input
              className={inputCls}
              inputMode="numeric"
              value={shippingFee}
              onChange={(e) => setShippingFee(e.target.value)}
              placeholder="0"
            />
          </label>
          <label className="mt-3 block text-sm">
            <span className="mb-1 block font-medium text-gray-700">Đã cọc / đã chuyển khoản</span>
            <input
              className={inputCls}
              inputMode="numeric"
              value={paid}
              onChange={(e) => setPaid(e.target.value)}
              placeholder="vd 100k hoặc 100000"
            />
          </label>
          <label className="mt-3 block text-sm">
            <span className="mb-1 block font-medium text-gray-700">Ghi chú nội bộ</span>
            <textarea
              className={inputCls}
              rows={2}
              value={adminNote}
              onChange={(e) => setAdminNote(e.target.value)}
              placeholder="vd FB GUDO, đổi size…"
            />
          </label>
        </div>
        <div className="rounded-xl border border-amber-200 bg-amber-50 p-4 sm:p-5">
          <dl className="space-y-1.5 text-sm">
            <div className="flex justify-between">
              <dt className="text-gray-700">Tiền hàng</dt>
              <dd className="tabular-nums">{formatVnd(subtotal)}</dd>
            </div>
            <div className="flex justify-between">
              <dt className="text-gray-700">Phí ship</dt>
              <dd className="tabular-nums">{formatVnd(parseMoney(shippingFee))}</dd>
            </div>
            <div className="flex justify-between border-t border-amber-200 pt-1.5 font-semibold">
              <dt>Tổng đơn</dt>
              <dd className="tabular-nums">{formatVnd(total)}</dd>
            </div>
            <div className="flex justify-between">
              <dt className="text-gray-700">Đã cọc / đã trả</dt>
              <dd className="tabular-nums">− {formatVnd(paidNum)}</dd>
            </div>
            <div className="flex justify-between border-t border-amber-200 pt-1.5 text-lg font-bold text-amber-950">
              <dt>Thu khi giao (COD)</dt>
              <dd className="tabular-nums">{formatVnd(remaining)}</dd>
            </div>
          </dl>
          <button
            type="submit"
            disabled={saving}
            className="mt-4 w-full rounded-lg bg-[#ea580c] px-4 py-2.5 text-sm font-semibold text-white hover:bg-[#c2410c] disabled:opacity-60"
          >
            {saving ? 'Đang tạo…' : 'Tạo đơn'}
          </button>
        </div>
      </section>
    </form>
    </div>
  );
}
