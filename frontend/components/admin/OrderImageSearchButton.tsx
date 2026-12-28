'use client';

import { useEffect, useRef, useState } from 'react';

function imageFromFiles(files: FileList | undefined | null): File | undefined {
  return Array.from(files ?? []).find((f) => f.type.startsWith('image/'));
}

/** Nút «Tìm bằng ảnh»: dán ảnh (nút hoặc Ctrl+V), chụp ảnh trên điện thoại, chọn ảnh trong máy. */
export default function OrderImageSearchButton({
  busy,
  onImage,
}: {
  busy: boolean;
  onImage: (file: File) => void;
}) {
  const [open, setOpen] = useState(false);
  const [hint, setHint] = useState<string | null>(null);
  const [isTouch, setIsTouch] = useState(false);
  const rootRef = useRef<HTMLDivElement>(null);
  const fileRef = useRef<HTMLInputElement>(null);
  const cameraRef = useRef<HTMLInputElement>(null);
  const onImageRef = useRef(onImage);
  onImageRef.current = onImage;

  useEffect(() => {
    setIsTouch(window.matchMedia('(pointer: coarse)').matches);
  }, []);

  const submit = (file: File) => {
    setOpen(false);
    setHint(null);
    onImageRef.current(file);
  };

  useEffect(() => {
    if (!open) return;
    const onPaste = (e: ClipboardEvent) => {
      const file = imageFromFiles(e.clipboardData?.files);
      e.preventDefault();
      e.stopPropagation();
      if (file) submit(file);
      else setHint('Chưa có ảnh nào được copy. Hãy copy ảnh rồi dán lại.');
    };
    const onPointerDown = (e: PointerEvent) => {
      if (!rootRef.current?.contains(e.target as Node)) setOpen(false);
    };
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setOpen(false);
    };
    document.addEventListener('paste', onPaste, true);
    document.addEventListener('pointerdown', onPointerDown);
    document.addEventListener('keydown', onKeyDown);
    return () => {
      document.removeEventListener('paste', onPaste, true);
      document.removeEventListener('pointerdown', onPointerDown);
      document.removeEventListener('keydown', onKeyDown);
    };
  }, [open]);

  const pasteFromClipboard = async () => {
    const fallback = isTouch
      ? 'Trình duyệt không cho đọc ảnh đã copy. Hãy dùng Chụp ảnh hoặc Chọn ảnh.'
      : 'Trình duyệt không cho đọc ảnh đã copy. Hãy bấm Ctrl+V ngay lúc này.';
    if (!navigator.clipboard?.read) {
      setHint(fallback);
      return;
    }
    try {
      for (const item of await navigator.clipboard.read()) {
        const type = item.types.find((t) => t.startsWith('image/'));
        if (type) {
          submit(new File([await item.getType(type)], 'clipboard', { type }));
          return;
        }
      }
      setHint('Chưa có ảnh nào được copy. Hãy copy ảnh rồi dán lại.');
    } catch {
      setHint(fallback);
    }
  };

  const onPicked = (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    e.target.value = '';
    if (file) submit(file);
  };

  const option =
    'flex w-full items-center rounded-md px-3 py-2.5 text-left text-sm font-medium text-gray-800 hover:bg-orange-50 hover:text-[#ea580c]';

  return (
    <div ref={rootRef} className="relative shrink-0">
      <button
        type="button"
        onClick={() => {
          setHint(null);
          setOpen((v) => !v);
        }}
        disabled={busy}
        aria-expanded={open}
        className="inline-flex h-full min-h-[38px] items-center gap-1.5 whitespace-nowrap rounded-lg bg-[#ea580c] px-3 text-sm font-semibold text-white hover:bg-[#c2410c] disabled:opacity-60"
      >
        <svg viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeWidth="1.7" className="h-4 w-4" aria-hidden="true">
          <path d="M2.5 7A1.5 1.5 0 014 5.5h2L7.2 3.8h5.6L14 5.5h2A1.5 1.5 0 0117.5 7v7.5A1.5 1.5 0 0116 16H4a1.5 1.5 0 01-1.5-1.5z" strokeLinejoin="round" />
          <circle cx="10" cy="10.5" r="3" />
        </svg>
        {busy ? 'Đang tìm…' : 'Tìm bằng ảnh'}
      </button>

      {open ? (
        <div className="absolute right-0 top-full z-40 mt-1 w-64 rounded-lg border border-gray-200 bg-white p-1.5 shadow-lg">
          <button type="button" className={option} onClick={() => void pasteFromClipboard()}>
            Dán ảnh đã copy
            {isTouch ? null : <span className="ml-auto text-xs font-normal text-gray-500">Ctrl+V</span>}
          </button>
          {isTouch ? (
            <button type="button" className={option} onClick={() => cameraRef.current?.click()}>
              Chụp ảnh
            </button>
          ) : null}
          <button type="button" className={option} onClick={() => fileRef.current?.click()}>
            {isTouch ? 'Chọn ảnh có sẵn' : 'Chọn ảnh trong thư mục'}
          </button>
          {hint ? (
            <p role="status" className="px-3 pb-1.5 pt-1 text-xs text-amber-800">
              {hint}
            </p>
          ) : null}
        </div>
      ) : null}

      <input ref={fileRef} type="file" accept="image/*" className="hidden" tabIndex={-1} aria-hidden="true" onChange={onPicked} />
      <input
        ref={cameraRef}
        type="file"
        accept="image/*"
        capture="environment"
        className="hidden"
        tabIndex={-1}
        aria-hidden="true"
        onChange={onPicked}
      />
    </div>
  );
}
