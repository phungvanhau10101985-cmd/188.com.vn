'use client';

import { useState } from 'react';
import type {
  AdminOrderRevision,
  AdminOrderRevisionChange,
  AdminOrderSnapshot,
  AdminOrderSnapshotItem,
} from '@/lib/admin-api';
import { cdnUrl, normalizeRemoteImageUrlForDisplay } from '@/lib/cdn-url';

const MONEY_FIELDS = new Set([
  'subtotal',
  'shipping_fee',
  'discount_amount',
  'total_amount',
  'deposit_amount',
  'deposit_paid',
  'remaining_amount',
  'unit_price',
  'total_price',
]);

const PAYMENT_TEXTS: Record<string, string> = {
  pending: 'Chờ thanh toán',
  deposit_paid: 'Đã đặt cọc',
  partially_paid: 'Đã thanh toán một phần',
  paid: 'Đã thanh toán',
  failed: 'Thanh toán thất bại',
  refunded: 'Đã hoàn tiền',
};

const FULFILLMENT_TEXTS: Record<string, string> = {
  china: 'Đặt TQ',
  vietnam: 'Kho VN',
};

function formatVnd(n: unknown) {
  const x = typeof n === 'number' ? n : parseFloat(String(n ?? 0));
  return new Intl.NumberFormat('vi-VN', { style: 'currency', currency: 'VND' }).format(Number.isFinite(x) ? x : 0);
}

function formatDateTime(s?: string | null) {
  if (!s) return '';
  const d = new Date(s);
  if (Number.isNaN(d.getTime())) return s;
  return `${d.toLocaleDateString('vi-VN')} ${d.toLocaleTimeString('vi-VN', { hour: '2-digit', minute: '2-digit' })}`;
}

function displayValue(field: string | undefined, value: unknown): string {
  if (value == null || value === '') return '(trống)';
  if (field && MONEY_FIELDS.has(field)) return formatVnd(value);
  if (field === 'payment_status') return PAYMENT_TEXTS[String(value)] || String(value);
  if (field === 'fulfillment_source') return FULFILLMENT_TEXTS[String(value).toLowerCase()] || String(value);
  return String(value);
}

function imageSrc(src?: string | null): string | null {
  if (!src?.trim()) return null;
  const s = normalizeRemoteImageUrlForDisplay(src);
  if (/^https?:\/\//i.test(s)) return s;
  return cdnUrl(s.startsWith('/') ? s : `/${s}`);
}

function itemSummary(it: AdminOrderSnapshotItem | null | undefined): string {
  if (!it) return '';
  const parts = [
    it.product_sku ? `Mã ${it.product_sku}` : null,
    it.selected_color ? `Màu ${it.selected_color}` : null,
    it.selected_size ? `Size ${it.selected_size}` : null,
    `SL ${it.quantity}`,
    `Giá ${formatVnd(it.unit_price)}`,
  ].filter(Boolean);
  return parts.join(' · ');
}

function ChangeLine({ change }: { change: AdminOrderRevisionChange }) {
  if (change.action === 'added') {
    const it = change.new as AdminOrderSnapshotItem | null;
    return (
      <li className="text-emerald-800">
        <span className="font-medium">+ Thêm sản phẩm</span> «{change.item_name}» — {itemSummary(it)}
      </li>
    );
  }
  if (change.action === 'removed') {
    const it = change.old as AdminOrderSnapshotItem | null;
    return (
      <li className="text-red-700">
        <span className="font-medium">− Xoá sản phẩm</span> «{change.item_name}» — {itemSummary(it)}
      </li>
    );
  }
  return (
    <li className="text-gray-800">
      {change.scope === 'item' ? <span className="text-gray-500">SP «{change.item_name}» — </span> : null}
      <span className="font-medium">{change.label}:</span>{' '}
      <span className="break-words text-gray-500 line-through decoration-gray-400">
        {displayValue(change.field, change.old)}
      </span>{' '}
      → <span className="break-words font-medium text-[#c2410c]">{displayValue(change.field, change.new)}</span>
    </li>
  );
}

export function OrderSnapshotView({ snapshot, title }: { snapshot: AdminOrderSnapshot; title: string }) {
  const items = snapshot.items || [];
  return (
    <div className="mt-2 rounded-lg border border-gray-200 bg-white p-3 text-sm">
      <p className="mb-2 font-semibold text-gray-900">{title}</p>
      <div className="grid grid-cols-1 gap-x-4 gap-y-1 sm:grid-cols-2">
        <p>
          <span className="text-gray-500">Người nhận: </span>
          <span className="font-medium">{snapshot.customer_name}</span>
        </p>
        <p>
          <span className="text-gray-500">SĐT: </span>
          {snapshot.customer_phone}
        </p>
        <p className="sm:col-span-2 whitespace-pre-wrap break-words">
          <span className="text-gray-500">Địa chỉ: </span>
          {snapshot.customer_address || '(trống)'}
        </p>
        {snapshot.customer_email ? (
          <p>
            <span className="text-gray-500">Email: </span>
            {snapshot.customer_email}
          </p>
        ) : null}
        {snapshot.fulfillment_source ? (
          <p>
            <span className="text-gray-500">Nguồn kho: </span>
            <span className="font-medium">
              {FULFILLMENT_TEXTS[String(snapshot.fulfillment_source).toLowerCase()] || snapshot.fulfillment_source}
            </span>
          </p>
        ) : null}
        {snapshot.customer_note ? (
          <p className="sm:col-span-2">
            <span className="text-gray-500">Ghi chú khách: </span>
            {snapshot.customer_note}
          </p>
        ) : null}
      </div>
      <div className="mt-3 overflow-x-auto">
        <table className="w-full min-w-[520px] text-xs">
          <thead>
            <tr className="border-b text-gray-500">
              <th className="py-1 text-left font-medium">Sản phẩm</th>
              <th className="py-1 text-right font-medium">SL</th>
              <th className="py-1 text-right font-medium">Đơn giá</th>
              <th className="py-1 text-right font-medium">Thành tiền</th>
            </tr>
          </thead>
          <tbody>
            {items.map((it) => {
              const img = imageSrc(it.product_image);
              return (
                <tr key={it.id} className="border-b align-top">
                  <td className="py-1.5 pr-2">
                    <div className="flex gap-2">
                      {img ? (
                        /* eslint-disable-next-line @next/next/no-img-element */
                        <img
                          src={img}
                          alt=""
                          width={44}
                          height={44}
                          referrerPolicy="no-referrer"
                          className="h-11 w-11 shrink-0 rounded border border-gray-100 object-cover"
                        />
                      ) : null}
                      <div className="min-w-0">
                        <p className="font-medium text-gray-900">{it.product_name}</p>
                        <p className="text-gray-500">
                          {[
                            it.product_sku ? `Mã ${it.product_sku}` : null,
                            it.selected_color ? `Màu ${it.selected_color}` : null,
                            it.selected_size ? `Size ${it.selected_size}` : null,
                            it.shop_name_chinese ? `Shop ${it.shop_name_chinese}` : null,
                          ]
                            .filter(Boolean)
                            .join(' · ')}
                        </p>
                        {it.source_url ? (
                          <a
                            href={it.source_url}
                            target="_blank"
                            rel="noopener noreferrer"
                            className="break-all text-blue-700 hover:underline"
                          >
                            {it.source_url.replace(/^https?:\/\//, '')}
                          </a>
                        ) : null}
                      </div>
                    </div>
                  </td>
                  <td className="py-1.5 text-right">{it.quantity}</td>
                  <td className="whitespace-nowrap py-1.5 text-right">{formatVnd(it.unit_price)}</td>
                  <td className="whitespace-nowrap py-1.5 text-right font-medium">{formatVnd(it.total_price)}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      <dl className="mt-2 grid gap-0.5 text-xs sm:ml-auto sm:max-w-xs">
        <div className="flex justify-between">
          <dt className="text-gray-500">Tiền hàng</dt>
          <dd>{formatVnd(snapshot.subtotal)}</dd>
        </div>
        <div className="flex justify-between">
          <dt className="text-gray-500">Phí ship</dt>
          <dd>{formatVnd(snapshot.shipping_fee)}</dd>
        </div>
        {snapshot.discount_amount ? (
          <div className="flex justify-between">
            <dt className="text-gray-500">Giảm giá</dt>
            <dd>−{formatVnd(snapshot.discount_amount)}</dd>
          </div>
        ) : null}
        <div className="flex justify-between font-semibold">
          <dt>Tổng đơn</dt>
          <dd>{formatVnd(snapshot.total_amount)}</dd>
        </div>
        <div className="flex justify-between">
          <dt className="text-gray-500">Cần cọc / Đã cọc</dt>
          <dd>
            {formatVnd(snapshot.deposit_amount)} / {formatVnd(snapshot.deposit_paid)}
          </dd>
        </div>
        <div className="flex justify-between font-semibold text-red-700">
          <dt>Thu khi nhận hàng</dt>
          <dd>{formatVnd(snapshot.remaining_amount)}</dd>
        </div>
      </dl>
    </div>
  );
}

type Props = {
  revisions: AdminOrderRevision[];
  loading: boolean;
};

export default function AdminOrderRevisionHistory({ revisions, loading }: Props) {
  const [open, setOpen] = useState<Record<string, boolean>>({});
  const toggle = (key: string) => setOpen((prev) => ({ ...prev, [key]: !prev[key] }));
  const oldest = revisions.length ? revisions[revisions.length - 1] : null;

  return (
    <div className="mb-4 rounded-lg border border-violet-100 bg-violet-50/50 p-4">
      <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
        <h3 className="font-semibold text-violet-900">Lịch sử sửa đơn ({revisions.length})</h3>
        {oldest ? (
          <button
            type="button"
            onClick={() => toggle('original')}
            className="rounded-md border border-violet-200 bg-white px-2.5 py-1 text-xs font-medium text-violet-800 hover:bg-violet-100"
          >
            {open.original ? 'Ẩn đơn gốc' : 'Xem đơn gốc (trước lần sửa đầu)'}
          </button>
        ) : null}
      </div>
      {loading ? <p className="text-sm text-gray-500">Đang tải lịch sử…</p> : null}
      {!loading && !revisions.length ? <p className="text-sm text-gray-500">Đơn chưa được sửa lần nào.</p> : null}
      {oldest && open.original ? (
        <OrderSnapshotView snapshot={oldest.snapshot_before} title="Đơn gốc — trước lần sửa #1" />
      ) : null}
      <ol className="mt-2 space-y-3">
        {revisions.map((rev) => {
          const beforeKey = `b-${rev.id}`;
          const afterKey = `a-${rev.id}`;
          return (
            <li key={rev.id} className="rounded-lg border border-violet-100 bg-white p-3">
              <p className="text-sm font-semibold text-gray-900">
                Lần sửa #{rev.revision_no}
                <span className="ml-2 font-normal text-gray-500">
                  {formatDateTime(rev.created_at)}
                  {rev.admin_name ? ` · bởi ${rev.admin_name}` : ''}
                </span>
              </p>
              {rev.reason ? <p className="mt-1 text-sm text-gray-700">Lý do: {rev.reason}</p> : null}
              <ul className="mt-2 list-none space-y-1 text-sm">
                {rev.changes.map((c, idx) => (
                  <ChangeLine key={`${rev.id}-${idx}`} change={c} />
                ))}
              </ul>
              <div className="mt-2 flex flex-wrap gap-2">
                <button
                  type="button"
                  onClick={() => toggle(beforeKey)}
                  className="rounded-md border border-gray-200 px-2.5 py-1 text-xs font-medium text-gray-700 hover:bg-gray-50"
                >
                  {open[beforeKey] ? 'Ẩn đơn trước khi sửa' : 'Xem đơn trước khi sửa'}
                </button>
                <button
                  type="button"
                  onClick={() => toggle(afterKey)}
                  className="rounded-md border border-gray-200 px-2.5 py-1 text-xs font-medium text-gray-700 hover:bg-gray-50"
                >
                  {open[afterKey] ? 'Ẩn đơn sau khi sửa' : 'Xem đơn sau khi sửa'}
                </button>
              </div>
              {open[beforeKey] ? (
                <OrderSnapshotView snapshot={rev.snapshot_before} title={`Đơn trước lần sửa #${rev.revision_no}`} />
              ) : null}
              {open[afterKey] ? (
                <OrderSnapshotView snapshot={rev.snapshot_after} title={`Đơn sau lần sửa #${rev.revision_no}`} />
              ) : null}
            </li>
          );
        })}
      </ol>
    </div>
  );
}
