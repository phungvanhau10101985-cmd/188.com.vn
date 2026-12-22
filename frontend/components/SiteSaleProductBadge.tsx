'use client';

import type { SiteSaleProductPricing } from '@/types/api';
import { siteSaleDateBadgeLabel } from '@/lib/site-sale';

type Props = {
  siteSale?: SiteSaleProductPricing | null;
  className?: string;
  /** Nằm trong cột badge (không absolute). */
  embedded?: boolean;
};

/**
 * Badge góc ảnh — gọn chỉ «-6%» (tên chương trình đã hiện ở thanh đếm ngược dưới ảnh),
 * tên đầy đủ «Sale Giáng sinh 2026 -6%» giữ trong title/aria để không che ảnh.
 */
export default function SiteSaleProductBadge({ siteSale, className = '', embedded = false }: Props) {
  const phase = siteSale?.phase;
  if (!phase || !siteSale) return null;

  const label = siteSaleDateBadgeLabel(siteSale);
  const pct = siteSale.percent ?? 0;
  if (!label || pct <= 0) return null;

  const isTeaser = phase === 'teaser';

  return (
    <div
      className={`${embedded ? 'relative' : 'pointer-events-none absolute left-2 top-2 z-[2]'} whitespace-nowrap rounded-full px-1.5 py-0.5 text-[11px] font-bold leading-none text-white shadow-md sm:text-xs ${
        isTeaser ? 'bg-amber-600' : 'bg-red-600'
      } ${className}`}
      title={label}
      aria-label={label}
    >
      -{pct}%
    </div>
  );
}
