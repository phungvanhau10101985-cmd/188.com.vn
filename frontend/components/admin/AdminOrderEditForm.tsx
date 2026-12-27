'use client';

import { useMemo, useState } from 'react';
import {
  adminOrderAPI,
  type AdminOrder,
  type AdminOrderEditInput,
  type AdminOrderEditItemInput,
} from '@/lib/admin-api';
import { partialDepositAmount } from '@/lib/order-deposit';
import { isChinaSourceUrl } from '@/lib/purchase-quick-codes';

type Notify = (type: 'ok' | 'err', msg: string) => void;

type Props = {
  order: AdminOrder;
  onCancel: () => void;
  onSaved: (order: AdminOrder) => void;
  notify: Notify;
};

type Row = {
  key: string;
  id?: number;
  sku: string;
  product_name: string;
  product_image: string;
  source_url: string;
  shop_name_chinese: string;
  color: string;
  size: string;
  quantity: string;
  unit_price: number;
  inactiveLabel?: string;
  lookupBusy?: boolean;
};

const INACTIVE_LABELS: Record<string, string> = {
  out_of_stock: 'Hết hàng — không tính tiền',
  cancelled: 'Khách huỷ dòng — không tính tiền',
};

const SHIPPED_STATUSES = ['shipping', 'delivered', 'completed', 'returned'];

function num(value: unknown): number {
  if (value == null || value === '') return 0;
  const x = typeof value === 'number' ? value : parseFloat(String(value).replace(/\s/g, '').replace(/,/g, ''));
  return Number.isFinite(x) ? x : 0;
}

function formatVnd(n: number) {
  return new Intl.NumberFormat('vi-VN', { style: 'currency', currency: 'VND' }).format(Number.isFinite(n) ? n : 0);
}

function digitsToNumber(raw: string): number {
  const d = raw.replace(/\D/g, '');
  return d ? Math.min(Number(d), 99_999_999_999) : 0;
}

function MoneyInput({
  value,
  onChange,
  className = '',
  ariaLabel,
}: {
  value: number;
  onChange: (n: number) => void;
  className?: string;
  ariaLabel?: string;
}) {
  return (
    <input
      type="text"
      inputMode="numeric"
      aria-label={ariaLabel}
      value={value ? new Intl.NumberFormat('vi-VN').format(value) : '0'}
      onChange={(e) => onChange(digitsToNumber(e.target.value))}
      className={`w-full rounded border border-gray-200 px-2 py-1.5 text-right text-sm tabular-nums focus:border-[#ea580c] focus:outline-none ${className}`}
    />
  );
}

let rowSeq = 0;
function newKey() {
  rowSeq += 1;
  return `new-${Date.now()}-${rowSeq}`;
}

function rowsFromOrder(order: AdminOrder): Row[] {
  return (order.items || []).map((it) => ({
    key: `item-${it.id}`,
    id: it.id,
    sku: it.product_sku || it.product_code || '',
    product_name: it.product_name || '',
    product_image: it.product_image || '',
    source_url: it.product_url || '',
    shop_name_chinese: it.shop_name_chinese || '',
    color: it.selected_color_name || it.selected_color || '',
    size: it.selected_size || '',
    quantity: String(it.quantity || 1),
    unit_price: num(it.unit_price),
    inactiveLabel: INACTIVE_LABELS[it.purchase_status || ''],
  }));
}

const inputCls =
  'mt-1 w-full rounded border border-gray-200 px-2 py-1.5 text-sm text-gray-900 focus:border-[#ea580c] focus:outline-none';

export default function AdminOrderEditForm({ order, onCancel, onSaved, notify }: Props) {
  const originalSource: 'china' | 'vietnam' =
    (order.fulfillment_source || '').trim().toLowerCase() === 'china' ? 'china' : 'vietnam';
  const [fulfillmentSource, setFulfillmentSource] = useState<'china' | 'vietnam'>(originalSource);
  const [customerName, setCustomerName] = useState(order.customer_name || '');
  const [customerPhone, setCustomerPhone] = useState(order.customer_phone || '');
  const [customerEmail, setCustomerEmail] = useState(order.customer_email || '');
  const [customerAddress, setCustomerAddress] = useState(order.customer_address || '');
  const [customerNote, setCustomerNote] = useState(order.customer_note || '');
  const [shippingFee, setShippingFee] = useState(num(order.shipping_fee));
  const [discount, setDiscount] = useState(num(order.discount_amount));
  const [depositPaid, setDepositPaid] = useState(num(order.deposit_paid));
  const [depositAmount, setDepositAmount] = useState(num(order.deposit_amount));
  const [depositTouched, setDepositTouched] = useState(false);
  const [rows, setRows] = useState<Row[]>(() => rowsFromOrder(order));
  const [itemsDirty, setItemsDirty] = useState(false);
  const [reason, setReason] = useState('');
  const [saving, setSaving] = useState(false);

  const isSourceLocked =
    SHIPPED_STATUSES.includes(order.status) ||
    order.status === 'cancelled' ||
    Boolean(order.shipped_at) ||
    Boolean((order.tracking_number || '').trim());
  const hasChinaPurchaseData = (order.items || []).some(
    (it) =>
      Boolean(it.purchased_at) ||
      Boolean((it.tq_order_no || '').trim()) ||
      Boolean((it.tq_tracking_no || '').trim()) ||
      Boolean(it.received_at),
  );
  const hasChinaSignals = rows.some(
    (r) => isChinaSourceUrl(r.source_url) || Boolean(r.shop_name_chinese.trim()),
  );

  const originalPaid = num(order.deposit_paid);
  const wallet = num(order.wallet_amount_used);
  const requiresDeposit =
    !!order.requires_deposit || (order.items || []).some((i) => i.requires_deposit) || depositPaid > 0;

  const money = useMemo(() => {
    const subtotal = rows.reduce((sum, r) => {
      if (r.inactiveLabel) return sum;
      const qty = Math.max(0, Math.round(num(r.quantity)));
      return sum + qty * r.unit_price;
    }, 0);
    const total = Math.max(0, subtotal + shippingFee - discount - wallet);
    let need = depositAmount;
    if (!depositTouched && depositPaid <= 0 && requiresDeposit) {
      const pct = Number(order.deposit_percentage) || 0;
      if (pct >= 100 || order.deposit_type === 'percent_100') need = total;
      else if (pct > 0) need = Math.min(total, partialDepositAmount(Math.max(0, total - shippingFee), pct));
    }
    let remaining: number;
    if (depositPaid > 0) remaining = total - depositPaid;
    else if (requiresDeposit) remaining = total - need;
    else remaining = total;
    return { subtotal, total, need, remaining: Math.max(0, Math.round(remaining)) };
  }, [rows, shippingFee, discount, wallet, depositAmount, depositTouched, depositPaid, requiresDeposit, order]);

  const updateRow = (key: string, patch: Partial<Row>) => {
    setRows((prev) => prev.map((r) => (r.key === key ? { ...r, ...patch } : r)));
    setItemsDirty(true);
  };

  const removeRow = (key: string) => {
    setRows((prev) => prev.filter((r) => r.key !== key));
    setItemsDirty(true);
  };

  const addRow = () => {
    setRows((prev) => [
      ...prev,
      {
        key: newKey(),
        sku: '',
        product_name: '',
        product_image: '',
        source_url: '',
        shop_name_chinese: '',
        color: '',
        size: '',
        quantity: '1',
        unit_price: 0,
      },
    ]);
    setItemsDirty(true);
  };

  const lookupSku = async (row: Row) => {
    const sku = row.sku.trim();
    if (!sku) {
      notify('err', 'Nhập mã SP trước khi tra');
      return;
    }
    setRows((prev) => prev.map((r) => (r.key === row.key ? { ...r, lookupBusy: true } : r)));
    try {
      const found = await adminOrderAPI.lookupExternalProduct(sku);
      if (!found) {
        notify('err', `Không tìm thấy sản phẩm mã ${sku} — nhập tay thông tin`);
        setRows((prev) => prev.map((r) => (r.key === row.key ? { ...r, lookupBusy: false } : r)));
        return;
      }
      const sizeFromSku = sku.split('/')[1]?.trim() || '';
      updateRow(row.key, {
        lookupBusy: false,
        product_name: found.name || row.product_name,
        unit_price: found.price > 0 ? Math.round(found.price) : row.unit_price,
        product_image: found.image || row.product_image,
        source_url: found.source_url || row.source_url,
        shop_name_chinese: found.shop_name_chinese || row.shop_name_chinese,
        size: row.size || sizeFromSku,
      });
      notify('ok', `Đã lấy thông tin SP ${found.code || sku}`);
    } catch (err: unknown) {
      setRows((prev) => prev.map((r) => (r.key === row.key ? { ...r, lookupBusy: false } : r)));
      notify('err', err instanceof Error ? err.message : 'Không tra được mã SP');
    }
  };

  const handleSave = async () => {
    if (!customerName.trim()) return notify('err', 'Nhập tên người nhận');
    if (customerPhone.trim() && customerPhone.replace(/\D/g, '').length < 9) {
      return notify('err', 'Số điện thoại người nhận không hợp lệ — để trống nếu khách chưa cho');
    }
    if (!rows.length) return notify('err', 'Đơn phải có ít nhất 1 sản phẩm');
    for (const [i, r] of rows.entries()) {
      if (!r.product_name.trim() && !r.sku.trim()) return notify('err', `Dòng ${i + 1}: nhập tên hoặc mã sản phẩm`);
      if (Math.round(num(r.quantity)) < 1) return notify('err', `Dòng ${i + 1}: số lượng phải ≥ 1`);
    }
    if (originalPaid > 0 && depositPaid <= 0) {
      return notify('err', 'Muốn bỏ tiền cọc, dùng nút «Duyệt hoàn cọc»');
    }

    const payload: AdminOrderEditInput = {
      customer_name: customerName.trim(),
      customer_phone: customerPhone.trim(),
      customer_email: customerEmail.trim(),
      customer_address: customerAddress.trim(),
      customer_note: customerNote.trim(),
      shipping_fee: shippingFee,
      discount_amount: discount,
      reason: reason.trim() || undefined,
    };
    if (fulfillmentSource !== originalSource) payload.fulfillment_source = fulfillmentSource;
    if (depositPaid !== originalPaid) payload.deposit_paid = depositPaid;
    if (depositTouched) payload.deposit_amount = depositAmount;
    if (itemsDirty) {
      payload.items = rows.map(
        (r): AdminOrderEditItemInput => ({
          ...(r.id ? { id: r.id } : {}),
          sku: r.sku.trim(),
          product_name: r.product_name.trim(),
          product_image: r.product_image.trim(),
          source_url: r.source_url.trim(),
          shop_name_chinese: r.shop_name_chinese.trim(),
          color: r.color.trim(),
          size: r.size.trim(),
          quantity: Math.round(num(r.quantity)),
          unit_price: r.unit_price,
        }),
      );
    }

    setSaving(true);
    try {
      const updated = await adminOrderAPI.editOrder(order.id, payload);
      notify('ok', 'Đã lưu đơn — bản đơn cũ đã được lưu vào lịch sử sửa');
      onSaved(updated);
    } catch (err: unknown) {
      notify('err', err instanceof Error ? err.message : 'Không lưu được đơn');
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="space-y-4">
      {SHIPPED_STATUSES.includes(order.status) ? (
        <div className="rounded-lg border border-amber-300 bg-amber-50 px-3 py-2 text-sm text-amber-900">
          Đơn đã gửi đi — sửa ở đây chỉ cập nhật dữ liệu trên hệ thống, không tự sửa vận đơn/COD bên EMS.
        </div>
      ) : null}

      <section className="rounded-lg border border-gray-200 p-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h3 className="font-semibold text-gray-900">Nguồn kho xử lý</h3>
            <p className="text-xs text-gray-500">
              Đơn «Đặt TQ» đi luồng đặt hàng TQ (Chưa đặt / Đã đặt / mã VC TQ). Đơn «Kho VN» lấy sẵn tại kho Việt Nam, không bấm «Đã đặt».
            </p>
          </div>
          <div className="flex items-center gap-1.5">
            {(
              [
                ['china', 'Đặt TQ'],
                ['vietnam', 'Kho VN'],
              ] as const
            ).map(([k, label]) => {
              const disabled =
                isSourceLocked || (k === 'vietnam' && originalSource === 'china' && hasChinaPurchaseData);
              const active = fulfillmentSource === k;
              return (
                <button
                  key={k}
                  type="button"
                  disabled={disabled}
                  onClick={() => setFulfillmentSource(k)}
                  aria-pressed={active}
                  className={`rounded-lg border px-3 py-1.5 text-sm font-medium transition-colors disabled:cursor-not-allowed disabled:opacity-50 ${
                    active
                      ? k === 'china'
                        ? 'border-[#ea580c] bg-orange-50 text-[#c2410c]'
                        : 'border-emerald-600 bg-emerald-50 text-emerald-800'
                      : 'border-gray-300 bg-white text-gray-700 hover:bg-gray-50'
                  }`}
                >
                  {label}
                </button>
              );
            })}
          </div>
        </div>
        {isSourceLocked ? (
          <p className="mt-2 text-xs text-gray-500">Đơn đã gửi / hoàn / huỷ — không thể đổi nguồn kho.</p>
        ) : originalSource === 'china' && hasChinaPurchaseData ? (
          <p className="mt-2 text-xs text-gray-500">
            Đơn đã có dữ liệu đặt hàng TQ (Đã đặt / mã đơn TQ / mã VC / về kho) — cần xoá dữ liệu đặt TQ trước mới chuyển sang Kho VN được.
          </p>
        ) : null}
        {fulfillmentSource === 'vietnam' && hasChinaSignals ? (
          <div className="mt-2 flex flex-wrap items-center justify-between gap-2 rounded-md border border-amber-300 bg-amber-50 px-3 py-2 text-xs text-amber-900">
            <span>
              Phát hiện sản phẩm có link TQ (1688/Taobao/Tmall) hoặc Shop TQ nhưng nguồn đang là <strong>Kho VN</strong> — đơn sẽ không hiện ở mục «Đã đặt».
            </span>
            {!isSourceLocked ? (
              <button
                type="button"
                onClick={() => setFulfillmentSource('china')}
                className="shrink-0 rounded-md bg-[#ea580c] px-2.5 py-1 font-semibold text-white hover:bg-[#c2410c]"
              >
                Chuyển sang Đặt TQ
              </button>
            ) : null}
          </div>
        ) : null}
        {fulfillmentSource !== originalSource ? (
          <p className="mt-2 text-xs font-medium text-blue-700">
            Khi bấm «Lưu thay đổi», nguồn đơn và toàn bộ sản phẩm sẽ chuyển sang «{fulfillmentSource === 'china' ? 'Đặt TQ' : 'Kho VN'}», đồng bộ lại lịch trình vận chuyển và lưu lịch sử sửa.
          </p>
        ) : null}
      </section>

      <section className="rounded-lg border border-gray-200 p-4">
        <h3 className="mb-3 font-semibold text-gray-900">Người nhận</h3>
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <label className="block text-xs text-gray-600">
            Tên người nhận *
            <input value={customerName} onChange={(e) => setCustomerName(e.target.value)} className={inputCls} />
          </label>
          <label className="block text-xs text-gray-600">
            Số điện thoại người nhận
            <input
              value={customerPhone}
              onChange={(e) => setCustomerPhone(e.target.value)}
              inputMode="tel"
              placeholder="Chưa có thì để trống"
              className={inputCls}
            />
          </label>
          <label className="block text-xs text-gray-600 sm:col-span-2">
            Địa chỉ nhận hàng
            <textarea
              value={customerAddress}
              onChange={(e) => setCustomerAddress(e.target.value)}
              rows={2}
              placeholder="Chưa có thì để trống"
              className={inputCls}
            />
            {!customerPhone.trim() || !customerAddress.trim() ? (
              <span className="mt-1 block text-[11px] font-medium text-amber-700">
                Còn thiếu thông tin nhận hàng — đơn giữ tag «Chưa đủ thông tin» và chưa gửi EMS được; nhập đủ SĐT &amp;
                địa chỉ thì tag tự gỡ.
              </span>
            ) : null}
          </label>
          <label className="block text-xs text-gray-600">
            Email
            <input value={customerEmail} onChange={(e) => setCustomerEmail(e.target.value)} className={inputCls} />
          </label>
          <label className="block text-xs text-gray-600">
            Ghi chú của khách
            <input value={customerNote} onChange={(e) => setCustomerNote(e.target.value)} className={inputCls} />
          </label>
        </div>
      </section>

      <section className="rounded-lg border border-gray-200 p-4">
        <div className="mb-3 flex items-center justify-between gap-2">
          <h3 className="font-semibold text-gray-900">Sản phẩm đặt</h3>
          <button
            type="button"
            onClick={addRow}
            className="rounded-lg border border-[#ea580c] px-3 py-1.5 text-sm font-medium text-[#ea580c] hover:bg-orange-50"
          >
            + Thêm sản phẩm
          </button>
        </div>
        <div className="space-y-3">
          {rows.map((r, idx) => {
            const qty = Math.max(0, Math.round(num(r.quantity)));
            return (
              <div key={r.key} className="rounded-lg border border-gray-100 bg-gray-50/60 p-3">
                <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
                  <span className="text-xs font-semibold text-gray-500">
                    Dòng {idx + 1}
                    {r.id ? ` · #${r.id}` : ' · mới'}
                    {r.inactiveLabel ? <span className="ml-2 text-red-600">({r.inactiveLabel})</span> : null}
                  </span>
                  <button
                    type="button"
                    onClick={() => removeRow(r.key)}
                    className="rounded px-2 py-0.5 text-xs font-medium text-red-600 hover:bg-red-50"
                  >
                    Xoá dòng
                  </button>
                </div>
                <div className="grid grid-cols-1 gap-2 sm:grid-cols-12">
                  <label className="block text-xs text-gray-600 sm:col-span-4">
                    Mã SP (SKU)
                    <div className="mt-1 flex gap-1">
                      <input
                        value={r.sku}
                        onChange={(e) => updateRow(r.key, { sku: e.target.value })}
                        placeholder="VD: B5817/2XL/1"
                        className="w-full rounded border border-gray-200 px-2 py-1.5 text-sm focus:border-[#ea580c] focus:outline-none"
                      />
                      <button
                        type="button"
                        disabled={r.lookupBusy}
                        onClick={() => void lookupSku(r)}
                        title="Tra mã để lấy tên, giá, ảnh, link"
                        className="shrink-0 rounded border border-gray-300 bg-white px-2 text-xs hover:bg-gray-100 disabled:opacity-50"
                      >
                        {r.lookupBusy ? '…' : 'Tra'}
                      </button>
                    </div>
                  </label>
                  <label className="block text-xs text-gray-600 sm:col-span-8">
                    Tên sản phẩm *
                    <input
                      value={r.product_name}
                      onChange={(e) => updateRow(r.key, { product_name: e.target.value })}
                      className={inputCls}
                    />
                  </label>
                  <label className="block text-xs text-gray-600 sm:col-span-3">
                    Màu
                    <input
                      value={r.color}
                      onChange={(e) => updateRow(r.key, { color: e.target.value })}
                      className={inputCls}
                    />
                  </label>
                  <label className="block text-xs text-gray-600 sm:col-span-2">
                    Size
                    <input
                      value={r.size}
                      onChange={(e) => updateRow(r.key, { size: e.target.value })}
                      className={inputCls}
                    />
                  </label>
                  <label className="block text-xs text-gray-600 sm:col-span-2">
                    SL
                    <input
                      type="number"
                      min={1}
                      value={r.quantity}
                      onChange={(e) => updateRow(r.key, { quantity: e.target.value })}
                      className={`${inputCls} text-right`}
                    />
                  </label>
                  <label className="block text-xs text-gray-600 sm:col-span-3">
                    Đơn giá (đ)
                    <div className="mt-1">
                      <MoneyInput value={r.unit_price} onChange={(n) => updateRow(r.key, { unit_price: n })} />
                    </div>
                  </label>
                  <div className="text-xs text-gray-600 sm:col-span-2">
                    Thành tiền
                    <p className="mt-2 text-right text-sm font-semibold tabular-nums text-gray-900">
                      {formatVnd(qty * r.unit_price)}
                    </p>
                  </div>
                  <label className="block text-xs text-gray-600 sm:col-span-6">
                    Link Trung Quốc
                    <input
                      value={r.source_url}
                      onChange={(e) => updateRow(r.key, { source_url: e.target.value })}
                      placeholder="https://detail.1688.com/offer/…"
                      className={inputCls}
                    />
                  </label>
                  <label className="block text-xs text-gray-600 sm:col-span-6">
                    Link ảnh
                    <input
                      value={r.product_image}
                      onChange={(e) => updateRow(r.key, { product_image: e.target.value })}
                      className={inputCls}
                    />
                  </label>
                  <label className="block text-xs text-gray-600 sm:col-span-6">
                    Shop TQ
                    <input
                      value={r.shop_name_chinese}
                      onChange={(e) => updateRow(r.key, { shop_name_chinese: e.target.value })}
                      className={inputCls}
                    />
                  </label>
                </div>
              </div>
            );
          })}
          {!rows.length ? <p className="text-sm text-red-600">Đơn phải có ít nhất 1 sản phẩm.</p> : null}
        </div>
      </section>

      <section className="rounded-lg border border-amber-200 bg-amber-50/70 p-4">
        <h3 className="mb-3 font-semibold text-amber-900">Thanh toán</h3>
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <label className="block text-xs text-gray-600">
            Phí ship (đ)
            <div className="mt-1">
              <MoneyInput value={shippingFee} onChange={setShippingFee} ariaLabel="Phí ship" />
            </div>
          </label>
          <label className="block text-xs text-gray-600">
            Giảm giá (đ)
            <div className="mt-1">
              <MoneyInput value={discount} onChange={setDiscount} ariaLabel="Giảm giá" />
            </div>
          </label>
          <label className="block text-xs text-gray-600">
            Cần cọc (đ){!depositTouched && depositPaid <= 0 && requiresDeposit ? ' — tự tính theo tổng mới' : ''}
            <div className="mt-1">
              <MoneyInput
                value={depositTouched ? depositAmount : Math.round(money.need)}
                onChange={(n) => {
                  setDepositTouched(true);
                  setDepositAmount(n);
                }}
                ariaLabel="Cần cọc"
              />
            </div>
          </label>
          <label className="block text-xs text-gray-600">
            Đã cọc (đ)
            <div className="mt-1">
              <MoneyInput
                value={depositPaid}
                onChange={setDepositPaid}
                ariaLabel="Đã cọc"
                className={order.status === 'waiting_deposit' && originalPaid <= 0 ? 'bg-gray-100' : ''}
              />
            </div>
            {order.status === 'waiting_deposit' && originalPaid <= 0 ? (
              <span className="mt-1 block text-[11px] text-gray-500">Đơn chờ cọc: ghi nhận cọc bằng nút «Xác nhận cọc».</span>
            ) : null}
          </label>
        </div>
        <dl className="mt-4 grid gap-1.5 border-t border-amber-200 pt-3 text-sm">
          <div className="flex justify-between">
            <dt className="text-gray-600">Tiền hàng</dt>
            <dd className="tabular-nums">{formatVnd(money.subtotal)}</dd>
          </div>
          {wallet > 0 ? (
            <div className="flex justify-between">
              <dt className="text-gray-600">Ví affiliate đã dùng</dt>
              <dd className="tabular-nums">−{formatVnd(wallet)}</dd>
            </div>
          ) : null}
          <div className="flex justify-between">
            <dt className="text-gray-600">Tổng đơn mới</dt>
            <dd className="font-semibold tabular-nums">
              {formatVnd(money.total)}
              {Math.round(money.total) !== Math.round(num(order.total_amount)) ? (
                <span className="ml-2 text-xs font-normal text-gray-500">(cũ: {formatVnd(num(order.total_amount))})</span>
              ) : null}
            </dd>
          </div>
          <div className="flex justify-between">
            <dt className="font-medium text-gray-800">Số tiền thanh toán khi nhận hàng</dt>
            <dd className="font-semibold tabular-nums text-red-700">{formatVnd(money.remaining)}</dd>
          </div>
          {depositPaid > money.total ? (
            <p className="text-xs text-amber-800">
              Khách đã cọc nhiều hơn tổng đơn mới {formatVnd(depositPaid - money.total)} — cần hoàn lại cho khách.
            </p>
          ) : null}
        </dl>
      </section>

      <label className="block text-sm font-medium text-gray-800">
        Lý do sửa (lưu vào lịch sử)
        <textarea
          value={reason}
          onChange={(e) => setReason(e.target.value)}
          rows={2}
          placeholder="VD: Khách đổi size 2XL → XL, đổi người nhận…"
          className={inputCls}
        />
      </label>

      <div className="flex flex-wrap justify-end gap-2 border-t pt-4">
        <button type="button" onClick={onCancel} disabled={saving} className="rounded-lg border px-4 py-2 hover:bg-gray-50">
          Huỷ
        </button>
        <button
          type="button"
          onClick={() => void handleSave()}
          disabled={saving}
          className="rounded-lg bg-[#ea580c] px-4 py-2 font-medium text-white hover:bg-[#c2410c] disabled:opacity-60"
        >
          {saving ? 'Đang lưu…' : 'Lưu thay đổi'}
        </button>
      </div>
    </div>
  );
}
