'use client';

import { useEffect, useRef, useState } from 'react';
import { isTypedConfirmationValid, TYPED_CONFIRM_PHRASE } from '@/lib/purchase-quick-codes';

export type TypedConfirmModalProps = {
  title: string;
  orderCode?: string;
  itemLabel?: string;
  summary: string;
  warning?: string;
  confirmButtonLabel?: string;
  busy?: boolean;
  onConfirm: () => void | Promise<void>;
  onCancel: () => void;
};

/**
 * Popup xác nhận bắt buộc gõ đầy đủ chữ «xác nhận» trước khi sửa, nhập lại hoặc gỡ bỏ
 * trạng thái / mã đã nhập trên bảng Quản lý đơn đặt và gửi.
 */
export default function TypedConfirmModal({
  title,
  orderCode,
  itemLabel,
  summary,
  warning,
  confirmButtonLabel = 'Xác nhận thay đổi',
  busy = false,
  onConfirm,
  onCancel,
}: TypedConfirmModalProps) {
  const [typed, setTyped] = useState('');
  const inputRef = useRef<HTMLInputElement | null>(null);
  const valid = isTypedConfirmationValid(typed);

  useEffect(() => {
    inputRef.current?.focus();
  }, []);

  useEffect(() => {
    const onKeyDown = (e: globalThis.KeyboardEvent) => {
      if (e.key === 'Escape' && !busy) {
        e.preventDefault();
        onCancel();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [busy, onCancel]);

  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    if (!valid || busy) return;
    void onConfirm();
  };

  return (
    <div
      role="presentation"
      className="fixed inset-0 z-[90] flex items-center justify-center bg-black/50 p-3"
      onClick={() => {
        if (!busy) onCancel();
      }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby="typed-confirm-title"
        onClick={(e) => e.stopPropagation()}
        className="w-full max-w-md rounded-xl border border-amber-300 bg-white p-4 shadow-2xl"
      >
        <div className="flex items-start justify-between gap-2">
          <div className="min-w-0">
            <span className="inline-block rounded bg-amber-100 px-2 py-0.5 text-[10px] font-bold uppercase tracking-wide text-amber-900">
              Cần xác nhận
            </span>
            <h3 id="typed-confirm-title" className="mt-1 text-sm font-bold text-gray-900">
              {title}
            </h3>
          </div>
          <button
            type="button"
            disabled={busy}
            onClick={onCancel}
            aria-label="Đóng"
            className="rounded px-1.5 text-lg leading-none text-gray-400 hover:bg-gray-100 hover:text-gray-700 disabled:opacity-40"
          >
            ×
          </button>
        </div>

        {orderCode || itemLabel ? (
          <div className="mt-2 rounded-md border border-gray-200 bg-gray-50 px-2.5 py-1.5 text-xs text-gray-700">
            {orderCode ? (
              <span className="font-mono font-bold text-[#ea580c]">{orderCode}</span>
            ) : null}
            {orderCode && itemLabel ? <span className="mx-1.5 text-gray-400">·</span> : null}
            {itemLabel ? <span className="break-words text-gray-800">{itemLabel}</span> : null}
          </div>
        ) : null}

        <p className="mt-2.5 text-xs leading-relaxed text-gray-800">{summary}</p>

        {warning ? (
          <p className="mt-2 rounded-md border border-red-200 bg-red-50 px-2.5 py-1.5 text-[11px] leading-relaxed text-red-800">
            {warning}
          </p>
        ) : null}

        <form onSubmit={handleSubmit} className="mt-3">
          <label htmlFor="typed-confirm-input" className="block text-xs font-medium text-gray-700">
            Gõ chính xác chữ{' '}
            <span className="rounded bg-amber-100 px-1.5 py-0.5 font-mono font-bold text-amber-950">
              {TYPED_CONFIRM_PHRASE}
            </span>{' '}
            để cho phép sửa hoặc xoá:
          </label>
          <input
            ref={inputRef}
            id="typed-confirm-input"
            type="text"
            autoComplete="off"
            spellCheck={false}
            disabled={busy}
            value={typed}
            onChange={(e) => setTyped(e.target.value)}
            placeholder={`Nhập «${TYPED_CONFIRM_PHRASE}»`}
            className="mt-1.5 w-full rounded-lg border border-gray-300 px-3 py-2 text-sm text-gray-900 focus:border-[#ea580c] focus:outline-none focus:ring-2 focus:ring-[#ea580c]/30 disabled:opacity-50"
          />

          <div className="mt-4 flex items-center justify-end gap-2">
            <button
              type="button"
              disabled={busy}
              onClick={onCancel}
              className="rounded-lg border border-gray-300 bg-white px-3 py-1.5 text-xs font-medium text-gray-700 hover:bg-gray-50 disabled:opacity-50"
            >
              Huỷ (giữ nguyên)
            </button>
            <button
              type="submit"
              disabled={!valid || busy}
              className="rounded-lg bg-red-600 px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-red-700 disabled:cursor-not-allowed disabled:bg-gray-300 disabled:text-gray-500"
            >
              {busy ? 'Đang lưu…' : confirmButtonLabel}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
