'use client';

import { useEffect, useMemo, useRef, useState } from 'react';
import {
  adminOrderAPI,
  type AdminOrder,
  type ExternalOrderChannel,
  type ExternalOrderCreateInput,
} from '@/lib/admin-api';
import { resolveDisplayImageUrl } from '@/lib/cdn-url';
import { isChinaSourceUrl } from '@/lib/purchase-quick-codes';

type ItemRow = {
  key: number;
  sku: string;
  product_name: string;
  image: string;
  source_url: string;
  shop_name_chinese: string;
  short_ems_name: string;
  weight_grams: number | null;
  color: string;
  size: string;
  quantity: string;
  unit_price: string;
  source_site: '' | '188' | 'gudo';
  lookupFulfillmentSource: '' | 'china' | 'vietnam';
  lookedUpBase: string;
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
    image: '',
    source_url: '',
    shop_name_chinese: '',
    short_ems_name: '',
    weight_grams: null,
    color: '',
    size: '',
    quantity: '1',
    unit_price: '',
    source_site: '',
    lookupFulfillmentSource: '',
    lookedUpBase: '',
    lookup: 'idle',
    lookupNote: '',
  };
}

function extractBaseSku(raw: string): string {
  const m = /^\s*([A-Za-z0-9]+)/.exec(raw || '');
  return m ? m[1].toUpperCase() : '';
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
  const [vnChinaSubmitGuard, setVnChinaSubmitGuard] = useState(false);
  const lookupSeqRef = useRef<Record<number, number>>({});
  const debounceTimersRef = useRef<Record<number, number>>({});

  const clearDebounce = (rowKey: number) => {
    const t = debounceTimersRef.current[rowKey];
    if (t !== undefined) {
      window.clearTimeout(t);
      delete debounceTimersRef.current[rowKey];
    }
  };

  const clearAllDebounces = () => {
    for (const k of Object.keys(debounceTimersRef.current)) {
      window.clearTimeout(debounceTimersRef.current[Number(k)]);
    }
    debounceTimersRef.current = {};
  };

  useEffect(() => () => clearAllDebounces(), []);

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

  const hasChinaIndicators = useMemo(
    () =>
      items.some(
        (it) =>
          isChinaSourceUrl(it.source_url) ||
          it.source_site === 'gudo' ||
          it.lookup === 'inferred_1688' ||
          it.lookup === 'inferred_taobao' ||
          it.lookupFulfillmentSource === 'china' ||
          Boolean(it.shop_name_chinese.trim()),
      ),
    [items],
  );

  const hasLookupVietnamOnly = useMemo(() => {
    const active = items.filter((it) => it.sku.trim() || it.product_name.trim() || it.source_url.trim());
    return (
      active.length > 0 &&
      !hasChinaIndicators &&
      active.every((it) => it.lookupFulfillmentSource === 'vietnam')
    );
  }, [items, hasChinaIndicators]);

  const updateItem = (key: number, patch: Partial<ItemRow>) => {
    setVnChinaSubmitGuard(false);
    setItems((rows) => rows.map((r) => (r.key === key ? { ...r, ...patch } : r)));
  };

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

  const lookupSku = async (rowKey: number, rawSku: string) => {
    clearDebounce(rowKey);
    const sku = rawSku.trim();
    const base = extractBaseSku(sku);
    if (!base) return;
    const seq = (lookupSeqRef.current[rowKey] || 0) + 1;
    lookupSeqRef.current[rowKey] = seq;
    const hint = parseSkuHint(sku);

    setItems((rows) =>
      rows.map((r) =>
        r.key === rowKey
          ? {
              ...r,
              lookup: 'loading',
              lookupNote: '',
              size: hint.inferredSize ?? r.size,
              source_url: hint.inferredUrl || r.source_url,
            }
          : r,
      ),
    );

    try {
      const p = await adminOrderAPI.lookupExternalProduct(sku);
      if (lookupSeqRef.current[rowKey] !== seq) return;
      if (p) {
        const site: '188' | 'gudo' = p.source_site === 'gudo' ? 'gudo' : '188';
        setCodOverride(null);
        setItems((rows) =>
          rows.map((r) => {
            if (r.key !== rowKey) return r;
            const curHint = parseSkuHint(r.sku);
            return {
              ...r,
              lookup: 'found',
              source_site: site,
              lookupFulfillmentSource:
                p.fulfillment_source === 'vietnam'
                  ? 'vietnam'
                  : p.fulfillment_source === 'china' || site === 'gudo'
                    ? 'china'
                    : '',
              lookedUpBase: base,
              lookupNote: site === 'gudo' ? 'Gudo.vn' : '188.com.vn',
              product_name: p.name || '',
              unit_price: p.price > 0 ? String(Math.round(p.price)) : '',
              source_url: p.source_url || curHint.inferredUrl || '',
              shop_name_chinese: p.shop_name_chinese || r.shop_name_chinese,
              short_ems_name: p.short_ems_name || '',
              weight_grams: p.weight_grams ?? null,
              image: p.image || '',
              size: curHint.inferredSize || r.size,
            };
          }),
        );
        return;
      }

      if (hint.platform === '1688' && hint.inferredUrl) {
        setCodOverride(null);
        setItems((rows) =>
          rows.map((r) => {
            if (r.key !== rowKey) return r;
            const curHint = parseSkuHint(r.sku);
            return {
              ...r,
              lookup: 'inferred_1688',
              source_site: '',
              lookupFulfillmentSource: 'china',
              lookedUpBase: base,
              lookupNote: `1688 #${hint.itemId}`,
              product_name: '',
              unit_price: '',
              source_url: curHint.inferredUrl || hint.inferredUrl || '',
              shop_name_chinese: r.shop_name_chinese,
              image: '',
              size: curHint.inferredSize || '',
            };
          }),
        );
        return;
      }
      if (hint.platform === 'taobao' && hint.inferredUrl) {
        setCodOverride(null);
        setItems((rows) =>
          rows.map((r) => {
            if (r.key !== rowKey) return r;
            const curHint = parseSkuHint(r.sku);
            return {
              ...r,
              lookup: 'inferred_taobao',
              source_site: '',
              lookupFulfillmentSource: 'china',
              lookedUpBase: base,
              lookupNote: `Taobao #${hint.itemId}`,
              product_name: '',
              unit_price: '',
              source_url: curHint.inferredUrl || hint.inferredUrl || '',
              shop_name_chinese: r.shop_name_chinese,
              image: '',
              size: curHint.inferredSize || '',
            };
          }),
        );
        return;
      }

      setItems((rows) =>
        rows.map((r) =>
          r.key === rowKey
            ? {
                ...r,
                lookup: 'none',
                source_site: '',
                lookupFulfillmentSource: '',
                lookedUpBase: base,
                lookupNote: 'Nhập tay',
                image: '',
              }
            : r,
        ),
      );
    } catch {
      if (lookupSeqRef.current[rowKey] !== seq) return;
      if (hint.platform === '1688' && hint.inferredUrl) {
        setItems((rows) =>
          rows.map((r) =>
            r.key === rowKey
              ? {
                  ...r,
                  lookup: 'inferred_1688',
                  source_site: '',
                  lookupFulfillmentSource: 'china',
                  lookedUpBase: base,
                  lookupNote: `1688 #${hint.itemId}`,
                  source_url: hint.inferredUrl || '',
                  image: '',
                }
              : r,
          ),
        );
      } else if (hint.platform === 'taobao' && hint.inferredUrl) {
        setItems((rows) =>
          rows.map((r) =>
            r.key === rowKey
              ? {
                  ...r,
                  lookup: 'inferred_taobao',
                  source_site: '',
                  lookupFulfillmentSource: 'china',
                  lookedUpBase: base,
                  lookupNote: `Taobao #${hint.itemId}`,
                  source_url: hint.inferredUrl || '',
                  image: '',
                }
              : r,
          ),
        );
      } else {
        setItems((rows) =>
          rows.map((r) =>
            r.key === rowKey
              ? {
                  ...r,
                  lookup: 'none',
                  source_site: '',
                  lookupFulfillmentSource: '',
                  lookedUpBase: base,
                  lookupNote: 'Nhập tay',
                }
              : r,
          ),
        );
      }
    }
  };

  const handleSkuChange = (row: ItemRow, nextSku: string) => {
    const prevBase = extractBaseSku(row.sku);
    const nextBase = extractBaseSku(nextSku);
    const baseChanged = nextBase !== prevBase;
    const prevHint = parseSkuHint(row.sku);
    const nextHint = parseSkuHint(nextSku);
    const justTypedSlash = !row.sku.includes('/') && nextSku.includes('/') && nextBase.length >= 2;
    const shouldLookupNow =
      justTypedSlash || (baseChanged && nextSku.includes('/') && nextBase.length >= 2);

    if (baseChanged) {
      lookupSeqRef.current[row.key] = (lookupSeqRef.current[row.key] || 0) + 1;
      const hadAutoData = row.lookedUpBase !== '' || row.lookup !== 'idle' || nextBase === '';
      if (hadAutoData) {
        setCodOverride(null);
      }
      setItems((rows) =>
        rows.map((r) => {
          if (r.key !== row.key) return r;
          if (hadAutoData) {
            return {
              ...r,
              sku: nextSku,
              product_name: '',
              image: '',
              source_url: nextHint.inferredUrl || '',
              shop_name_chinese: '',
              short_ems_name: '',
              weight_grams: null,
              color: '',
              size: nextHint.inferredSize || '',
              unit_price: '',
              source_site: '',
              lookupFulfillmentSource: '',
              lookedUpBase: '',
              lookup: 'idle',
              lookupNote: '',
            };
          }
          return {
            ...r,
            sku: nextSku,
            source_url: nextHint.inferredUrl || r.source_url,
            size: nextHint.inferredSize || r.size,
            lookup: 'idle',
            lookupNote: '',
          };
        }),
      );
    } else {
      const sizeChanged = nextHint.inferredSize !== prevHint.inferredSize;
      setItems((rows) =>
        rows.map((r) =>
          r.key === row.key
            ? {
                ...r,
                sku: nextSku,
                size: sizeChanged ? nextHint.inferredSize || '' : r.size,
              }
            : r,
        ),
      );
    }

    if (shouldLookupNow && (baseChanged || row.lookedUpBase !== nextBase)) {
      void lookupSku(row.key, nextSku);
      return;
    }

    // Tự tra sau 450ms khi gõ đủ mã dạng C9234 / Cl3009 (kể cả chưa bấm dấu "/")
    clearDebounce(row.key);
    if (baseChanged && /^[A-Z]{1,3}\d{3,}$/.test(nextBase)) {
      debounceTimersRef.current[row.key] = window.setTimeout(() => {
        delete debounceTimersRef.current[row.key];
        void lookupSku(row.key, nextSku);
      }, 450);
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
    clearAllDebounces();
    lookupSeqRef.current = {};
    setItems([emptyRow()]);
    setError(null);
    setVnChinaSubmitGuard(false);
  };

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !saving) onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [open, saving, onClose]);

  const doCreateOrder = async (overrideSource?: 'china' | 'vietnam') => {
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
    if (phone.trim() && phone.replace(/\D/g, '').length < 9) {
      setError('Số điện thoại không hợp lệ — để trống nếu khách chưa cho.');
      return;
    }

    const effectiveSource = overrideSource ?? source;
    if (!overrideSource && effectiveSource === 'vietnam' && hasChinaIndicators) {
      setVnChinaSubmitGuard(true);
      return;
    }
    setVnChinaSubmitGuard(false);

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
      fulfillment_source: effectiveSource,
      shipping_fee: shipNum,
      paid_amount: paidNum,
      admin_note: noteParts.join('\n') || undefined,
      items: cleanItems.map((it) => {
        const hint = parseSkuHint(it.sku);
        return {
          sku: it.sku.trim() || undefined,
          product_name: it.product_name.trim() || undefined,
          image: it.image.trim() || undefined,
          source_url: it.source_url.trim() || hint.inferredUrl || undefined,
          shop_name_chinese: it.shop_name_chinese.trim() || undefined,
          short_ems_name: it.short_ems_name.trim() || undefined,
          weight_grams: it.weight_grams && it.weight_grams > 0 ? it.weight_grams : undefined,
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

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    await doCreateOrder();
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
              Mã <span className="font-mono">C9234/</span> (188) · <span className="font-mono">Cl3009/</span> (Gudo) ·{' '}
              <span className="font-mono">A…</span>→1688 · <span className="font-mono">T…</span>→Taobao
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
                    onClick={() => {
                      setSource(k);
                      setVnChinaSubmitGuard(false);
                    }}
                    aria-pressed={source === k}
                    className={`rounded-md border px-2.5 py-1 text-xs font-medium ${
                      source === k
                        ? k === 'china'
                          ? 'border-[#ea580c] bg-orange-50 text-[#c2410c]'
                          : 'border-emerald-600 bg-emerald-50 text-emerald-800'
                        : 'border-gray-300 bg-white text-gray-700 hover:bg-gray-50'
                    }`}
                  >
                    {label}
                  </button>
                ))}
              </div>
            </div>

            {source === 'vietnam' && hasChinaIndicators ? (
              <div className="mt-2 flex flex-wrap items-center justify-between gap-2 rounded-md border border-amber-300 bg-amber-50 px-2.5 py-1.5 text-[11px] text-amber-950">
                <span>
                  Có sản phẩm đặt từ TQ (1688 / Taobao / Gudo / có Shop TQ) nhưng bạn đang chọn{' '}
                  <strong>Kho VN</strong> — đơn Kho VN sẽ không hiện ở mục «Đã đặt» và không bấm được «Đã đặt».
                </span>
                <button
                  type="button"
                  onClick={() => {
                    setSource('china');
                    setVnChinaSubmitGuard(false);
                  }}
                  className="shrink-0 rounded-md bg-[#ea580c] px-2.5 py-1 font-semibold text-white hover:bg-[#c2410c]"
                >
                  Đổi về Đặt TQ
                </button>
              </div>
            ) : null}

            {source === 'china' && hasLookupVietnamOnly ? (
              <div className="mt-2 flex flex-wrap items-center justify-between gap-2 rounded-md border border-emerald-200 bg-emerald-50 px-2.5 py-1.5 text-[11px] text-emerald-900">
                <span>Sản phẩm vừa tra đang là hàng có sẵn tại Kho VN.</span>
                <button
                  type="button"
                  onClick={() => {
                    setSource('vietnam');
                    setVnChinaSubmitGuard(false);
                  }}
                  className="shrink-0 rounded-md border border-emerald-400 bg-white px-2 py-0.5 font-semibold text-emerald-800 hover:bg-emerald-100"
                >
                  Chuyển sang Kho VN
                </button>
              </div>
            ) : null}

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
                <span className={labelCls}>Số điện thoại</span>
                <input
                  className={`${inputCls} font-mono`}
                  value={phone}
                  onChange={(e) => setPhone(e.target.value)}
                  inputMode="tel"
                  placeholder="Chưa có thì để trống"
                />
              </label>
              <label className="block sm:col-span-5">
                <span className={labelCls}>Địa chỉ giao hàng</span>
                <input
                  className={inputCls}
                  value={address}
                  onChange={(e) => setAddress(e.target.value)}
                  placeholder="Số nhà, đường, xã/phường, tỉnh/TP — chưa có thì để trống"
                />
                {!phone.trim() || !address.trim() ? (
                  <span className="mt-1 block text-[11px] font-medium text-amber-700">
                    Thiếu {[!phone.trim() ? 'SĐT' : '', !address.trim() ? 'địa chỉ' : ''].filter(Boolean).join(' & ')} — vẫn tạo được
                    đơn, tự gắn tag «Chưa đủ thông tin» (bổ sung sau bằng «Sửa đơn»).
                  </span>
                ) : null}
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
                          {it.lookup === 'found' ? (
                            <span className={it.source_site === 'gudo' ? 'font-semibold text-indigo-700' : 'text-green-700'}>
                              ✓ {it.lookupNote || 'Web'}
                            </span>
                          ) : null}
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
                          onChange={(e) => handleSkuChange(it, e.target.value)}
                          onBlur={() => {
                            const base = extractBaseSku(it.sku);
                            if (base && (it.lookedUpBase !== base || it.lookup === 'idle')) {
                              void lookupSku(it.key, it.sku);
                            }
                          }}
                          onKeyDown={(e) => {
                            if (e.key === 'Enter') {
                              const base = extractBaseSku(it.sku);
                              if (base && (it.lookedUpBase !== base || it.lookup === 'idle')) {
                                e.preventDefault();
                                void lookupSku(it.key, it.sku);
                              }
                            }
                          }}
                          placeholder="C9234/L hoặc Cl3009/38"
                        />
                      </label>
                      <label className="block sm:col-span-3">
                        <span className={labelCls}>Tên sản phẩm *</span>
                        <div className="flex items-center gap-1.5">
                          {it.image.trim() ? (
                            // eslint-disable-next-line @next/next/no-img-element
                            <img
                              src={resolveDisplayImageUrl(it.image.trim()) || it.image.trim()}
                              alt=""
                              className="h-7 w-7 shrink-0 rounded border border-gray-200 object-cover"
                              referrerPolicy="no-referrer"
                            />
                          ) : null}
                          <input
                            className={inputCls}
                            value={it.product_name}
                            onChange={(e) => updateItem(it.key, { product_name: e.target.value })}
                            placeholder="Tên sản phẩm"
                          />
                        </div>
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
                      <label className="block sm:col-span-3">
                        <span className={labelCls}>Shop TQ</span>
                        <input
                          className={inputCls}
                          value={it.shop_name_chinese}
                          onChange={(e) => updateItem(it.key, { shop_name_chinese: e.target.value })}
                          maxLength={255}
                          placeholder="Nhập tên shop TQ…"
                          title={it.shop_name_chinese || 'Nhập tay tên shop TQ hoặc tự điền khi mã SP có trên web'}
                        />
                      </label>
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
          {vnChinaSubmitGuard && source === 'vietnam' && hasChinaIndicators ? (
            <div
              role="alert"
              className="mb-2 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-amber-400 bg-white px-3 py-2 text-xs text-amber-950 shadow-sm"
            >
              <span>
                <strong>Xác nhận nguồn kho:</strong> Đơn có sản phẩm link TQ / Gudo nhưng đang chọn{' '}
                <strong>Kho VN</strong> (sẽ không bấm được «Đã đặt»). Bạn muốn đổi về <strong>Đặt TQ</strong> luôn không?
              </span>
              <div className="flex flex-wrap items-center gap-1.5">
                <button
                  type="button"
                  disabled={saving}
                  onClick={() => {
                    setSource('china');
                    void doCreateOrder('china');
                  }}
                  className="rounded-md bg-[#ea580c] px-2.5 py-1 font-semibold text-white hover:bg-[#c2410c] disabled:opacity-60"
                >
                  Đổi về Đặt TQ &amp; Tạo đơn
                </button>
                <button
                  type="button"
                  disabled={saving}
                  onClick={() => void doCreateOrder('vietnam')}
                  className="rounded-md border border-gray-300 bg-white px-2.5 py-1 font-medium text-gray-700 hover:bg-gray-50 disabled:opacity-60"
                >
                  Vẫn tạo Kho VN
                </button>
              </div>
            </div>
          ) : null}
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
