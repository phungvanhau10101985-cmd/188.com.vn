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
  shop_name_chinese: string;
  color: string;
  size: string;
  quantity: string;
  unit_price: string;
  lookup: 'idle' | 'loading' | 'found' | 'inferred_1688' | 'inferred_taobao' | 'none';
  lookupNote: string;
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
    shop_name_chinese: '',
    color: '',
    size: '',
    quantity: '1',
    unit_price: '',
    lookup: 'idle',
    lookupNote: '',
  };
}

/**
 * Suy ra link sàn và size từ mã đặt:
 * - A690798493077/M/17 → link 1688 (offer 690798493077), size M
 * - T690798493077/M/17 → link Taobao/Tmall (id 690798493077), size M
 * - B9886/L/2 → size L (tra sản phẩm trên web lấy tên, giá, link TQ, shop TQ)
 */
function parseSkuHint(raw: string): {
  platform: '1688' | 'taobao' | null;
  itemId: string | null;
  inferredUrl: string | null;
  inferredSize: string | null;
} {
  const s = (raw || '').trim();
  const parts = s.split('/').map((p) => p.trim());
  const inferredSize = parts.length >= 2 && parts[1] ? parts[1] : null;
  const m = /^\s*([AT])(\d{8,})(?:[/\s-]|$)/i.exec(s);
  if (!m) {
    return { platform: null, itemId: null, inferredUrl: null, inferredSize };
  }
  const prefix = m[1].toUpperCase();
  const itemId = m[2];
  if (prefix === 'A') {
    return {
      platform: '1688',
      itemId,
      inferredUrl: `https://detail.1688.com/offer/${itemId}.html`,
      inferredSize,
    };
  }
  return {
    platform: 'taobao',
    itemId,
    inferredUrl: `https://item.taobao.com/item.htm?id=${itemId}`,
    inferredSize,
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
  return new Intl.NumberFormat('vi-VN').format(Number.isFinite(n) ? Math.round(n) : 0) + ' đ';
}

const inputCls =
  'w-full rounded-md border border-gray-300 bg-white px-2 py-1.5 text-xs text-gray-900 focus:border-[#ea580c] focus:outline-none focus:ring-1 focus:ring-[#ea580c]';
const labelCls = 'mb-0.5 block text-[11px] font-medium text-gray-600';

type Props = {
  open: boolean;
  onClose: () => void;
  /** Gọi sau khi tạo xong — trang cha báo toast, nhảy đơn mới lên đầu danh sách. */
  onCreated: (order: AdminOrder) => void;
};

/** Hộp thoại tạo đơn ngoài (Zalo / Facebook / Khác) thiết kế gọn vừa trọn 1 màn hình. */
export default function ExternalOrderModal({ open, onClose, onCreated }: Props) {
  const [channel, setChannel] = useState<ExternalOrderChannel>('zalo');
  const [originDetail, setOriginDetail] = useState('');
  const [source, setSource] = useState<'china' | 'vietnam'>('china');
  const [name, setName] = useState('');
  const [phone, setPhone] = useState('');
  const [address, setAddress] = useState('');
  const [customerNote, setCustomerNote] = useState('');
  const [adminNote, setAdminNote] = useState('');
  const [shippingFee, setShippingFee] = useState('');
  const [paid, setPaid] = useState('');
  const [codOverride, setCodOverride] = useState<string | null>(null);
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
  const shipNum = parseMoney(shippingFee);
  const paidNum = parseMoney(paid);
  const autoTotal = subtotal + shipNum;
  const autoCod = Math.max(0, autoTotal - paidNum);
  const codDisplay = codOverride !== null ? codOverride : autoCod > 0 ? String(autoCod) : '';
  const codNum = codOverride !== null ? parseMoney(codOverride) : autoCod;
  const effectiveTotal = codOverride !== null ? paidNum + codNum : autoTotal;

  const updateItem = (key: number, patch: Partial<ItemRow>) =>
    setItems((rows) => rows.map((r) => (r.key === key ? { ...r, ...patch } : r)));

  const handleUnitOrQtyChange = (key: number, patch: Partial<ItemRow>) => {
    setCodOverride(null);
    updateItem(key, patch);
  };

  /**
   * Khi sửa trực tiếp ô «COD thanh toán khi nhận»:
   * tự tính lại đơn giá (cho dòng cuối / đơn 1 SP) để Tổng đơn = Đã cọc + COD khớp tuyệt đối.
   */
  const handleCodChange = (rawCod: string) => {
    setCodOverride(rawCod);
    const targetCod = parseMoney(rawCod);
    const targetSubtotal = Math.max(0, paidNum + targetCod - shipNum);
    setItems((rows) => {
      if (rows.length === 0) return rows;
      const otherSum = rows.slice(0, -1).reduce((sum, it) => {
        const q = Math.max(1, parseInt(it.quantity || '1', 10) || 1);
        return sum + parseMoney(it.unit_price) * q;
      }, 0);
      const last = rows[rows.length - 1];
      const lastQty = Math.max(1, parseInt(last.quantity || '1', 10) || 1);
      const nextUnit = Math.max(0, Math.round((targetSubtotal - otherSum) / lastQty));
      return rows.map((r, i) => (i === rows.length - 1 ? { ...r, unit_price: nextUnit > 0 ? String(nextUnit) : '' } : r));
    });
  };

  const lookupSku = async (row: ItemRow) => {
    const sku = row.sku.trim();
    if (!sku) return;
    const hint = parseSkuHint(sku);

    if (hint.inferredUrl || hint.inferredSize) {
      setItems((rows) =>
        rows.map((r) =>
          r.key === row.key
            ? {
                ...r,
                size: r.size.trim() ? r.size : hint.inferredSize || '',
                source_url: r.source_url.trim() ? r.source_url : hint.inferredUrl || '',
              }
            : r,
        ),
      );
    }

    updateItem(row.key, { lookup: 'loading', lookupNote: '' });
    try {
      const p = await adminOrderAPI.lookupExternalProduct(sku);
      if (p) {
        setCodOverride(null);
        setItems((rows) =>
          rows.map((r) =>
            r.key === row.key
              ? {
                  ...r,
                  lookup: 'found',
                  lookupNote: 'Có trên web',
                  product_name: r.product_name.trim() ? r.product_name : p.name,
                  unit_price: r.unit_price.trim() ? r.unit_price : String(Math.round(p.price || 0)),
                  source_url: r.source_url.trim() ? r.source_url : p.source_url || hint.inferredUrl || '',
                  shop_name_chinese: p.shop_name_chinese || '',
                  size: r.size.trim() ? r.size : hint.inferredSize || '',
                }
              : r,
          ),
        );
        return;
      }

      if (hint.platform === '1688' && hint.inferredUrl) {
        updateItem(row.key, {
          lookup: 'inferred_1688',
          lookupNote: `1688 #${hint.itemId}`,
          source_url: row.source_url.trim() ? row.source_url : hint.inferredUrl,
          shop_name_chinese: '',
          size: row.size.trim() ? row.size : hint.inferredSize || '',
        });
        return;
      }
      if (hint.platform === 'taobao' && hint.inferredUrl) {
        updateItem(row.key, {
          lookup: 'inferred_taobao',
          lookupNote: `Taobao #${hint.itemId}`,
          source_url: row.source_url.trim() ? row.source_url : hint.inferredUrl,
          shop_name_chinese: '',
          size: row.size.trim() ? row.size : hint.inferredSize || '',
        });
        return;
      }

      updateItem(row.key, {
        lookup: 'none',
        lookupNote: 'Nhập tay',
        shop_name_chinese: '',
      });
    } catch {
      if (hint.platform === '1688' && hint.inferredUrl) {
        updateItem(row.key, {
          lookup: 'inferred_1688',
          lookupNote: `1688 #${hint.itemId}`,
          source_url: row.source_url.trim() ? row.source_url : hint.inferredUrl,
        });
      } else if (hint.platform === 'taobao' && hint.inferredUrl) {
        updateItem(row.key, {
          lookup: 'inferred_taobao',
          lookupNote: `Taobao #${hint.itemId}`,
          source_url: row.source_url.trim() ? row.source_url : hint.inferredUrl,
        });
      } else {
        updateItem(row.key, { lookup: 'none', lookupNote: 'Nhập tay' });
      }
    }
  };

  const resetForm = () => {
    setChannel('zalo');
    setOriginDetail('');
    setSource('china');
    setName('');
    setPhone('');
    setAddress('');
    setCustomerNote('');
    setAdminNote('');
    setShippingFee('');
    setPaid('');
    setCodOverride(null);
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
    for (let i = 0; i < cleanItems.length; i += 1) {
      const it = cleanItems[i];
      if (!it.product_name.trim() && it.lookup !== 'found') {
        setError(`Sản phẩm #${i + 1}: nhập tên sản phẩm.`);
        return;
      }
    }
    if (paidNum > effectiveTotal) {
      setError('Số tiền đã cọc lớn hơn tổng đơn.');
      return;
    }

    const noteParts = [
      originDetail.trim() ? `Nguồn đơn: ${originDetail.trim()}` : '',
      adminNote.trim(),
    ].filter(Boolean);

    const payload: ExternalOrderCreateInput = {
      channel,
      customer_name: name.trim(),
      customer_phone: phone.trim(),
      customer_address: address.trim(),
      customer_note: customerNote.trim() || undefined,
      fulfillment_source: source,
      shipping_fee: shipNum,
      paid_amount: paidNum,
      admin_note: noteParts.join('\n') || undefined,
      items: cleanItems.map((it) => {
        const hint = parseSkuHint(it.sku);
        return {
          sku: it.sku.trim() || undefined,
          product_name: it.product_name.trim() || undefined,
          source_url: it.source_url.trim() || hint.inferredUrl || undefined,
          color: it.color.trim() || undefined,
          size: it.size.trim() || hint.inferredSize || undefined,
          quantity: Math.max(1, parseInt(it.quantity || '1', 10) || 1),
          unit_price: parseMoney(it.unit_price),
        };
      }),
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
      className="fixed inset-0 z-[90] flex items-center justify-center bg-black/45 p-2 sm:p-3"
      role="dialog"
      aria-modal="true"
      aria-labelledby="external-order-title"
    >
      <form
        onSubmit={submit}
        className="flex max-h-[95vh] w-full max-w-5xl flex-col overflow-hidden rounded-xl bg-white shadow-2xl"
      >
        {/* Header gọn 1 dòng */}
        <div className="flex shrink-0 items-center justify-between gap-2 border-b border-gray-200 bg-gray-50 px-4 py-2">
          <div className="flex flex-wrap items-baseline gap-x-3 gap-y-0.5">
            <h2 id="external-order-title" className="text-sm font-bold text-gray-900 sm:text-base">
              Thêm đơn Zalo / Đơn ngoài
            </h2>
            <span className="text-[11px] text-gray-500">
              Mã <span className="font-mono">A…</span>→1688 · <span className="font-mono">T…</span>→Taobao ·{' '}
              <span className="font-mono">B9886/L/2</span>→tự tra web &amp; Shop TQ
            </span>
          </div>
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

        {error ? (
          <div className="mx-4 mt-2 shrink-0 rounded-md border border-red-200 bg-red-50 px-3 py-1.5 text-xs text-red-700" role="alert">
            {error}
          </div>
        ) : null}

        {/* Phần nội dung: gọn để 1 SP vừa trọn màn hình, chỉ cuộn khi thêm nhiều dòng SP */}
        <div className="flex-1 space-y-2.5 overflow-y-auto px-4 py-2.5">
          {/* Nguồn đơn + Thông tin khách hàng */}
          <div className="rounded-lg border border-gray-200 bg-gray-50/60 p-2.5">
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5 border-b border-gray-200 pb-2">
              <div className="flex items-center gap-1.5">
                <span className="text-[11px] font-medium text-gray-600">Đơn từ:</span>
                {CHANNELS.map((c) => (
                  <button
                    key={c.key}
                    type="button"
                    onClick={() => setChannel(c.key)}
                    aria-pressed={channel === c.key}
                    className={`rounded-md border px-2.5 py-1 text-xs font-medium ${
                      channel === c.key
                        ? 'border-[#ea580c] bg-orange-50 text-[#c2410c]'
                        : 'border-gray-300 bg-white text-gray-700 hover:bg-gray-50'
                    }`}
                  >
                    {c.label}
                  </button>
                ))}
              </div>
              <input
                className="w-40 rounded-md border border-gray-300 bg-white px-2 py-1 text-xs focus:border-[#ea580c] focus:outline-none focus:ring-1 focus:ring-[#ea580c]"
                value={originDetail}
                onChange={(e) => setOriginDetail(e.target.value)}
                placeholder="Chi tiết nguồn (Page, Zalo…)"
                aria-label="Chi tiết nguồn đơn"
              />
              <span className="hidden h-4 w-px bg-gray-300 sm:inline-block" aria-hidden="true" />
              <div className="flex items-center gap-1.5">
                <span className="text-[11px] font-medium text-gray-600">Kho:</span>
                {(
                  [
                    ['china', 'Đặt TQ'],
                    ['vietnam', 'Kho VN'],
                  ] as const
                ).map(([k, label]) => (
                  <button
                    key={k}
                    type="button"
                    onClick={() => setSource(k)}
                    aria-pressed={source === k}
                    className={`rounded-md border px-2.5 py-1 text-xs font-medium ${
                      source === k
                        ? 'border-[#ea580c] bg-orange-50 text-[#c2410c]'
                        : 'border-gray-300 bg-white text-gray-700 hover:bg-gray-50'
                    }`}
                  >
                    {label}
                  </button>
                ))}
              </div>
            </div>

            <div className="mt-2 grid gap-2 sm:grid-cols-12">
              <label className="block sm:col-span-3">
                <span className={labelCls}>Tên khách *</span>
                <input
                  className={inputCls}
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                  placeholder="Họ tên khách"
                  required
                />
              </label>
              <label className="block sm:col-span-2">
                <span className={labelCls}>Số điện thoại *</span>
                <input
                  className={`${inputCls} font-mono`}
                  value={phone}
                  onChange={(e) => setPhone(e.target.value)}
                  inputMode="tel"
                  placeholder="0913284582"
                  required
                />
              </label>
              <label className="block sm:col-span-5">
                <span className={labelCls}>Địa chỉ giao hàng *</span>
                <input
                  className={inputCls}
                  value={address}
                  onChange={(e) => setAddress(e.target.value)}
                  placeholder="Số nhà, đường, xã/phường, quận/huyện, tỉnh/TP"
                  required
                />
              </label>
              <label className="block sm:col-span-2">
                <span className={labelCls}>Ghi chú khách</span>
                <input
                  className={inputCls}
                  value={customerNote}
                  onChange={(e) => setCustomerNote(e.target.value)}
                  placeholder="Tuỳ chọn"
                />
              </label>
            </div>
          </div>

          {/* Thông tin sản phẩm */}
          <div className="rounded-lg border border-gray-200 p-2.5">
            <div className="mb-1.5 flex items-center justify-between gap-2">
              <span className="text-xs font-semibold text-gray-800">
                Sản phẩm ({items.length})
              </span>
              <button
                type="button"
                onClick={() => {
                  setCodOverride(null);
                  setItems((rows) => [...rows, emptyRow()]);
                }}
                className="rounded-md border border-dashed border-[#ea580c] px-2 py-0.5 text-[11px] font-medium text-[#ea580c] hover:bg-orange-50"
              >
                + Thêm sản phẩm
              </button>
            </div>

            <div className="space-y-2">
              {items.map((it, idx) => {
                const qty = Math.max(1, parseInt(it.quantity || '1', 10) || 1);
                const lineTotal = parseMoney(it.unit_price) * qty;
                return (
                  <div key={it.key} className="rounded-md border border-gray-200 bg-gray-50/40 p-2">
                    <div className="grid gap-1.5 sm:grid-cols-12">
                      <label className="block sm:col-span-3">
                        <span className="mb-0.5 flex items-center justify-between text-[11px] font-medium text-gray-600">
                          <span>Mã SP {items.length > 1 ? `#${idx + 1}` : ''}</span>
                          {it.lookup === 'loading' ? <span className="text-gray-400">Tra…</span> : null}
                          {it.lookup === 'found' ? <span className="text-green-700">✓ Web</span> : null}
                          {it.lookup === 'inferred_1688' ? (
                            <span className="text-blue-700">✓ {it.lookupNote}</span>
                          ) : null}
                          {it.lookup === 'inferred_taobao' ? (
                            <span className="text-orange-700">✓ {it.lookupNote}</span>
                          ) : null}
                          {it.lookup === 'none' ? <span className="text-amber-700">{it.lookupNote}</span> : null}
                        </span>
                        <input
                          className={`${inputCls} font-mono`}
                          value={it.sku}
                          onChange={(e) => updateItem(it.key, { sku: e.target.value, lookup: 'idle', lookupNote: '' })}
                          onBlur={() => void lookupSku(it)}
                          placeholder="A690798493077/M/17"
                        />
                      </label>
                      <label className="block sm:col-span-3">
                        <span className={labelCls}>Tên sản phẩm *</span>
                        <input
                          className={inputCls}
                          value={it.product_name}
                          onChange={(e) => updateItem(it.key, { product_name: e.target.value })}
                          placeholder="Tên sản phẩm"
                        />
                      </label>
                      <label className="block sm:col-span-2">
                        <span className={labelCls}>Màu</span>
                        <input
                          className={inputCls}
                          value={it.color}
                          onChange={(e) => updateItem(it.key, { color: e.target.value })}
                          placeholder="Đen, Trắng…"
                        />
                      </label>
                      <label className="block sm:col-span-1">
                        <span className={labelCls}>Size</span>
                        <input
                          className={inputCls}
                          value={it.size}
                          onChange={(e) => updateItem(it.key, { size: e.target.value })}
                          placeholder="M, 38"
                        />
                      </label>
                      <label className="block sm:col-span-1">
                        <span className={labelCls}>SL</span>
                        <input
                          className={inputCls}
                          type="number"
                          min={1}
                          value={it.quantity}
                          onChange={(e) => handleUnitOrQtyChange(it.key, { quantity: e.target.value })}
                        />
                      </label>
                      <label className="block sm:col-span-2">
                        <span className={labelCls}>Đơn giá</span>
                        <input
                          className={`${inputCls} font-mono`}
                          inputMode="numeric"
                          value={it.unit_price}
                          onChange={(e) => handleUnitOrQtyChange(it.key, { unit_price: e.target.value })}
                          placeholder="vd 450k"
                        />
                      </label>

                      {/* Hàng 2 của sản phẩm: Link TQ + Shop TQ + Thành tiền */}
                      <label className="block sm:col-span-6">
                        <span className="mb-0.5 flex items-center justify-between text-[11px] font-medium text-gray-600">
                          <span>Link TQ (1688 / Taobao / Tmall)</span>
                          {it.source_url.trim() ? (
                            <a
                              href={it.source_url.trim()}
                              target="_blank"
                              rel="noopener noreferrer"
                              referrerPolicy="no-referrer"
                              className="text-[#1a73e8] hover:underline"
                            >
                              Mở link ↗
                            </a>
                          ) : null}
                        </span>
                        <input
                          className={inputCls}
                          value={it.source_url}
                          onChange={(e) => updateItem(it.key, { source_url: e.target.value })}
                          placeholder="Tự điền theo mã A / T / web hoặc dán link…"
                        />
                      </label>
                      <div className="sm:col-span-3">
                        <span className={labelCls}>Shop TQ</span>
                        <p
                          className="truncate rounded-md border border-gray-200 bg-white px-2 py-1.5 text-xs text-gray-700"
                          title={it.shop_name_chinese || 'Tự tra khi mã SP có trên web'}
                        >
                          {it.shop_name_chinese || '—'}
                        </p>
                      </div>
                      <div className="flex items-end justify-between gap-2 sm:col-span-3">
                        <div>
                          <span className={labelCls}>Thành tiền</span>
                          <p className="py-1 text-xs font-bold tabular-nums text-gray-900">
                            {formatVnd(lineTotal)}
                          </p>
                        </div>
                        {items.length > 1 ? (
                          <button
                            type="button"
                            onClick={() => {
                              setCodOverride(null);
                              setItems((rows) => rows.filter((r) => r.key !== it.key));
                            }}
                            className="rounded px-1.5 py-1 text-[11px] text-red-600 hover:bg-red-50"
                          >
                            Xoá
                          </button>
                        ) : null}
                      </div>
                    </div>
                  </div>
                );
              })}
            </div>
          </div>
        </div>

        {/* Footer Thanh toán & Tạo đơn luôn hiển thị rõ không cần cuộn */}
        <div className="shrink-0 border-t border-amber-200 bg-amber-50/80 px-4 py-2.5">
          <div className="grid items-end gap-2 sm:grid-cols-12">
            <label className="block sm:col-span-2">
              <span className={labelCls}>Đã cọc</span>
              <input
                className={`${inputCls} font-mono`}
                inputMode="numeric"
                value={paid}
                onChange={(e) => {
                  setCodOverride(null);
                  setPaid(e.target.value);
                }}
                placeholder="vd 100k"
              />
            </label>
            <label className="block sm:col-span-2">
              <span className={labelCls}>COD khi nhận</span>
              <input
                className={`${inputCls} font-mono font-semibold text-amber-950`}
                inputMode="numeric"
                value={codDisplay}
                onChange={(e) => handleCodChange(e.target.value)}
                placeholder="vd 350k"
              />
            </label>
            <label className="block sm:col-span-2">
              <span className={labelCls}>Phí ship</span>
              <input
                className={`${inputCls} font-mono`}
                inputMode="numeric"
                value={shippingFee}
                onChange={(e) => {
                  setCodOverride(null);
                  setShippingFee(e.target.value);
                }}
                placeholder="0"
              />
            </label>
            <label className="block sm:col-span-3">
              <span className={labelCls}>Ghi chú nội bộ</span>
              <input
                className={inputCls}
                value={adminNote}
                onChange={(e) => setAdminNote(e.target.value)}
                placeholder="Đổi size, giao giờ HC…"
              />
            </label>
            <div className="flex flex-col justify-end gap-1 sm:col-span-3">
              <div className="flex items-center justify-between text-[11px] text-amber-950">
                <span>Tổng: <strong className="tabular-nums">{formatVnd(effectiveTotal)}</strong></span>
                <span>COD: <strong className="tabular-nums text-[#c2410c]">{formatVnd(codNum)}</strong></span>
              </div>
              <button
                type="submit"
                disabled={saving}
                className="w-full rounded-lg bg-[#ea580c] px-3 py-1.5 text-xs font-semibold text-white hover:bg-[#c2410c] disabled:opacity-60"
              >
                {saving ? 'Đang tạo đơn…' : 'Tạo đơn'}
              </button>
            </div>
          </div>
        </div>
      </form>
    </div>
  );
}
