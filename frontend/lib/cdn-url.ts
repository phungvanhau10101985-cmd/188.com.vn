import { CDN_PUBLIC_FALLBACK, getCdnPublicBase } from '@/lib/site-config';

const OWN_LEGACY_BUNNY_HOSTS: ReadonlySet<string> = (() => {
  const hosts = new Set<string>(['188comvn.b-cdn.net']);
  try {
    const h = new URL(CDN_PUBLIC_FALLBACK).hostname.trim().toLowerCase();
    if (h.endsWith('.b-cdn.net')) hosts.add(h);
  } catch {
    // ignore malformed fallback
  }
  return hosts;
})();

/**
 * Host Pull Zone mặc định cũ CỦA RIÊNG 188.com.vn — một số ISP VN không phân giải được *.b-cdn.net.
 * Chỉ rewrite host thuộc Pull Zone 188 (vd `188comvn.b-cdn.net`), KHÔNG đụng `*.b-cdn.net` của shop đối tác
 * (vd `gudo-vn-*.b-cdn.net`) vì `/cdn-media` trên 188 chỉ proxy về Pull Zone của 188.
 */
export function isLegacyBunnyCdnHost(hostname: string): boolean {
  return OWN_LEGACY_BUNNY_HOSTS.has((hostname || '').trim().toLowerCase());
}

/**
 * URL ảnh lưu trong DB/HTML trỏ Pull Zone cũ của 188 (`188comvn.b-cdn.net`) → base CDN hiện tại
 * (vd. `https://188.com.vn/cdn-media` hoặc `https://cdn.188.com.vn`).
 * Không rewrite host `*.b-cdn.net` của shop khác (vd Gudo.vn).
 */
export function rewriteLegacyBunnyCdnUrl(raw: string): string {
  const s = (raw || '').trim();
  if (!s) return s;

  try {
    const withScheme = s.startsWith('//') ? `https:${s}` : s;
    if (!/^https?:\/\//i.test(withScheme)) return s;

    const parsed = new URL(withScheme);
    if (!isLegacyBunnyCdnHost(parsed.hostname)) return s;

    const baseClean = getCdnPublicBase().replace(/\/$/, '');
    const baseHost = new URL(`${baseClean}/`).hostname.toLowerCase();
    if (parsed.hostname.toLowerCase() === baseHost) return s;

    return `${baseClean}${parsed.pathname}${parsed.search}${parsed.hash}`;
  } catch {
    return s;
  }
}

/**
 * Chuẩn hoá ảnh Taobao/1688: `//img.alicdn.com/...`, `//cbu01.alicdn.com/img/ibank/...`, v.v.
 * Trường hợp hiếm: `/img.alicdn.com/...` (thiếu một dấu /) → vẫn coi là host tuyệt đối.
 */
export function normalizeRemoteImageUrlForDisplay(raw: string): string {
  const s = raw.trim();
  if (s.startsWith('//')) {
    return `https:${s}`;
  }
  if (s.startsWith('/') && s.length > 1) {
    const firstSegment = s.slice(1).split('/')[0] || '';
    if (firstSegment.includes('.')) {
      return `https:${s}`;
    }
  }
  if (!/^https?:\/\//i.test(s) && /alicdn\.com/i.test(s)) {
    return `https://${s.replace(/^\/+/, '')}`;
  }
  return s;
}

/**
 * Ảnh trong `frontend/public/` khi đã đẩy Bunny — base từ NEXT_PUBLIC_CDN_URL hoặc fallback site-config.
 * Custom hostname: sau CNAME → *.b-cdn.net và SSL trên Bunny, đặt NEXT_PUBLIC_CDN_URL = https://cdn.domain.com
 *
 * Lưu ý: URL từ Taobao/1688 thường là protocol-relative (`//img.alicdn.com/...`).
 * Không được ghép base CDN vào những URL đó — trả về `https:` + path.
 */
export function cdnUrl(path: string): string {
  const raw = path.trim();
  if (raw.startsWith('//')) {
    return `https:${raw}`;
  }
  const base = getCdnPublicBase();
  const p = raw.startsWith('/') ? raw : `/${raw}`;
  return `${base}${p}`;
}

/** OG / JSON-LD: cùng base với CDN (env hoặc fallback trong site-config) */
export function absolutePublicAssetUrl(path: string): string {
  return cdnUrl(path);
}

/**
 * Chuẩn hoá URL ảnh sản phẩm / đơn hàng để hiển thị trong `<img>`:
 * - `//cbu01.alicdn.com/...` hoặc `cbu01.alicdn.com/...` → `https://...`
 * - `*.b-cdn.net` cũ → base CDN hiện tại
 * - Đường dẫn tương đối (`/uploads/...`) → ghép base CDN
 */
export function resolveDisplayImageUrl(src: string | null | undefined): string | null {
  const raw = (src || '').trim();
  if (!raw) return null;
  const s = rewriteLegacyBunnyCdnUrl(normalizeRemoteImageUrlForDisplay(raw));
  if (/^https?:\/\//i.test(s) || s.startsWith('data:') || s.startsWith('blob:')) {
    return s;
  }
  return cdnUrl(s.startsWith('/') ? s : `/${s}`);
}
