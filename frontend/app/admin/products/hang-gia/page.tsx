'use client';

import Link from 'next/link';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useToast } from '@/components/ToastProvider';
import { bulkDeleteAdminProducts } from '@/lib/admin-product-delete';
import { productPathSlugFromApi } from '@/lib/product-path-slug';
import {
  adminCounterfeitReportAPI,
  type AdminCounterfeitBatch,
  type AdminCounterfeitCounts,
  type AdminCounterfeitOverview,
  type AdminCounterfeitReport,
  type CounterfeitListStatus,
} from '@/lib/admin-api';

const TABS: {
  id: CounterfeitListStatus;
  label: string;
  hint: string;
  countKey: keyof AdminCounterfeitCounts;
}[] = [
  { id: 'unchecked', label: 'Chưa kiểm tra', hint: 'Chưa có kết quả', countKey: 'unchecked' },
  { id: 'checked', label: 'Đã chạy', hint: 'Đã có kết quả', countKey: 'checked' },
  { id: 'clean', label: 'Không vấn đề', hint: 'Đã chạy, không thấy logo', countKey: 'clean' },
  { id: 'flagged', label: 'Gắn cờ hàng giả', hint: 'Có logo, không vào nguồn cấp', countKey: 'flagged' },
];

const EMPTY_TEXT: Record<CounterfeitListStatus, string> = {
  unchecked: 'Không còn sản phẩm chưa kiểm tra.',
  checked: 'Chưa có sản phẩm đã chạy kiểm tra.',
  clean: 'Chưa có sản phẩm đã chạy và không có vấn đề.',
  flagged: 'Chưa có sản phẩm gắn cờ hàng giả.',
};

type ConfirmState =
  | { kind: 'one'; productId: string; name: string }
  | { kind: 'selected' }
  | { kind: 'all' };

function formatPrice(value: number): string {
  const n = Number(value);
  if (!Number.isFinite(n)) return '—';
  return new Intl.NumberFormat('vi-VN').format(n) + 'đ';
}

function formatCount(value: number | undefined): string {
  return new Intl.NumberFormat('vi-VN').format(value || 0);
}

function formatWhen(iso: string): string {
  if (!iso) return '';
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return '';
  return new Intl.DateTimeFormat('vi-VN', { dateStyle: 'short', timeStyle: 'short' }).format(date);
}

function shortBatchName(name: string): string {
  const part = name.split('/').filter(Boolean).pop();
  return part || name || 'batch';
}

function BatchPanel({
  batch,
  batchable,
  sending,
  onSend,
}: {
  batch: AdminCounterfeitBatch | null;
  batchable: number;
  sending: boolean;
  onSend: () => void;
}) {
  const running = Boolean(batch?.running || batch?.building);
  const inflightCount = batch?.inflight.reduce((sum, job) => sum + (job.product_count || 0), 0) ?? 0;
  return (
    <section className="mt-4 rounded-lg border border-zinc-200 bg-white p-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h2 className="text-sm font-semibold text-zinc-900">Tiến trình kiểm tra</h2>
          <p className="mt-1 text-sm text-zinc-600">
            {running
              ? 'Đang chạy. Kết quả Gemini có thể về trong 24 giờ.'
              : 'Chưa có batch đang chạy.'}{' '}
            Có thể gửi {formatCount(batchable)} sản phẩm đang bán, có ảnh, chưa kiểm tra.
          </p>
        </div>
        <button
          type="button"
          onClick={onSend}
          disabled={sending}
          className="rounded-lg bg-zinc-900 px-4 py-2 text-sm font-medium text-white disabled:opacity-50"
        >
          {sending ? 'Đang gửi…' : 'Gửi batch'}
        </button>
      </div>
      {batch?.paused && (
        <p className="mt-3 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-sm text-amber-800">
          Lần gửi tự động vừa lỗi nên đang nghỉ
          {batch.retry_at && formatWhen(batch.retry_at) ? ` đến ${formatWhen(batch.retry_at)}` : ' khoảng 1 giờ'}.
          Hết giờ hệ thống tự gửi lại. Nút Gửi batch vẫn bấm được.
        </p>
      )}
      <dl className="mt-3 grid gap-2 text-sm text-zinc-700 sm:grid-cols-3">
        <div className="rounded-lg bg-zinc-50 px-3 py-2">
          <dt className="text-xs text-zinc-500">Hàng đợi</dt>
          <dd className="font-medium">{formatCount(batch?.queued)} sản phẩm</dd>
        </div>
        <div className="rounded-lg bg-zinc-50 px-3 py-2">
          <dt className="text-xs text-zinc-500">Đang dựng file</dt>
          <dd className="font-medium">
            {batch?.building
              ? `${formatCount(batch.building.product_count)} sản phẩm${
                  formatWhen(batch.building.started_at) ? ` · ${formatWhen(batch.building.started_at)}` : ''
                }`
              : 'Không'}
          </dd>
        </div>
        <div className="rounded-lg bg-zinc-50 px-3 py-2">
          <dt className="text-xs text-zinc-500">Batch đang chạy</dt>
          <dd className="font-medium">
            {batch?.inflight.length
              ? `${batch.inflight.length} batch · ${formatCount(inflightCount)} sản phẩm`
              : 'Không'}
          </dd>
        </div>
      </dl>
      {batch && batch.inflight.length > 0 && (
        <ul className="mt-3 space-y-1 text-xs text-zinc-600">
          {batch.inflight.map((job) => (
            <li key={job.name}>
              {shortBatchName(job.name)} · {formatCount(job.product_count)} sản phẩm
              {formatWhen(job.submitted_at) ? ` · gửi ${formatWhen(job.submitted_at)}` : ''}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

export default function AdminCounterfeitReportPage() {
  const { pushToast } = useToast();
  const [status, setStatus] = useState<CounterfeitListStatus>('unchecked');
  const [page, setPage] = useState(1);
  const [draftQuery, setDraftQuery] = useState('');
  const [query, setQuery] = useState('');
  const [data, setData] = useState<AdminCounterfeitReport | null>(null);
  const [overview, setOverview] = useState<AdminCounterfeitOverview | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [overviewError, setOverviewError] = useState<string | null>(null);
  const [exporting, setExporting] = useState(false);
  const [sending, setSending] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [confirm, setConfirm] = useState<ConfirmState | null>(null);
  const overviewSeq = useRef(0);

  const load = useCallback(() => {
    let cancelled = false;
    setLoading(true);
    setError(null);
    adminCounterfeitReportAPI
      .list({ page, q: query, status })
      .then((res) => {
        if (cancelled) return;
        const size = res.page_size || 50;
        const pages = Math.max(1, Math.ceil(res.total / size));
        if (page > pages) {
          setPage(pages);
          return;
        }
        setData(res);
      })
      .catch((err: unknown) => {
        if (!cancelled) setError(err instanceof Error ? err.message : 'Không tải được danh sách');
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [page, query, status]);

  const loadOverview = useCallback(() => {
    const seq = ++overviewSeq.current;
    adminCounterfeitReportAPI
      .overview()
      .then((res) => {
        if (seq === overviewSeq.current) {
          setOverview(res);
          setOverviewError(null);
        }
      })
      .catch((err: unknown) => {
        if (seq === overviewSeq.current) {
          setOverviewError(err instanceof Error ? err.message : 'Không tải được tiến trình');
        }
      });
  }, []);

  useEffect(() => load(), [load]);

  const batchRunning = Boolean(overview?.batch.running || overview?.batch.building || sending);

  useEffect(() => {
    loadOverview();
    const timer = window.setInterval(loadOverview, batchRunning ? 15000 : 60000);
    return () => window.clearInterval(timer);
  }, [loadOverview, batchRunning]);

  useEffect(() => {
    setSelected(new Set());
  }, [status, query]);

  useEffect(() => {
    if (!confirm) return;
    function onKey(event: KeyboardEvent) {
      if (event.key === 'Escape' && !deleting) setConfirm(null);
    }
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [confirm, deleting]);

  const counts = overview?.counts;
  const total = data?.total ?? 0;
  const pageSize = data?.page_size || 50;
  const pages = Math.max(1, Math.ceil(total / pageSize));
  const items = data?.items ?? [];
  const pageIds = useMemo(
    () => items.map((item) => item.product_id).filter(Boolean),
    [items],
  );
  const allPageSelected = pageIds.length > 0 && pageIds.every((id) => selected.has(id));
  const flaggedView = status === 'flagged';

  function toggleOne(productId: string) {
    setSelected((current) => {
      const next = new Set(current);
      if (next.has(productId)) next.delete(productId);
      else next.add(productId);
      return next;
    });
  }

  function togglePage() {
    setSelected((current) => {
      const next = new Set(current);
      if (allPageSelected) pageIds.forEach((id) => next.delete(id));
      else pageIds.forEach((id) => next.add(id));
      return next;
    });
  }

  async function onExport() {
    setExporting(true);
    try {
      await adminCounterfeitReportAPI.exportFile(query);
    } catch (err: unknown) {
      pushToast({
        title: 'Không xuất được file',
        description: err instanceof Error ? err.message : 'Thử lại sau',
        variant: 'error',
      });
    } finally {
      setExporting(false);
    }
  }

  async function onSendBatch() {
    setSending(true);
    try {
      const res = await adminCounterfeitReportAPI.sendBatch();
      setOverview((current) =>
        current ? { ...current, batch: { ...current.batch, ...res } } : current,
      );
      pushToast({
        title: res.accepted ? 'Đã gửi batch' : 'Chưa gửi batch',
        description: res.message,
        variant: res.accepted ? 'success' : 'info',
      });
      loadOverview();
    } catch (err: unknown) {
      pushToast({
        title: 'Không gửi được batch',
        description: err instanceof Error ? err.message : 'Thử lại sau',
        variant: 'error',
      });
    } finally {
      setSending(false);
    }
  }

  async function runDelete() {
    if (!confirm) return;
    setDeleting(true);
    try {
      if (confirm.kind === 'all') {
        const res = await adminCounterfeitReportAPI.deleteFlagged({
          all_flagged: true,
          q: query,
        });
        pushToast({
          title: `Đã xóa ${formatCount(res.deleted_count)} sản phẩm`,
          description: res.error_count ? `${res.error_count} sản phẩm không xóa được` : undefined,
          variant: res.error_count ? 'error' : 'success',
        });
        setSelected(new Set());
        setPage(1);
      } else {
        const ids = confirm.kind === 'one' ? [confirm.productId] : [...selected];
        const res = await bulkDeleteAdminProducts(ids);
        pushToast({
          title: `Đã xóa ${formatCount(res.deleted_count)} sản phẩm`,
          description: res.errors.length ? `${res.errors.length} sản phẩm không xóa được` : undefined,
          variant: res.errors.length ? 'error' : 'success',
        });
        setSelected((current) => {
          const next = new Set(current);
          res.deleted.forEach((id) => next.delete(id));
          return next;
        });
      }
      setConfirm(null);
      load();
      loadOverview();
    } catch (err: unknown) {
      pushToast({
        title: 'Không xóa được',
        description: err instanceof Error ? err.message : 'Thử lại sau',
        variant: 'error',
      });
    } finally {
      setDeleting(false);
    }
  }

  const confirmTitle =
    confirm?.kind === 'all'
      ? query
        ? `Xóa mọi sản phẩm gắn cờ khớp «${query}»?`
        : `Xóa tất cả ${formatCount(counts?.flagged)} sản phẩm gắn cờ hàng giả?`
      : confirm?.kind === 'selected'
        ? `Xóa ${formatCount(selected.size)} sản phẩm đã chọn?`
        : confirm?.kind === 'one'
          ? `Xóa sản phẩm ${confirm.name || confirm.productId}?`
          : '';

  return (
    <div className="mx-auto max-w-6xl p-4 sm:p-6">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold text-zinc-900">Báo cáo hàng giả</h1>
          <p className="mt-1 max-w-3xl text-sm text-zinc-600">
            Batch Gemini 3.8 Flash đọc logo trên ảnh. Sản phẩm đã đăng vẫn hiện trên web cho đến khi
            bị gắn cờ. Hàng có logo bị ẩn, không bản địa hóa và không vào nguồn cấp. Hàng sạch phải
            bản địa hóa xong mới vào Google, Meta, TikTok và web nền tảng khác.
          </p>
        </div>
        <button
          type="button"
          onClick={onExport}
          disabled={exporting || (counts?.flagged ?? 0) === 0}
          className="rounded-lg border border-zinc-300 bg-white px-4 py-2 text-sm font-medium text-zinc-800 disabled:opacity-50"
        >
          {exporting ? 'Đang xuất…' : 'Xuất Excel hàng giả'}
        </button>
      </div>

      <div className="mt-4 grid gap-2 sm:grid-cols-2 lg:grid-cols-4">
        {TABS.map((tab) => {
          const active = status === tab.id;
          const value = counts?.[tab.countKey];
          return (
            <button
              key={tab.id}
              type="button"
              onClick={() => {
                setStatus(tab.id);
                setPage(1);
              }}
              aria-pressed={active}
              className={`rounded-lg border px-3 py-3 text-left ${
                active ? 'border-zinc-900 bg-white ring-1 ring-zinc-900' : 'border-zinc-200 bg-zinc-50'
              }`}
            >
              <div className="text-xs text-zinc-500">{tab.label}</div>
              <div className={`mt-1 text-2xl font-semibold ${tab.id === 'flagged' ? 'text-red-700' : 'text-zinc-900'}`}>
                {counts ? formatCount(value) : '…'}
              </div>
              <div className="mt-1 text-xs text-zinc-500">{tab.hint}</div>
            </button>
          );
        })}
      </div>

      <BatchPanel
        batch={overview?.batch ?? null}
        batchable={counts?.batchable ?? 0}
        sending={sending}
        onSend={onSendBatch}
      />

      {overviewError && (
        <div className="mt-3 rounded-lg border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700">
          {overviewError}{' '}
          <button type="button" onClick={loadOverview} className="font-medium underline">
            Thử lại
          </button>
        </div>
      )}

      <form
        className="mt-4 flex gap-2"
        onSubmit={(event) => {
          event.preventDefault();
          setPage(1);
          setQuery(draftQuery.trim());
        }}
      >
        <input
          value={draftQuery}
          onChange={(event) => setDraftQuery(event.target.value)}
          placeholder="Mã, SKU hoặc tên sản phẩm"
          className="w-full max-w-md rounded-lg border border-zinc-300 px-3 py-2 text-sm"
          aria-label="Tìm sản phẩm"
        />
        <button type="submit" className="rounded-lg border border-zinc-300 px-3 py-2 text-sm">
          Tìm
        </button>
      </form>

      {error && (
        <div className="mt-4 rounded-lg border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700">
          {error}{' '}
          <button type="button" onClick={load} className="font-medium underline">
            Thử lại
          </button>
        </div>
      )}

      {flaggedView && (
        <div className="mt-4 flex flex-wrap items-center gap-2">
          <span className="text-sm text-zinc-600">Đã chọn {formatCount(selected.size)}</span>
          <button
            type="button"
            disabled={selected.size === 0 || deleting}
            onClick={() => setConfirm({ kind: 'selected' })}
            className="rounded-lg border border-red-300 px-3 py-2 text-sm font-medium text-red-700 disabled:opacity-40"
          >
            Xóa đã chọn
          </button>
          <button
            type="button"
            disabled={(counts?.flagged ?? 0) === 0 || deleting}
            onClick={() => setConfirm({ kind: 'all' })}
            className="rounded-lg bg-red-700 px-3 py-2 text-sm font-medium text-white disabled:opacity-40"
          >
            Xóa tất cả
          </button>
        </div>
      )}

      {loading && <p className="mt-6 text-sm text-zinc-500">Đang tải danh sách…</p>}

      {!loading && !error && total === 0 && (
        <p className="mt-6 rounded-lg border border-dashed border-zinc-300 px-4 py-8 text-center text-sm text-zinc-600">
          {query ? 'Không có sản phẩm khớp từ khóa trong nhóm này.' : EMPTY_TEXT[status]}
        </p>
      )}

      {!loading && !error && total > 0 && (
        <>
          <p className="mt-4 text-sm text-zinc-600">
            {formatCount(total)} sản phẩm
            {query ? ` khớp «${query}»` : ''}
          </p>
          <div className="mt-2 overflow-x-auto rounded-lg border border-zinc-200">
            <table className="min-w-full text-left text-sm">
              <thead className="bg-zinc-50 text-zinc-600">
                <tr>
                  {flaggedView && (
                    <th className="px-3 py-2">
                      <input
                        type="checkbox"
                        checked={allPageSelected}
                        onChange={togglePage}
                        aria-label="Chọn tất cả sản phẩm trên trang này"
                      />
                    </th>
                  )}
                  <th className="px-3 py-2 font-medium">Sản phẩm</th>
                  <th className="px-3 py-2 font-medium">Kết quả</th>
                  <th className="px-3 py-2 font-medium">Giá</th>
                  <th className="px-3 py-2 font-medium">Trạng thái</th>
                  {flaggedView && <th className="px-3 py-2 font-medium"> </th>}
                </tr>
              </thead>
              <tbody>
                {items.map((item) => (
                  <tr key={item.id} className="border-t border-zinc-100 align-top">
                    {flaggedView && (
                      <td className="px-3 py-3">
                        <input
                          type="checkbox"
                          checked={selected.has(item.product_id)}
                          onChange={() => toggleOne(item.product_id)}
                          aria-label={`Chọn ${item.name || item.product_id}`}
                        />
                      </td>
                    )}
                    <td className="px-3 py-3">
                      <div className="flex gap-3">
                        {item.main_image ? (
                          // eslint-disable-next-line @next/next/no-img-element
                          <img
                            src={item.main_image}
                            alt=""
                            className="h-12 w-12 shrink-0 rounded object-cover bg-zinc-100"
                          />
                        ) : null}
                        <div>
                          <div className="font-medium text-zinc-900">{item.name || '—'}</div>
                          <div className="text-xs text-zinc-500">
                            {item.product_id}
                            {item.code ? ` · ${item.code}` : ''}
                          </div>
                          {productPathSlugFromApi(item.slug, item.product_id) ? (
                            <Link
                              href={`/products/${productPathSlugFromApi(item.slug, item.product_id)}`}
                              className="text-xs text-zinc-700 underline"
                            >
                              Xem trang sản phẩm
                            </Link>
                          ) : null}
                        </div>
                      </div>
                    </td>
                    <td className="px-3 py-3">
                      {item.risk ? (
                        <>
                          <div>{item.hits.join(', ') || 'Có logo'}</div>
                          <ul className="mt-1 space-y-1 text-xs text-zinc-500">
                            {item.images.map((image) => (
                              <li key={image.url}>
                                <a href={image.url} className="break-all underline" target="_blank" rel="noreferrer">
                                  {image.hits.join(', ')}
                                </a>
                              </li>
                            ))}
                          </ul>
                        </>
                      ) : item.checked ? (
                        <span className="text-emerald-700">Không có vấn đề</span>
                      ) : item.in_batch ? (
                        <span className="text-amber-700">Đang trong batch</span>
                      ) : (
                        <span className="text-zinc-500">Chưa chạy</span>
                      )}
                    </td>
                    <td className="px-3 py-3 whitespace-nowrap">{formatPrice(item.price)}</td>
                    <td className="px-3 py-3">{item.is_active ? 'Đang bán' : 'Đang ẩn'}</td>
                    {flaggedView && (
                      <td className="px-3 py-3">
                        <button
                          type="button"
                          onClick={() =>
                            setConfirm({
                              kind: 'one',
                              productId: item.product_id,
                              name: item.name || item.product_id,
                            })
                          }
                          className="text-sm font-medium text-red-700 underline"
                        >
                          Xóa
                        </button>
                      </td>
                    )}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {pages > 1 && (
            <div className="mt-3 flex items-center gap-2 text-sm">
              <button
                type="button"
                disabled={page <= 1}
                onClick={() => setPage((current) => Math.max(1, current - 1))}
                className="rounded border border-zinc-300 px-3 py-1 disabled:opacity-40"
              >
                Trước
              </button>
              <span>
                {page}/{pages}
              </span>
              <button
                type="button"
                disabled={page >= pages}
                onClick={() => setPage((current) => current + 1)}
                className="rounded border border-zinc-300 px-3 py-1 disabled:opacity-40"
              >
                Sau
              </button>
            </div>
          )}
        </>
      )}

      {confirm && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 p-4"
          onClick={() => {
            if (!deleting) setConfirm(null);
          }}
        >
          <div
            role="dialog"
            aria-modal="true"
            aria-labelledby="counterfeit-delete-title"
            className="w-full max-w-md rounded-xl bg-white p-5 shadow-lg"
            onClick={(event) => event.stopPropagation()}
          >
            <h2 id="counterfeit-delete-title" className="text-base font-semibold text-zinc-900">
              {confirmTitle}
            </h2>
            <p className="mt-2 text-sm text-zinc-600">
              Sản phẩm bị xóa khỏi catalog. Ảnh trên CDN được xếp hàng xóa. Không hoàn tác.
            </p>
            <div className="mt-4 flex justify-end gap-2">
              <button
                type="button"
                onClick={() => setConfirm(null)}
                disabled={deleting}
                autoFocus
                className="rounded-lg border border-zinc-300 px-3 py-2 text-sm"
              >
                Hủy
              </button>
              <button
                type="button"
                onClick={runDelete}
                disabled={deleting}
                className="rounded-lg bg-red-700 px-3 py-2 text-sm font-medium text-white disabled:opacity-50"
              >
                {deleting ? 'Đang xóa…' : 'Xóa sản phẩm'}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
