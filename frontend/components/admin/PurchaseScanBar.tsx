'use client';

import { useRef, useState } from 'react';
import {
  adminOrderAPI,
  type PurchaseOrderProgress,
  type PurchaseScanResult,
} from '@/lib/admin-api';
import { resolveDisplayImageUrl } from '@/lib/cdn-url';

type Props = {
  /** Sau khi nhận hàng / gán mã VC — trang cha tải lại danh sách + số đếm. */
  onChanged: () => void;
  /** Mở chi tiết đơn theo mã DH. */
  onOpenOrder: (orderCode: string) => void;
};

function ProgressLine({ p, onOpenOrder }: { p: PurchaseOrderProgress; onOpenOrder: (c: string) => void }) {
  return (
    <li className={`rounded-lg px-3 py-2 text-sm ${p.complete ? 'bg-green-100 text-green-900' : 'bg-amber-50 text-amber-900'}`}>
      <button type="button" onClick={() => onOpenOrder(p.order_code)} className="font-mono font-semibold underline">
        {p.order_code}
      </button>{' '}
      · {p.customer_name} · {p.customer_phone} —{' '}
      {p.complete ? (
        <strong>Đủ hàng ({p.received_items}/{p.active_items}) — gửi được</strong>
      ) : (
        <>
          Đã về {p.received_items}/{p.active_items}, còn thiếu:{' '}
          {p.missing
            .map((m) => `${m.product_name}${m.tq_tracking_no ? ` (VC ${m.tq_tracking_no})` : m.tq_order_no ? ` (đơn TQ ${m.tq_order_no}, chưa có VC)` : ' (chưa đặt TQ)'}`)
            .join('; ')}
        </>
      )}
    </li>
  );
}

/** Hàng về: quét / gõ mã vận chuyển TQ → kiện này của khách nào → tick đã nhận. */
export default function PurchaseScanBar({ onChanged, onOpenOrder }: Props) {
  const [code, setCode] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [scan, setScan] = useState<PurchaseScanResult | null>(null);
  const [picked, setPicked] = useState<Set<number>>(new Set());
  const [result, setResult] = useState<{
    orders: PurchaseOrderProgress[];
    same_phone_ready: { order_id: number; order_code: string; customer_name: string }[];
  } | null>(null);
  const [showBulk, setShowBulk] = useState(false);
  const [bulkText, setBulkText] = useState('');
  const [bulkMsg, setBulkMsg] = useState<string | null>(null);
  const inputRef = useRef<HTMLInputElement>(null);

  const doScan = async () => {
    const c = code.trim();
    if (!c) return;
    setBusy(true);
    setError(null);
    setResult(null);
    try {
      const r = await adminOrderAPI.scanPurchaseCode(c);
      setScan(r);
      setPicked(new Set(r.items.filter((it) => !it.received_at).map((it) => it.item_id)));
    } catch (err) {
      setScan(null);
      setError(err instanceof Error ? err.message : 'Không tra được mã');
    } finally {
      setBusy(false);
    }
  };

  const doReceive = async () => {
    if (!picked.size) return;
    setBusy(true);
    setError(null);
    try {
      const r = await adminOrderAPI.receivePurchaseItems([...picked]);
      setResult({ orders: r.orders, same_phone_ready: r.same_phone_ready });
      setScan(null);
      setCode('');
      onChanged();
      inputRef.current?.focus();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Không lưu được');
    } finally {
      setBusy(false);
    }
  };

  const doBulk = async () => {
    setBusy(true);
    setBulkMsg(null);
    try {
      const r = await adminOrderAPI.bulkTrackingByTqOrder(bulkText);
      setBulkMsg(
        `Đã gán mã VC cho ${r.updated_items} dòng hàng.` +
          (r.not_found.length ? ` Không thấy mã đơn TQ: ${r.not_found.join(', ')}` : ''),
      );
      if (!r.not_found.length) setBulkText('');
      onChanged();
    } catch (err) {
      setBulkMsg(err instanceof Error ? err.message : 'Không lưu được');
    } finally {
      setBusy(false);
    }
  };

  return (
    <section className="mb-4 rounded-lg bg-white p-4 shadow" aria-label="Nhận hàng về">
      <div className="flex flex-wrap items-center gap-2">
        <label htmlFor="purchase-scan" className="text-sm font-semibold text-gray-900">
          Hàng về — quét mã vận chuyển TQ:
        </label>
        <input
          id="purchase-scan"
          ref={inputRef}
          value={code}
          onChange={(e) => setCode(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter') {
              e.preventDefault();
              void doScan();
            }
          }}
          placeholder="Quét hoặc gõ mã VC / mã đơn TQ rồi Enter"
          className="min-w-[16rem] flex-1 rounded-lg border border-gray-300 px-3 py-2 font-mono text-sm"
          autoComplete="off"
        />
        <button
          type="button"
          onClick={() => void doScan()}
          disabled={busy || !code.trim()}
          className="rounded-lg bg-[#ea580c] px-4 py-2 text-sm font-medium text-white hover:bg-[#c2410c] disabled:opacity-50"
        >
          Tra
        </button>
        <button
          type="button"
          onClick={() => setShowBulk((v) => !v)}
          className="rounded-lg border border-gray-300 px-3 py-2 text-sm text-gray-700 hover:bg-gray-50"
          aria-expanded={showBulk}
        >
          Dán mã VC hàng loạt
        </button>
      </div>

      {showBulk ? (
        <div className="mt-3 rounded-lg border border-gray-200 bg-gray-50 p-3">
          <p className="mb-1 text-xs text-gray-600">
            Mỗi dòng: <span className="font-mono">mã đơn TQ</span> rồi <span className="font-mono">mã VC</span> (cách nhau
            bởi tab, dấu phẩy hoặc khoảng trắng). Mã VC được gán cho mọi sản phẩm thuộc mã đơn TQ đó.
          </p>
          <textarea
            value={bulkText}
            onChange={(e) => setBulkText(e.target.value)}
            rows={4}
            className="w-full rounded-lg border border-gray-300 px-3 py-2 font-mono text-xs"
            placeholder={'3316374446036073468\tYT7639454871054\n3305106699320282698\tSF5179594908320'}
          />
          <div className="mt-2 flex items-center gap-3">
            <button
              type="button"
              onClick={() => void doBulk()}
              disabled={busy || !bulkText.trim()}
              className="rounded-lg bg-[#ea580c] px-3 py-1.5 text-sm font-medium text-white hover:bg-[#c2410c] disabled:opacity-50"
            >
              Gán mã VC
            </button>
            {bulkMsg ? <p className="text-sm text-gray-700">{bulkMsg}</p> : null}
          </div>
        </div>
      ) : null}

      {error ? <p className="mt-2 text-sm text-red-600">{error}</p> : null}

      {scan ? (
        <div className="mt-3">
          {scan.items.length === 0 ? (
            <p className="text-sm text-amber-700">
              Không có sản phẩm nào gắn mã <span className="font-mono">{scan.code}</span>. Kiểm tra lại mã hoặc nhập mã VC
              cho đơn ở tab «Chờ hàng về».
            </p>
          ) : (
            <>
              <p className="mb-2 text-sm text-gray-700">
                Kiện <span className="font-mono font-semibold">{scan.code}</span> gồm {scan.items.length} sản phẩm — tick
                những món đã kiểm đủ:
              </p>
              <ul className="divide-y rounded-lg border">
                {scan.items.map((it) => (
                  <li key={it.item_id} className="flex items-start gap-3 px-3 py-2 text-sm">
                    <input
                      type="checkbox"
                      className="mt-1 h-4 w-4 accent-[#16a34a]"
                      checked={picked.has(it.item_id) || !!it.received_at}
                      disabled={!!it.received_at}
                      onChange={(e) =>
                        setPicked((s) => {
                          const n = new Set(s);
                          if (e.target.checked) n.add(it.item_id);
                          else n.delete(it.item_id);
                          return n;
                        })
                      }
                      aria-label={`Đã nhận ${it.product_name}`}
                    />
                    {resolveDisplayImageUrl(it.product_image) ? (
                      // eslint-disable-next-line @next/next/no-img-element
                      <img
                        src={resolveDisplayImageUrl(it.product_image)!}
                        alt=""
                        className="h-12 w-12 shrink-0 rounded object-cover"
                        loading="lazy"
                        referrerPolicy="no-referrer"
                      />
                    ) : null}
                    <div className="min-w-0 flex-1">
                      <p className="font-medium text-gray-900">
                        <span className="font-mono text-[#c2410c]">{it.order_code}</span> · {it.customer_name} ·{' '}
                        {it.customer_phone}
                      </p>
                      <p className="text-gray-700">
                        {it.product_name}
                        {[it.product_sku, it.selected_color, it.selected_size].filter(Boolean).length
                          ? ` — ${[it.product_sku, it.selected_color, it.selected_size].filter(Boolean).join(' · ')}`
                          : ''}{' '}
                        · SL {it.quantity}
                      </p>
                      {it.received_at ? <p className="text-xs text-green-700">Đã nhận trước đó</p> : null}
                      {it.purchase_status === 'out_of_stock' ? (
                        <p className="text-xs text-red-600">Đang đánh dấu hết hàng</p>
                      ) : null}
                    </div>
                  </li>
                ))}
              </ul>
              <ul className="mt-2 space-y-1">
                {scan.orders.map((p) => (
                  <ProgressLine key={p.order_id} p={p} onOpenOrder={onOpenOrder} />
                ))}
              </ul>
              <button
                type="button"
                onClick={() => void doReceive()}
                disabled={busy || picked.size === 0}
                className="mt-3 rounded-lg bg-green-600 px-4 py-2 text-sm font-semibold text-white hover:bg-green-700 disabled:opacity-50"
              >
                Xác nhận đã nhận {picked.size} sản phẩm
              </button>
            </>
          )}
        </div>
      ) : null}

      {result ? (
        <div className="mt-3">
          <p className="mb-1 text-sm font-semibold text-gray-900">Kết quả nhận hàng</p>
          <ul className="space-y-1">
            {result.orders.map((p) => (
              <ProgressLine key={p.order_id} p={p} onOpenOrder={onOpenOrder} />
            ))}
          </ul>
          {result.same_phone_ready.length ? (
            <p className="mt-2 rounded-lg bg-blue-50 px-3 py-2 text-sm text-blue-900">
              Cùng khách còn đơn đã đủ hàng, nên gửi chung:{' '}
              {result.same_phone_ready.map((o, i) => (
                <span key={o.order_id}>
                  {i ? ', ' : ''}
                  <button type="button" className="font-mono font-semibold underline" onClick={() => onOpenOrder(o.order_code)}>
                    {o.order_code}
                  </button>
                </span>
              ))}
            </p>
          ) : null}
        </div>
      ) : null}
    </section>
  );
}
