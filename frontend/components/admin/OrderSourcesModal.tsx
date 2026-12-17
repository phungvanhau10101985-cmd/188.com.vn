'use client';

import { useCallback, useEffect, useState } from 'react';
import { adminOrderAPI, type ExternalOrderSource, type OrderSyncStats } from '@/lib/admin-api';

type Props = {
  open: boolean;
  onClose: () => void;
  /** Gọi sau mỗi lần đồng bộ có đơn mới/đổi — trang tải lại danh sách. */
  onSynced: () => void;
};

function fmtTime(iso: string | null) {
  if (!iso) return 'chưa chạy';
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? '—' : d.toLocaleString('vi-VN');
}

function statsLine(s: OrderSyncStats | null) {
  if (!s) return '';
  const parts = [`nhận ${s.received} đơn`];
  if (s.created) parts.push(`${s.created} đơn mới`);
  if (s.updated) parts.push(`${s.updated} cập nhật`);
  if (s.cancelled) parts.push(`${s.cancelled} huỷ`);
  if (s.errors?.length) parts.push(`${s.errors.length} lỗi`);
  return parts.join(' · ');
}

/**
 * Kết nối nguồn đơn: dán link cổng xuất đơn đã cọc (shop NanoAI) → 188 tự kéo đơn vào trang này.
 * Hợp đồng: contracts/deposited-orders-export-v1.md
 */
export default function OrderSourcesModal({ open, onClose, onSynced }: Props) {
  const [items, setItems] = useState<ExternalOrderSource[]>([]);
  const [intervalSec, setIntervalSec] = useState(600);
  const [loading, setLoading] = useState(false);
  const [url, setUrl] = useState('');
  const [name, setName] = useState('');
  const [busy, setBusy] = useState<string | null>(null);
  const [msg, setMsg] = useState<{ type: 'ok' | 'err'; text: string } | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const res = await adminOrderAPI.listOrderSources();
      setItems(res.items);
      setIntervalSec(res.interval_seconds);
    } catch (err: unknown) {
      setMsg({ type: 'err', text: err instanceof Error ? err.message : 'Không tải được danh sách nguồn' });
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (!open) return;
    setMsg(null);
    void load();
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !busy) onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [open, load, onClose, busy]);

  if (!open) return null;

  const run = async (key: string, fn: () => Promise<void>) => {
    setBusy(key);
    setMsg(null);
    try {
      await fn();
    } catch (err: unknown) {
      setMsg({ type: 'err', text: err instanceof Error ? err.message : 'Có lỗi xảy ra' });
    } finally {
      setBusy(null);
    }
  };

  const add = () =>
    run('add', async () => {
      const res = await adminOrderAPI.createOrderSource({ url: url.trim(), name: name.trim() || undefined });
      setUrl('');
      setName('');
      await load();
      if (res.error) {
        setMsg({ type: 'err', text: `Đã lưu link nhưng lần kéo đầu lỗi: ${res.error}` });
      } else {
        setMsg({ type: 'ok', text: `Đã kết nối ${res.source.shop_name || res.source.name} — ${statsLine(res.stats)}` });
        onSynced();
      }
    });

  const sync = (src: ExternalOrderSource, full: boolean) =>
    run(`sync-${src.id}`, async () => {
      const res = await adminOrderAPI.syncOrderSource(src.id, full);
      await load();
      setMsg({ type: 'ok', text: `${src.name}: ${statsLine(res.stats)}` });
      onSynced();
    });

  const toggle = (src: ExternalOrderSource) =>
    run(`toggle-${src.id}`, async () => {
      await adminOrderAPI.updateOrderSource(src.id, { enabled: !src.enabled });
      await load();
    });

  const replaceUrl = (src: ExternalOrderSource) => {
    const next = window.prompt(`Dán link mới cho «${src.name}» (khi shop đã tạo link mới):`);
    if (!next?.trim()) return;
    void run(`url-${src.id}`, async () => {
      await adminOrderAPI.updateOrderSource(src.id, { url: next.trim() });
      await load();
      setMsg({ type: 'ok', text: 'Đã thay link.' });
    });
  };

  const remove = (src: ExternalOrderSource) => {
    if (!window.confirm(`Gỡ kết nối «${src.name}»? Đơn đã kéo về vẫn giữ nguyên.`)) return;
    void run(`del-${src.id}`, async () => {
      await adminOrderAPI.deleteOrderSource(src.id);
      await load();
    });
  };

  return (
    <div
      className="fixed inset-0 z-[90] flex items-start justify-center overflow-y-auto bg-black/40 p-2 sm:p-6"
      role="dialog"
      aria-modal="true"
      aria-label="Kết nối nguồn đơn"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget && !busy) onClose();
      }}
    >
      <div className="w-full max-w-3xl rounded-2xl bg-gray-50 p-4 shadow-xl sm:p-6">
        <div className="mb-4 flex items-start justify-between gap-3">
          <div>
            <h2 className="text-lg font-bold text-gray-900">Kết nối nguồn đơn</h2>
            <p className="mt-1 text-sm text-gray-600">
              Dán link «Cổng xuất đơn» của shop NanoAI (nanoai.vn → Tích hợp API). Đơn khách đã cọc hoặc sản phẩm
              không cần cọc tự về trang này mỗi {Math.round(intervalSec / 60)} phút, vào bước Cần đặt TQ — không tạo
              trùng.
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            disabled={Boolean(busy)}
            className="rounded-lg px-2 py-1 text-xl leading-none text-gray-500 hover:bg-gray-200"
            aria-label="Đóng"
          >
            ×
          </button>
        </div>

        <section className="rounded-xl border border-gray-200 bg-white p-4">
          <label htmlFor="order-source-url" className="text-sm font-medium text-gray-800">
            Link cổng xuất đơn
          </label>
          <input
            id="order-source-url"
            value={url}
            onChange={(e) => setUrl(e.target.value)}
            placeholder="https://nanoai.vn/api/shop-orders/export/ox_…"
            className="mt-1 w-full rounded-lg border border-gray-300 px-3 py-2 font-mono text-xs"
            autoComplete="off"
            spellCheck={false}
          />
          <div className="mt-2 flex flex-wrap gap-2">
            <input
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder="Tên gợi nhớ (tuỳ chọn)"
              className="min-w-0 flex-1 rounded-lg border border-gray-300 px-3 py-2 text-sm"
            />
            <button
              type="button"
              onClick={() => void add()}
              disabled={!url.trim() || Boolean(busy)}
              className="rounded-lg bg-[#ea580c] px-4 py-2 text-sm font-semibold text-white hover:bg-orange-700 disabled:opacity-50"
            >
              {busy === 'add' ? 'Đang kết nối…' : 'Kết nối & kéo đơn'}
            </button>
          </div>
        </section>

        {msg ? (
          <p
            className={`mt-3 rounded-lg px-3 py-2 text-sm ${
              msg.type === 'ok' ? 'bg-green-50 text-green-800' : 'bg-red-50 text-red-700'
            }`}
            role="status"
          >
            {msg.text}
          </p>
        ) : null}

        <section className="mt-4">
          <h3 className="mb-2 text-sm font-semibold text-gray-800">Nguồn đang kết nối</h3>
          {loading && items.length === 0 ? <p className="text-sm text-gray-500">Đang tải…</p> : null}
          {!loading && items.length === 0 ? (
            <p className="rounded-lg border border-dashed border-gray-300 bg-white px-4 py-6 text-center text-sm text-gray-500">
              Chưa có nguồn nào.
            </p>
          ) : null}
          <ul className="space-y-2">
            {items.map((src) => (
              <li key={src.id} className="rounded-xl border border-gray-200 bg-white p-3">
                <div className="flex flex-wrap items-start justify-between gap-2">
                  <div className="min-w-0">
                    <p className="font-semibold text-gray-900">
                      {src.name}
                      {src.shop_name && src.shop_name !== src.name ? (
                        <span className="font-normal text-gray-500"> · {src.shop_name}</span>
                      ) : null}
                      <span
                        className={`ml-2 rounded-full px-2 py-0.5 text-[11px] font-medium ${
                          src.enabled ? 'bg-green-50 text-green-700' : 'bg-gray-100 text-gray-500'
                        }`}
                      >
                        {src.enabled ? 'Tự đồng bộ' : 'Tạm dừng'}
                      </span>
                    </p>
                    <p className="mt-0.5 truncate font-mono text-[11px] text-gray-400">{src.url_masked}</p>
                    <p className="mt-1 text-xs text-gray-600">
                      Lần chạy gần nhất: {fmtTime(src.last_synced_at)}
                      {src.last_stats ? ` — ${statsLine(src.last_stats)}` : ''}
                    </p>
                    {src.last_error ? (
                      <p className={`mt-1 text-xs ${src.last_ok ? 'text-amber-700' : 'text-red-600'}`}>
                        {src.last_ok ? 'Một số đơn chưa kéo được: ' : 'Lỗi: '}
                        {src.last_error}
                      </p>
                    ) : null}
                  </div>
                  <div className="flex flex-wrap gap-1.5">
                    <button
                      type="button"
                      onClick={() => void sync(src, false)}
                      disabled={Boolean(busy)}
                      className="rounded-lg bg-[#ea580c] px-3 py-1.5 text-xs font-semibold text-white disabled:opacity-50"
                    >
                      {busy === `sync-${src.id}` ? 'Đang đồng bộ…' : 'Đồng bộ ngay'}
                    </button>
                    <button
                      type="button"
                      onClick={() => void sync(src, true)}
                      disabled={Boolean(busy)}
                      title="Kéo lại toàn bộ đơn đã cọc, bỏ qua mốc lần trước"
                      className="rounded-lg border border-gray-300 px-3 py-1.5 text-xs text-gray-700 hover:bg-gray-50 disabled:opacity-50"
                    >
                      Kéo lại toàn bộ
                    </button>
                    <button
                      type="button"
                      onClick={() => void toggle(src)}
                      disabled={Boolean(busy)}
                      className="rounded-lg border border-gray-300 px-3 py-1.5 text-xs text-gray-700 hover:bg-gray-50 disabled:opacity-50"
                    >
                      {src.enabled ? 'Tạm dừng' : 'Bật lại'}
                    </button>
                    <button
                      type="button"
                      onClick={() => replaceUrl(src)}
                      disabled={Boolean(busy)}
                      className="rounded-lg border border-gray-300 px-3 py-1.5 text-xs text-gray-700 hover:bg-gray-50 disabled:opacity-50"
                    >
                      Thay link
                    </button>
                    <button
                      type="button"
                      onClick={() => remove(src)}
                      disabled={Boolean(busy)}
                      className="rounded-lg border border-red-200 px-3 py-1.5 text-xs text-red-600 hover:bg-red-50 disabled:opacity-50"
                    >
                      Gỡ
                    </button>
                  </div>
                </div>
              </li>
            ))}
          </ul>
        </section>
      </div>
    </div>
  );
}
