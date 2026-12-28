/**
 * Admin API client - dùng admin_token (Bearer) cho các endpoint /api/v1/orders/admin/*
 */
import { getApiBaseUrl, getBackendOriginUrl, ngrokFetchHeaders } from '@/lib/api-base';
import {
  adminStepUpHeaders,
  isAdminStepUpRequiredDetail,
  promptAdminStepUpAndRetry,
} from '@/lib/admin-step-up';

/** Grep trên trình duyệt (Console): IMPORT_EXCEL_CLIENT */
const IMPORT_EXCEL_CLIENT_TAG = '[IMPORT_EXCEL_CLIENT]';

function logImportExcelClient(stage: string, url: string, err: unknown) {
  console.warn(IMPORT_EXCEL_CLIENT_TAG, stage, url, err instanceof Error ? err.message : err);
}

function getImportExcelUploadApiBaseUrl(): string {
  if (typeof window === 'undefined') return getApiBaseUrl();
  if (window.location.protocol === 'http:' && process.env.NODE_ENV === 'development') {
    return `${getBackendOriginUrl().replace(/\/$/, '')}/api/v1`;
  }
  return getApiBaseUrl();
}

/**
 * Khi `fetch` báo "Failed to fetch" — thường là lỗi mạng/CORS/mixed content, không phải lỗi JSON từ API.
 * Server: nếu không thấy `[IMPORT_EXCEL] queued` trong log backend thì request chưa tới API.
 */
export function formatImportFetchFailureMessage(
  stage: 'post_async' | 'poll_job' | 'post_sync',
  url: string,
  err: unknown,
): string {
  const msg = err instanceof Error ? err.message : String(err);
  const base = typeof window !== 'undefined' ? getApiBaseUrl() : '';
  if (!/failed to fetch|networkerror|load failed/i.test(msg)) {
    return msg;
  }
  const stepLabel =
    stage === 'post_async'
      ? 'POST …/import/excel/async (tải file)'
      : stage === 'poll_job'
        ? 'GET …/import/excel/job/{id} (poll tiến trình)'
        : 'POST …/import/excel (đồng bộ)';
  let corsHint = '';
  if (typeof window !== 'undefined' && base && url) {
    try {
      const pageHost = window.location.hostname;
      const apiHost = new URL(base).hostname;
      if (
        (pageHost === 'localhost' || pageHost === '127.0.0.1') &&
        apiHost !== pageHost &&
        apiHost !== ''
      ) {
        corsHint =
          'Rất hay gặp: admin localhost nhưng API trỏ domain production → CORS → Failed to fetch; hoặc dev gọi thẳng :8001 mà backend chưa chạy. Cách xử lý: (1) VPS: thêm http://localhost:3001 vào BACKEND_CORS_ORIGINS và restart backend; (2) dev local: để Next proxy (getApiBaseUrl() mặc định là cùng host /api/v1) và chạy FastAPI cổng 8001 để rewrite hoạt động; (3) nếu cần gọi trực tiếp :8001: NEXT_PUBLIC_API_NEXT_PROXY=0 và NEXT_PUBLIC_API_BASE_URL=http://localhost:8001/api/v1.';
      }
    } catch {
      /* ignore URL parse */
    }
  }
  return [
    `Lỗi mạng tại: ${stepLabel}`,
    `(${msg})`,
    url ? `URL: ${url}` : '',
    base ? `API đang dùng: ${base}` : '',
    corsHint ||
      'Hay gặp: trang HTTPS gọi nhầm http://localhost — dùng cùng host /api/v1. Kiểm tra nginx, pm2.',
    'Trên server: pm2 logs … | findstr IMPORT_EXCEL — không có "queued" thì request chưa tới API (thường CORS/mạng).',
  ]
    .filter(Boolean)
    .join('\n');
}

function getAdminToken(): string | null {
  if (typeof window === 'undefined') return null;
  return localStorage.getItem('admin_token');
}

function sanitizeDownloadFilename(name: string): string {
  const n = (name || '').trim() || 'download.bin';
  return n.replace(/[/\\?%*:|"<>]/g, '_');
}

/** Tải thẳng về thư mục Downloads mặc định của trình duyệt, không mở hộp thoại chọn nơi lưu. */
async function triggerBlobDownloadPreferred(blob: Blob, filename: string): Promise<void> {
  const safeName = sanitizeDownloadFilename(filename);
  const w = typeof window !== 'undefined' ? window : undefined;
  if (!w) return;

  const objectUrl = URL.createObjectURL(blob);
  const revokeLater = () => {
    window.setTimeout(() => URL.revokeObjectURL(objectUrl), 60_000);
  };

  try {
    const a = document.createElement('a');
    a.href = objectUrl;
    a.download = safeName;
    a.rel = 'noopener noreferrer';
    a.style.display = 'none';
    document.body.appendChild(a);
    a.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, view: w }));
    document.body.removeChild(a);
  } catch (e) {
    console.warn('[admin-api] anchor download failed, trying window.open(blob)', e);
    try {
      const opened = w.open(objectUrl, '_blank', 'noopener,noreferrer');
      if (!opened) {
        throw new Error('popup blocked');
      }
    } catch {
      URL.revokeObjectURL(objectUrl);
      throw new Error(
        'Trình duyệt chặn tải file sau khi nhận dữ liệu. Thử Chrome/Edge (có hộp thoại Lưu), tắt chặn popup, hoặc kiểm tra HTTPS.',
      );
    }
  }
  revokeLater();
}

async function assertBlobLooksLikeXlsx(blob: Blob): Promise<void> {
  if (blob.size < 64) {
    throw new Error(
      `Phản hồi quá nhỏ (${blob.size} byte). Thường do proxy/nginx trả HTML thay vì Excel — kiểm tra tab Network.`,
    );
  }
  const head = new Uint8Array(await blob.slice(0, 4).arrayBuffer());
  const pk =
    head[0] === 0x50 &&
    head[1] === 0x4b &&
    (head[2] === 0x03 || head[2] === 0x05 || head[2] === 0x07) &&
    (head[3] === 0x04 || head[3] === 0x06 || head[3] === 0x08);
  if (pk) return;
  const snippet = (await blob.slice(0, 500).text()).replace(/\s+/g, ' ').trim().slice(0, 240);
  if (snippet.startsWith('<') || /hệ thống đang nâng cấp/i.test(snippet)) {
    throw new Error('API đang bận hoặc đang khởi động lại. Đợi khoảng 1 phút rồi bấm tải lại.');
  }
  throw new Error(
    snippet.startsWith('{')
      ? `Không nhận được Excel — phản hồi là JSON (${snippet.slice(0, 120)}…).`
      : 'Không nhận được file Excel (.xlsx là ZIP). Kiểm tra phản hồi server.',
  );
}

async function downloadAdminGetXlsx(endpoint: string, fallbackFilename: string): Promise<void> {
  const token = getAdminToken();
  if (!token) throw new Error('Chưa đăng nhập admin');
  const url = endpoint.startsWith('http') ? endpoint : `${getApiBaseUrl()}${endpoint}`;
  const res = await fetch(url, {
    headers: { Authorization: `Bearer ${token}`, ...ngrokFetchHeaders() },
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({ detail: res.statusText }));
    throw new Error(formatFastApiDetail(err?.detail ?? err) || 'Tải file mẫu thất bại');
  }
  const blob = await res.blob();
  await assertBlobLooksLikeXlsx(blob);
  const cd = res.headers.get('Content-Disposition');
  const m = cd && /filename="?([^";]+)"?/i.exec(cd);
  const filename = m?.[1]?.trim() || fallbackFilename;
  await triggerBlobDownloadPreferred(blob, filename);
}

const TRANSIENT_DOWNLOAD_HTTP = new Set([502, 503, 504]);

function sleepMs(ms: number): Promise<void> {
  return new Promise((resolve) => {
    window.setTimeout(resolve, ms);
  });
}

/** 502/503/504 hoặc trang HTML nâng cấp của nginx — không dán nguyên markup vào UI. */
function messageForAdminFileDownloadFailure(status: number, statusText: string, body: string): string {
  const raw = body.trim();
  let detail = '';
  if (raw.startsWith('{') || raw.startsWith('[')) {
    try {
      const err = JSON.parse(raw) as { detail?: unknown };
      detail = formatFastApiDetail(err?.detail);
    } catch {
      /* body không phải JSON */
    }
  }
  if (detail) {
    return `${detail} (HTTP ${status}${statusText ? ` ${statusText}` : ''})`;
  }
  const html =
    raw.startsWith('<') ||
    /<!doctype\s+html/i.test(raw) ||
    /<html[\s>]/i.test(raw) ||
    /hệ thống đang nâng cấp/i.test(raw);
  if (TRANSIENT_DOWNLOAD_HTTP.has(status) || html) {
    return 'API đang bận hoặc đang khởi động lại. Đợi khoảng 1 phút rồi bấm tải lại.';
  }
  const clip = raw.replace(/\s+/g, ' ').slice(0, 180);
  return clip
    ? `${clip} (HTTP ${status}${statusText ? ` ${statusText}` : ''})`
    : `Tải file thất bại (HTTP ${status}${statusText ? ` ${statusText}` : ''})`;
}

function filenameFromImageUrl(url: string, mime: string): string {
  const ext =
    mime === 'image/png' ? 'png' : mime === 'image/webp' ? 'webp' : mime === 'image/gif' ? 'gif' : 'jpg';
  try {
    const last = decodeURIComponent(new URL(url).pathname.split('/').pop() || '');
    const clean = last.replace(/[^\w.\- ]+/g, '').slice(0, 80);
    if (/\.(jpe?g|png|webp|gif)$/i.test(clean)) return clean;
  } catch {
    /* giữ tên mặc định */
  }
  return `anh-tu-link.${ext}`;
}

/** Chuỗi thân thiện từ FastAPI detail (chuỗi | mảng validation | object { message }) */
function formatFastApiDetail(detail: unknown): string {
  if (detail == null || detail === '') return '';
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail))
    return detail
      .map((item) =>
        typeof item === 'object' && item !== null && 'msg' in item
          ? (() => {
              const row = item as { msg?: unknown; loc?: unknown };
              const loc = Array.isArray(row.loc)
                ? row.loc
                    .filter((part) => part !== 'body')
                    .map((part) => String(part))
                    .join('.')
                : '';
              const msg = String(row.msg ?? '');
              return loc ? `${loc}: ${msg}` : msg;
            })()
          : typeof item === 'string'
            ? item
            : JSON.stringify(item),
      )
      .filter(Boolean)
      .join('; ');
  if (typeof detail === 'object' && detail !== null) {
    const o = detail as Record<string, unknown>;
    if (typeof o.message === 'string') return o.message;
    try {
      return JSON.stringify(o, null, 2);
    } catch {
      return String(detail);
    }
  }
  return String(detail);
}

/** Scrape nguồn có thể chạy lâu — phải ≥ timeout proxy/nginx (khuyến nghị 600s+ cho location API). */
export const ADMIN_SOURCE_STOCK_SCAN_TIMEOUT_MS = 660_000;

async function adminRawFetch(url: string, init: RequestInit = {}): Promise<Response> {
  const token = getAdminToken();
  if (!token) {
    throw new Error('Chưa đăng nhập admin');
  }
  const headers: Record<string, string> = {
    Authorization: `Bearer ${token}`,
    ...ngrokFetchHeaders(),
    ...adminStepUpHeaders(),
    ...(init.headers as Record<string, string>),
  };
  const res = await fetch(url, {
    ...init,
    headers,
    credentials: 'include',
  });
  if (res.status === 428) {
    const err = await res.clone().json().catch(() => ({}));
    if (isAdminStepUpRequiredDetail((err as { detail?: unknown }).detail)) {
      return promptAdminStepUpAndRetry(() => adminRawFetch(url, init));
    }
  }
  return res;
}

const TRANSIENT_ADMIN_READ_STATUSES = new Set([429, 502, 503, 504]);
const MAX_ADMIN_READ_RETRIES = 2;

async function fetchAdmin<T>(
  endpoint: string,
  options: RequestInit & { timeoutMs?: number } = {},
): Promise<T> {
  const token = getAdminToken();
  if (!token) {
    throw new Error('Chưa đăng nhập admin');
  }
  const url = endpoint.startsWith('http') ? endpoint : `${getApiBaseUrl()}${endpoint}`;
  const { timeoutMs, signal: userSignal, ...fetchOpts } = options;
  const headers: Record<string, string> = {
    Authorization: `Bearer ${token}`,
    ...ngrokFetchHeaders(),
    ...adminStepUpHeaders(),
    ...(fetchOpts.headers as Record<string, string>),
  };
  if (!headers['Content-Type']) headers['Content-Type'] = 'application/json';

  const method = (fetchOpts.method || 'GET').toUpperCase();
  const canRetryTransient = method === 'GET' || method === 'HEAD';
  const maxAttempts = canRetryTransient ? 1 + MAX_ADMIN_READ_RETRIES : 1;

  for (let attempt = 0; attempt < maxAttempts; attempt++) {
    const ctrl = new AbortController();
    let timedOut = false;
    const tid =
      typeof timeoutMs === 'number' && timeoutMs > 0
        ? setTimeout(() => {
            timedOut = true;
            ctrl.abort();
          }, timeoutMs)
        : undefined;
    const onUserAbort = () => ctrl.abort();
    if (userSignal) {
      if (userSignal.aborted) ctrl.abort();
      else userSignal.addEventListener('abort', onUserAbort, { once: true });
    }

    try {
      const res = await fetch(url, { ...fetchOpts, headers, signal: ctrl.signal, credentials: 'include' });
      if (res.status === 428) {
        const err = await res.clone().json().catch(() => ({}));
        if (isAdminStepUpRequiredDetail((err as { detail?: unknown }).detail)) {
          // 428 chỉ xảy ra khi request KHÔNG gửi skip_step_up (xóa đơn lẻ/route khác) — vẫn
          // cho xác minh OTP bình thường để admin hoàn tất thao tác, tránh bị kẹt cứng.
          return promptAdminStepUpAndRetry(() => fetchAdmin<T>(endpoint, options));
        }
      }
      if (res.status === 401) {
        if (typeof window !== 'undefined') {
          localStorage.removeItem('admin_token');
          localStorage.removeItem('admin_role');
          localStorage.removeItem('admin_modules');
          window.location.href = '/admin/login';
        }
        throw new Error('Phiên đăng nhập hết hạn');
      }
      if (
        !res.ok &&
        canRetryTransient &&
        TRANSIENT_ADMIN_READ_STATUSES.has(res.status) &&
        attempt < maxAttempts - 1 &&
        !userSignal?.aborted
      ) {
        const retryAfterSec = Number(res.headers.get('Retry-After') || '0');
        const delayMs =
          Number.isFinite(retryAfterSec) && retryAfterSec > 0
            ? Math.min(retryAfterSec * 1000, 4000)
            : 600 * (attempt + 1);
        await sleepMs(delayMs);
        continue;
      }
      if (!res.ok) {
        const err = await res.json().catch(() => ({ detail: res.statusText }));
        const msg = formatFastApiDetail((err as { detail?: unknown }).detail) || `Lỗi ${res.status}`;
        const statusHint =
          res.status === 422 && endpoint.includes('/import-1688/')
            ? '[422] Body JSON cần dạng: {"url":"https://..." , "download_images":true}. '
            : res.status === 422
              ? '[422] '
            : res.status === 503
              ? '[503] '
              : res.status === 504 || res.status === 502
              ? `[${res.status}] Hết giờ chờ proxy (gateway timeout) — request lâu hơn giới hạn nginx/Cloudflare. Cấu hình proxy_read_timeout ≥ 10 phút cho route API ${
                  /import-export\/(sync\/google-sheet|cron\/sync-google-sheet)/.test(endpoint)
                    ? '/import-export/sync/google-sheet-*'
                    : '/products/'
                } hoặc thử lại. `
            : res.status === 404
              ? endpoint.includes('/orders/admin/shipping/operations-stats')
                ? `[404 ${url}] API chưa có endpoint thống kê vận hành — trên VPS chạy: git pull origin main && pm2 restart 188-api (chỉ build web không đủ). `
                : endpoint.includes('/orders/admin/shipping/return-warehouse')
                  ? `[404] API nhập hàng hoàn chưa được nạp — khởi động lại backend FastAPI (port 8001): dừng process cũ rồi chạy lại uvicorn/pm2 restart 188-api. `
                  : endpoint.includes('/admin/vps-backup')
                    ? `[404 ${url}] API Backup VPS chưa load — trên VPS: git pull origin main && pm2 delete 188-api && pm2 start deploy/ecosystem.config.cjs --only 188-api && bash deploy/verify-vps-backup-api.sh. `
                    : `[404 ${url}] `
              : '';
        throw new Error(statusHint + msg);
      }
      if (res.status === 204) return {} as T;
      return res.json();
    } catch (e) {
      const aborted =
        (typeof DOMException !== 'undefined' && e instanceof DOMException && e.name === 'AbortError') ||
        (e instanceof Error && e.name === 'AbortError');
      if (aborted) {
        if (userSignal?.aborted && !timedOut) {
          throw e;
        }
        throw new Error(
          'Hết thời gian chờ server (timeout). API có thể quá tải hoặc pool PostgreSQL đầy — xem pm2 logs 188-api.',
        );
      }
      const rawMsg = e instanceof Error ? e.message : String(e);
      const isNetworkErr =
        e instanceof TypeError || /failed to fetch|network|load failed/i.test(rawMsg);
      if (canRetryTransient && isNetworkErr && attempt < maxAttempts - 1 && !userSignal?.aborted) {
        await sleepMs(600 * (attempt + 1));
        continue;
      }
      throw e;
    } finally {
      if (tid !== undefined) clearTimeout(tid);
      if (userSignal) userSignal.removeEventListener('abort', onUserAbort);
    }
  }
  throw new Error('Không tải được dữ liệu quản trị sau nhiều lần thử');
}

export interface AdminOrderItem {
  id: number;
  product_id?: number;
  product_slug?: string | null;
  product_code?: string | null;
  product_sku?: string | null;
  product_url?: string | null;
  shop_name_chinese?: string | null;
  short_ems_name?: string | null;
  product_weight_grams?: number | null;
  product_name: string;
  product_image?: string | null;
  quantity: number;
  unit_price: number;
  total_price: number;
  requires_deposit?: boolean;
  selected_size?: string | null;
  selected_color?: string | null;
  selected_color_name?: string | null;
  fulfillment_source?: 'china' | 'vietnam';
  source_platform?: '1688' | 'taobao' | 'tmall' | null;
  is_warehouse_item?: boolean;
  /** Mua hàng TQ cho dòng này */
  tq_order_no?: string | null;
  tq_tracking_no?: string | null;
  /** '' | out_of_stock | defect | cancelled */
  purchase_status?: string | null;
  purchased_at?: string | null;
  received_at?: string | null;
  packing_at?: string | null;
  /** Ngày admin nhập mã đơn TQ / mã VC TQ / báo hết hàng. */
  tq_order_at?: string | null;
  tq_tracking_at?: string | null;
  out_of_stock_at?: string | null;
}

export type PurchaseStage =
  | 'all_orders'
  | 'need_purchase'
  | 'purchased'
  | 'has_tq_order'
  | 'no_tq_order'
  | 'no_tracking'
  | 'has_tracking'
  | 'waiting_arrival'
  | 'ready_to_ship'
  | 'shipped'
  | 'out_of_stock'
  | 'returned';

/** Tag có sẵn để gắn cho đơn + số đơn đang gắn. */
export interface OrderTagUsage {
  id: number;
  tag: string;
  count: number;
}

export interface PurchaseOrderProgress {
  order_id: number;
  order_code: string;
  customer_name: string;
  customer_phone: string;
  active_items: number;
  received_items: number;
  complete: boolean;
  missing: { item_id: number; product_name: string; tq_tracking_no?: string | null; tq_order_no?: string | null }[];
}

export interface PurchaseScanItem {
  item_id: number;
  order_id: number;
  order_code: string;
  customer_name: string;
  customer_phone: string;
  product_name: string;
  product_image?: string | null;
  product_sku?: string | null;
  selected_color?: string | null;
  selected_size?: string | null;
  quantity: number;
  tq_order_no?: string | null;
  tq_tracking_no?: string | null;
  purchase_status: string;
  received_at?: string | null;
}

export interface PurchaseScanResult {
  code: string;
  items: PurchaseScanItem[];
  orders: PurchaseOrderProgress[];
  same_phone_ready: { order_id: number; order_code: string; customer_name: string }[];
}

export interface PurchaseReceiveResult {
  received_items: number;
  orders: PurchaseOrderProgress[];
  same_phone_ready: { order_id: number; order_code: string; customer_name: string }[];
}

export interface PurchaseGoogleSheetSyncStatus {
  enabled: boolean;
  spreadsheet_id: string;
  sheet_gid: number;
  sheet_url: string;
  debounce_seconds: number;
  syncing: boolean;
  last_synced_at: string | null;
  last_attempt_at: string | null;
  last_row_count: number;
  last_order_count: number;
  last_duration_ms: number | null;
  last_error: string | null;
  last_reason: string | null;
  sheet_title: string | null;
}

export interface PurchaseGoogleSheetSyncResult {
  ok: boolean;
  synced: boolean;
  skipped_unchanged: boolean;
  orders_count: number;
  rows_count: number;
  sheet_title: string | null;
  sheet_url: string;
  synced_at: string | null;
  duration_ms: number;
  status?: PurchaseGoogleSheetSyncStatus;
}

/** Kết quả gửi email «Đã nhận cọc» khi admin xác nhận cọc. */
export interface DepositConfirmedEmailResult {
  sent: boolean;
  to?: string | null;
  detail: string;
}

export interface AdminOrderDepositConfirmResult {
  order: AdminOrder;
  deposit_email: DepositConfirmedEmailResult;
}

export interface AdminOrder {
  id: number;
  order_code: string;
  customer_name: string;
  customer_phone: string;
  customer_address?: string;
  total_amount: number;
  status: string;
  payment_status: string;
  /** Nhân viên đã liên hệ tư vấn */
  staff_consultation_contacted?: boolean;
  requires_deposit: boolean;
  deposit_amount: number;
  deposit_paid: number;
  deposit_paid_at?: string | null;
  deposit_percentage?: number;
  deposit_type?: string | null;
  shipping_fee?: number;
  remaining_amount?: number;
  tracking_number?: string | null;
  shipping_provider?: string | null;
  shipped_at?: string | null;
  created_at: string;
  items: AdminOrderItem[];
  fulfillment_source: 'china' | 'vietnam';
  checkout_group_id?: string | null;
  split_index?: number;
  stock_hold_expires_at?: string | null;
  deposit_hold_overdue?: boolean;
  deposit_exception?: boolean;
  deposit_exception_note?: string | null;
  fulfillment_needs_review?: boolean;
  sla_warnings?: string[];
  /** Kênh tạo đơn: web (rỗng/null) | zalo | facebook | other (đơn ngoài admin nhập tay) | nanoai (đồng bộ đối tác) */
  order_channel?: string | null;
  /** ID & tên shop nguồn khi đơn đồng bộ từ đối tác (vd `gudo.vn`) — ưu tiên hiển thị thay nhãn `NanoAI`. */
  external_source_id?: number | null;
  external_source_name?: string | null;
  /** Tag admin gắn cho đơn (theo dõi nội bộ). */
  admin_tags?: string[];
  /** Ghi chú / chú ý riêng của admin cho đơn trên bảng Quản lý đơn đặt và gửi. */
  purchase_note?: string | null;
  /** Trọng lượng đóng gói (gram) do người đóng nhập. */
  shipping_weight_grams?: number | null;
  /** Số gói ghi trên kiện, giữ nguyên tới khi gửi (kể cả qua ngày); null khi không «Đang đóng hàng». */
  packing_seq?: number | null;
  /** Trọng lượng tự tính từ Product.weight trong DB (gram). */
  auto_weight_grams?: number | null;
  customer_note?: string | null;
  customer_email?: string | null;
  subtotal?: number;
  discount_amount?: number;
  wallet_amount_used?: number;
}

/** Dòng sản phẩm khi admin sửa đơn: có `id` = sửa dòng cũ, không có = thêm mới. */
export interface AdminOrderEditItemInput {
  id?: number;
  sku?: string;
  product_name?: string;
  product_image?: string;
  source_url?: string;
  shop_name_chinese?: string;
  color?: string;
  size?: string;
  quantity: number;
  unit_price: number;
}

export interface AdminOrderEditInput {
  customer_name?: string;
  customer_phone?: string;
  customer_email?: string;
  customer_address?: string;
  customer_note?: string;
  fulfillment_source?: 'china' | 'vietnam';
  shipping_fee?: number;
  discount_amount?: number;
  deposit_amount?: number;
  deposit_paid?: number;
  items?: AdminOrderEditItemInput[];
  reason?: string;
}

export interface AdminOrderSnapshotItem {
  id: number;
  product_id?: number | null;
  product_name: string;
  product_image?: string | null;
  product_sku?: string | null;
  source_url?: string | null;
  shop_name_chinese?: string | null;
  selected_size?: string | null;
  selected_color?: string | null;
  quantity: number;
  unit_price: number;
  total_price: number;
  purchase_status?: string | null;
  tq_order_no?: string | null;
  tq_tracking_no?: string | null;
}

/** Bản chụp đầy đủ đơn tại một thời điểm (trước/sau một lần sửa). */
export interface AdminOrderSnapshot {
  order_code?: string;
  customer_name?: string;
  customer_phone?: string;
  customer_email?: string | null;
  customer_address?: string | null;
  customer_note?: string | null;
  fulfillment_source?: string | null;
  subtotal?: number;
  shipping_fee?: number;
  discount_amount?: number;
  wallet_amount_used?: number;
  total_amount?: number;
  requires_deposit?: boolean;
  deposit_amount?: number;
  deposit_paid?: number;
  remaining_amount?: number;
  status?: string;
  payment_status?: string;
  items?: AdminOrderSnapshotItem[];
}

export interface AdminOrderRevisionChange {
  scope: 'order' | 'item';
  action: 'changed' | 'added' | 'removed';
  field?: string;
  label: string;
  item_id?: number;
  item_name?: string | null;
  old: unknown;
  new: unknown;
}

export interface AdminOrderRevision {
  id: number;
  order_id: number;
  revision_no: number;
  admin_id?: number | null;
  admin_name?: string | null;
  reason?: string | null;
  changes: AdminOrderRevisionChange[];
  snapshot_before: AdminOrderSnapshot;
  snapshot_after: AdminOrderSnapshot;
  created_at?: string | null;
}

export interface EmsDispatchParcelInput {
  order_ids: number[];
  product_name?: string;
  weight_grams?: number;
  quantity?: number;
  goods_total?: number;
  cod_amount?: number;
  note?: string;
  recipient_name?: string;
  phone?: string;
  address?: string;
}

export interface EmsDispatchResult {
  ok: boolean;
  batch_id: number;
  dispatch_date: string;
  dispatch_seq: number;
  source_filename: string;
  parcel_count: number;
  order_count: number;
  total_cod_amount: number;
  reference_codes: string[];
  skipped_already_sent: { order_code: string; reference_code: string }[];
  tracking_refresh_job_id?: string | null;
}

export interface EmsDispatchBatchItem {
  id: number;
  dispatch_seq: number;
  time_label: string;
  parcel_count: number;
  total_cod_amount: number;
  source_filename: string;
}

export interface EmsDispatchDateGroup {
  dispatch_date: string;
  label: string;
  parcel_count: number;
  total_cod_amount: number;
  batches: EmsDispatchBatchItem[];
}

export type ExternalOrderChannel = 'zalo' | 'facebook' | 'other';

/** Nguồn đơn ngoài: link cổng xuất đơn đã cọc (shop NanoAI). contracts/deposited-orders-export-v1.md */
export interface OrderSyncStats {
  pages: number;
  received: number;
  created: number;
  updated: number;
  unchanged: number;
  cancelled: number;
  skipped: number;
  errors: string[];
  seconds?: number;
}

export interface ExternalOrderSource {
  id: number;
  name: string;
  kind: string;
  url_masked: string;
  enabled: boolean;
  shop_name: string | null;
  cursor: string | null;
  last_synced_at: string | null;
  last_ok: boolean | null;
  last_error: string | null;
  last_stats: OrderSyncStats | null;
  outbound_token?: string | null;
  outbound_enabled?: boolean;
  outbound_rotated_at?: string | null;
  outbound_last_access_at?: string | null;
  last_push_at?: string | null;
  last_push_ok?: boolean | null;
  last_push_error?: string | null;
}

export interface ExternalOrderItemInput {
  sku?: string;
  product_name?: string;
  image?: string;
  source_url?: string;
  shop_name_chinese?: string;
  short_ems_name?: string;
  weight_grams?: number;
  color?: string;
  size?: string;
  quantity: number;
  unit_price: number;
}

export interface ExternalOrderCreateInput {
  channel: ExternalOrderChannel;
  customer_name: string;
  customer_phone: string;
  customer_address: string;
  customer_note?: string;
  fulfillment_source: 'china' | 'vietnam';
  shipping_fee: number;
  paid_amount: number;
  admin_note?: string;
  items: ExternalOrderItemInput[];
}

export interface ExternalProductLookup {
  product_id: number | null;
  code: string;
  name: string;
  price: number;
  image?: string | null;
  source_url?: string | null;
  shop_name_chinese?: string | null;
  short_ems_name?: string | null;
  weight_grams?: number | null;
  source_site?: '188' | 'gudo' | string;
  fulfillment_source?: 'china' | 'vietnam' | string | null;
}

export interface AdminOrderListPagination {
  skip: number;
  limit: number;
  filtered_total: number;
}

export interface ReceivablePeriodStat {
  key: string;
  label: string;
  order_count: number;
  order_total: number;
  deposit_collected: number;
  amount_due: number;
}

export interface DepositedNoEmsReceivable {
  order_count: number;
  order_total: number;
  deposit_collected: number;
  amount_due: number;
  periods?: ReceivablePeriodStat[];
}

/** exact = khớp đủ | loose = khớp khi bỏ qua dấu | partial = không đơn nào khớp hết, đang hiện đơn gần nhất. */
export type AdminOrderSearchMode = 'exact' | 'loose' | 'partial';

export interface AdminOrderListResponse {
  items: AdminOrder[];
  pagination: AdminOrderListPagination;
  search?: { mode: AdminOrderSearchMode; matched_item_ids: number[] } | null;
  receivable?: DepositedNoEmsReceivable | null;
}

export interface DepositPercentStat {
  percent: number;
  orders: number;
  revenue: number;
  amount: number;
}

export interface AdminOrderStats {
  total_orders: number;
  total_revenue: number;
  orders_including_cancelled?: number;
  pending_orders: number;
  waiting_deposit_orders: number;
  deposit_overdue_orders?: number;
  deposit_paid_orders: number;
  confirmed_orders: number;
  processing_orders: number;
  shipping_orders: number;
  delivered_orders: number;
  completed_orders: number;
  returned_orders: number;
  cancelled_orders: number;
  deposited_orders?: number;
  deposited_revenue?: number;
  deposited_amount?: number;
  deposited_no_ems_orders?: number;
  deposit_percent_breakdown?: DepositPercentStat[];
  period_label?: string | null;
  date_from?: string | null;
  date_to?: string | null;
}

export type AdminOrderStatsPreset =
  | 'today'
  | 'this_week'
  | 'last_week'
  | 'this_month'
  | 'last_month';

export type AdminOrderStatsQuery = {
  period?: 'today' | 'week' | 'month' | 'year' | 'all';
  preset?: AdminOrderStatsPreset;
  date?: string;
  year?: number;
  date_from?: string;
  date_to?: string;
};

export interface PaymentRecord {
  id: number;
  payment_code: string;
  order_id: number;
  amount: number;
  payment_status: string;
  created_at?: string;
}

export interface AdminProduct {
  id: number;
  product_id: string;
  code?: string;
  name: string;
  slug?: string;
  price: number;
  /** Giá nhập nhân dân tệ lúc cào — hàng Trung Quốc. */
  cost_cny?: number | null;
  /** Giá nhập đồng — hàng Việt Nam. */
  cost_vnd?: number | null;
  brand_name?: string;
  category?: string;
  subcategory?: string;
  sub_subcategory?: string;
  main_image?: string;
  /** gallery_images — ảnh thư viện / carousel */
  images?: string[];
  /** detail_images — ảnh mô tả chi tiết SP */
  gallery?: string[];
  available?: number;
  is_active?: boolean;
  deposit_require?: boolean;
  description?: string;
  /** Xuất xứ lúc cào. Hàng 1688 ghi `1688`. */
  origin?: string | null;
  /** Link nguồn Excel `product_url` — dùng cho kiểm tra tồn 1688. */
  link_default?: string | null;
  /** Cache worker kiểm tra trang chi tiết 1688 (`unknown`, `queued`, …). */
  source_stock_status?: string | null;
  source_stock_checked_at?: string | null;
  source_stock_next_check_at?: string | null;
  source_stock_error?: string | null;
  /** Admin Kiểm tra nguồn (DB): không xếp hàng lại cho đến khi đủ số ngày cooldown */
  admin_source_batch_scanned_at?: string | null;
  image_localization_status?: string | null;
  image_localization_language?: string | null;
  image_localized_at?: string | null;
  image_localization_error?: string | null;
  is_warehouse_clearance?: boolean;
  base_sku?: string | null;
  [key: string]: unknown;
}

export interface AdminProductsResponse {
  total: number;
  products: AdminProduct[];
  page: number;
  size: number;
  total_pages: number;
}

export interface AdminSourceStockBatchOneMatched {
  id: number;
  name: string;
  slug: string;
  product_id: string | null;
}

export interface AdminSourceStockBatchOneResult {
  ok: boolean;
  canonical_url: string;
  domain: string;
  raw_status?: string | null;
  classified_out_of_stock: boolean;
  detail?: string | null;
  warnings?: string[];
  matched_products: AdminSourceStockBatchOneMatched[];
  updated_product_ids: number[];
  matched_count: number;
  updates_committed?: boolean;
  /** Hai nền đều lỗi; backend vẫn ghi mốc lỗi lên SP hàng chờ rồi client dừng lặp. */
  dual_platform_both_failed?: boolean;
  dual_attempts?: Array<{ domain: string; raw_status?: string | null; detail?: string | null }>;
  skipped_after_retry?: boolean;
  alternate_fallback_used?: boolean;
  alternate_failed_domain?: string;
  alternate_sequence_index?: number;
  alternate_primary_domain?: string;
  /** Theo DB: SP hàng chờ được gắn thêm vào nhóm kết quả khi cần neo đúng `products.id`. */
  anchor_included_db_id?: number;
  /** Khi OOS và slug không map nhưng vẫn commit, SP hàng chờ được gắn thêm vào nhóm khớp. */
  oos_commit_included_anchor_db_id?: number;
}

/** Kiểm tra tuần tự từ DB (thêm các trường done / seed). */
export type AdminSourceStockBatchDbNextResult = AdminSourceStockBatchOneResult & {
  done?: boolean;
  cursor_after_product_id: number;
  seed_product_db_id?: number | null;
  seed_product_name?: string | null;
  seed_link_default?: string | null;
  admin_batch_scan_cooldown_days?: number;
  seed_admin_batch_scanned_at?: string | null;
};

export interface AdminSourceStockProductUrlsResponse {
  urls: string[];
  count: number;
  domain_filter: string;
  active_only?: boolean;
}

export interface AdminSourceStockBatchDeleteBlockedItem {
  db_id: number;
  reason: string;
}

export interface AdminSourceStockBatchDeleteByDbIdsResult {
  ok: boolean;
  deleted_count: number;
  deleted_db_ids: number[];
  not_found_db_ids: number[];
  blocked_db_ids?: AdminSourceStockBatchDeleteBlockedItem[];
}

export interface AdminSourceStockQueueStats {
  ok: boolean;
  domain: string;
  active_only: boolean;
  admin_batch_scan_cooldown_days: number;
  admin_batch_traffic_view_window_days?: number;
  admin_batch_traffic_check_gap_days?: number;
  cooldown_cutoff_utc_iso: string;
  traffic_recent_check_cutoff_utc_iso?: string;
  traffic_view_since_utc_iso?: string;
  total_in_scope: number;
  eligible_now: number;
  /** Trong nhóm được xếp hàng ngay — chưa từng đánh batch (scanned_at null) */
  eligible_never_scanned?: number;
  /** Trong nhóm được xếp hàng ngay — đã đánh batch trước đây và đã hết chờ TTL */
  eligible_rescan_after_ttl?: number;
  /** Trong nhóm đến lượt có lượt xem PDP trong cửa sổ traffic */
  eligible_with_recent_customer_view?: number;
  /** Đến lượt, không có lượt xem PDP trong cửa sổ — xử lý theo TTL «thường» */
  eligible_without_recent_customer_view?: number;
  in_cooldown: number;
}

/** Một dòng trong các bảng mẫu báo cáo kiểm tra nguồn (30 ngày). */
export interface AdminSourceStockActivityReportSampleRow {
  id: number;
  product_id: string;
  name: string;
  slug: string;
  link_default: string;
  /** URL trang item CSSBuy sau quy đổi (như batch Excel / worker). */
  link_convert_cssbuy?: string;
  link_convert_cssbuy_err?: string;
  /** URL Vipomall (gương 1688) sau quy đổi. */
  link_convert_vipomall?: string;
  link_convert_vipomall_err?: string;
  source_stock_status: string | null;
  source_stock_checked_at: string | null;
  /** Nền đã đọc PDP cho kết quả kiểm tra (worker: cssbuy; batch: cssbuy, vipomall, cssbuy+vipomall…) */
  source_stock_check_platform?: string | null;
  admin_source_batch_scanned_at: string | null;
  available: number;
}

export interface AdminSourceStockActivityReportCounts {
  batch_ttl_stamped_in_window: number;
  source_stock_checked_any_in_window: number;
  source_stock_oos_signal_in_window: number;
  source_stock_in_stock_signal_in_window: number;
  checked_available_positive_in_window: number;
  checked_available_zero_or_negative_in_window: number;
}

/** Phân trang một nhóm mẫu (API có thể clamp `page` xuống `total_pages`). */
export interface AdminSourceStockReportSamplePaginationSlice {
  page: number;
  total: number;
  total_pages: number;
}

/** Phân trang danh sách mẫu — mỗi nhóm có `page` riêng, `page_size` chung. */
export interface AdminSourceStockSamplesPagination {
  page_size: number;
  oos: AdminSourceStockReportSamplePaginationSlice;
  in_stock: AdminSourceStockReportSamplePaginationSlice;
  batch_ttl_recent: AdminSourceStockReportSamplePaginationSlice;
}

/** Báo cáo rolling N ngày + lặp lại `queue` để đối chiếu hàng chờ. */
export interface AdminSourceStockActivityReport {
  ok: boolean;
  domain: string;
  active_only: boolean;
  window_days: number;
  window_since_utc_iso: string;
  samples_pagination: AdminSourceStockSamplesPagination;
  queue: AdminSourceStockQueueStats;
  counts: AdminSourceStockActivityReportCounts;
  checked_in_window_by_source_stock_status: Record<string, number>;
  samples: {
    oos: AdminSourceStockActivityReportSampleRow[];
    in_stock: AdminSourceStockActivityReportSampleRow[];
    batch_ttl_recent: AdminSourceStockActivityReportSampleRow[];
  };
}

/** Gỡ cờ «hết hàng nguồn» sai từ báo cáo — không xóa sản. */
export interface AdminSourceStockClearOosFlagResult {
  ok: boolean;
  product_db_id: number;
  source_stock_status?: string | null;
  available?: number;
  source_stock_checked_at?: string | null;
  detail?: string;
}

export interface AdminSourceStockClearOosFlagsBulkResult {
  ok: boolean;
  cleared: number;
  restored_available: number;
  all_in_window?: boolean;
  domain?: string;
  window_days?: number | null;
  detail?: string;
}

/** Toàn bộ products.id gắn cờ OOS trong cửa sổ báo cáo (không phân trang mẫu). */
export interface AdminSourceStockWindowOosDbIdsResult {
  ok: boolean;
  domain: string;
  active_only: boolean;
  window_days: number;
  window_since_utc_iso: string;
  total: number;
  returned: number;
  truncated: boolean;
  limit: number;
  db_ids: number[];
}

/** Xếp worker PDP kiểm tra lại (force). */
export interface AdminSourceStockForceWorkerRecheckResult {
  ok: boolean;
  product_db_id: number;
  enqueued_now: boolean;
  skip_reason?: string | null;
  source_stock_status?: string | null;
  source_stock_next_check_at?: string | null;
}

/** Thử PDP theo một link — không ghi DB (CSSBuy→Vipomall như worker). */
export interface AdminSourceStockPreviewUrlBranch {
  status: string;
  error?: string | null;
  checked_via?: string | null;
}

export interface AdminSourceStockPreviewUrlCoercion {
  cssbuy_url: string;
  cssbuy_coercion_error: string;
  vipomall_url?: string;
  vipomall_coercion_error?: string;
  pandamall_url?: string;
  pandamall_coercion_error?: string;
}

export interface AdminSourceStockPreviewUrlResult {
  ok: boolean;
  canonical_input: string;
  link_eligible: boolean;
  coercion: AdminSourceStockPreviewUrlCoercion;
  cssbuy: AdminSourceStockPreviewUrlBranch;
  vipomall?: AdminSourceStockPreviewUrlBranch;
  pandamall?: AdminSourceStockPreviewUrlBranch;
  merged: AdminSourceStockPreviewUrlBranch;
}

/** Reset PDP source_stock_* trong phạm vi link + domain (bulk). */
export interface AdminSourceStockResetPdpResult {
  ok: boolean;
  domain: string;
  active_only: boolean;
  products_updated: number;
  memory_queue_cleared: number;
  detail?: string;
}

/** Dòng PDP trong snapshot worker (đang làm / vừa xong / sắp tới). */
export interface AdminSourceStockWorkerProgressRow {
  product_db_id: number;
  product_code?: string | null;
  name?: string | null;
  link_default?: string | null;
  checking_started_at_utc_iso?: string | null;
  finished_at_utc_iso?: string | null;
  source_stock_status?: string | null;
  /** Nền đã đọc PDP trong lần kiểm tra gần nhất (snapshot merge từ products). */
  source_stock_check_platform?: string | null;
  queue_hint?: string | null;
  queue_hint_vi?: string | null;
}

export interface AdminSourceStockProductsCommitAudit {
  ok?: boolean | null;
  at_utc_iso?: string | null;
  detail?: string | null;
  product_db_id?: number | null;
  consistency_hint_vi?: string | null;
}

/** Trạng thái worker kiểm tra nguồn (daemon + cờ pause DB). */
export interface AdminSourceStockWorkerState {
  ok: boolean;
  env_source_stock_check_enabled: boolean;
  /** false khi Chromium chạy ở PM2 188-stock-worker, không trong API. */
  worker_runs_in_api?: boolean;
  worker_process_name?: string | null;
  db_paused: boolean;
  db_pause_updated_at_utc_iso?: string | null;
  daemon_thread_started_flag: boolean;
  daemon_thread_alive: boolean;
  process_in_memory_queue_depth: number;
  check_interval_seconds: number;
  effective_idle_reason: string | null;
  effective_idle_hint_vi?: string | null;
  deployment_notes_vi?: string | null;
  checking?: AdminSourceStockWorkerProgressRow | null;
  last_completed?: AdminSourceStockWorkerProgressRow | null;
  next_upcoming_primary?: AdminSourceStockWorkerProgressRow | null;
  upcoming_candidates?: AdminSourceStockWorkerProgressRow[];
  products_commit_audit?: AdminSourceStockProductsCommitAudit | null;
  progress_notes_vi?: string | null;
}

export interface AdminImageLocalizationJob {
  job_id: string;
  status: 'queued' | 'running' | 'done' | 'error' | 'cancelled';
  phase?: string;
  message?: string;
  current?: number;
  total?: number | null;
  done?: number;
  failed?: number;
  skipped?: number;
  percent?: number | null;
  language?: string;
  gemini_mode?: 'api' | 'openai';
  gemini_image_model?: string;
  gemini_image_size?: string;
  openai_image_model?: string;
  openai_image_quality?: string;
  openai_image_size?: string;
  inference_tier?: 'standard' | 'flex';
  allow_ai_image_models?: boolean | null;
  local_image_only?: boolean;
  include_failed?: boolean;
  auto_triggered?: boolean;
  current_product_id?: string | null;
  cancel_requested?: boolean;
  /** Snapshot id trong lượt chạy (backend có thể cắt nếu batch rất lớn — xem job_queue_truncated). */
  job_queue_product_ids?: string[];
  job_queue_truncated?: boolean;
  skipped_product_reports?: Array<{
    product_id: string;
    message?: string | null;
  }>;
  recent_results?: Array<{
    product_id: string;
    status: string;
    message?: string;
    processed_images?: number;
  }>;
}

export interface AdminImageLocalizationTrial {
  id: string;
  filename: string;
  created_at: string;
  expires_at: string;
  language: string;
  mode: 'local_only' | 'api' | 'openai' | string;
  product_kind?: 'apparel' | 'other' | string;
  status: string;
  engine: 'local' | 'gemini' | 'gpt' | 'kept' | 'deleted' | 'error' | string;
  model: string;
  message: string;
  elapsed_ms: number;
  logs: string[];
  detail?: Record<string, unknown>;
  ocr_lines?: string[];
  files: { source: boolean; result: boolean };
}

export interface AdminImageLocalizationSummary {
  pending: number;
  localized: number;
  failed: number;
  processing: number;
  skipped?: number;
}

export interface AdminImageLocalizationJobList {
  items: AdminImageLocalizationJob[];
  active_count: number;
}

export interface AdminImageLocalizationClearTerminalJobsResult {
  deleted_count: number;
  deleted_job_ids: string[];
}

export interface AdminImageLocalizationReportItem {
  original_url: string;
  final_url?: string | null;
  status: string;
  category: string;
  label_vi: string;
  message: string;
  /** Phần có cấu trúc từ DB (vd. split_parts sau ảnh dài). */
  detail?: Record<string, unknown> | null;
  bucket?: string | null;
  index?: number | null;
}

export interface AdminImageLocalizationReportSummary {
  total: number;
  deleted: number;
  error: number;
  ai_image: number;
  local_draw: number;
  local_pipeline: number;
  processed_other: number;
  kept_cdn: number;
  kept_other: number;
  unknown: number;
}

export interface AdminImageLocalizationProductReport {
  product_id: string;
  db_status?: string | null;
  db_language?: string | null;
  db_error?: string | null;
  report_language?: string | null;
  report_processed_at?: string | null;
  has_report: boolean;
  summary: AdminImageLocalizationReportSummary;
  items: AdminImageLocalizationReportItem[];
}

export interface AdminGeminiAuthBranch {
  ready: boolean;
  cookie_configured?: boolean;
  cookie_count?: number;
  cookies_all_expired?: boolean;
  cookie_expiry_known_for_all?: boolean;
  cookie_deploy_block_reason?: string | null;
  requires_cookie_or_login_marker_for_headless?: boolean;
  profile_marker?: boolean;
  profile_logged_in_marker?: boolean;
  profile_path?: string;
  key_configured?: boolean;
  model?: string;
  inference_tier?: string;
  openai_flex_is_economy_preset?: boolean;
  /** Backend đã bỏ preset Flex/OpenAI tiết kiệm */
  openai_flex_removed?: boolean;
}

export interface AdminDeepseekPricingStatus {
  peak_now: boolean;
  off_peak_only_enabled: boolean;
  off_peak_only_env_default?: boolean;
  off_peak_only_runtime_overridden?: boolean;
  seconds_until_off_peak: number;
  minutes_until_off_peak: number;
  resume_at_vn?: string | null;
  schedule_summary_vn: string;
  banner_message_vi?: string | null;
  banner_variant?: 'wait' | 'cost' | null;
}

export interface AdminImageLocalizationAutoRunStatus {
  enabled: boolean;
  env_default?: boolean;
  runtime_overridden?: boolean;
  scan_interval_seconds: number;
  smtp_configured: boolean;
  alert_recipients: string[];
  alert_recipients_count: number;
  pause_reason_vi?: string | null;
}

export interface AdminGeminiAuthStatus {
  /** false = admin chỉ được pipeline OCR + DeepSeek + vẽ local (Gemini/GPT ảnh tắt trên server). */
  ai_image_jobs_allowed?: boolean;
  default_gemini_mode: 'api' | 'openai';
  image_model: string;
  openai_image_model: string;
  gemini_api_image_sizes?: string[];
  openai_image_qualities?: string[];
  openai_image_sizes?: string[];
  inference_tier_options?: string[];
  inference_tier_notes?: Record<string, string>;
  api: AdminGeminiAuthBranch;
  openai: AdminGeminiAuthBranch;
  deepseek_pricing?: AdminDeepseekPricingStatus;
  auto_run?: AdminImageLocalizationAutoRunStatus;
}

/** Trạng thái import Excel async (GET .../import/excel/job/{id}) */
export interface AdminImportExcelJob {
  job_id: string;
  status: 'queued' | 'running' | 'done' | 'error' | 'cancelled';
  phase: string;
  current: number;
  total: number | null;
  percent: number | null;
  message: string;
  cancel_requested?: boolean;
  created_at?: string;
  finished_at?: string | null;
  result?: {
    success?: boolean;
    message?: string;
    data?: {
      created: number;
      updated: number;
      /** Import Excel: số dòng có listed=0 và đã xóa khỏi DB */
      deleted?: number;
      skipped_count?: number;
      total_processed: number;
      success_rate?: string;
      file_name?: string;
      import_time?: string;
    };
    warnings?: string[];
    errors?: string[];
    /** Dòng bỏ qua (trùng id nguồn / SKU kiểu «…a188…») */
    skipped?: string[] | null;
  } | null;
  detail?: string | null;
  /** Có file Excel báo cáo (lý do bỏ qua / lỗi / cảnh báo) để tải. */
  report_ready?: boolean;
  /** Kèm detail khi lỗi (dòng trong file / traceback rút gọn) */
  errors?: string[] | null;
  warnings?: string[] | null;
  total_rows?: number | null;
}

export interface AdminImport1688Draft {
  id: number;
  job_id: string;
  source: string;
  source_url: string;
  source_offer_id?: string | null;
  status: string;
  phase?: string | null;
  message?: string | null;
  percent?: number | null;
  raw_payload?: Record<string, unknown> | null;
  product_data?: Partial<AdminProduct> & Record<string, unknown>;
  errors?: string[];
  warnings?: string[];
  published_product_id?: string | null;
  created_at?: string;
  updated_at?: string | null;
  finished_at?: string | null;
}

export interface AdminImport1688Job {
  job_id: string;
  status: 'queued' | 'running' | 'done' | 'error' | 'published' | string;
  phase?: string | null;
  message?: string | null;
  percent?: number | null;
  draft_id?: number | null;
  product_data?: Partial<AdminProduct> & Record<string, unknown>;
  errors?: string[];
  warnings?: string[];
  published_product_id?: string | null;
  created_at?: string;
  finished_at?: string | null;
}

export interface AdminImport1688ExcelBatchStart {
  batch_token: string;
  total: number;
  draft_ids: number[];
  job_ids: string[];
  skipped: string[];
}

export interface AdminImport1688BatchStatusItem {
  draft_id: number;
  job_id: string;
  excel_row?: number | null;
  status: string;
  phase?: string | null;
  message?: string | null;
}

export interface AdminImport1688BatchStatus {
  batch_token: string;
  total: number;
  completed: number;
  failed: number;
  pending: number;
  items: AdminImport1688BatchStatusItem[];
}

/** Một đợt Excel (aggregate), không chứa từng dòng chi tiết. */
export interface AdminImport1688ExcelBatchSummary {
  batch_token: string;
  created_at?: string | null;
  total_links: number;
  completed: number;
  failed: number;
  pending: number;
  skipped_lines: number;
}

export interface AdminImport1688ExcelBatchListResponse {
  items: AdminImport1688ExcelBatchSummary[];
  limit: number;
}

export interface AdminImport1688ExcelBatchDeleteResponse {
  success: boolean;
  batch_token: string;
  draft_ids_deleted: number[];
  meta_removed: boolean;
}

export interface AdminImport1688BatchResumeResponse {
  success: boolean;
  message: string;
  pending: number;
}

export interface AdminListingImportQueueCounts {
  total: number;
  done: number;
  error: number;
  pending: number;
  running: number;
}

export interface AdminListingImportQueueItem {
  id: string;
  url: string;
  source: string;
  label?: string | null;
  chinese_name?: string | null;
  shop_name_chinese?: string | null;
  state: string;
  job_id?: string | null;
  draft_id?: number | null;
  message?: string | null;
  finished_at?: string | null;
}

export interface AdminListingImportQueueStatus {
  queue_token: string;
  created_at?: string | null;
  updated_at?: string | null;
  run_status: string;
  pause_requested: boolean;
  stop_requested: boolean;
  worker_alive: boolean;
  worker_error?: string | null;
  current_item_id?: string | null;
  counts: AdminListingImportQueueCounts;
  items: AdminListingImportQueueItem[];
  can_resume: boolean;
  can_pause: boolean;
  can_stop: boolean;
}

export interface AdminListingImportQueueEnqueueResponse {
  queue_token: string;
  added: number;
  message: string;
}

export interface AdminListingImportQueueRunCounts {
  total: number;
  done: number;
  error: number;
  pending: number;
  running: number;
}

export interface AdminListingImportQueueRunSummary {
  queue_token: string;
  created_at?: string | null;
  updated_at?: string | null;
  run_status?: string;
  pause_requested?: boolean;
  stop_requested?: boolean;
  worker_alive?: boolean;
  counts: AdminListingImportQueueRunCounts;
}

export interface AdminListingImportQueueRunsResponse {
  items: AdminListingImportQueueRunSummary[];
  total: number;
  limit: number;
  offset: number;
}

export interface AdminImport1688DraftListResponse {
  items: AdminImport1688Draft[];
  total: number;
  limit: number;
  offset: number;
}

export interface AdminImport1688CookieSettings {
  enabled: boolean;
  cookie_file?: string | null;
  has_cookie: boolean;
  cookie_count: number;
  cookie_names: string[];
  cookie_domains?: string[];
  cookie_saved_at?: string | null;
  cookie_status?: 'missing' | 'configured' | 'expired' | 'warning' | string;
  cookie_warnings?: string[];
  cookie_expiry_known_for_all?: boolean;
  cookies_all_expired?: boolean;
  cookies_expired_count?: number;
  usage_note?: string | null;
  message?: string | null;
}

export interface AdminSearchMapping {
  id: number;
  keyword_input: string;
  keyword_target: string;
  type: 'product_search' | 'category_redirect';
  hit_count: number;
  created_at?: string;
  updated_at?: string;
}

export interface AdminSearchMappingsResponse {
  items: AdminSearchMapping[];
  total: number;
  page: number;
  size: number;
  total_pages: number;
}

export interface AdminSearchMappingCreateRequest {
  keyword_input: string;
  keyword_target: string;
  type: 'product_search' | 'category_redirect';
}

/** Upload multipart, chờ 202 + JSON — có xhr.upload progress (fetch không báo %). */
function postImportExcelAsyncMultipart(
  url: string,
  token: string,
  file: File,
  onUploadProgress?: (loaded: number, total: number) => void,
): Promise<{ job_id: string; message?: string; poll_url?: string }> {
  const form = new FormData();
  form.append('file', file);
  const ng = ngrokFetchHeaders();

  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open('POST', url);
    xhr.timeout = 35 * 60 * 1000;
    xhr.setRequestHeader('Authorization', `Bearer ${token}`);
    Object.entries(adminStepUpHeaders()).forEach(([k, v]) => {
      if (v) xhr.setRequestHeader(k, v);
    });
    Object.entries(ng).forEach(([k, v]) => {
      if (v) xhr.setRequestHeader(k, v);
    });

    let lastLoaded = 0;
    let lastActivity = Date.now();
    /** Nếu không còn byte nào được gửi trong ~90s nhưng chưa xong → rất hay do nginx client_body_timeout (~60s). */
    const stallIv = window.setInterval(() => {
      if (xhr.readyState === XMLHttpRequest.DONE) {
        clearInterval(stallIv);
        return;
      }
      const idle = Date.now() - lastActivity;
      if (idle >= 90000 && lastLoaded > 0 && lastLoaded < file.size) {
        console.warn(
          IMPORT_EXCEL_CLIENT_TAG,
          'upload_idle — không có byte mới',
          Math.round(idle / 1000),
          's @',
          Math.round((lastLoaded / file.size) * 100),
          '% — kiểm tra nginx client_body_timeout / mạng',
        );
        lastActivity = Date.now();
      }
    }, 15000);

    const cleanup = () => clearInterval(stallIv);

    xhr.upload.onprogress = (ev) => {
      lastLoaded = ev.loaded;
      lastActivity = Date.now();
      if (ev.lengthComputable && onUploadProgress && ev.total > 0) {
        onUploadProgress(ev.loaded, ev.total);
      }
    };

    xhr.onload = () => {
      cleanup();
      const text = xhr.responseText || '';
      try {
        const data = text ? (JSON.parse(text) as { detail?: unknown; job_id?: string }) : {};
        if (xhr.status === 428 && isAdminStepUpRequiredDetail(data?.detail)) {
          void promptAdminStepUpAndRetry(() =>
            postImportExcelAsyncMultipart(url, token, file, onUploadProgress),
          )
            .then(resolve)
            .catch(reject);
          return;
        }
        if (xhr.status === 202 && data.job_id) {
          resolve(data as { job_id: string; message?: string; poll_url?: string });
          return;
        }
        const detail = formatFastApiDetail(data?.detail ?? data);
        reject(new Error(detail || `Import lỗi ${xhr.status}`));
      } catch {
        const snippet = text.replace(/\s+/g, ' ').trim().slice(0, 280);
        reject(
          new Error(
            snippet
              ? `Phản hồi không phải JSON (${xhr.status}): ${snippet}`
              : `Phản hồi không hợp lệ (${xhr.status})`,
          ),
        );
      }
    };

    xhr.onerror = () => {
      cleanup();
      logImportExcelClient('post_async', url, new Error('xhr network error'));
      reject(new Error(formatImportFetchFailureMessage('post_async', url, new Error('Failed to fetch'))));
    };

    xhr.ontimeout = () => {
      cleanup();
      reject(
        new Error(
          'Hết thời gian chờ upload (35 phút). Kiểm tra mạng và nginx (proxy_read_timeout, client_max_body_size, client_body_timeout).',
        ),
      );
    };

    xhr.send(form);
  });
}

/** Timeout danh sách SP admin — tránh treo "Đang tải..." khi API/pool DB chờ quá lâu */
const ADMIN_PRODUCTS_LIST_TIMEOUT_MS = 120_000;

/** Admin /admin/products — kiểu sắp xếp danh sách. */
export type AdminProductListSort =
  | 'id_desc'
  | 'newest'
  | 'oldest'
  | 'views_desc'
  | 'available_desc'
  | 'available_asc';

/** Kết quả POST /import-export/sync/google-sheet-product-catalog */
export type AdminGoogleSheetProductCatalogSyncResult = {
  ok: boolean;
  skipped?: boolean;
  reason?: string;
  error?: string;
  spreadsheet_id?: string;
  sheet_gid?: number;
  sheet_title?: string;
  column_count?: number;
  product_rows?: number;
  cleared_trailing_rows?: number;
  synced_at?: string;
};

/** Chỉ cho phép một vòng xóa source-stock chạy tại một thời điểm (chặn bấm chồng). */
let sourceStockDeleteByDbIdsInFlight = false;

async function deleteSourceStockBatchProductsByDbIdsImpl(
  dbIds: number[],
  options?: {
    onProgress?: (progress: {
      processed: number;
      total: number;
      deleted: number;
      chunkIndex: number;
      chunkTotal: number;
      chunkSize?: number;
      waitingRetrySec?: number;
      timeoutRetryAttempt?: number;
    }) => void;
    skipStepUp?: boolean;
    timeoutRetryDelayMs?: number;
    maxConsecutiveTimeoutRetries?: number;
  },
): Promise<AdminSourceStockBatchDeleteByDbIdsResult> {
  const unique = [...new Set(dbIds.filter((id) => Number.isFinite(id) && id > 0))];
  if (!unique.length) {
    return { ok: true, deleted_count: 0, deleted_db_ids: [], not_found_db_ids: [], blocked_db_ids: [] };
  }
  /**
   * Mỗi lô là một request ngắn. 502/503/504 (API restart, pool DB, Cloudflare) thì giảm lô
   * và thử lại — không dừng cả danh sách.
   */
  const INITIAL_CHUNK = 25;
  const MIN_CHUNK = 1;
  const MAX_CHUNK = 40;
  /** Chờ API hồi (watchdog ~2 phút) rồi tự xóa tiếp. */
  const TIMEOUT_RETRY_DELAY_MS = options?.timeoutRetryDelayMs ?? 5_000;
  const MAX_CONSECUTIVE_TIMEOUT_RETRIES = options?.maxConsecutiveTimeoutRetries ?? 48;
  let chunkSize = INITIAL_CHUNK;
  const deleted_db_ids: number[] = [];
  const not_found_db_ids: number[] = [];
  const blocked_db_ids: AdminSourceStockBatchDeleteBlockedItem[] = [];
  let cursor = 0;
  let chunkIndex = 0;
  let consecutiveTimeoutRetries = 0;

  const isGatewayOrTimeout = (err: unknown) => {
    const msg = err instanceof Error ? err.message : String(err);
    if (/integrity|notnull|not null|foreign key|violates|duplicate key|unique constraint/i.test(msg)) {
      return false;
    }
    return /\[502\]|\[503\]|\[504\]|\[500\]|Hết giờ chờ proxy|Hết thời gian chờ server|gateway timeout|Service Unavailable|Internal Server Error|Failed to fetch|NetworkError|ECONNREFUSED|ECONNRESET|Cơ sở dữ liệu tạm thời|Load failed|fetch failed/i.test(
      msg,
    );
  };

  const isAuthStop = (err: unknown) => {
    const msg = err instanceof Error ? err.message : String(err);
    return /Phiên đăng nhập|\[401\]|\[403\]|\[428\]/.test(msg);
  };

  const emitProgress = (extra?: {
    waitingRetrySec?: number;
    timeoutRetryAttempt?: number;
    chunkTotalOverride?: number;
  }) => {
    const remaining = unique.length - cursor;
    options?.onProgress?.({
      processed: cursor,
      total: unique.length,
      deleted: deleted_db_ids.length,
      chunkIndex,
      chunkTotal:
        extra?.chunkTotalOverride ??
        chunkIndex + Math.max(0, Math.ceil(remaining / Math.max(1, chunkSize))),
      chunkSize,
      waitingRetrySec: extra?.waitingRetrySec,
      timeoutRetryAttempt: extra?.timeoutRetryAttempt,
    });
  };

  const waitBeforeRetry = async (attempt: number) => {
    const end = Date.now() + TIMEOUT_RETRY_DELAY_MS;
    while (Date.now() < end) {
      const secLeft = Math.max(0, Math.ceil((end - Date.now()) / 1000));
      emitProgress({ waitingRetrySec: secLeft, timeoutRetryAttempt: attempt });
      const slice = Math.min(1000, end - Date.now());
      if (slice <= 0) break;
      await new Promise<void>((resolve) => setTimeout(resolve, slice));
    }
    emitProgress({ waitingRetrySec: 0, timeoutRetryAttempt: attempt });
  };

  while (cursor < unique.length) {
    const chunk = unique.slice(cursor, cursor + chunkSize);
    const remaining = unique.length - cursor;
    const chunkTotal = chunkIndex + Math.max(1, Math.ceil(remaining / chunkSize));
    chunkIndex += 1;
    emitProgress({ chunkTotalOverride: chunkTotal });
    try {
      const res = await fetchAdmin<AdminSourceStockBatchDeleteByDbIdsResult>(
        '/products/admin/source-stock-batch/delete-by-db-ids',
        {
          method: 'POST',
          body: JSON.stringify({ db_ids: chunk, skip_step_up: !!options?.skipStepUp }),
          /** Dưới ngưỡng Cloudflare ~100s để kịp giảm lô thay vì treo đến 502. */
          timeoutMs: 90_000,
        },
      );
      consecutiveTimeoutRetries = 0;
      deleted_db_ids.push(...(res.deleted_db_ids ?? []));
      not_found_db_ids.push(...(res.not_found_db_ids ?? []));
      blocked_db_ids.push(...(res.blocked_db_ids ?? []));
      cursor += chunk.length;
      // Thành công ổn định → từ từ tăng lô lại (tối đa MAX_CHUNK).
      if (chunkSize < MAX_CHUNK && consecutiveTimeoutRetries === 0) {
        chunkSize = Math.min(MAX_CHUNK, chunkSize + 5);
      }
      emitProgress();
    } catch (err) {
      const base = err instanceof Error ? err.message : String(err);
      if (isAuthStop(err)) {
        const done = deleted_db_ids.length;
        const left = unique.length - cursor;
        throw new Error(
          done > 0 ? `Đã xóa ${done}/${unique.length} sản rồi dừng (còn ${left}). ${base}` : base,
        );
      }
      if (chunkSize > MIN_CHUNK) {
        chunkSize = Math.max(MIN_CHUNK, Math.floor(chunkSize / 2));
        chunkIndex -= 1;
        if (isGatewayOrTimeout(err)) {
          consecutiveTimeoutRetries += 1;
          if (consecutiveTimeoutRetries <= MAX_CONSECUTIVE_TIMEOUT_RETRIES) {
            await waitBeforeRetry(consecutiveTimeoutRetries);
          }
        }
        continue;
      }
      if (isGatewayOrTimeout(err) && consecutiveTimeoutRetries < MAX_CONSECUTIVE_TIMEOUT_RETRIES) {
        consecutiveTimeoutRetries += 1;
        chunkIndex -= 1;
        await waitBeforeRetry(consecutiveTimeoutRetries);
        continue;
      }
      if (!isGatewayOrTimeout(err)) {
        blocked_db_ids.push({ db_id: chunk[0], reason: base.slice(0, 300) });
        cursor += chunk.length;
        consecutiveTimeoutRetries = 0;
        emitProgress();
        continue;
      }
      const done = deleted_db_ids.length;
      const left = unique.length - cursor;
      throw new Error(
        done > 0
          ? `Đã xóa ${done}/${unique.length} sản rồi dừng (còn ${left}). Đã tự thử lại ${consecutiveTimeoutRetries} lần sau mỗi ${Math.round(TIMEOUT_RETRY_DELAY_MS / 1000)}s vẫn lỗi. ${base}`
          : base,
      );
    }
  }
  return {
    ok: true,
    deleted_count: deleted_db_ids.length,
    deleted_db_ids,
    not_found_db_ids,
    blocked_db_ids,
  };
}

export const adminProductAPI = {
  getPandamallAccount: async (): Promise<{ username?: string; password?: string }> => {
    return fetchAdmin<{ username?: string; password?: string }>('/admin/pandamall-account');
  },

  savePandamallAccount: async (username: string, password?: string): Promise<{ message: string }> => {
    return fetchAdmin<{ message: string }>('/admin/pandamall-account', {
      method: 'PUT',
      body: JSON.stringify({ username, password }),
    });
  },

  getProducts: (
    params?: {
      skip?: number;
      limit?: number;
      q?: string;
      product_id?: string;
      /** Shop Trung Quốc — admin khớp chứa chuỗi (`shop_name_chinese`). */
      shop_name_chinese?: string;
      sort?: AdminProductListSort;
      /** Bỏ COUNT(*) — lưới admin mặc định bật khi không lọc. */
      skipTotal?: boolean;
    },
    fetchOpts?: RequestInit & { timeoutMs?: number },
  ) => {
    const sp = new URLSearchParams();
    sp.set('skip', String(params?.skip ?? 0));
    sp.set('limit', String(params?.limit ?? 100));
    if (params?.q) sp.set('q', params.q);
    if (params?.product_id) sp.set('product_id', params.product_id);
    if (params?.shop_name_chinese) sp.set('shop_name_chinese', params.shop_name_chinese);
    if (params?.sort) sp.set('sort', params.sort);
    if (params?.skipTotal) sp.set('skip_total', 'true');
    sp.set('admin_list', 'true');
    sp.set('include_warehouse_clearance', 'false');
    return fetchAdmin<AdminProductsResponse>(`/products/?${sp.toString()}`, {
      timeoutMs: ADMIN_PRODUCTS_LIST_TIMEOUT_MS,
      cache: 'no-store',
      ...fetchOpts,
    });
  },

  /**
   * Đối chiếu ID parse HTML listing với DB.
   * - Mặc định (như trước): ``products`` + nháp import ``done`` có ``product_data`` — dùng cho lưới «chưa có trên shop».
   * - Modal đăng sau crawl: ``{ includeDoneDrafts: false, productsActiveOnly: true }`` — chỉ SP đang ``is_active`` trên shop.
   */
  listingParserDbPresence: (
    ids: string[],
    opts?: { includeDoneDrafts?: boolean; productsActiveOnly?: boolean },
  ) =>
    fetchAdmin<{ existing_normalized: string[] }>('/products/listing-parser-db-presence', {
      method: 'POST',
      body: JSON.stringify({
        ids,
        include_done_drafts: opts?.includeDoneDrafts ?? true,
        products_active_only: opts?.productsActiveOnly ?? false,
      }),
    }),

  updateProduct: (productId: string, data: Partial<AdminProduct>) =>
    fetchAdmin<AdminProduct>(
      `/products/by-product-id?product_id=${encodeURIComponent(productId)}`,
      {
        method: 'PUT',
        body: JSON.stringify(data),
      },
    ),

  deleteProduct: (productId: string) =>
    fetchAdmin<AdminProduct>('/products/by-product-id/delete', {
      method: 'POST',
      body: JSON.stringify({ product_id: productId }),
    }),

  bulkDeleteProducts: (productIds: string[]) =>
    fetchAdmin<{
      deleted: string[];
      deleted_count: number;
      errors: { product_id: string; status: number; detail: string }[];
    }>('/products/by-product-id/bulk-delete', {
      method: 'POST',
      body: JSON.stringify({ product_ids: productIds }),
    }),

  /** Xếp hàng kiểm tra tình trạng nguồn qua worker scrape (`SOURCE_STOCK_CHECK_*`). Không chờ worker xong. */
  enqueueSourceStockCheckByDbId: (dbPkId: number) =>
    fetchAdmin<{
      queued: boolean;
      source_stock_status?: string | null;
      source_stock_checked_at?: string | null;
      source_stock_next_check_at?: string | null;
    }>(`/products/by-id/${dbPkId}/source-stock-check/enqueue`, { method: 'POST' }),

  /** Một SP kế trong DB — kiểm tra qua CSSBuy hoặc Vipomall. */
  runSourceStockBatchNextFromDb: (params: {
    domain: 'cssbuy' | 'vipomall';
    activeOnly?: boolean;
    cursorAfterProductId?: number;
    /** products.id — giữ kiểm tra lại đúng SP sau lỗi tạm (captcha/chặn…). */
    stickySeedProductId?: number;
    /** Retry sticky vẫn lỗi thì backend đóng TTL để bỏ qua vòng này. */
    skipStickyAfterFailure?: boolean;
    dualAlternateFallback?: boolean;
    alternateSequenceIndex?: number;
  }) =>
    fetchAdmin<AdminSourceStockBatchDbNextResult>('/products/admin/source-stock-batch/run-next-from-db', {
      method: 'POST',
      body: JSON.stringify({
        domain: params.domain,
        active_only: params.activeOnly ?? true,
        cursor_after_product_id: params.cursorAfterProductId ?? 0,
        sticky_seed_product_id: params.stickySeedProductId ?? 0,
        skip_sticky_after_failure: params.skipStickyAfterFailure ?? false,
        dual_alternate_fallback: params.dualAlternateFallback ?? false,
        alternate_sequence_index: params.alternateSequenceIndex ?? 0,
      }),
      timeoutMs: ADMIN_SOURCE_STOCK_SCAN_TIMEOUT_MS,
    }),

  /** Nạp `link_default` trong DB — lọc theo miền kiểm tra (cssbuy vs vipomall). */
  fetchSourceStockProductUrls: (params: {
    domain: 'cssbuy' | 'vipomall';
    limit?: number;
    activeOnly?: boolean;
  }) =>
    fetchAdmin<AdminSourceStockProductUrlsResponse>(
      `/products/admin/source-stock-batch/product-urls?domain=${encodeURIComponent(params.domain)}&limit=${params.limit ?? 8000}&active_only=${params.activeOnly ?? true}`,
      { timeoutMs: 120_000 },
    ),

  fetchSourceStockQueueStats: (params: { domain: 'cssbuy' | 'vipomall'; activeOnly?: boolean }) =>
    fetchAdmin<AdminSourceStockQueueStats>(
      `/products/admin/source-stock-batch/queue-stats?domain=${encodeURIComponent(params.domain)}&active_only=${params.activeOnly ?? true}`,
      { timeoutMs: 60_000 },
    ),

  fetchSourceStockWorkerState: () =>
    fetchAdmin<AdminSourceStockWorkerState>('/products/admin/source-stock-batch/worker-state', {
      timeoutMs: 45_000,
    }),

  setSourceStockWorkerPaused: (paused: boolean) =>
    fetchAdmin<AdminSourceStockWorkerState>('/products/admin/source-stock-batch/worker-pause', {
      method: 'POST',
      body: JSON.stringify({ paused }),
      timeoutMs: 45_000,
    }),

  /** Đếm đã kiểm tra / OOS / còn hàng trong cửa sổ + mẫu chi tiết (phân trang, mới nhất trước). */
  fetchSourceStockActivityReport: (params: {
    domain: 'cssbuy' | 'vipomall';
    activeOnly?: boolean;
    windowDays?: number;
    samplesOosPage?: number;
    samplesInStockPage?: number;
    samplesBatchTtlPage?: number;
    samplePageSize?: number;
  }) => {
    const sp = new URLSearchParams();
    sp.set('domain', params.domain);
    sp.set('active_only', String(params.activeOnly ?? true));
    sp.set('window_days', String(params.windowDays ?? 30));
    sp.set('samples_oos_page', String(params.samplesOosPage ?? 1));
    sp.set('samples_in_stock_page', String(params.samplesInStockPage ?? 1));
    sp.set('samples_batch_ttl_page', String(params.samplesBatchTtlPage ?? 1));
    sp.set('sample_page_size', String(params.samplePageSize ?? 200));
    return fetchAdmin<AdminSourceStockActivityReport>(
      `/products/admin/source-stock-batch/report?${sp.toString()}`,
      { timeoutMs: 120_000 },
    );
  },

  /** Toàn bộ id DB gắn cờ hết hàng trong cửa sổ báo cáo (không chỉ 200 dòng trang mẫu). */
  fetchSourceStockWindowOosDbIds: (params: {
    domain: 'cssbuy' | 'vipomall';
    activeOnly?: boolean;
    windowDays?: number;
    limit?: number;
  }) => {
    const sp = new URLSearchParams();
    sp.set('domain', params.domain);
    sp.set('active_only', String(params.activeOnly ?? true));
    sp.set('window_days', String(params.windowDays ?? 30));
    if (params.limit != null) sp.set('limit', String(params.limit));
    return fetchAdmin<AdminSourceStockWindowOosDbIdsResult>(
      `/products/admin/source-stock-batch/oos-db-ids?${sp.toString()}`,
      { timeoutMs: 120_000 },
    );
  },

  getProductByDatabaseId: (dbId: number) =>
    fetchAdmin<AdminProduct>(`/products/by-id/${dbId}`, { timeoutMs: 60_000 }),

  clearSourceStockOosFlagByDbId: (dbId: number) =>
    fetchAdmin<AdminSourceStockClearOosFlagResult>('/products/admin/source-stock-batch/clear-oos-flag', {
      method: 'POST',
      body: JSON.stringify({ db_id: dbId }),
      timeoutMs: 60_000,
    }),

  clearSourceStockOosFlagsBulk: (params: {
    dbIds?: number[];
    allInWindow?: boolean;
    domain?: 'cssbuy' | 'vipomall';
    activeOnly?: boolean;
    windowDays?: number;
  }) =>
    fetchAdmin<AdminSourceStockClearOosFlagsBulkResult>('/products/admin/source-stock-batch/clear-oos-flag-bulk', {
      method: 'POST',
      body: JSON.stringify({
        db_ids: params.dbIds ?? [],
        all_in_window: !!params.allInWindow,
        domain: params.domain ?? 'cssbuy',
        active_only: params.activeOnly ?? true,
        window_days: params.windowDays ?? 30,
      }),
      timeoutMs: 120_000,
    }),

  forceWorkerSourceStockRecheckByDbId: (dbId: number) =>
    fetchAdmin<AdminSourceStockForceWorkerRecheckResult>(
      '/products/admin/source-stock-batch/force-worker-recheck',
      {
        method: 'POST',
        body: JSON.stringify({ db_id: dbId }),
        timeoutMs: 60_000,
      },
    ),

  /** Một request thử PDP (CSSBuy→Vipomall) theo URL — không cập nhật products. */
  previewSourceStockByUrl: (url: string) =>
    fetchAdmin<AdminSourceStockPreviewUrlResult>('/products/admin/source-stock-batch/preview-url', {
      method: 'POST',
      body: JSON.stringify({ url }),
      timeoutMs: 240_000,
    }),

  /**
   * Xóa lịch/ghi PDP (source_stock_*) và reset trạng thái kiểm tra trong phạm vi link giống queue-stats.
   * Xóa hàng chờ RAM chỉ trên một process backend.
   */
  resetSourceStockPdpCycle: (params: {
    domain: 'cssbuy' | 'vipomall';
    activeOnly?: boolean;
    confirm: boolean;
  }) =>
    fetchAdmin<AdminSourceStockResetPdpResult>('/products/admin/source-stock-batch/reset-pdp-cycle', {
      method: 'POST',
      body: JSON.stringify({
        domain: params.domain,
        active_only: params.activeOnly ?? true,
        confirm: params.confirm,
      }),
      timeoutMs: 120_000,
    }),

  /** Xóa vĩnh viễn các sản theo khóa chính `products.id` (sau phiên kiểm tra nguồn). */
  deleteSourceStockBatchProductsByDbIds: async (
    dbIds: number[],
    options?: {
      onProgress?: (progress: {
        processed: number;
        total: number;
        deleted: number;
        chunkIndex: number;
        chunkTotal: number;
        chunkSize?: number;
        /** Đang tạm dừng vì 502/503/timeout — giây còn lại trước khi tự xóa tiếp. */
        waitingRetrySec?: number;
        timeoutRetryAttempt?: number;
      }) => void;
      skipStepUp?: boolean;
      /** Chờ giữa các lần retry khi gặp 502/503/timeout (mặc định 5s). */
      timeoutRetryDelayMs?: number;
      /** Số lần retry liên tiếp tối đa khi lô = 1 vẫn lỗi tạm (mặc định 48). */
      maxConsecutiveTimeoutRetries?: number;
    },
  ) => {
    if (sourceStockDeleteByDbIdsInFlight) {
      throw new Error(
        'Đang có một lượt xóa source-stock chạy — đợi xong rồi mới bấm tiếp (tránh chồng request).',
      );
    }
    sourceStockDeleteByDbIdsInFlight = true;
    try {
      return await deleteSourceStockBatchProductsByDbIdsImpl(dbIds, options);
    } finally {
      sourceStockDeleteByDbIdsInFlight = false;
    }
  },

  getGeminiImageLocalizationAuth: (language = 'vi') =>
    fetchAdmin<AdminGeminiAuthStatus>(
      `/image-localization/settings/gemini-auth?language=${encodeURIComponent(language)}`,
      { timeoutMs: 60_000 },
    ),

  setImageLocalizationDeepseekOffPeak: (enabled: boolean) =>
    fetchAdmin<{ deepseek_pricing: AdminDeepseekPricingStatus }>(
      '/image-localization/settings/deepseek-off-peak',
      {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled }),
        timeoutMs: 30_000,
      },
    ),

  setImageLocalizationAutoRun: (enabled: boolean) =>
    fetchAdmin<{
      auto_run: AdminImageLocalizationAutoRunStatus;
      created_job_id?: string | null;
    }>('/image-localization/settings/auto-run', {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled }),
      timeoutMs: 30_000,
    }),

  getImageLocalizationSummary: () =>
    fetchAdmin<AdminImageLocalizationSummary>('/image-localization/summary', { timeoutMs: 60_000 }),

  listImageLocalizationJobs: (params?: { limit?: number; active_only?: boolean }) => {
    const qs = new URLSearchParams();
    if (params?.limit != null) qs.set('limit', String(params.limit));
    if (params?.active_only) qs.set('active_only', 'true');
    const suffix = qs.toString() ? `?${qs.toString()}` : '';
    return fetchAdmin<AdminImageLocalizationJobList>(`/image-localization/jobs${suffix}`, {
      timeoutMs: 60_000,
    });
  },

  getImageLocalizationProductReport: (productId: string) =>
    fetchAdmin<AdminImageLocalizationProductReport>(
      `/image-localization/products/${encodeURIComponent(productId)}/report`,
      { timeoutMs: 60_000 },
    ),

  startImageLocalization: (payload: {
    language: string;
    force?: boolean;
    dry_run?: boolean;
    product_ids?: string[];
    limit?: number;
    gemini_mode?: 'api' | 'openai';
    /** false = chỉ DeepSeek + vẽ, không Gemini/GPT ảnh cho cả batch */
    allow_ai_image_models?: boolean | null;
    gemini_image_model?: string;
    gemini_image_size?: string;
    openai_image_model?: string;
    openai_image_quality?: string;
    openai_image_size?: string;
    inference_tier?: 'standard';
  }) =>
    fetchAdmin<{ job_id: string; status: string }>('/image-localization/jobs', {
      method: 'POST',
      body: JSON.stringify(payload),
      timeoutMs: 60_000,
    }),

  getImageLocalizationJob: (jobId: string) =>
    fetchAdmin<AdminImageLocalizationJob>(`/image-localization/jobs/${encodeURIComponent(jobId)}`, {
      timeoutMs: 60_000,
    }),

  cancelImageLocalizationJob: (jobId: string, mode: 'graceful' | 'force' = 'graceful') =>
    fetchAdmin<AdminImageLocalizationJob>(
      `/image-localization/jobs/${encodeURIComponent(jobId)}/cancel?mode=${encodeURIComponent(mode)}`,
      {
        method: 'POST',
        timeoutMs: 60_000,
      },
    ),

  clearImageLocalizationTerminalJobs: () =>
    fetchAdmin<AdminImageLocalizationClearTerminalJobsResult>('/image-localization/jobs/terminal', {
      method: 'DELETE',
      timeoutMs: 60_000,
    }),

  deleteImageLocalizationJob: (jobId: string) =>
    fetchAdmin<{ deleted: boolean; job_id: string }>(
      `/image-localization/jobs/${encodeURIComponent(jobId)}`,
      {
        method: 'DELETE',
        timeoutMs: 60_000,
      },
    ),

  listImageLocalizationTrials: () =>
    fetchAdmin<{ items: AdminImageLocalizationTrial[]; ttl_days: number }>('/image-localization/trials', {
      timeoutMs: 60_000,
    }),

  fetchImageLocalizationTrialSource: async (url: string) => {
    const token = getAdminToken();
    if (!token) throw new Error('Chưa đăng nhập admin');
    const trimmed = url.trim();
    const res = await fetch(`${getApiBaseUrl()}/image-localization/trials/fetch-url`, {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${token}`,
        'Content-Type': 'application/json',
        ...ngrokFetchHeaders(),
        ...adminStepUpHeaders(),
      },
      body: JSON.stringify({ url: trimmed }),
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(formatFastApiDetail((err as { detail?: unknown }).detail) || `Lỗi ${res.status}`);
    }
    const blob = await res.blob();
    const mime = (blob.type || 'image/jpeg').split(';')[0].trim().toLowerCase();
    if (!mime.startsWith('image/')) throw new Error('Link không trỏ tới file ảnh.');
    return new File([blob], filenameFromImageUrl(trimmed, mime), { type: mime });
  },

  runImageLocalizationTrial: async (file: File, payload: {
    language: string;
    mode: 'local_only' | 'api' | 'openai';
    product_kind: 'apparel' | 'other';
    openai_image_model?: string;
    openai_image_quality?: string;
    openai_image_size?: string;
  }) => {
    const token = getAdminToken();
    if (!token) throw new Error('Chưa đăng nhập admin');
    const form = new FormData();
    form.append('file', file);
    form.append('language', payload.language);
    form.append('mode', payload.mode);
    form.append('product_kind', payload.product_kind);
    if (payload.openai_image_model) form.append('openai_image_model', payload.openai_image_model);
    if (payload.openai_image_quality) form.append('openai_image_quality', payload.openai_image_quality);
    if (payload.openai_image_size) form.append('openai_image_size', payload.openai_image_size);
    const res = await fetch(`${getApiBaseUrl()}/image-localization/trials`, {
      method: 'POST',
      headers: { Authorization: `Bearer ${token}`, ...ngrokFetchHeaders(), ...adminStepUpHeaders() },
      body: form,
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(formatFastApiDetail((err as { detail?: unknown }).detail) || `Lỗi ${res.status}`);
    }
    return res.json() as Promise<AdminImageLocalizationTrial>;
  },

  fetchImageLocalizationTrialFile: async (trialId: string, kind: 'source' | 'result') => {
    const token = getAdminToken();
    if (!token) throw new Error('Chưa đăng nhập admin');
    const res = await fetch(
      `${getApiBaseUrl()}/image-localization/trials/${encodeURIComponent(trialId)}/file/${kind}`,
      { headers: { Authorization: `Bearer ${token}`, ...ngrokFetchHeaders() } },
    );
    if (!res.ok) throw new Error('Không tải được ảnh thử');
    return res.blob();
  },

  deleteImageLocalizationTrial: (trialId: string) =>
    fetchAdmin<{ deleted: boolean; id: string }>(
      `/image-localization/trials/${encodeURIComponent(trialId)}`,
      { method: 'DELETE', timeoutMs: 60_000 },
    ),

  importExcel: async (file: File, overwrite = false) => {
    const form = new FormData();
    form.append('file', file);
    const url = `${getApiBaseUrl()}/import-export/import/excel?overwrite=${overwrite}`;
    let res: Response;
    try {
      res = await adminRawFetch(url, {
        method: 'POST',
        body: form,
      });
    } catch (err) {
      logImportExcelClient('post_sync', url, err);
      throw new Error(formatImportFetchFailureMessage('post_sync', url, err));
    }
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(formatFastApiDetail(err?.detail ?? err) || `Import lỗi ${res.status}`);
    }
    return res.json();
  },

  /**
   * Import lớn: server trả 202 + job_id; dùng getImportExcelJob để poll tiến trình.
   * Dùng XMLHttpRequest để có tiến trình upload (loaded/total); fetch không có %.
   */
  startImportExcelAsync: async (
    file: File,
    overwrite = false,
    onUploadProgress?: (loaded: number, total: number) => void,
  ) => {
    const token = getAdminToken();
    if (!token) throw new Error('Chưa đăng nhập admin');
    const url = `${getImportExcelUploadApiBaseUrl()}/import-export/import/excel/async?overwrite=${overwrite}`;
    console.info('[IMPORT_EXCEL_CLIENT]', 'post_async_start', {
      url,
      file: file.name,
      bytes: file.size,
    });
    return postImportExcelAsyncMultipart(url, token, file, onUploadProgress);
  },

  getImportExcelJob: async (jobId: string) => {
    const ep = `/import-export/import/excel/job/${encodeURIComponent(jobId)}`;
    const url = `${getApiBaseUrl()}${ep}`;
    try {
      return await fetchAdmin<AdminImportExcelJob>(ep);
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      if (/failed to fetch|networkerror|load failed/i.test(msg)) {
        logImportExcelClient('poll_job', url, err);
        throw new Error(formatImportFetchFailureMessage('poll_job', url, err));
      }
      throw err;
    }
  },

  cancelImportExcelJob: (jobId: string) =>
    fetchAdmin<AdminImportExcelJob>(
      `/import-export/import/excel/job/${encodeURIComponent(jobId)}/cancel`,
      { method: 'POST', timeoutMs: 30_000 },
    ),

  downloadImportExcelJobReport: (jobId: string) =>
    downloadAdminGetXlsx(
      `/import-export/import/excel/job/${encodeURIComponent(jobId)}/report`,
      `bao-cao-import-${jobId.slice(0, 8)}.xlsx`,
    ),

  startImport1688: (url: string, downloadImages = true, source?: '1688' | 'vipomall' | 'pandamall') =>
    fetchAdmin<{ job_id: string; draft_id: number; message?: string; poll_url?: string }>(
      '/import-1688/jobs',
      {
        method: 'POST',
        body: JSON.stringify({ url, download_images: downloadImages, source }),
        timeoutMs: 60_000,
      },
    ),

  enqueueListingImportQueue: (params: {
    queue_token?: string | null;
    items: {
      url: string;
      source?: string;
      label?: string | null;
      chinese_name?: string | null;
      shop_name_chinese?: string | null;
      price?: number | null;
      pro_lower_price?: string | null;
      pro_high_price?: string | null;
    }[];
  }) =>
    fetchAdmin<AdminListingImportQueueEnqueueResponse>('/import-1688/listing-queue/enqueue', {
      method: 'POST',
      body: JSON.stringify({
        queue_token: params.queue_token ?? undefined,
        items: params.items,
      }),
      timeoutMs: 120_000,
    }),

  getListingImportQueueStatus: (queueToken: string) =>
    fetchAdmin<AdminListingImportQueueStatus>(
      `/import-1688/listing-queue/${encodeURIComponent(queueToken)}`,
      { timeoutMs: 120_000 },
    ),

  pauseListingImportQueue: (queueToken: string) =>
    fetchAdmin<{ queue_token: string; message: string }>(
      `/import-1688/listing-queue/${encodeURIComponent(queueToken)}/pause`,
      { method: 'POST', timeoutMs: 30_000 },
    ),

  resumeListingImportQueue: (queueToken: string) =>
    fetchAdmin<{ queue_token: string; message: string }>(
      `/import-1688/listing-queue/${encodeURIComponent(queueToken)}/resume`,
      { method: 'POST', timeoutMs: 60_000 },
    ),

  stopListingImportQueue: (queueToken: string) =>
    fetchAdmin<{ queue_token: string; message: string }>(
      `/import-1688/listing-queue/${encodeURIComponent(queueToken)}/stop`,
      { method: 'POST', timeoutMs: 60_000 },
    ),

  listListingImportQueueRuns: (params?: { limit?: number; offset?: number }) => {
    const limit = params?.limit ?? 50;
    const offset = params?.offset ?? 0;
    const qs = `?limit=${encodeURIComponent(String(limit))}&offset=${encodeURIComponent(String(offset))}`;
    return fetchAdmin<AdminListingImportQueueRunsResponse>(`/import-1688/listing-queue/runs${qs}`, {
      timeoutMs: 60_000,
    });
  },

  deleteListingImportQueueSaved: (queueToken: string) =>
    fetchAdmin<{ queue_token: string; deleted: boolean }>(
      `/import-1688/listing-queue/${encodeURIComponent(queueToken)}`,
      { method: 'DELETE', timeoutMs: 30_000 },
    ),

  downloadListingImportQueueCsv: async (
    queueToken: string,
    options?: { finishedOnly?: boolean },
  ) => {
    const token = getAdminToken();
    if (!token) throw new Error('Chưa đăng nhập admin');
    const finishedOnly = options?.finishedOnly === true;
    const qs = finishedOnly ? '?finished_only=true' : '';
    const url = `${getApiBaseUrl()}/import-1688/listing-queue/${encodeURIComponent(queueToken)}/export.csv${qs}`;
    const res = await fetch(url, {
      headers: { Authorization: `Bearer ${token}`, ...ngrokFetchHeaders() },
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(formatFastApiDetail(err?.detail ?? err) || 'Tải CSV hàng đợi thất bại');
    }
    const blob = await res.blob();
    const suffix = finishedOnly ? '_ket_qua' : '_snapshot';
    await triggerBlobDownloadPreferred(blob, `listing_import_queue_${queueToken.slice(0, 12)}${suffix}.csv`);
  },

  /** Excel mẫu nhập web — dữ liệu sản phẩm từ draft các dòng đã xong trong đợt (giống export bulk draft). */
  downloadListingImportQueueProductsExcel: async (queueToken: string) => {
    const token = getAdminToken();
    if (!token) throw new Error('Chưa đăng nhập admin');
    const url = `${getApiBaseUrl()}/import-1688/listing-queue/${encodeURIComponent(queueToken)}/export-products.xlsx`;
    const ctrl = new AbortController();
    const tid =
      typeof window !== 'undefined'
        ? window.setTimeout(() => ctrl.abort(), 600_000)
        : undefined;
    const backoffMs = [2_000, 5_000];
    try {
      let res: Response | null = null;
      for (let attempt = 0; attempt < 3; attempt += 1) {
        if (ctrl.signal.aborted) break;
        try {
          res = await fetch(url, {
            headers: { Authorization: `Bearer ${token}`, ...ngrokFetchHeaders() },
            signal: ctrl.signal,
          });
        } catch (err) {
          if (attempt === 2 || ctrl.signal.aborted) throw err;
          await sleepMs(backoffMs[attempt] ?? 5_000);
          continue;
        }
        if (res.ok || !TRANSIENT_DOWNLOAD_HTTP.has(res.status) || attempt === 2) break;
        await res.arrayBuffer().catch(() => undefined);
        await sleepMs(backoffMs[attempt] ?? 5_000);
      }
      if (!res) throw new Error('Tải Excel thất bại');
      if (!res.ok) {
        const text = await res.text().catch(() => '');
        throw new Error(messageForAdminFileDownloadFailure(res.status, res.statusText, text));
      }
      const blob = await res.blob();
      await assertBlobLooksLikeXlsx(blob);
      const cd = res.headers.get('Content-Disposition');
      let filename = `listing_queue_products_${queueToken.slice(0, 12)}.xlsx`;
      const m = cd && /filename="?([^";]+)"?/i.exec(cd);
      if (m?.[1]) filename = m[1].trim();
      await triggerBlobDownloadPreferred(blob, filename);
    } finally {
      if (tid != null) window.clearTimeout(tid);
    }
  },

  /** Excel mẫu tái nhập listing (2 hàng nhãn, cột Sku trống) — chỉ tiêu đề, không dòng dữ liệu. */
  downloadListingLinkSampleExcel: async () => {
    const staticUrl = `${getBackendOriginUrl().replace(/\/$/, '')}/static/templates/listing_link_import_mau.xlsx`;
    const res = await fetch(staticUrl, { headers: ngrokFetchHeaders() });
    if (!res.ok) {
      const token = getAdminToken();
      if (!token) throw new Error('Chưa đăng nhập admin');
      const apiUrl = `${getApiBaseUrl()}/import-1688/listing-link-template-sample.xlsx`;
      const apiRes = await fetch(apiUrl, {
        headers: { Authorization: `Bearer ${token}`, ...ngrokFetchHeaders() },
      });
      if (!apiRes.ok) {
        const err = await apiRes.json().catch(() => ({ detail: apiRes.statusText }));
        throw new Error(formatFastApiDetail(err?.detail ?? err) || 'Tải file mẫu thất bại');
      }
      const blob = await apiRes.blob();
      await assertBlobLooksLikeXlsx(blob);
      const cd = apiRes.headers.get('Content-Disposition');
      let filename = 'listing_link_import_mau.xlsx';
      const m = cd && /filename="?([^";]+)"?/i.exec(cd);
      if (m?.[1]) filename = m[1].trim();
      await triggerBlobDownloadPreferred(blob, filename);
      return;
    }
    const blob = await res.blob();
    await assertBlobLooksLikeXlsx(blob);
    await triggerBlobDownloadPreferred(blob, 'listing_link_import_mau.xlsx');
  },

  /** Excel mẫu tái nhập listing (2 hàng nhãn, cột Sku trống) — từ các dòng đã chọn trên trang parse. */
  downloadListingLinkTemplateExcel: async (
    rows: Array<{
      product_id: string;
      url: string;
      shop_name_chinese: string;
      china_price: number | null;
      chinese_name: string;
    }>,
  ) => {
    const token = getAdminToken();
    if (!token) throw new Error('Chưa đăng nhập admin');
    if (!rows.length) throw new Error('Chưa chọn dòng nào để xuất.');
    const url = `${getApiBaseUrl()}/import-1688/export-listing-link-template.xlsx`;
    const res = await fetch(url, {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${token}`,
        'Content-Type': 'application/json',
        ...ngrokFetchHeaders(),
      },
      body: JSON.stringify({ rows }),
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(formatFastApiDetail(err?.detail ?? err) || 'Xuất Excel listing thất bại');
    }
    const blob = await res.blob();
    await assertBlobLooksLikeXlsx(blob);
    const cd = res.headers.get('Content-Disposition');
    let filename = `listing_link_selected_${rows.length}_${new Date().toISOString().slice(0, 10)}.xlsx`;
    const m = cd && /filename="?([^";]+)"?/i.exec(cd);
    if (m?.[1]) filename = m[1].trim();
    await triggerBlobDownloadPreferred(blob, filename);
  },

  getImport1688Job: (jobId: string) =>
    fetchAdmin<AdminImport1688Job>(`/import-1688/jobs/${encodeURIComponent(jobId)}`, {
      timeoutMs: 60_000,
    }),

  getImport1688Draft: (draftId: number) =>
    fetchAdmin<AdminImport1688Draft>(`/import-1688/drafts/${draftId}`, {
      timeoutMs: 60_000,
    }),

  deleteImport1688Draft: (draftId: number) =>
    fetchAdmin<{ success: boolean; draft_id: number }>(`/import-1688/drafts/${draftId}`, {
      method: 'DELETE',
      timeoutMs: 60_000,
    }),

  updateImport1688Draft: (draftId: number, productData: Partial<AdminProduct> & Record<string, unknown>) =>
    fetchAdmin<AdminImport1688Draft>(`/import-1688/drafts/${draftId}`, {
      method: 'PUT',
      body: JSON.stringify({ product_data: productData }),
      timeoutMs: 60_000,
    }),

  publishImport1688Draft: (draftId: number) =>
    fetchAdmin<{ success: boolean; action: 'created' | 'updated'; product_id: string; slug?: string }>(
      `/import-1688/drafts/${draftId}/publish`,
      { method: 'POST', timeoutMs: 120_000 },
    ),

  exportImport1688DraftExcel: async (draftId: number) => {
    const token = getAdminToken();
    if (!token) throw new Error('Chưa đăng nhập admin');
    const url = `${getApiBaseUrl()}/import-1688/drafts/${draftId}/export-excel`;
    const res = await fetch(url, {
      headers: { Authorization: `Bearer ${token}`, ...ngrokFetchHeaders() },
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(formatFastApiDetail(err?.detail ?? err) || 'Export draft 1688 thất bại');
    }
    const blob = await res.blob();
    await assertBlobLooksLikeXlsx(blob);
    const disposition = res.headers.get('Content-Disposition');
    const match = disposition?.match(/filename="?([^";]+)"?/);
    const filename = match ? match[1] : `import_1688_draft_${draftId}.xlsx`;
    await triggerBlobDownloadPreferred(blob, filename);
  },

  uploadImport1688ExcelBatch: async (
    file: File,
    fetchTarget: 'auto' | 'vipomall' | 'pandamall' = 'auto',
    appendBatchToken?: string | null,
  ): Promise<AdminImport1688ExcelBatchStart> => {
    const token = getAdminToken();
    if (!token) throw new Error('Chưa đăng nhập admin');
    const form = new FormData();
    form.append('file', file);
    form.append('fetch_target', fetchTarget);
    const appendTok = (appendBatchToken || '').trim();
    if (appendTok) form.append('append_batch_token', appendTok);
    const url = `${getApiBaseUrl()}/import-1688/jobs/batch-from-excel`;
    const res = await fetch(url, {
      method: 'POST',
      headers: { Authorization: `Bearer ${token}`, ...ngrokFetchHeaders() },
      body: form,
    });
    const body = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(formatFastApiDetail(body?.detail ?? body) || 'Upload batch import link thất bại');
    }
    return body as AdminImport1688ExcelBatchStart;
  },

  getImport1688ExcelBatchStatus: (batchToken: string) =>
    fetchAdmin<AdminImport1688BatchStatus>(
      `/import-1688/jobs/batch-excel/${encodeURIComponent(batchToken)}/status`,
      { timeoutMs: 60_000 },
    ),

  listImport1688ExcelBatches: (params?: { limit?: number }) => {
    const tail = typeof params?.limit === 'number' ? `?limit=${params.limit}` : '';
    return fetchAdmin<AdminImport1688ExcelBatchListResponse>(`/import-1688/jobs/excel-batches${tail}`, {
      timeoutMs: 60_000,
    });
  },

  deleteImport1688ExcelBatch: (batchToken: string) =>
    fetchAdmin<AdminImport1688ExcelBatchDeleteResponse>(
      `/import-1688/jobs/excel-batches/${encodeURIComponent(batchToken)}`,
      { method: 'DELETE', timeoutMs: 120_000 },
    ),

  resumeImport1688ExcelBatch: (batchToken: string) =>
    fetchAdmin<AdminImport1688BatchResumeResponse>(
      `/import-1688/jobs/excel-batches/${encodeURIComponent(batchToken)}/resume`,
      { method: 'POST', timeoutMs: 120_000 },
    ),

  listImport1688Drafts: (params?: { status?: string; limit?: number; offset?: number }) => {
    const qs = new URLSearchParams();
    if (params?.status) qs.set('status', params.status);
    if (params?.limit != null) qs.set('limit', String(params.limit));
    if (params?.offset != null) qs.set('offset', String(params.offset));
    const tail = qs.toString() ? `?${qs.toString()}` : '';
    return fetchAdmin<AdminImport1688DraftListResponse>(`/import-1688/drafts${tail}`, { timeoutMs: 60_000 });
  },

  exportImport1688DraftsExcelBulk: async (draftIds: number[]) => {
    const token = getAdminToken();
    if (!token) throw new Error('Chưa đăng nhập admin');
    const url = `${getApiBaseUrl()}/import-1688/drafts/export-excel-bulk`;
    const res = await fetch(url, {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${token}`,
        'Content-Type': 'application/json',
        ...ngrokFetchHeaders(),
      },
      body: JSON.stringify({ draft_ids: draftIds }),
    });
    if (!res.ok) {
      const errBody = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(formatFastApiDetail(errBody?.detail ?? errBody) || 'Export gộp draft thất bại');
    }
    const blob = await res.blob();
    const disposition = res.headers.get('Content-Disposition');
    const match = disposition?.match(/filename="?([^";]+)"?/);
    const filename = match ? match[1] : 'import_1688_drafts_bulk.xlsx';
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = filename;
    a.click();
    URL.revokeObjectURL(a.href);
  },

  exportImport1688ExcelBatch: async (batchToken: string) => {
    const token = getAdminToken();
    if (!token) throw new Error('Chưa đăng nhập admin');
    const url = `${getApiBaseUrl()}/import-1688/jobs/excel-batches/${encodeURIComponent(batchToken)}/export-excel`;
    const res = await fetch(url, {
      method: 'POST',
      headers: { Authorization: `Bearer ${token}`, ...ngrokFetchHeaders() },
    });
    if (!res.ok) {
      const errBody = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(formatFastApiDetail(errBody?.detail ?? errBody) || 'Export Excel đợt thất bại');
    }
    const blob = await res.blob();
    await assertBlobLooksLikeXlsx(blob);
    const disposition = res.headers.get('Content-Disposition');
    const match = disposition?.match(/filename="?([^";]+)"?/);
    const filename = match ? match[1] : `import_1688_batch_${batchToken.slice(0, 12)}.xlsx`;
    await triggerBlobDownloadPreferred(blob, filename);
  },

  getImport1688CookieSettings: () =>
    fetchAdmin<AdminImport1688CookieSettings>('/import-1688/settings/cookie', {
      timeoutMs: 60_000,
    }).catch((err) => {
      const msg = err instanceof Error ? err.message : String(err);
      if (!/\b404\b|not found/i.test(msg)) throw err;
      return fetchAdmin<AdminImport1688CookieSettings>('/admin/import-1688-cookie', {
        timeoutMs: 60_000,
      });
    }),

  saveImport1688CookieSettings: (cookieText: string) =>
    fetchAdmin<AdminImport1688CookieSettings>('/import-1688/settings/cookie', {
      method: 'PUT',
      body: JSON.stringify({ cookie_text: cookieText }),
      timeoutMs: 60_000,
    }).catch((err) => {
      const msg = err instanceof Error ? err.message : String(err);
      if (!/\b404\b|not found/i.test(msg)) throw err;
      return fetchAdmin<AdminImport1688CookieSettings>('/admin/import-1688-cookie', {
        method: 'PUT',
        body: JSON.stringify({ cookie_text: cookieText }),
        timeoutMs: 60_000,
      });
    }),

  deleteImport1688CookieSettings: () =>
    fetchAdmin<AdminImport1688CookieSettings>('/import-1688/settings/cookie', {
      method: 'DELETE',
      timeoutMs: 60_000,
    }).catch((err) => {
      const msg = err instanceof Error ? err.message : String(err);
      if (!/\b404\b|not found/i.test(msg)) throw err;
      return fetchAdmin<AdminImport1688CookieSettings>('/admin/import-1688-cookie', {
        method: 'DELETE',
        timeoutMs: 60_000,
      });
    }),

  restartBackendApi: () =>
    fetchAdmin<{ success: boolean; message: string }>('/import-1688/settings/restart-api', {
      method: 'POST',
      timeoutMs: 30_000,
    }).catch((err) => {
      const msg = err instanceof Error ? err.message : String(err);
      if (!/\b404\b|not found/i.test(msg)) throw err;
      return fetchAdmin<{ success: boolean; message: string }>('/admin/restart-api', {
        method: 'POST',
        timeoutMs: 30_000,
      });
    }),

  /** Đồng bộ toàn bộ catalog (41 cột Excel) lên Google Sheet catalog. */
  syncGoogleSheetProductCatalog: () =>
    fetchAdmin<AdminGoogleSheetProductCatalogSyncResult>(
      '/import-export/sync/google-sheet-product-catalog',
      {
        method: 'POST',
        body: JSON.stringify({}),
        timeoutMs: 600_000,
      },
    ),

  exportExcel: async (productIds?: string[]) => {
    const token = getAdminToken();
    if (!token) throw new Error('Chưa đăng nhập admin');
    const sp = new URLSearchParams();
    sp.set('download', 'true');
    if (productIds && productIds.length > 0) {
      for (const id of productIds) {
        const trimmed = id.trim();
        if (trimmed) sp.append('product_ids', trimmed);
      }
    }
    const url = `${getApiBaseUrl()}/import-export/export/excel?${sp.toString()}`;
    let res: Response;
    try {
      res = await fetch(url, {
        headers: { Authorization: `Bearer ${token}`, ...ngrokFetchHeaders() },
        signal: AbortSignal.timeout(900_000),
      });
    } catch (e) {
      const aborted =
        (typeof DOMException !== 'undefined' && e instanceof DOMException && e.name === 'AbortError') ||
        (e instanceof Error && e.name === 'AbortError');
      if (aborted) {
        throw new Error(
          'Export quá lâu (timeout 15 phút). Catalog lớn có thể cần export theo lô (chọn từng trang) hoặc thử lại khi VPS ít tải — xem pm2 logs 188-api.',
        );
      }
      throw e;
    }
    if (!res.ok) {
      const ct = (res.headers.get('content-type') || '').toLowerCase();
      if (ct.includes('application/json')) {
        const err = await res.json().catch(() => ({}));
        throw new Error(
          formatFastApiDetail((err as { detail?: unknown }).detail ?? err) ||
            `Export thất bại (HTTP ${res.status})`,
        );
      }
      const text = (await res.text().catch(() => '')).trim();
      throw new Error(text.slice(0, 600) || `Export thất bại (HTTP ${res.status})`);
    }
    const blob = await res.blob();
    const disposition = res.headers.get('Content-Disposition');
    const match = disposition?.match(/filename="?([^";]+)"?/);
    const filename = match ? match[1] : `export_products_${Date.now()}.xlsx`;
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = filename;
    a.click();
    URL.revokeObjectURL(a.href);
  },

  /** Excel một cột sku: mã chưa có trên SP và chưa từng export (đã ghi nhận ở server). */
  exportUnusedInternalSkus: async (count: number) => {
    const token = getAdminToken();
    if (!token) throw new Error('Chưa đăng nhập admin');
    const sp = new URLSearchParams();
    sp.set('count', String(Math.max(1, Math.min(10_000, Math.floor(count)))));
    const url = `${getApiBaseUrl()}/products/export-unused-internal-skus?${sp.toString()}`;
    const res = await fetch(url, {
      method: 'POST',
      headers: { Authorization: `Bearer ${token}`, ...ngrokFetchHeaders() },
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(formatFastApiDetail(err?.detail ?? err) || 'Export SKU trống thất bại');
    }
    const blob = await res.blob();
    const disposition = res.headers.get('Content-Disposition');
    const match = disposition?.match(/filename="?([^";]+)"?/);
    const filename = match ? match[1] : `internal_skus_unused_${Date.now()}.xlsx`;
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = filename;
    a.click();
    URL.revokeObjectURL(a.href);
  },

  getUnusedInternalSkuStats: () =>
    fetchAdmin<{
      total_space: number;
      available: number;
      used_on_products: number;
      exported_reserved: number;
      blocked_distinct: number;
    }>('/products/export-unused-internal-skus/available-count'),

  /** Tải file Excel mẫu để import sản phẩm (36 cột) */
  downloadSampleTemplate: async () => {
    const token = getAdminToken();
    if (!token) throw new Error('Chưa đăng nhập admin');
    const url = `${getApiBaseUrl()}/import-export/download/sample`;
    const res = await fetch(url, {
      headers: { Authorization: `Bearer ${token}`, ...ngrokFetchHeaders() },
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(formatFastApiDetail(err?.detail ?? err) || 'Tải file mẫu thất bại');
    }
    const blob = await res.blob();
    const disposition = res.headers.get('Content-Disposition');
    const match = disposition?.match(/filename="?([^";]+)"?/);
    const filename = match ? match[1] : 'sample_import_template.xlsx';
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = filename;
    a.click();
    URL.revokeObjectURL(a.href);
  },
};

export type CounterfeitListStatus = 'unchecked' | 'checked' | 'clean' | 'flagged';

export type AdminCounterfeitReportItem = {
  id: number;
  product_id: string;
  code: string;
  name: string;
  price: number;
  is_active: boolean;
  slug: string;
  main_image: string;
  hits: string[];
  images: { url: string; hits: string[] }[];
  checked?: boolean;
  risk?: boolean;
  in_batch?: boolean;
};

export type AdminCounterfeitReport = {
  total: number;
  page: number;
  page_size: number;
  status?: CounterfeitListStatus;
  items: AdminCounterfeitReportItem[];
};

export type AdminCounterfeitCounts = {
  total: number;
  unchecked: number;
  checked: number;
  clean: number;
  flagged: number;
  batchable: number;
};

export type AdminCounterfeitBatch = {
  queued: number;
  running: boolean;
  paused: boolean;
  retry_at?: string;
  building: { product_count: number; started_at: string } | null;
  inflight: { name: string; product_count: number; submitted_at: string }[];
  accepted?: boolean;
  message?: string;
};

export type AdminCounterfeitOverview = {
  counts: AdminCounterfeitCounts;
  batch: AdminCounterfeitBatch;
};

export const adminCounterfeitReportAPI = {
  list: (params: { page?: number; q?: string; status?: CounterfeitListStatus } = {}) => {
    const sp = new URLSearchParams();
    sp.set('page', String(params.page || 1));
    sp.set('page_size', '50');
    sp.set('status', params.status || 'flagged');
    if (params.q) sp.set('q', params.q);
    return fetchAdmin<AdminCounterfeitReport>(`/products/admin/counterfeit-report?${sp.toString()}`);
  },
  overview: () =>
    fetchAdmin<AdminCounterfeitOverview>('/products/admin/counterfeit-report/overview'),
  sendBatch: () =>
    fetchAdmin<AdminCounterfeitBatch>('/products/admin/counterfeit-report/batch', {
      method: 'POST',
      timeoutMs: 120000,
    }),
  deleteFlagged: (body: { product_ids?: string[]; all_flagged?: boolean; q?: string }) =>
    fetchAdmin<{ deleted_count: number; error_count: number; errors: { product_id: string; detail: string }[] }>(
      '/products/admin/counterfeit-report/delete',
      { method: 'POST', body: JSON.stringify(body), timeoutMs: 180000 },
    ),
  exportFile: (q = '') =>
    downloadAdminGetXlsx(
      `/products/admin/counterfeit-report/export?q=${encodeURIComponent(q)}`,
      'bao-cao-hang-gia.xlsx',
    ),
};

export const adminSearchMappingAPI = {
  getMappings: (params?: { skip?: number; limit?: number; keyword?: string; mapping_type?: string }) => {
    const sp = new URLSearchParams();
    sp.set('skip', String(params?.skip ?? 0));
    sp.set('limit', String(params?.limit ?? 50));
    if (params?.keyword) sp.set('keyword', params.keyword);
    if (params?.mapping_type) sp.set('mapping_type', params.mapping_type);
    return fetchAdmin<AdminSearchMappingsResponse>(`/admin/search-mappings?${sp.toString()}`);
  },

  deleteMapping: (mappingId: number) =>
    fetchAdmin<void>(`/admin/search-mappings/${mappingId}`, { method: 'DELETE' }),

  createMapping: (payload: AdminSearchMappingCreateRequest) =>
    fetchAdmin<AdminSearchMapping>(`/admin/search-mappings`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
};

export interface SearchKeywordStatItem {
  keyword: string;
  search_count: number;
  avg_result_count: number;
  ai_processed_count: number;
}

export interface SearchKeywordStatsResponse {
  days: number;
  total_distinct_keywords: number;
  items: SearchKeywordStatItem[];
}

export interface ProductSearchCacheRowItem {
  cache_key: string;
  expires_at: string | null;
  created_at: string | null;
  response_size_bytes: number;
  hint_query: string | null;
}

export interface ProductSearchCacheListResponse {
  total_rows: number;
  active_rows: number;
  expired_rows: number;
  items: ProductSearchCacheRowItem[];
}

export const adminSearchCacheAPI = {
  getKeywordStats: (params?: { days?: number; skip?: number; limit?: number }) => {
    const sp = new URLSearchParams();
    if (params?.days != null) sp.set('days', String(params.days));
    sp.set('skip', String(params?.skip ?? 0));
    sp.set('limit', String(params?.limit ?? 100));
    return fetchAdmin<SearchKeywordStatsResponse>(`/admin/search-analytics/keywords?${sp.toString()}`);
  },

  getProductCache: (params?: { skip?: number; limit?: number }) => {
    const sp = new URLSearchParams();
    sp.set('skip', String(params?.skip ?? 0));
    sp.set('limit', String(params?.limit ?? 50));
    return fetchAdmin<ProductSearchCacheListResponse>(`/admin/product-search-cache?${sp.toString()}`);
  },

  clearProductCache: (scope: 'expired' | 'all') =>
    fetchAdmin<{ deleted: number; scope: string }>(`/admin/product-search-cache?scope=${scope}`, {
      method: 'DELETE',
    }),
};

export interface ListingFacetCacheRowItem {
  id: number;
  scope_type: string;
  scope_key: string;
  display_label: string | null;
  product_count: number;
  sizes_count: number;
  colors_count: number;
  style_tags_count: number;
  price_min: number | null;
  price_max: number | null;
  is_manual: boolean;
  is_enabled: boolean;
  is_stale: boolean;
  updated_at: string | null;
  created_at: string | null;
}

export interface ListingFacetCacheListResponse {
  total_rows: number;
  counts_by_type: Record<string, number>;
  items: ListingFacetCacheRowItem[];
}

export interface ListingFacetCacheDetailResponse {
  id: number;
  scope_type: string;
  scope_key: string;
  display_label: string | null;
  product_count: number;
  facets: {
    sizes: string[];
    colors: string[];
    style_tags: string[];
    price_min: number | null;
    price_max: number | null;
  };
  is_manual: boolean;
  is_enabled: boolean;
  is_stale: boolean;
  updated_at: string | null;
  created_at: string | null;
}

export const adminListingFacetCacheAPI = {
  list: (params?: { scope_type?: string; skip?: number; limit?: number }) => {
    const sp = new URLSearchParams();
    if (params?.scope_type) sp.set('scope_type', params.scope_type);
    sp.set('skip', String(params?.skip ?? 0));
    sp.set('limit', String(params?.limit ?? 50));
    return fetchAdmin<ListingFacetCacheListResponse>(`/admin/listing-facet-cache?${sp.toString()}`);
  },

  getDetail: (id: number) =>
    fetchAdmin<ListingFacetCacheDetailResponse>(`/admin/listing-facet-cache/${id}`),

  rebuild: (scope: 'category' | 'search' | 'seo_cluster' | 'all') =>
    fetchAdmin<{ rebuilt: number; scope: string; message: string }>(
      '/admin/listing-facet-cache/rebuild',
      {
        method: 'POST',
        body: JSON.stringify({ scope }),
      },
    ),

  pinSearch: (keyword: string) =>
    fetchAdmin<ListingFacetCacheDetailResponse>('/admin/listing-facet-cache/pin-search', {
      method: 'POST',
      body: JSON.stringify({ keyword }),
    }),

  toggleEnabled: (id: number, is_enabled: boolean) =>
    fetchAdmin<ListingFacetCacheRowItem>(`/admin/listing-facet-cache/${id}`, {
      method: 'PATCH',
      body: JSON.stringify({ is_enabled }),
    }),

  deleteRow: (id: number) =>
    fetchAdmin<{ deleted: number; scope_type: string | null }>(`/admin/listing-facet-cache/${id}`, {
      method: 'DELETE',
    }),

  clearAll: (scope_type?: string) => {
    const sp = new URLSearchParams();
    if (scope_type) sp.set('scope_type', scope_type);
    const qs = sp.toString();
    return fetchAdmin<{ deleted: number; scope_type: string | null }>(
      `/admin/listing-facet-cache${qs ? `?${qs}` : ''}`,
      { method: 'DELETE' },
    );
  },
};

export interface VpsBackupSettings {
  enabled: boolean;
  hour: number;
  minute: number;
  days_of_week: number[];
  keep_count: number;
  include_cache: boolean;
  notify_on_complete: boolean;
  last_triggered_at: string | null;
  updated_at: string | null;
  backup_available: boolean;
  backup_root: string;
  script_path: string;
  drive_upload_enabled?: boolean;
  drive_upload_configured?: boolean;
  drive_folder_id?: string | null;
  drive_keep_count?: number;
  drive_credentials_configured?: boolean;
  drive_service_account_email?: string | null;
  drive_requires_shared_drive?: boolean;
}

export interface VpsBackupRunItem {
  id: number;
  trigger: string;
  status: string;
  archive_filename: string | null;
  archive_path: string | null;
  archive_size_bytes: number | null;
  archive_size_pretty: string | null;
  keep_count: number | null;
  include_cache: boolean;
  error_message: string | null;
  drive_upload_status?: string | null;
  drive_web_link?: string | null;
  drive_upload_error?: string | null;
  started_at: string | null;
  finished_at: string | null;
  created_at: string;
}

export interface VpsBackupArchiveItem {
  filename: string;
  path: string;
  size_bytes: number;
  size_pretty: string;
  modified_at: string;
  linked_run_id: number | null;
}

export const adminVpsBackupAPI = {
  getSettings: () => fetchAdmin<VpsBackupSettings>('/admin/vps-backup/settings'),

  updateSettings: (payload: Partial<VpsBackupSettings>) =>
    fetchAdmin<VpsBackupSettings>('/admin/vps-backup/settings', {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),

  listRuns: (params?: { skip?: number; limit?: number }) => {
    const sp = new URLSearchParams();
    sp.set('skip', String(params?.skip ?? 0));
    sp.set('limit', String(params?.limit ?? 50));
    return fetchAdmin<{ total: number; items: VpsBackupRunItem[] }>(`/admin/vps-backup/runs?${sp}`);
  },

  listArchives: () =>
    fetchAdmin<{
      total: number;
      total_size_bytes: number;
      total_size_pretty: string;
      items: VpsBackupArchiveItem[];
    }>('/admin/vps-backup/archives'),

  triggerRun: () =>
    fetchAdmin<{ run_id: number; status: string; message: string }>('/admin/vps-backup/run', {
      method: 'POST',
    }),

  downloadArchive: async (filename: string) => {
    const token = getAdminToken();
    if (!token) throw new Error('Chưa đăng nhập admin');
    const url = `${getApiBaseUrl()}/admin/vps-backup/archives/${encodeURIComponent(filename)}/download`;
    const res = await fetch(url, {
      headers: { Authorization: `Bearer ${token}`, ...ngrokFetchHeaders() },
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(formatFastApiDetail(err?.detail ?? err) || 'Tải backup thất bại');
    }
    const blob = await res.blob();
    const cd = res.headers.get('Content-Disposition');
    const m = cd && /filename="?([^";]+)"?/i.exec(cd);
    const outName = m?.[1]?.trim() || filename;
    await triggerBlobDownloadPreferred(blob, outName);
  },

  deleteArchive: (filename: string) =>
    fetchAdmin<{ deleted: boolean; filename: string }>(
      `/admin/vps-backup/archives/${encodeURIComponent(filename)}`,
      { method: 'DELETE' },
    ),
};

export type AdSpendDay = {
  date: string;
  spend: number;
  impressions: number;
  clicks: number;
  conversions?: number;
  conversion_value?: number;
};

export type AdSpendCampaign = {
  id: string;
  name: string;
  spend: number;
  impressions: number;
  clicks: number;
  conversions?: number;
  conversion_value?: number;
};

export type AdSpendPlatformReport = {
  configured: boolean;
  ok: boolean;
  error: string | null;
  currency: string | null;
  spend: number;
  impressions: number;
  clicks: number;
  conversions?: number;
  conversion_value?: number;
  daily: AdSpendDay[];
  campaigns: AdSpendCampaign[];
  partial?: boolean;
};

export type AdSpendReport = {
  date_from: string;
  date_to: string;
  google: AdSpendPlatformReport;
  facebook: AdSpendPlatformReport;
  total_spend: number | null;
  total_currency: string | null;
  total_status: 'ok' | 'mixed_currency' | 'incomplete';
};

export type AdSpendSettingsView = {
  google_customer_id: string;
  google_login_customer_id: string;
  google_developer_token_set: boolean;
  google_client_id_set: boolean;
  google_client_secret_set: boolean;
  google_refresh_token_set: boolean;
  google_service_account_email: string;
  google_configured: boolean;
  google_credential_source: string;
  meta_ad_account_id: string;
  meta_access_token_set: boolean;
  facebook_configured: boolean;
  meta_credential_source: string;
  google_ads_api_version: string;
  meta_graph_api_version: string;
};

export type AdSpendSettingsUpdate = {
  google_customer_id?: string;
  google_login_customer_id?: string;
  google_developer_token?: string;
  google_client_id?: string;
  google_client_secret?: string;
  google_refresh_token?: string;
  meta_ad_account_id?: string;
  meta_access_token?: string;
  clear_google_secrets?: boolean;
  clear_meta_secrets?: boolean;
};

export type AdSpendProfitLine = {
  quantity: number;
  unit_price_vnd: number;
  line_total_vnd: number;
  catalog_cny: number | null;
  import_cny?: number | null;
  import_vnd?: number | null;
};

export type AdSpendProfitOrder = {
  order_id: number;
  order_code: string;
  deposited_on: string | null;
  revenue_vnd: number;
  merchandise_vnd: number;
  returned?: boolean;
  uncollected_vnd?: number;
  catalog_goods_cny: number | null;
  goods_vnd?: number;
  uses_china_ship?: boolean;
  import_stored?: boolean;
  all_items_inactive?: boolean;
  cost_estimated_from_sale?: boolean;
  fallback_sale_vnd?: number;
  lines: AdSpendProfitLine[];
  goods_cny_override: number | null;
  ship_china_domestic_cny_override: number | null;
  ship_border_to_hanoi_cny_override: number | null;
  ship_hanoi_to_customer_vnd_override: number | null;
  cost_vnd: number | null;
  gross_profit_vnd: number | null;
};

export type AdSpendProfitSheet = {
  date_from: string;
  date_to: string;
  vnd_per_cny: number;
  vnd_per_cny_saved: boolean;
  ship_china_domestic_cny: number;
  ship_border_to_hanoi_cny: number;
  ship_hanoi_to_customer_vnd: number;
  order_count: number;
  truncated: boolean;
  missing_goods_count: number;
  revenue_vnd: number;
  revenue_cny: number | null;
  cost_vnd: number | null;
  orders: AdSpendProfitOrder[];
};

export type AdSpendProfitInputsUpdate = {
  date_from: string;
  date_to: string;
  vnd_per_cny: number;
  ship_china_domestic_cny: number;
  ship_border_to_hanoi_cny: number;
  ship_hanoi_to_customer_vnd: number;
  orders: Array<{
    order_id: number;
    goods_cny: number | null;
    ship_china_domestic_cny: number | null;
    ship_border_to_hanoi_cny: number | null;
    ship_hanoi_to_customer_vnd: number | null;
  }>;
};

export const adminAdSpendAPI = {
  getSettings: () => fetchAdmin<AdSpendSettingsView>('/admin/ad-spend/settings'),

  updateSettings: (payload: AdSpendSettingsUpdate) =>
    fetchAdmin<AdSpendSettingsView>('/admin/ad-spend/settings', {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),

  getReport: (dateFrom: string, dateTo: string) => {
    const sp = new URLSearchParams({ date_from: dateFrom, date_to: dateTo });
    return fetchAdmin<AdSpendReport>(`/admin/ad-spend/report?${sp.toString()}`, { timeoutMs: 90000 });
  },

  getProfit: (dateFrom: string, dateTo: string) => {
    const sp = new URLSearchParams({ date_from: dateFrom, date_to: dateTo });
    return fetchAdmin<AdSpendProfitSheet>(`/admin/ad-spend/profit?${sp.toString()}`);
  },

  saveProfit: (payload: AdSpendProfitInputsUpdate) =>
    fetchAdmin<AdSpendProfitSheet>('/admin/ad-spend/profit', {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),
};

export type ApiStatsBucket = {
  key: string;
  label: string;
  calls: number;
  promptTokens: number;
  outputTokens: number;
  totalTokens: number;
  costVnd: number;
  inputCostVnd: number;
  outputCostVnd: number;
  calls1K?: number;
  calls2K?: number;
  calls4K?: number;
  callsNoImage?: number;
  listedPrice?: boolean;
};

export type ApiStatsDailyRow = {
  dateKey: string;
  dateLabel: string;
  requests: number;
  inputTokens: number;
  outputTokens: number;
  inputCostVnd: number;
  outputCostVnd: number;
  totalCostVnd: number;
};

export type ApiStatsReport = {
  from: string;
  to: string;
  usdToVnd: number;
  revenueVnd: number;
  orderCount: number;
  goodsCostVnd: number | null;
  shipCostVnd: number | null;
  costReady: boolean;
  missingGoodsCount: number;
  costNote: string;
  adSpendVnd: number | null;
  adSpendReady: boolean;
  adSpendNote: string;
  apiCostVnd: number;
  apiCostUsd: number;
  profitVnd: number | null;
  callCount: number;
  totals: {
    calls: number;
    promptTokens: number;
    outputTokens: number;
    totalTokens: number;
    inputCostVnd: number;
    outputCostVnd: number;
    totalCostVnd: number;
  };
  byModel: ApiStatsBucket[];
  byFeature: ApiStatsBucket[];
  detailByFeature: Array<ApiStatsBucket & { models: ApiStatsBucket[] }>;
  byImageSize: ApiStatsBucket[];
  recentLogs: Array<{
    id: number;
    model: string;
    modelLabel: string;
    feature: string;
    featureLabel: string;
    promptTokens: number;
    outputTokens: number;
    totalTokens: number;
    imageSize: string | null;
    inputCostVnd: number;
    outputCostVnd: number;
    costVnd: number;
    listedPrice: boolean;
    createdAt: string | null;
  }>;
  charts: {
    daily: ApiStatsDailyRow[];
    modelKeys: string[];
    modelLabels: Record<string, string>;
    tokensByModelRows: Array<Record<string, string | number>>;
    requestsByModelRows: Array<Record<string, string | number>>;
    costByModelRows: Array<Record<string, string | number>>;
    showOtherSeries: boolean;
    otherKey: string;
  };
};

export const adminApiStatsAPI = {
  getReport: (dateFrom: string, dateTo: string) => {
    const sp = new URLSearchParams({ date_from: dateFrom, date_to: dateTo });
    return fetchAdmin<ApiStatsReport>(`/admin/api-stats/report?${sp.toString()}`, { timeoutMs: 120000 });
  },
};

export type SiteErrorItem = {
  id: number;
  source: 'server' | 'web' | 'web_server' | string;
  level: string;
  logger_name: string;
  exc_type: string;
  message: string;
  path: string;
  method: string;
  status_code: number | null;
  occurrence_count: number;
  first_seen_at: string | null;
  last_seen_at: string | null;
  email_sent_at: string | null;
  resolved: boolean;
  log_day: string | null;
  detail?: string | null;
  user_agent?: string | null;
  client_ip?: string | null;
};

export type SiteErrorList = {
  items: SiteErrorItem[];
  total: number;
  page: number;
  page_size: number;
  summary: {
    today_errors: number;
    today_occurrences: number;
    today_emails: number;
    open_count: number;
  };
};

export const adminSiteErrorsAPI = {
  list: (params?: { days?: number; source?: string; status?: string; q?: string; page?: number; pageSize?: number }) => {
    const sp = new URLSearchParams();
    sp.set('days', String(params?.days ?? 7));
    if (params?.source) sp.set('source', params.source);
    sp.set('status', params?.status || 'open');
    if (params?.q?.trim()) sp.set('q', params.q.trim());
    sp.set('page', String(params?.page ?? 1));
    sp.set('page_size', String(params?.pageSize ?? 40));
    return fetchAdmin<SiteErrorList>(`/site-errors?${sp.toString()}`);
  },
  get: (id: number) => fetchAdmin<SiteErrorItem>(`/site-errors/${id}`),
  setResolved: (id: number, resolved: boolean) =>
    fetchAdmin<SiteErrorItem>(`/site-errors/${id}`, {
      method: 'PATCH',
      body: JSON.stringify({ resolved }),
    }),
};

export const adminOrderAPI = {
  getAllOrders: (params?: {
    status?: string;
    payment_status?: string;
    fulfillment_source?: 'china' | 'vietnam';
    deposit_hold_overdue?: boolean;
    fulfillment_needs_review?: boolean;
    preset?: 'china_no_deposit' | 'deposited_no_ems' | 'awaiting_ship';
    deposit_preset?: 'today' | 'this_week' | 'last_week' | 'this_month' | 'last_month';
    date_from?: string;
    date_to?: string;
    q?: string;
    order_channel?: 'web' | 'external' | ExternalOrderChannel;
    external_source_id?: number;
    purchase_stage?: PurchaseStage | string;
    tag?: string;
    shop_name_chinese?: string;
    include_external_synced?: boolean;
    /** Mốc ngày lọc theo dữ liệu admin nhập (Quản lý đơn đặt & gửi). Bỏ trống = ngày khách đặt. */
    date_basis?: string;
    /** ID dòng hàng từ tìm bằng ảnh, giống nhất trước. */
    match_item_ids?: number[];
    limit?: number;
    skip?: number;
    signal?: AbortSignal;
  }) => {
    const sp = new URLSearchParams();
    if (params?.match_item_ids?.length) sp.set('match_item_ids', params.match_item_ids.join(','));
    if (params?.tag) sp.set('tag', params.tag);
    if (params?.shop_name_chinese?.trim()) sp.set('shop_name_chinese', params.shop_name_chinese.trim());
    if (params?.status) sp.set('status', params.status);
    if (params?.order_channel) sp.set('order_channel', params.order_channel);
    if (params?.external_source_id != null) sp.set('external_source_id', String(params.external_source_id));
    if (params?.purchase_stage) sp.set('purchase_stage', params.purchase_stage);
    if (params?.payment_status) sp.set('payment_status', params.payment_status);
    if (params?.fulfillment_source) sp.set('fulfillment_source', params.fulfillment_source);
    if (params?.deposit_hold_overdue != null) sp.set('deposit_hold_overdue', String(params.deposit_hold_overdue));
    if (params?.fulfillment_needs_review != null) sp.set('fulfillment_needs_review', String(params.fulfillment_needs_review));
    if (params?.preset) sp.set('preset', params.preset);
    if (params?.deposit_preset) sp.set('deposit_preset', params.deposit_preset);
    if (params?.date_from) sp.set('date_from', params.date_from);
    if (params?.date_to) sp.set('date_to', params.date_to);
    if (params?.q?.trim()) sp.set('q', params.q.trim());
    if (params?.include_external_synced) sp.set('include_external_synced', 'true');
    if (params?.date_basis && (params.date_from || params.date_to)) sp.set('date_basis', params.date_basis);
    sp.set('limit', String(params?.limit ?? 100));
    sp.set('skip', String(params?.skip ?? 0));
    return fetchAdmin<AdminOrderListResponse>(`/orders/admin/all?${sp.toString()}`, {
      signal: params?.signal,
    });
  },

  getStats: (params?: AdminOrderStatsQuery | 'today' | 'week' | 'month' | 'year' | 'all') => {
    const sp = new URLSearchParams();
    if (typeof params === 'string') {
      sp.set('period', params);
    } else if (params) {
      if (params.period) sp.set('period', params.period);
      if (params.preset) sp.set('preset', params.preset);
      if (params.date) sp.set('date', params.date);
      if (params.year != null) sp.set('year', String(params.year));
      if (params.date_from) sp.set('date_from', params.date_from);
      if (params.date_to) sp.set('date_to', params.date_to);
    } else {
      sp.set('period', 'today');
    }
    return fetchAdmin<AdminOrderStats>(`/orders/admin/stats?${sp.toString()}`);
  },

  exportOrderStatsToExcel: async () => {
    return fetchAdmin<any>('/orders/admin/shipping/export-excel');
  },

  updateOrder: (orderId: number, data: {
    status?: string;
    payment_status?: string;
    staff_consultation_contacted?: boolean;
    tracking_number?: string;
    shipping_provider?: string;
    override_reason?: string;
  }) =>
    fetchAdmin<AdminOrder>(`/orders/admin/${orderId}`, {
      method: 'PATCH',
      body: JSON.stringify(data),
    }),

  createExternalOrder: (data: ExternalOrderCreateInput) =>
    fetchAdmin<AdminOrder>('/orders/admin/external', {
      method: 'POST',
      body: JSON.stringify(data),
    }),

  /** Sửa đơn (người nhận, SĐT, địa chỉ, sản phẩm, tiền) — backend lưu bản đơn cũ vào lịch sử. */
  editOrder: (orderId: number, data: AdminOrderEditInput) =>
    fetchAdmin<AdminOrder>(`/orders/admin/${orderId}/edit`, {
      method: 'PUT',
      body: JSON.stringify(data),
    }),

  /** Lịch sử sửa đơn (mới nhất trước). */
  getOrderRevisions: (orderId: number) =>
    fetchAdmin<AdminOrderRevision[]>(`/orders/admin/${orderId}/revisions`),

  listOrderSources: () =>
    fetchAdmin<{ items: ExternalOrderSource[]; interval_seconds: number }>('/orders/admin/order-sources'),

  testOrderSource: (url: string) =>
    fetchAdmin<{ ok: boolean; shop_name: string | null; total_orders: number }>(
      '/orders/admin/order-sources/test',
      { method: 'POST', body: JSON.stringify({ url }) },
    ),

  createOrderSource: (data: { name?: string; url: string }) =>
    fetchAdmin<{ source: ExternalOrderSource; stats: OrderSyncStats | null; error: string | null }>(
      '/orders/admin/order-sources',
      { method: 'POST', body: JSON.stringify(data) },
    ),

  updateOrderSource: (
    id: number,
    data: { name?: string; url?: string; enabled?: boolean; outbound_enabled?: boolean },
  ) =>
    fetchAdmin<ExternalOrderSource>(`/orders/admin/order-sources/${id}`, {
      method: 'PATCH',
      body: JSON.stringify(data),
    }),

  deleteOrderSource: (id: number) =>
    fetchAdmin<{ ok: boolean }>(`/orders/admin/order-sources/${id}`, { method: 'DELETE' }),

  syncOrderSource: (id: number, full = false) =>
    fetchAdmin<{ source: ExternalOrderSource; stats: OrderSyncStats }>(
      `/orders/admin/order-sources/${id}/sync${full ? '?full=true' : ''}`,
      { method: 'POST' },
    ),

  rotateOrderSourceOutboundToken: (id: number) =>
    fetchAdmin<ExternalOrderSource>(`/orders/admin/order-sources/${id}/outbound-rotate`, {
      method: 'POST',
    }),

  pushOrderSourceFulfillment: (id: number, onlyShipped = false) =>
    fetchAdmin<{
      source: ExternalOrderSource;
      result: { pushed: number; sources: number; errors: string[] };
    }>(`/orders/admin/order-sources/${id}/push-all${onlyShipped ? '?only_shipped=true' : ''}`, {
      method: 'POST',
    }),

  getPurchaseCounts: (range?: {
    date_from?: string;
    date_to?: string;
    order_channel?: 'web' | 'external' | ExternalOrderChannel;
    external_source_id?: number;
  }) => {
    const sp = new URLSearchParams();
    if (range?.date_from) sp.set('date_from', range.date_from);
    if (range?.date_to) sp.set('date_to', range.date_to);
    if (range?.order_channel) sp.set('order_channel', range.order_channel);
    if (range?.external_source_id != null) sp.set('external_source_id', String(range.external_source_id));
    const qs = sp.toString();
    return fetchAdmin<Record<PurchaseStage | 'awaiting_ship', number>>(
      `/orders/admin/purchase/counts${qs ? `?${qs}` : ''}`,
    );
  },

  /** Tìm SP trong đơn theo ảnh hoặc theo nghĩa của câu mô tả (vector Gemini). */
  visualSearchPurchase: async (input: {
    file?: File;
    q?: string;
    signal?: AbortSignal;
  }): Promise<{ item_ids: number[]; images_ready: number; images_total: number }> => {
    const form = new FormData();
    if (input.file) form.append('file', input.file);
    if (input.q) form.append('q', input.q);
    const res = await adminRawFetch(`${getApiBaseUrl()}/orders/admin/purchase/visual-search`, {
      method: 'POST',
      body: form,
      signal: input.signal,
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(formatFastApiDetail(err?.detail ?? err) || `Tìm sản phẩm lỗi ${res.status}`);
    }
    return res.json();
  },

  exportPurchaseExcel: (params?: {
    preset?: 'china_no_deposit' | 'deposited_no_ems' | 'awaiting_ship';
    deposit_preset?: 'today' | 'this_week' | 'last_week' | 'this_month' | 'last_month';
    date_from?: string;
    date_to?: string;
    order_channel?: 'web' | 'external' | ExternalOrderChannel;
    external_source_id?: number;
    purchase_stage?: PurchaseStage | string;
    tag?: string;
    shop_name_chinese?: string;
    q?: string;
    date_basis?: string;
    match_item_ids?: number[];
  }) => {
    const sp = new URLSearchParams();
    if (params?.match_item_ids?.length) sp.set('match_item_ids', params.match_item_ids.join(','));
    if (params?.preset) sp.set('preset', params.preset);
    if (params?.deposit_preset) sp.set('deposit_preset', params.deposit_preset);
    if (params?.date_from) sp.set('date_from', params.date_from);
    if (params?.date_to) sp.set('date_to', params.date_to);
    if (params?.order_channel) sp.set('order_channel', params.order_channel);
    if (params?.external_source_id != null) sp.set('external_source_id', String(params.external_source_id));
    if (params?.date_basis && (params.date_from || params.date_to)) sp.set('date_basis', params.date_basis);
    if (params?.purchase_stage) sp.set('purchase_stage', params.purchase_stage);
    if (params?.tag) sp.set('tag', params.tag);
    if (params?.shop_name_chinese?.trim()) sp.set('shop_name_chinese', params.shop_name_chinese.trim());
    if (params?.q?.trim()) sp.set('q', params.q.trim());
    const qs = sp.toString();
    const fallback = `don_dat_gui_${new Date().toISOString().slice(0, 10)}.xlsx`;
    return downloadAdminGetXlsx(`/orders/admin/purchase/export-excel${qs ? `?${qs}` : ''}`, fallback);
  },

  getOrderTags: (range?: {
    date_from?: string;
    date_to?: string;
    order_channel?: 'web' | 'external' | ExternalOrderChannel;
    external_source_id?: number;
  }) => {
    const sp = new URLSearchParams();
    if (range?.date_from) sp.set('date_from', range.date_from);
    if (range?.date_to) sp.set('date_to', range.date_to);
    if (range?.order_channel) sp.set('order_channel', range.order_channel);
    if (range?.external_source_id != null) sp.set('external_source_id', String(range.external_source_id));
    const qs = sp.toString();
    return fetchAdmin<OrderTagUsage[]>(`/orders/admin/order-tags${qs ? `?${qs}` : ''}`);
  },

  addOrderTagOption: (name: string) =>
    fetchAdmin<{ id: number; tag: string }>('/orders/admin/order-tags', {
      method: 'POST',
      body: JSON.stringify({ name }),
    }),

  /** Thay toàn bộ tag của đơn ([] = gỡ hết). */
  setOrderTags: (orderId: number, tags: string[]) =>
    fetchAdmin<AdminOrder>(`/orders/admin/${orderId}/tags`, {
      method: 'PUT',
      body: JSON.stringify({ tags }),
    }),

  /** Cập nhật trọng lượng (gram), số tiền COD và/hoặc ghi chú chú ý của admin cho đơn. */
  updateOrderPacking: (
    orderId: number,
    data: {
      shipping_weight_grams?: number | null;
      clear_weight?: boolean;
      cod_amount?: number | null;
      purchase_note?: string | null;
    },
  ) =>
    fetchAdmin<AdminOrder>(`/orders/admin/${orderId}/packing`, {
      method: 'PATCH',
      body: JSON.stringify(data),
    }),

  /** Gửi hàng: đồng bộ sang Vận chuyển EMS (có đủ báo cáo) & sinh mã H<DDMMYY><STT>. */
  dispatchOrdersToEms: (data: { dispatch_date?: string; parcels: EmsDispatchParcelInput[] }) =>
    fetchAdmin<EmsDispatchResult>('/orders/admin/purchase/dispatch-ems', {
      method: 'POST',
      body: JSON.stringify(data),
    }),

  /** Danh sách ngày gửi & từng đợt gửi EMS để xuất Excel. */
  listEmsDispatchBatches: (limit = 80) =>
    fetchAdmin<{ dates: EmsDispatchDateGroup[] }>(`/orders/admin/purchase/ems-dispatch-batches?limit=${limit}`),

  /** Xuất file Excel theo đợt hoặc cả ngày: 16 cột gửi EMS (`ems_16`) hoặc 9 cột import trang Vận chuyển (`shipping_import`). */
  exportEmsDispatchExcel: (params: {
    batch_id?: number;
    dispatch_date?: string;
    format?: 'ems_16' | 'shipping_import';
  }) => {
    const sp = new URLSearchParams();
    if (params.batch_id != null) sp.set('batch_id', String(params.batch_id));
    if (params.dispatch_date) sp.set('dispatch_date', params.dispatch_date);
    if (params.format) sp.set('format', params.format);
    const prefix = params.format === 'shipping_import' ? 'IMPORT_VAN_CHUYEN' : 'HANG_GUI_EMS';
    const fallback = `${prefix}_${params.dispatch_date || new Date().toISOString().slice(0, 10)}.xlsx`;
    return downloadAdminGetXlsx(`/orders/admin/purchase/ems-dispatch-export?${sp.toString()}`, fallback);
  },

  /** Trạng thái đồng bộ thời gian thực sang Google Sheet. */
  getPurchaseSheetSyncStatus: () =>
    fetchAdmin<PurchaseGoogleSheetSyncStatus>('/orders/admin/purchase/google-sheet-sync/status'),

  /** Đồng bộ ngay toàn bộ bảng Quản lý đơn đặt và gửi lên Google Sheet. */
  triggerPurchaseSheetSync: () =>
    fetchAdmin<PurchaseGoogleSheetSyncResult>('/orders/admin/purchase/google-sheet-sync', {
      method: 'POST',
    }),

  /** null = giữ nguyên, '' = xoá */
  updateItemsPurchase: (data: {
    item_ids: number[];
    product_sku?: string | null;
    tq_order_no?: string | null;
    tq_tracking_no?: string | null;
    purchase_status?: string | null;
    received?: boolean | null;
    purchased?: boolean | null;
    packing?: boolean | null;
  }) =>
    fetchAdmin<AdminOrder[]>('/orders/admin/items/purchase', {
      method: 'PATCH',
      body: JSON.stringify(data),
    }),

  bulkTrackingByTqOrder: (text: string) =>
    fetchAdmin<{ pairs: number; updated_items: number; not_found: string[] }>(
      '/orders/admin/purchase/tracking-bulk',
      { method: 'POST', body: JSON.stringify({ text }) },
    ),

  scanPurchaseCode: (code: string) =>
    fetchAdmin<PurchaseScanResult>(
      `/orders/admin/purchase/scan?code=${encodeURIComponent(code.trim())}`,
    ),

  receivePurchaseItems: (itemIds: number[]) =>
    fetchAdmin<PurchaseReceiveResult>('/orders/admin/purchase/receive', {
      method: 'POST',
      body: JSON.stringify({ item_ids: itemIds }),
    }),

  lookupExternalProduct: (sku: string) =>
    fetchAdmin<ExternalProductLookup | null>(
      `/orders/admin/external/product-lookup?sku=${encodeURIComponent(sku.trim())}`,
    ),

  getOrderShipmentTimeline: (orderId: number) =>
    fetchAdmin<{
      order_id: number;
      order_code: string;
      order_status: string;
      fulfillment_source: 'china' | 'vietnam';
      timeline_variant: 'china_import' | 'vn_domestic';
      tracking_number?: string | null;
      shipping_provider?: string | null;
      footer_note: string;
      current_step_key?: string | null;
      waiting_admin_at_customs: boolean;
      waiting_admin_domestic_delivery: boolean;
      can_confirm_received: boolean;
      events: Array<{
        step_key: string;
        title: string;
        status: string;
        scheduled_at?: string | null;
        completed_at?: string | null;
        note?: string | null;
      }>;
      ems_tracking?: {
        available: boolean;
        tracking_code?: string | null;
        current_status?: number | null;
        current_status_description?: string | null;
        events: Array<{
          status_code?: number | null;
          description: string;
          address?: string | null;
          traced_at?: string | null;
        }>;
        error?: string | null;
      } | null;
    }>(`/orders/admin/${orderId}/shipment-timeline`),

  clearCustomsShipment: (orderId: number) =>
    fetchAdmin<AdminOrder>(`/orders/admin/${orderId}/shipment/clear-customs`, {
      method: 'POST',
      body: JSON.stringify({}),
    }),

  startVietnamPacking: (orderId: number) =>
    fetchAdmin<AdminOrder>(`/orders/admin/${orderId}/shipment/start-vietnam-packing`, {
      method: 'POST',
      body: JSON.stringify({}),
    }),

  markOutForCustomerConfirm: (orderId: number, data?: { tracking_number?: string; shipping_provider?: string }) =>
    fetchAdmin<AdminOrder>(`/orders/admin/${orderId}/shipment/mark-out-for-confirm`, {
      method: 'POST',
      body: JSON.stringify(data || {}),
    }),

  getOrderPayments: (orderId: number) =>
    fetchAdmin<PaymentRecord[]>(`/orders/admin/${orderId}/payments`),

  lookupOrderByCode: (orderCode: string) =>
    fetchAdmin<AdminOrder>(`/orders/admin/lookup-by-code/${encodeURIComponent(orderCode.trim())}`),

  confirmDeposit: (
    orderId: number,
    data: {
      payment_id: number;
      is_confirmed: boolean;
      confirmation_note?: string;
      received_amount?: number;
    },
  ) =>
    fetchAdmin<AdminOrderDepositConfirmResult>(`/orders/admin/${orderId}/confirm-deposit`, {
      method: 'POST',
      body: JSON.stringify(data),
    }),

  /** Xác nhận cọc khi chưa có giao dịch trong hệ thống (khách đã chuyển khoản) */
  confirmDepositManual: (orderId: number, data: { received_amount: number; confirmation_note?: string }) =>
    fetchAdmin<AdminOrderDepositConfirmResult>(`/orders/admin/${orderId}/confirm-deposit-manual`, {
      method: 'POST',
      body: JSON.stringify(data),
    }),

  refundDeposit: (orderId: number, data?: { refund_note?: string }) =>
    fetchAdmin<AdminOrder>(`/orders/admin/${orderId}/refund-deposit`, {
      method: 'POST',
      body: JSON.stringify(data || {}),
    }),

  approveReturnReceived: (orderId: number, data?: { note?: string }) =>
    fetchAdmin<AdminOrder>(`/orders/admin/${orderId}/approve-return-received`, {
      method: 'POST',
      body: JSON.stringify(data || {}),
    }),
};

export interface BankAccountAdmin {
  id: number;
  bank_name: string;
  account_number: string;
  account_holder: string;
  bank_code?: string | null;
  qr_template_url?: string | null;
  branch?: string | null;
  note?: string | null;
  is_active: boolean;
  sort_order: number;
}

export interface SiteEmbedCodeAdmin {
  id: number;
  platform: string;
  category: string;
  title: string;
  placement: string;
  content: string;
  hint?: string | null;
  is_active: boolean;
  sort_order: number;
  /** Conversion API: token đã lưu nhưng không trả về nội dung thật */
  secret_configured?: boolean;
}

export const adminSiteEmbedAPI = {
  getAll: () => fetchAdmin<SiteEmbedCodeAdmin[]>('/admin/site-embed-codes'),
  create: (data: {
    platform: string;
    category?: string;
    title: string;
    placement: string;
    content?: string;
    hint?: string | null;
    is_active?: boolean;
    sort_order?: number;
  }) =>
    fetchAdmin<SiteEmbedCodeAdmin>('/admin/site-embed-codes', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  update: (id: number, data: Partial<Omit<SiteEmbedCodeAdmin, 'id'>>) =>
    fetchAdmin<SiteEmbedCodeAdmin>(`/admin/site-embed-codes/${id}`, {
      method: 'PUT',
      body: JSON.stringify(data),
    }),
  delete: (id: number) => fetchAdmin<void>(`/admin/site-embed-codes/${id}`, { method: 'DELETE' }),
};

/** Link hộp thư NanoAI — admin bấm mở, không nhúng ra site. */
export const adminNanoAiInboxAPI = {
  get: () => fetchAdmin<{ url: string }>('/admin/nanoai-inbox-link'),
  save: (url: string) =>
    fetchAdmin<{ url: string }>('/admin/nanoai-inbox-link', {
      method: 'PUT',
      body: JSON.stringify({ url }),
    }),
};

/** Vị trí FAB «lướt video» (đồng bộ với GET public `/shop-video-fab/public`). */
export interface ShopVideoFabSettings {
  right_mobile_px: number;
  bottom_mobile_px_no_nav: number;
  bottom_mobile_px_with_nav: number;
  right_desktop_px: number;
  bottom_desktop_px: number;
}

export const adminShopVideoFabAPI = {
  get: () => fetchAdmin<ShopVideoFabSettings>('/admin/shop-video-fab-settings'),
  update: (data: ShopVideoFabSettings) =>
    fetchAdmin<ShopVideoFabSettings>('/admin/shop-video-fab-settings', {
      method: 'PUT',
      body: JSON.stringify(data),
    }),
};

export interface HolidayOccasionAdmin {
  code: string;
  name: string;
  calendar: 'solar' | 'lunar';
  calendar_label: string;
  tagline: string;
  summary: string;
  start_month: number;
  start_day: number;
  end_month: number;
  end_day: number;
  lead_days: number;
  after_days: number;
  sale_percent: number;
  sale_lead_days?: number | null;
  sale_days?: number | null;
  enabled: boolean;
  priority: number;
  solar_label: string;
  start_year: number | null;
  end_year: number | null;
  window_on_label?: string;
  window_off_label?: string;
  sale_on_label?: string;
  sale_off_label?: string;
  banner_headline?: string;
  banner_url?: string | null;
  banner_status?: string | null;
  banner_error?: string | null;
  showing_today: boolean;
}

export interface HolidayThemeAdminState {
  active_theme: string | null;
  active_label: string | null;
  schedule_note: string;
  occasions: HolidayOccasionAdmin[];
}

export interface HolidayOccasionUpdate {
  code: string;
  enabled?: boolean;
  start_month?: number;
  start_day?: number;
  end_month?: number;
  end_day?: number;
  lead_days?: number;
  after_days?: number;
  sale_percent?: number;
  sale_lead_days?: number | null;
  sale_days?: number | null;
}

export const adminHolidayThemeAPI = {
  get: () => fetchAdmin<HolidayThemeAdminState>('/admin/holiday-theme'),
  update: (body: HolidayOccasionUpdate) =>
    fetchAdmin<HolidayThemeAdminState>('/admin/holiday-theme', {
      method: 'PUT',
      body: JSON.stringify(body),
    }),
  previewGrant: (code: string) =>
    fetchAdmin<{ code: string; token: string; expires_at: number }>('/admin/holiday-theme/preview', {
      method: 'POST',
      body: JSON.stringify({ code }),
    }),
  clearPreview: () =>
    fetchAdmin<{ ok: boolean }>('/admin/holiday-theme/preview', {
      method: 'DELETE',
    }),
  generateBanners: (body?: { code?: string; force?: boolean }) =>
    fetchAdmin<{ accepted: boolean; message: string }>('/admin/holiday-theme/banners', {
      method: 'POST',
      body: JSON.stringify(body ?? {}),
    }),
};

export interface AdminIntegrationKeyRow {
  env_var: string;
  label: string;
  configured: boolean;
  hint: string;
}

export interface AdminIntegrationKeyGroup {
  title: string;
  items: AdminIntegrationKeyRow[];
}

export interface AdminIntegrationKeysOverview {
  groups: AdminIntegrationKeyGroup[];
  disclaimer: string;
}

export interface AdminShippingLookupKeyRow {
  id: string;
  label: string;
  last4: string;
  created_at: string;
}

export interface AdminShippingLookupKeysList {
  keys: AdminShippingLookupKeyRow[];
  env_key_count: number;
  configured: boolean;
}

export interface AdminShippingLookupKeyCreated extends AdminShippingLookupKeyRow {
  token: string;
}

export const adminIntegrationsAPI = {
  getApiKeysOverview: () =>
    fetchAdmin<AdminIntegrationKeysOverview>('/admin/integrations/api-keys-overview'),
  listShippingLookupKeys: () =>
    fetchAdmin<AdminShippingLookupKeysList>('/admin/shipping-lookup-keys'),
  createShippingLookupKey: (data: { label: string; token?: string }) =>
    fetchAdmin<AdminShippingLookupKeyCreated>('/admin/shipping-lookup-keys', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  revealShippingLookupKey: (id: string) =>
    fetchAdmin<AdminShippingLookupKeyCreated>(`/admin/shipping-lookup-keys/${encodeURIComponent(id)}`),
  revokeShippingLookupKey: (id: string) =>
    fetchAdmin<{ ok: boolean; id: string }>(`/admin/shipping-lookup-keys/${encodeURIComponent(id)}`, {
      method: 'DELETE',
    }),
};

export interface AdminBirthdayPromoTestSettings {
  birthday_promo_enabled: boolean;
  birthday_promo_expires_at?: string | null;
  test_duration_minutes?: number;
  admin_email?: string | null;
  test_email?: string | null;
  linked_user_id?: number | null;
  can_apply_on_web: boolean;
  test_email_sent?: boolean;
  test_email_error?: string | null;
}

export interface AdminSiteSaleTestSettings {
  site_sale_test_enabled: boolean;
  site_sale_test_expires_at?: string | null;
  site_sale_test_phase: 'teaser' | 'active';
  test_duration_minutes?: number;
  admin_email?: string | null;
  test_email?: string | null;
  linked_user_id?: number | null;
  can_apply_on_web: boolean;
}

async function fetchAdminFirstOk<T>(
  endpoints: string[],
  options: RequestInit & { timeoutMs?: number } = {},
): Promise<T> {
  let lastError: Error | null = null;
  for (const endpoint of endpoints) {
    try {
      return await fetchAdmin<T>(endpoint, options);
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      if (message.includes('[404')) {
        lastError = err instanceof Error ? err : new Error(message);
        continue;
      }
      throw err;
    }
  }
  throw lastError ?? new Error('Không tìm thấy API admin phù hợp.');
}

export const adminFeatureTestAPI = {
  getBirthdayPromoSettings: () =>
    fetchAdmin<AdminBirthdayPromoTestSettings>('/birthday-promo/admin/test-settings'),
  updateBirthdayPromoSettings: (birthday_promo_enabled: boolean, test_email?: string | null) =>
    fetchAdmin<AdminBirthdayPromoTestSettings>('/birthday-promo/admin/test-settings', {
      method: 'PUT',
      body: JSON.stringify({ birthday_promo_enabled, test_email }),
    }),
  getSiteSaleSettings: () =>
    fetchAdminFirstOk<AdminSiteSaleTestSettings>([
      '/birthday-promo/admin/site-sale-test-settings',
      '/sale-calendar/admin/test-settings',
    ]),
  updateSiteSaleSettings: (
    site_sale_test_enabled: boolean,
    site_sale_test_phase: 'teaser' | 'active',
    test_email?: string | null,
  ) =>
    fetchAdminFirstOk<AdminSiteSaleTestSettings>(
      [
        '/birthday-promo/admin/site-sale-test-settings',
        '/sale-calendar/admin/test-settings',
      ],
      {
        method: 'PUT',
        body: JSON.stringify({ site_sale_test_enabled, site_sale_test_phase, test_email }),
      },
    ),
};

export interface BunnyCdnStatus {
  configured: boolean;
  cdn_public_base: string;
  upload_path_prefix: string;
}

export interface BunnyCdnUploadResult {
  public_url: string;
  remote_path: string;
  bytes: number;
}

export const adminBunnyCdnAPI = {
  getStatus: () => fetchAdmin<BunnyCdnStatus>('/admin/bunny-cdn/status'),

  upload: async (file: File, subfolder?: string): Promise<BunnyCdnUploadResult> => {
    const token =
      typeof window !== 'undefined' ? localStorage.getItem('admin_token') : null;
    if (!token) throw new Error('Chưa đăng nhập admin');
    const url = `${getApiBaseUrl()}/admin/bunny-cdn/upload`;
    const form = new FormData();
    form.append('file', file);
    const sf = (subfolder ?? '').trim();
    if (sf) form.append('subfolder', sf);
    const res = await fetch(url, {
      method: 'POST',
      headers: { Authorization: `Bearer ${token}`, ...ngrokFetchHeaders() },
      body: form,
    });
    if (res.status === 401) {
      if (typeof window !== 'undefined') {
        localStorage.removeItem('admin_token');
        localStorage.removeItem('admin_role');
        localStorage.removeItem('admin_modules');
        window.location.href = '/admin/login';
      }
      throw new Error('Phiên đăng nhập hết hạn');
    }
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(formatFastApiDetail(err?.detail ?? err) || `Lỗi ${res.status}`);
    }
    return res.json();
  },
};

export type ManualProductCreateMode = 'manual' | 'ai';

export type ManualProductJobCreatePayload = {
  mode: ManualProductCreateMode;
  price: number;
  material: string;
  product_name?: string;
  /** Loại sản phẩm — điều chỉnh Studio ảnh + prompt AI phù hợp từng loại. */
  product_type?: 'apparel' | 'shoes' | 'accessory' | 'medicine' | 'household' | string;
  gender?: string;
  style?: string;
  sizes?: string[];
  no_size?: boolean;
  /** Chuẩn catalog: [{ name, img }] — img có thể rỗng (AI sẽ tạo). */
  colors?: Array<string | { name: string; img?: string }>;
  available?: number;
  notes?: string;
  brand_name?: string | null;
  shop_name?: string | null;
  main_image?: string | null;
  images?: string[];
  gallery?: string[];
  ref_image_urls?: string[];
  gallery_count?: number;
  detail_count?: number;
  /** Model tạo ảnh AI: pro | flash | flash3 */
  image_model?: 'pro' | 'flash' | 'flash3' | string;
  /** Tỷ lệ khung Gemini: 1:1 | 3:4 | 4:3 | 9:16 | 16:9 … */
  aspect_ratio?: string;
  /** none = không người mẫu; model = có người mẫu */
  model_presence?: 'none' | 'model' | string;
  /** Bắt buộc nếu model_presence=model: female | male */
  model_gender?: 'female' | 'male' | string;
  /** Bắt buộc nếu model_presence=model: baby | child | teen | adult | middle_aged */
  model_age_group?: 'baby' | 'child' | 'teen' | 'adult' | 'middle_aged' | string;
  /** Bắt buộc nếu model_presence=model: asian | western */
  model_ethnicity?: 'asian' | 'western' | string;
  /** studio | lifestyle | outdoor */
  shot_style?: 'studio' | 'lifestyle' | 'outdoor' | string;
  require_taxonomy?: boolean;
};

export type ManualProductJobResult = {
  product_id?: string;
  product_db_id?: number;
  code?: string;
  slug?: string;
  name?: string;
  category?: string | null;
  subcategory?: string | null;
  sub_subcategory?: string | null;
  category_id?: number | null;
  ladipage_id?: number | null;
  ladipage_slug?: string | null;
  ladipage_status?: string | null;
  mode?: string;
  warnings?: string[];
};

export type ManualProductStudioSlot = {
  kind?: string;
  index?: number;
  name?: string | null;
  url?: string | null;
  attempt?: number;
  user_prompt?: string | null;
  ref_urls?: string[] | null;
  attach_url?: string | null;
};

export type ManualProductRefPoolItem = {
  id?: string;
  url: string;
  label?: string;
  kind?: string;
};

export type ManualProductStudio = {
  product_key?: string;
  plan?: {
    gallery_count?: number;
    detail_count?: number;
    model_presence?: string;
    shot_style?: string;
    image_model?: string;
  };
  ref_pool?: ManualProductRefPoolItem[];
  phase?: string;
  suggested_prompt?: string;
  next_actions?: string[];
  color_names?: string[];
  colors?: Array<{ name?: string; img?: string; status?: string }>;
  main_image?: string;
  images?: string[];
  gallery?: string[];
  material_image?: string;
  material_callouts?: string[];
  material_body?: string;
  color_user_prompt?: string;
  last_ref_urls?: Partial<Record<'gallery' | 'detail' | 'material', string[]>>;
  current_slot?: ManualProductStudioSlot | null;
  can_publish?: boolean;
};

export type ManualProductJob = {
  job_id: string;
  status: string;
  step?: string | null;
  message?: string | null;
  progress: number;
  result?: ManualProductJobResult | null;
  error?: string | null;
  vision_product_name?: string | null;
  vision_colors?: string[] | null;
  studio?: ManualProductStudio | null;
  created_at?: string | null;
  updated_at?: string | null;
  /** Job đã lưu có thể thiếu field so với payload lúc create. */
  payload?: Partial<ManualProductJobCreatePayload> | null;
  mode?: ManualProductCreateMode | string | null;
};

export type ManualProductJobSummary = {
  job_id: string;
  status: string;
  message?: string | null;
  progress: number;
  mode?: ManualProductCreateMode | string | null;
  product_name?: string | null;
  material?: string | null;
  updated_at?: string | null;
  created_at?: string | null;
};

export type ManualProductUploadResult = {
  public_url: string;
  remote_path: string;
  bytes: number;
  purpose: string;
};

export const manualProductCreateAPI = {
  uploadImage: async (
    file: File,
    purpose: 'catalog' | 'ref' = 'catalog',
  ): Promise<ManualProductUploadResult> => {
    const token =
      typeof window !== 'undefined' ? localStorage.getItem('admin_token') : null;
    if (!token) throw new Error('Chưa đăng nhập admin');
    const url = `${getApiBaseUrl()}/manual-products/upload-image`;
    const form = new FormData();
    form.append('file', file);
    form.append('purpose', purpose);
    const res = await fetch(url, {
      method: 'POST',
      headers: { Authorization: `Bearer ${token}`, ...ngrokFetchHeaders() },
      body: form,
    });
    if (res.status === 401) {
      if (typeof window !== 'undefined') {
        localStorage.removeItem('admin_token');
        localStorage.removeItem('admin_role');
        localStorage.removeItem('admin_modules');
        window.location.href = '/admin/login';
      }
      throw new Error('Phiên đăng nhập hết hạn');
    }
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(formatFastApiDetail(err?.detail ?? err) || `Lỗi ${res.status}`);
    }
    return res.json();
  },

  createJob: (payload: ManualProductJobCreatePayload) =>
    fetchAdmin<ManualProductJob>('/manual-products/jobs', {
      method: 'POST',
      body: JSON.stringify(payload),
      timeoutMs: 60_000,
    }),

  getJob: (jobId: string) =>
    fetchAdmin<ManualProductJob>(`/manual-products/jobs/${encodeURIComponent(jobId)}`, {
      timeoutMs: 30_000,
    }),

  listJobs: (params?: { active?: boolean; limit?: number }) => {
    const q = new URLSearchParams();
    if (params?.active === false) q.set('active', 'false');
    if (params?.limit) q.set('limit', String(params.limit));
    const qs = q.toString();
    return fetchAdmin<ManualProductJobSummary[]>(
      `/manual-products/jobs${qs ? `?${qs}` : ''}`,
      { timeoutMs: 30_000 },
    );
  },

  deleteJob: (jobId: string) =>
    fetchAdmin<void>(`/manual-products/jobs/${encodeURIComponent(jobId)}/discard`, {
      method: 'POST',
      timeoutMs: 30_000,
    }),

  setColors: (jobId: string, colors: Array<string | { name: string }>) =>
    fetchAdmin<ManualProductJob>(
      `/manual-products/jobs/${encodeURIComponent(jobId)}/colors`,
      {
        method: 'POST',
        body: JSON.stringify({ colors }),
        timeoutMs: 30_000,
      },
    ),

  generateImage: (
    jobId: string,
    body: {
      kind: 'color' | 'main' | 'gallery' | 'detail' | 'material' | string;
      name?: string;
      prompt?: string;
      ref_urls?: string[];
      attach_url?: string;
      image_model?: 'pro' | 'flash' | 'flash3' | string;
      aspect_ratio?: string;
    },
  ) =>
    fetchAdmin<ManualProductJob>(
      `/manual-products/jobs/${encodeURIComponent(jobId)}/images/generate`,
      {
        method: 'POST',
        body: JSON.stringify(body),
        timeoutMs: 30_000,
      },
    ),

  approveImage: (jobId: string) =>
    fetchAdmin<ManualProductJob>(
      `/manual-products/jobs/${encodeURIComponent(jobId)}/images/approve`,
      { method: 'POST', timeoutMs: 30_000 },
    ),

  regenerateImage: (
    jobId: string,
    body?: {
      prompt?: string | null;
      ref_urls?: string[] | null;
      attach_url?: string | null;
      image_model?: 'pro' | 'flash' | 'flash3' | string;
      aspect_ratio?: string | null;
    },
  ) =>
    fetchAdmin<ManualProductJob>(
      `/manual-products/jobs/${encodeURIComponent(jobId)}/images/regenerate`,
      {
        method: 'POST',
        body: JSON.stringify(body || {}),
        timeoutMs: 30_000,
      },
    ),

  adoptImages: (
    jobId: string,
    body: { kind: 'gallery' | 'detail' | 'material' | string; urls: string[] },
  ) =>
    fetchAdmin<ManualProductJob>(
      `/manual-products/jobs/${encodeURIComponent(jobId)}/images/adopt`,
      {
        method: 'POST',
        body: JSON.stringify(body),
        timeoutMs: 30_000,
      },
    ),

  selectImages: (
    jobId: string,
    body: { kind: 'gallery' | 'detail' | 'material'; urls: string[] },
  ) =>
    fetchAdmin<ManualProductJob>(
      `/manual-products/jobs/${encodeURIComponent(jobId)}/images/select`,
      {
        method: 'POST',
        body: JSON.stringify(body),
        timeoutMs: 30_000,
      },
    ),

  publishJob: (jobId: string) =>
    fetchAdmin<ManualProductJob>(
      `/manual-products/jobs/${encodeURIComponent(jobId)}/publish`,
      { method: 'POST', timeoutMs: 30_000 },
    ),

  retryJob: (jobId: string) =>
    fetchAdmin<ManualProductJob>(`/manual-products/jobs/${encodeURIComponent(jobId)}/retry`, {
      method: 'POST',
      timeoutMs: 30_000,
    }),
};

export interface AdminSepayHmacSecretStatus {
  configured: boolean;
  source: 'admin' | 'env' | null;
  last4: string;
  updated_at: string;
  admin_configured: boolean;
  env_configured: boolean;
}

export interface DepositPercentSetting {
  partial_percent: number;
  min_amount: number;
  high_order_amount: number;
  high_order_percent: number;
}

export const adminBankAPI = {
  getDepositPercent: () => fetchAdmin<DepositPercentSetting>('/admin/bank-accounts/deposit-percent'),
  saveDepositPercent: (
    partial_percent: number,
    min_amount: number,
    high_order_amount: number,
    high_order_percent: number,
  ) =>
    fetchAdmin<DepositPercentSetting>('/admin/bank-accounts/deposit-percent', {
      method: 'PUT',
      body: JSON.stringify({
        partial_percent,
        min_amount,
        high_order_amount,
        high_order_percent,
      }),
    }),
  getSepayHmacSecret: () => fetchAdmin<AdminSepayHmacSecretStatus>('/admin/sepay-hmac-secret'),
  saveSepayHmacSecret: (secret_key: string) =>
    fetchAdmin<AdminSepayHmacSecretStatus>('/admin/sepay-hmac-secret', {
      method: 'PUT',
      body: JSON.stringify({ secret_key }),
    }),
  clearSepayHmacSecret: () =>
    fetchAdmin<AdminSepayHmacSecretStatus>('/admin/sepay-hmac-secret', { method: 'DELETE' }),
  getAll: () => fetchAdmin<BankAccountAdmin[]>('/admin/bank-accounts/all'),
  create: (data: {
    bank_name: string;
    account_number: string;
    account_holder: string;
    bank_code?: string | null;
    qr_template_url?: string | null;
    branch?: string;
    note?: string;
    is_active?: boolean;
    sort_order?: number;
  }) => fetchAdmin<BankAccountAdmin>('/admin/bank-accounts/', { method: 'POST', body: JSON.stringify(data) }),
  update: (id: number, data: Partial<BankAccountAdmin>) =>
    fetchAdmin<BankAccountAdmin>(`/admin/bank-accounts/${id}`, { method: 'PUT', body: JSON.stringify(data) }),
  delete: (id: number) => fetchAdmin<void>(`/admin/bank-accounts/${id}`, { method: 'DELETE' }),
};

export interface AdminMember {
  id: number;
  phone?: string | null;
  email?: string | null;
  full_name?: string | null;
  date_of_birth?: string | null;
  gender?: string | null;
  address?: string | null;
  avatar?: string | null;
  is_active: boolean;
  is_verified: boolean;
  created_at?: string | null;
  updated_at?: string | null;
  last_login?: string | null;
  has_linked_admin?: boolean;
  linked_admin_role?: string | null;
  linked_admin_username?: string | null;
  linked_admin_modules?: string[] | null;
}

export interface AdminMembersResponse {
  items: AdminMember[];
  total: number;
}

export type LinkedStaffRoleOption =
  | 'none'
  | 'order_manager'
  | 'admin'
  | 'product_manager'
  | 'content_manager';

export interface AdminStaffAccountRow {
  id: number;
  username: string;
  email: string;
  login_email?: string | null;
  full_name?: string | null;
  phone?: string | null;
  role: string;
  is_active: boolean;
  linked_user_id?: number | null;
  modules: string[];
  uses_custom_modules: boolean;
}

export type StaffPermissionsModulesMode = 'unchanged' | 'preset' | 'custom';

export const adminStaffAPI = {
  list: () => fetchAdmin<{ items: AdminStaffAccountRow[] }>('/admin/admin-users'),
  patchPermissions: (
    id: number,
    body: {
      role?: string;
      modules_mode: StaffPermissionsModulesMode;
      modules?: string[];
    },
  ) =>
    fetchAdmin<AdminStaffAccountRow>(`/admin/admin-users/${id}/permissions`, {
      method: 'PATCH',
      body: JSON.stringify(body),
    }),
  delete: (id: number) => fetchAdmin<void>(`/admin/admin-users/${id}`, { method: 'DELETE' }),
};

export interface StaffRolePresetCrudFlags {
  view: boolean;
  create: boolean;
  update: boolean;
  delete: boolean;
}

export interface StaffRolePresetItem {
  role: string;
  modules: string[];
  module_crud: Record<string, StaffRolePresetCrudFlags>;
}

export const adminStaffRolePresetsAPI = {
  list: () => fetchAdmin<{ items: StaffRolePresetItem[] }>('/admin/staff-role-presets'),
  put: (role: string, body: { modules: string[]; module_crud: Record<string, StaffRolePresetCrudFlags> }) =>
    fetchAdmin<StaffRolePresetItem>(`/admin/staff-role-presets/${encodeURIComponent(role)}`, {
      method: 'PUT',
      body: JSON.stringify(body),
    }),
};

export const adminMemberAPI = {
  getMembers: (params?: { skip?: number; limit?: number; keyword?: string }) => {
    const sp = new URLSearchParams();
    sp.set('skip', String(params?.skip ?? 0));
    sp.set('limit', String(params?.limit ?? 50));
    if (params?.keyword?.trim()) sp.set('keyword', params.keyword.trim());
    return fetchAdmin<AdminMembersResponse>(`/admin/users?${sp.toString()}`);
  },
  getMember: (id: number) => fetchAdmin<AdminMember>(`/admin/users/${id}`),
  updateMember: (id: number, data: { is_active?: boolean; full_name?: string; email?: string; address?: string }) =>
    fetchAdmin<AdminMember>(`/admin/users/${id}`, { method: 'PATCH', body: JSON.stringify(data) }),
  deleteMember: (id: number) =>
    fetchAdmin<void>(`/admin/users/${id}`, { method: 'DELETE' }),
  setLinkedStaff: (
    id: number,
    staff_role: LinkedStaffRoleOption,
    modules?: string[],
  ) =>
    fetchAdmin<AdminMember>(`/admin/users/${id}/linked-staff`, {
      method: 'PATCH',
      body: JSON.stringify(
        modules === undefined ? { staff_role } : { staff_role, modules },
      ),
    }),

  importFile: async (file: File) => {
    const token = getAdminToken();
    if (!token) throw new Error('Chưa đăng nhập admin');
    const url = `${getApiBaseUrl()}/admin/users/import-file`;
    const fd = new FormData();
    fd.append('file', file);
    const ac = new AbortController();
    const timer = window.setTimeout(() => ac.abort(), 15 * 60 * 1000);
    try {
      const res = await fetch(url, {
        method: 'POST',
        headers: { Authorization: `Bearer ${token}`, ...ngrokFetchHeaders() },
        body: fd,
        signal: ac.signal,
      });
      if (!res.ok) {
        const err = await res.json().catch(() => ({ detail: res.statusText }));
        const detail = formatFastApiDetail((err as { detail?: unknown }).detail);
        if (res.status === 413) {
          throw new Error(
            'File quá lớn (nginx 413). Trên VPS thêm location import thành viên với client_max_body_size 200m — xem deploy/nginx-site-188.com.vn.conf.example',
          );
        }
        if (res.status === 504 || res.status === 502) {
          throw new Error(
            detail ||
              `Gateway timeout (${res.status}). Import nhiều dòng có thể >3 phút — tăng proxy_read_timeout nginx cho /api/v1/admin/users/import-file.`,
          );
        }
        throw new Error(detail || `Import thất bại (HTTP ${res.status})`);
      }
      return res.json() as Promise<AdminMemberImportResponse>;
    } catch (e) {
      if (e instanceof Error && e.name === 'AbortError') {
        throw new Error('Import quá lâu (>15 phút). Thử chia file nhỏ hơn hoặc kiểm tra backend.');
      }
      if (e instanceof Error && /failed to fetch|networkerror|load failed/i.test(e.message)) {
        throw new Error(
          `Không kết nối được API import (${e.message}). Kiểm tra backend :8001 đang chạy và nginx cho phép upload file lớn.`,
        );
      }
      throw e;
    } finally {
      window.clearTimeout(timer);
    }
  },
};

export type AdminMemberImportResponse = {
  created: number;
  updated: number;
  skipped: number;
  invalid: number;
  corrected?: number;
  duplicate_in_file?: number;
  total_input: number;
  parsed: number;
  message: string;
  corrections?: Array<{ row: number; original: string; fixed: string; fixes: string[] }>;
  invalid_rows?: Array<{ row: number; email: string; name: string; reason: string }>;
};

export interface ProductQuestionAdmin {
  id: number;
  user_name: string;
  content: string;
  group: number;
  product_id: number | null;
  product_slug?: string | null;
  useful: number;
  reply_admin_name?: string;
  reply_admin_content?: string;
  reply_admin_at?: string | null;
  reply_user_one_id?: number | null;
  reply_user_one_name?: string;
  reply_user_one_content?: string;
  reply_user_one_at?: string | null;
  reply_user_two_id?: number | null;
  reply_user_two_name?: string;
  reply_user_two_content?: string;
  reply_user_two_at?: string | null;
  reply_count: number;
  is_active: boolean;
  is_imported?: boolean;
  created_at?: string | null;
  updated_at?: string | null;
}

export interface ProductQuestionsListResponse {
  items: ProductQuestionAdmin[];
  total: number;
  skip: number;
  limit: number;
}

export const adminProductQuestionsAPI = {
  getList: (params?: {
    skip?: number;
    limit?: number;
    group?: number;
    product_id?: number;
    search_group?: string;
    sort_by?: string;
    sort_desc?: boolean;
  }) => {
    const sp = new URLSearchParams();
    sp.set('skip', String(params?.skip ?? 0));
    sp.set('limit', String(params?.limit ?? 10));
    if (params?.group != null) sp.set('group', String(params.group));
    if (params?.product_id != null) sp.set('product_id', String(params.product_id));
    if (params?.search_group) sp.set('search_group', params.search_group);
    if (params?.sort_by) sp.set('sort_by', params.sort_by);
    if (params?.sort_desc !== undefined) sp.set('sort_desc', String(params.sort_desc));
    return fetchAdmin<ProductQuestionsListResponse>(`/product-questions/admin/list?${sp.toString()}`);
  },

  getOne: (id: number) => fetchAdmin<ProductQuestionAdmin>(`/product-questions/admin/${id}`),

  create: (data: Partial<ProductQuestionAdmin>) =>
    fetchAdmin<ProductQuestionAdmin>('/product-questions/admin/', {
      method: 'POST',
      body: JSON.stringify(data),
    }),

  update: (id: number, data: Partial<ProductQuestionAdmin>) =>
    fetchAdmin<ProductQuestionAdmin>(`/product-questions/admin/${id}`, {
      method: 'PUT',
      body: JSON.stringify(data),
    }),

  delete: (id: number) =>
    fetchAdmin<{ message: string }>(`/product-questions/admin/${id}`, { method: 'DELETE' }),

  importExcel: async (file: File) => {
    const token = getAdminToken();
    if (!token) throw new Error('Chưa đăng nhập admin');
    const form = new FormData();
    form.append('file', file);
    const url = `${getApiBaseUrl()}/product-questions/admin/import/excel`;
    const res = await fetch(url, {
      method: 'POST',
      headers: { Authorization: `Bearer ${token}`, ...ngrokFetchHeaders() },
      body: form,
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(formatFastApiDetail(err?.detail ?? err) || 'Import thất bại');
    }
    return res.json();
  },

  /** Tải file Excel mẫu (cần gọi với token, trigger download ở client). */
  downloadSampleExcel: async () => {
    const token = getAdminToken();
    if (!token) throw new Error('Chưa đăng nhập admin');
    const url = `${getApiBaseUrl()}/product-questions/admin/export/sample`;
    const res = await fetch(url, {
      headers: { Authorization: `Bearer ${token}`, ...ngrokFetchHeaders() },
    });
    if (!res.ok) throw new Error('Không tải được file mẫu');
    const blob = await res.blob();
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = 'cau_hoi_san_pham_mau.xlsx';
    a.click();
    URL.revokeObjectURL(a.href);
  },
};

export interface ProductReviewAdmin {
  id: number;
  user_id?: number | null;
  user_name: string;
  star: number;
  title: string;
  content: string;
  group: number;
  product_id: number | null;
  product_slug?: string | null;
  useful: number;
  reply_name?: string;
  reply_content?: string;
  reply_at?: string | null;
  images?: string[];
  is_active: boolean;
  is_imported?: boolean;
  created_at?: string | null;
  updated_at?: string | null;
}

export interface ProductReviewsListResponse {
  items: ProductReviewAdmin[];
  total: number;
  skip: number;
  limit: number;
}

export interface RatingGroupWithoutReviews {
  rating_group_id: number;
  level: number;
  category_id: number;
  category_name: string;
  category_path: string;
  full_slug: string;
}

export const adminProductReviewsAPI = {
  groupsWithoutReviews: () =>
    fetchAdmin<{ items: RatingGroupWithoutReviews[]; total: number }>(
      '/product-reviews/admin/groups-without-reviews',
    ),

  getList: (params?: { skip?: number; limit?: number; search_group?: string }) => {
    const sp = new URLSearchParams();
    sp.set('skip', String(params?.skip ?? 0));
    sp.set('limit', String(params?.limit ?? 10));
    if (params?.search_group) sp.set('search_group', params.search_group);
    return fetchAdmin<ProductReviewsListResponse>(`/product-reviews/admin/list?${sp.toString()}`);
  },

  update: (id: number, data: Partial<ProductReviewAdmin>) =>
    fetchAdmin<ProductReviewAdmin>(`/product-reviews/admin/${id}`, {
      method: 'PUT',
      body: JSON.stringify(data),
    }),

  delete: (id: number) =>
    fetchAdmin<{ message: string }>(`/product-reviews/admin/${id}`, { method: 'DELETE' }),

  deleteAll: () =>
    fetchAdmin<{ message: string; deleted: number }>('/product-reviews/admin/delete-all', {
      method: 'DELETE',
    }),

  importExcel: async (file: File) => {
    const token = getAdminToken();
    if (!token) throw new Error('Chưa đăng nhập admin');
    const form = new FormData();
    form.append('file', file);
    const url = `${getApiBaseUrl()}/product-reviews/admin/import/excel`;
    const res = await fetch(url, {
      method: 'POST',
      headers: { Authorization: `Bearer ${token}`, ...ngrokFetchHeaders() },
      body: form,
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(formatFastApiDetail(err?.detail ?? err) || 'Import thất bại');
    }
    return res.json();
  },

  downloadSampleExcel: async () => {
    const token = getAdminToken();
    if (!token) throw new Error('Chưa đăng nhập admin');
    const url = `${getApiBaseUrl()}/product-reviews/admin/export/sample`;
    const res = await fetch(url, {
      headers: { Authorization: `Bearer ${token}`, ...ngrokFetchHeaders() },
    });
    if (!res.ok) throw new Error('Không tải được file mẫu');
    const blob = await res.blob();
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = 'danh_gia_san_pham_mau.xlsx';
    a.click();
    URL.revokeObjectURL(a.href);
  },
};

export interface AdminLoyaltyTier {
  id: number;
  name: string;
  min_spend: number;
  discount_percent: number;
  description: string;
}

export const adminLoyaltyAPI = {
  getTiers: () => fetchAdmin<AdminLoyaltyTier[]>('/loyalty/tiers'),
  createTier: (data: Omit<AdminLoyaltyTier, 'id'>) =>
    fetchAdmin<AdminLoyaltyTier>('/loyalty/tiers', { method: 'POST', body: JSON.stringify(data) }),
  updateTier: (id: number, data: Partial<AdminLoyaltyTier>) =>
    fetchAdmin<AdminLoyaltyTier>(`/loyalty/tiers/${id}`, { method: 'PUT', body: JSON.stringify(data) }),
  deleteTier: (id: number) =>
    fetchAdmin<void>(`/loyalty/tiers/${id}`, { method: 'DELETE' }),
};

export interface AdminWelcomePromoSettings {
  code: string;
  name: string;
  description?: string | null;
  discount_percent: number;
  max_discount_amount: number;
  eligible_within_days?: number | null;
  show_days_remaining: boolean;
  is_active: boolean;
  first_order_only: boolean;
}

export interface AdminPromotionCode {
  id: number;
  code: string;
  name: string;
  description?: string | null;
  discount_percent: number;
  max_discount_amount?: number | null;
  first_order_only: boolean;
  stack_with_birthday: boolean;
  stack_with_loyalty: boolean;
  is_active: boolean;
  valid_from?: string | null;
  valid_to?: string | null;
  usage_limit?: number | null;
  per_user_limit: number;
  eligible_within_days?: number | null;
  grant_valid_days?: number | null;
  requires_wallet_grant: boolean;
  auto_grant_trigger: string;
  grants_count: number;
  usages_count: number;
  is_system_template: boolean;
  created_at?: string | null;
  updated_at?: string | null;
}

export type AdminPromotionCodeInput = {
  code: string;
  name: string;
  description?: string;
  discount_percent: number;
  max_discount_amount?: number | null;
  first_order_only?: boolean;
  stack_with_birthday?: boolean;
  stack_with_loyalty?: boolean;
  is_active?: boolean;
  valid_from?: string | null;
  valid_to?: string | null;
  usage_limit?: number | null;
  per_user_limit?: number;
  eligible_within_days?: number | null;
  grant_valid_days?: number | null;
  requires_wallet_grant?: boolean;
  auto_grant_trigger?: string;
  is_system_template?: boolean;
};

export const adminPromotionsAPI = {
  listPromotions: () =>
    fetchAdmin<{ items: AdminPromotionCode[] }>('/promotions/admin/promotions'),
  getPromotion: (id: number) =>
    fetchAdmin<AdminPromotionCode>(`/promotions/admin/promotions/${id}`),
  createPromotion: (data: AdminPromotionCodeInput) =>
    fetchAdmin<AdminPromotionCode>('/promotions/admin/promotions', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  updatePromotion: (id: number, data: Partial<AdminPromotionCodeInput>) =>
    fetchAdmin<AdminPromotionCode>(`/promotions/admin/promotions/${id}`, {
      method: 'PATCH',
      body: JSON.stringify(data),
    }),
  getWelcomeSettings: () => fetchAdmin<AdminWelcomePromoSettings>('/promotions/admin/welcome'),
  updateWelcomeSettings: (data: {
    name?: string;
    description?: string;
    discount_percent?: number;
    max_discount_amount?: number;
    eligible_within_days?: number;
    is_active?: boolean;
  }) =>
    fetchAdmin<AdminWelcomePromoSettings>('/promotions/admin/welcome', {
      method: 'PATCH',
      body: JSON.stringify(data),
    }),
  grantToUser: (data: {
    user_id: number;
    promo_code: string;
    expires_in_days?: number;
    message?: string;
    notify?: boolean;
  }) =>
    fetchAdmin<AdminUserGrantRow>('/promotions/admin/grant', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  grantComebackSegment: (inactive_days?: number) =>
    fetchAdmin<{ granted: number; skipped: number }>('/promotions/admin/grant-segment', {
      method: 'POST',
      body: JSON.stringify({ segment: 'comeback', inactive_days: inactive_days ?? 30 }),
    }),
  backfillWelcome: () =>
    fetchAdmin<{ granted: number; skipped: number }>('/promotions/admin/grant-segment', {
      method: 'POST',
      body: JSON.stringify({ segment: 'welcome_backfill' }),
    }),
  getReminders: (days = 30) =>
    fetchAdmin<AdminReminderOverview>(`/promotions/admin/reminders?days=${days}`),
  listUserGrants: (user_id: number) =>
    fetchAdmin<AdminUserGrantRow[]>(`/promotions/admin/grants?user_id=${user_id}`),
};

export type AdminReminderOverview = {
  days: number;
  preview: {
    enabled: boolean;
    planned: number;
    counts: Record<string, number>;
    sample: { flow: string; step: number; backlog: boolean; email: string }[];
  };
  stats: { flow: string; step: number; variant: string; sent: number; converted: number; rate: number }[];
};

export type AdminNewsletterSubscriber = {
  id: number;
  email: string;
  user_id?: number | null;
  user_full_name?: string | null;
  subscriber_name?: string | null;
  gender?: string | null;
  birthday?: string | null;
  phone?: string | null;
  email_original?: string | null;
  source: string;
  is_active: boolean;
  subscribed_at?: string | null;
  unsubscribed_at?: string | null;
  created_at?: string | null;
};

export type AdminNewsletterListResponse = {
  items: AdminNewsletterSubscriber[];
  total: number;
  skip: number;
  limit: number;
  active_total: number;
};

export const adminNewsletterAPI = {
  list: (params?: {
    skip?: number;
    limit?: number;
    q?: string;
    active_only?: boolean | null;
  }) => {
    const qs = new URLSearchParams();
    const skip = params?.skip ?? 0;
    const limit = params?.limit ?? 50;
    qs.set('skip', String(skip));
    qs.set('limit', String(limit));
    if (params?.q?.trim()) qs.set('q', params.q.trim());
    if (params?.active_only === true) qs.set('active_only', 'true');
    if (params?.active_only === false) qs.set('active_only', 'false');
    return fetchAdmin<AdminNewsletterListResponse>(`/newsletter/admin/subscribers?${qs.toString()}`);
  },

  exportCsv: async (params?: { q?: string; active_only?: boolean | null }) => {
    const token = getAdminToken();
    if (!token) throw new Error('Chưa đăng nhập admin');
    const qs = new URLSearchParams();
    if (params?.q?.trim()) qs.set('q', params.q.trim());
    if (params?.active_only === true) qs.set('active_only', 'true');
    if (params?.active_only === false) qs.set('active_only', 'false');
    const query = qs.toString();
    const url = `${getApiBaseUrl()}/newsletter/admin/subscribers/export.csv${query ? `?${query}` : ''}`;
    const res = await fetch(url, {
      headers: { Authorization: `Bearer ${token}`, ...ngrokFetchHeaders() },
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(formatFastApiDetail((err as { detail?: unknown }).detail) || 'Tải CSV thất bại');
    }
    const blob = await res.blob();
    const cd = res.headers.get('Content-Disposition');
    let filename = `newsletter_subscribers_${new Date().toISOString().slice(0, 10)}.csv`;
    const m = cd && /filename="?([^";]+)"?/i.exec(cd);
    if (m?.[1]) filename = m[1].trim();
    await triggerBlobDownloadPreferred(blob, filename);
  },

  importText: (emails_text: string, source = 'import') =>
    fetchAdmin<AdminNewsletterImportResponse>('/newsletter/admin/import-text', {
      method: 'POST',
      body: JSON.stringify({ emails_text, source }),
    }),

  importFile: async (file: File, source = 'import') => {
    const token = getAdminToken();
    if (!token) throw new Error('Chưa đăng nhập admin');
    const qs = new URLSearchParams();
    if (source.trim()) qs.set('source', source.trim());
    const query = qs.toString();
    const url = `${getApiBaseUrl()}/newsletter/admin/import-file${query ? `?${query}` : ''}`;
    const fd = new FormData();
    fd.append('file', file);
    const res = await fetch(url, {
      method: 'POST',
      headers: { Authorization: `Bearer ${token}`, ...ngrokFetchHeaders() },
      body: fd,
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(formatFastApiDetail((err as { detail?: unknown }).detail) || 'Import thất bại');
    }
    return res.json() as Promise<AdminNewsletterImportResponse>;
  },

  sendCampaign: (payload: {
    subject: string;
    message: string;
    test_email?: string;
  }) =>
    fetchAdmin<AdminNewsletterCampaignResponse>('/newsletter/admin/send-campaign', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  getCampaignStatus: () =>
    fetchAdmin<{ status: string; sent?: number; failed?: number; deferred_quota?: number; subject?: string }>(
      '/newsletter/admin/campaign-status',
    ),
};

export type AdminEmailSendManagement = {
  warmup_enabled: boolean;
  start_limit: number;
  daily_increment: number;
  max_limit: number | null;
  birthday_cron_enabled: boolean;
  warmup_day: number;
  warmup_started_at: string | null;
  daily_limit: number | null;
  daily_sent_total: number;
  daily_birthday_sent: number;
  daily_marketing_sent: number;
  remaining_today: number | null;
  birthday_pending_today: number;
  birthday_sent_all_time: number;
  birthday_send_days_before: number;
  recent_days: Array<{ date: string; birthday_sent: number }>;
  recent_sent: Array<{
    id: number;
    sent_at: string;
    recipient_email: string;
    user_id: number;
    user_name: string | null;
    birthday_date: string;
    campaign_key: string;
  }>;
};

export const adminEmailManagementAPI = {
  getOverview: () => fetchAdmin<AdminEmailSendManagement>('/newsletter/admin/email-management'),

  updateWarmupSettings: (payload: {
    warmup_enabled: boolean;
    start_limit: number;
    daily_increment: number;
    max_limit?: number | null;
    birthday_cron_enabled: boolean;
  }) =>
    fetchAdmin<AdminEmailSendManagement>('/newsletter/admin/warmup-settings', {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),

  runBirthdayBatch: () =>
    fetchAdmin<{
      ok: boolean;
      message: string;
      sent?: number;
      skipped?: number;
      failed?: number;
      deferred_quota?: number;
    }>('/newsletter/admin/run-birthday-batch', { method: 'POST' }),
};

export type AdminNewsletterImportResponse = {
  created: number;
  reactivated: number;
  skipped_active: number;
  updated_profile?: number;
  invalid: number;
  corrected?: number;
  duplicate_in_file?: number;
  total_input: number;
  parsed: number;
  corrections?: Array<{
    row: number;
    original: string;
    fixed: string;
    fixes: string[];
  }>;
  invalid_rows?: Array<{
    row: number;
    email: string;
    reason: string;
  }>;
};

export type AdminNewsletterCampaignResponse = {
  ok: boolean;
  mode: string;
  recipient_count: number;
  sent: number;
  failed: number;
  message: string;
};

export type AdminSaleCalendarSettings = {
  enabled: boolean;
  teaser_days: number;
  schedule_mode: 'auto' | 'scheduled' | 'manual';
  scheduled_sale_date?: string | null;
  scheduled_discount_percent?: number | null;
  manual_sale_date?: string | null;
  manual_discount_percent?: number | null;
  warehouse_clearance_enabled?: boolean;
  warehouse_clearance_discount_percent?: number | null;
  flash_sale_enabled?: boolean;
  month_rules: Array<{
    month: number;
    enabled: boolean;
    discount_percent_override: number | null;
    default_discount_percent: number;
  }>;
  upcoming: Array<{
    event_date: string;
    event_label: string;
    discount_percent: number;
    teaser_start: string;
    active_start: string;
    active_end: string;
    month_parity: string;
  }>;
  current: import('@/types/api').SiteSaleCalendarState;
};

export const adminSaleCalendarAPI = {
  getSettings: () => fetchAdmin<AdminSaleCalendarSettings>('/sale-calendar/admin/settings'),
  updateSettings: (data: {
    enabled?: boolean;
    teaser_days?: number;
    schedule_mode?: 'auto' | 'scheduled' | 'manual';
    scheduled_sale_date?: string | null;
    scheduled_discount_percent?: number | null;
    manual_sale_date?: string | null;
    manual_discount_percent?: number | null;
    clear_scheduled?: boolean;
    clear_manual?: boolean;
    warehouse_clearance_enabled?: boolean;
    warehouse_clearance_discount_percent?: number | null;
    flash_sale_enabled?: boolean;
  }) =>
    fetchAdmin<AdminSaleCalendarSettings>('/sale-calendar/admin/settings', {
      method: 'PATCH',
      body: JSON.stringify(data),
    }),
  updateMonthRule: (data: {
    month: number;
    enabled?: boolean;
    discount_percent_override?: number | null;
  }) =>
    fetchAdmin<AdminSaleCalendarSettings['month_rules'][number]>('/sale-calendar/admin/month-rules', {
      method: 'PATCH',
      body: JSON.stringify(data),
    }),
};

export type AdminMarketingBannerKind = 'sale' | 'birthday' | 'warehouse' | 'holiday';

export type AdminMarketingBannerAsset = {
  id: number;
  kind: AdminMarketingBannerKind;
  campaign_key: string;
  date_key: string;
  discount_percent: number;
  image_url?: string | null;
  aspect_ratio: string;
  image_width?: number | null;
  image_height?: number | null;
  prompt: string;
  provider: string;
  model: string;
  status: 'generating' | 'ready' | 'failed';
  error_message?: string | null;
  version: number;
  is_active: boolean;
  generated_at?: string | null;
  created_at?: string | null;
};

export type AdminMarketingIconAsset = {
  id: number;
  kind: 'sale';
  campaign_key: string;
  date_key: string;
  discount_percent: number;
  image_url?: string | null;
  source_image_url?: string | null;
  aspect_ratio: string;
  image_width?: number | null;
  image_height?: number | null;
  prompt: string;
  provider: string;
  model: string;
  status: 'generating' | 'ready' | 'failed';
  error_message?: string | null;
  version: number;
  is_active: boolean;
  generated_at?: string | null;
  created_at?: string | null;
};

export const adminMarketingIconAPI = {
  list: () => fetchAdmin<{ items: AdminMarketingIconAsset[] }>('/marketing-icons/admin/assets'),
  regenerate: (data: { day: number; month: number }) =>
    fetchAdmin<{ accepted: boolean; message: string }>('/marketing-icons/admin/regenerate', {
      method: 'POST',
      body: JSON.stringify({ kind: 'sale', ...data }),
    }),
  activate: (assetId: number) =>
    fetchAdmin<AdminMarketingIconAsset>(`/marketing-icons/admin/assets/${assetId}/activate`, {
      method: 'POST',
    }),
};

export const adminMarketingBannerAPI = {
  list: (kind?: AdminMarketingBannerKind) =>
    fetchAdmin<{ items: AdminMarketingBannerAsset[] }>(
      `/marketing-banners/admin/assets${kind ? `?kind=${kind}` : ''}`,
    ),
  regenerate: (data: {
    kind: AdminMarketingBannerKind;
    day?: number;
    month?: number;
    discount_percent?: number;
    code?: string;
  }) =>
    fetchAdmin<{ accepted: boolean; message: string }>('/marketing-banners/admin/regenerate', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  regenerateHolidays: (force?: boolean) =>
    fetchAdmin<{ accepted: boolean; message: string }>('/marketing-banners/admin/regenerate-holidays', {
      method: 'POST',
      body: JSON.stringify({ force: Boolean(force) }),
    }),
  activate: (assetId: number) =>
    fetchAdmin<AdminMarketingBannerAsset>(
      `/marketing-banners/admin/assets/${assetId}/activate`,
      { method: 'POST' },
    ),
};

export interface AdminUserGrantRow {
  id: number;
  user_id: number;
  code: string;
  name: string;
  status: string;
  source: string;
  granted_at?: string | null;
  expires_at?: string | null;
}

export interface AdminWalletWithdrawal {
  id: number;
  user_id: number;
  amount: number;
  bank_name: string;
  bank_account: string;
  account_holder: string;
  status: string;
  admin_note?: string | null;
  created_at: string;
  processed_at?: string | null;
}

export interface AdminAffiliateCommission {
  id: number;
  referrer_user_id: number;
  buyer_user_id?: number | null;
  order_id: number;
  order_base_amount: number;
  commission_percent: number;
  commission_amount: number;
  status: string;
  created_at: string;
  confirmed_at?: string | null;
}

export interface AdminAffiliateSettings {
  id: number;
  enabled: boolean;
  commission_percent: number;
  min_withdrawal: number;
  ref_cookie_days: number;
  commission_policy?: string | null;
  updated_by?: number | null;
  updated_at?: string | null;
}

export interface AdminAffiliateApplication {
  id: number;
  user_id: number;
  user_email?: string | null;
  status: string;
  social_links: string[];
  note?: string | null;
  admin_note?: string | null;
  reviewed_by?: number | null;
  submitted_at: string;
  reviewed_at?: string | null;
  updated_at?: string | null;
}

export const adminAffiliateAPI = {
  getSettings: () => fetchAdmin<AdminAffiliateSettings>('/affiliate/admin/settings'),
  updateSettings: (data: Omit<AdminAffiliateSettings, 'id' | 'updated_by' | 'updated_at'>) =>
    fetchAdmin<AdminAffiliateSettings>('/affiliate/admin/settings', {
      method: 'PUT',
      body: JSON.stringify(data),
    }),
  listCommissions: (status?: string) => {
    const q = status ? `?status=${encodeURIComponent(status)}` : '';
    return fetchAdmin<AdminAffiliateCommission[]>(`/affiliate/admin/commissions${q}`);
  },
  listApplications: (status?: string) => {
    const q = status ? `?status=${encodeURIComponent(status)}` : '';
    return fetchAdmin<AdminAffiliateApplication[]>(`/affiliate/admin/applications${q}`);
  },
  approveApplication: (id: number, admin_note?: string) =>
    fetchAdmin<AdminAffiliateApplication>(`/affiliate/admin/applications/${id}/approve`, {
      method: 'POST',
      body: JSON.stringify({ admin_note: admin_note ?? null }),
    }),
  rejectApplication: (id: number, admin_note?: string) =>
    fetchAdmin<AdminAffiliateApplication>(`/affiliate/admin/applications/${id}/reject`, {
      method: 'POST',
      body: JSON.stringify({ admin_note: admin_note ?? null }),
    }),
  listWithdrawals: (status?: string) => {
    const q = status ? `?status=${encodeURIComponent(status)}` : '';
    return fetchAdmin<AdminWalletWithdrawal[]>(`/affiliate/admin/withdrawals${q}`);
  },
  approveWithdrawal: (id: number) =>
    fetchAdmin<AdminWalletWithdrawal>(`/affiliate/admin/withdrawals/${id}/approve`, { method: 'POST' }),
  rejectWithdrawal: (id: number, admin_note?: string) =>
    fetchAdmin<AdminWalletWithdrawal>(`/affiliate/admin/withdrawals/${id}/reject`, {
      method: 'POST',
      body: JSON.stringify({ admin_note: admin_note ?? null }),
    }),
};

export type EmsShippingSyncStatus =
  | 'matched'
  | 'in_progress'
  | 'mismatch'
  | 'unlinked'
  | 'order_not_found'
  | 'ems_not_found'
  | 'parse_error'
  | 'pending';

export interface EmsShippingImportRow {
  id?: number | null;
  row_number: number;
  reference_code: string;
  recipient_label: string;
  order_code?: string | null;
  order_id?: number | null;
  order_status?: string | null;
  current_step_key?: string | null;
  tracking_number_saved?: string | null;
  ems_tracking_code?: string | null;
  ems_reference_code?: string | null;
  ems_status?: string | null;
  ems_phase?: string | null;
  sync_status: EmsShippingSyncStatus;
  sync_message: string;
    ems_error?: string | null;
    cod_amount?: number | null;
    cod_original_amount?: number | null;
    cod_edited_at?: string | null;
    cod_edit_note?: string | null;
    cod_paid_amount?: number | null;
  cod_paid_date?: string | null;
  cod_settlement_status?: string | null;
  cod_settlement_message?: string | null;
  cod_unpaid_reason?: string | null;
  ems_delivered_at?: string | null;
  cod_manual_confirmed_at?: string | null;
  /** Hiện ô lý do khi giao OK mà EMS chưa trả COD. */
  cod_unpaid_note_enabled?: boolean;
  /** Đủ 1 tháng, đã lưu lý do — được xác nhận thủ công. */
  cod_manual_confirm_eligible?: boolean;
  cod_manual_confirm_hint?: string | null;
  freight_amount?: number | null;
  freight_settled_at?: string | null;
  freight_settlement_status?: string | null;
  freight_settlement_message?: string | null;
  freight_high_fee_warning?: string | null;
  /** Đơn hoàn chưa trả shop | Đơn hoàn đã trả shop */
  return_to_shop_label?: string | null;
}

export interface EmsShippingListPagination {
  skip: number;
  limit: number;
  total: number;
  filtered_total: number;
  search?: string | null;
}

export type EmsShippingImportAction = 'created' | 'updated';

export interface EmsShippingImportReportRow extends EmsShippingImportRow {
  import_action?: EmsShippingImportAction | null;
}

export interface EmsShippingImportReport {
  order_count: number;
  total_cod_amount: number;
  created: number;
  updated: number;
  skipped_no_reference: number;
  orders_synced: number;
  rows: EmsShippingImportReportRow[];
}

export interface EmsShippingImportBatch {
  id: number;
  source_filename?: string | null;
  created_at?: string | null;
  file_rows_processed: number;
  order_count: number;
  created_count: number;
  updated_count: number;
  skipped_no_reference_count: number;
  orders_synced_count: number;
  total_cod_amount: number;
  import_report: EmsShippingImportReport;
}

export interface EmsShippingImportBatchesResult {
  ok: boolean;
  batches: EmsShippingImportBatch[];
  import_batch?: EmsShippingImportBatch | null;
}

export interface EmsShippingImportResult {
  ok: boolean;
  warnings: string[];
  summary: {
    total_rows: number;
    matched: number;
    in_progress: number;
    mismatch: number;
    unlinked?: number;
    order_not_found: number;
    ems_not_found: number;
    parse_error: number;
    total_cod_amount?: number;
    breakdown?: Array<{ key: string; count: number; cod_total: number }>;
  };
  import_stats?: {
    file_rows_processed: number;
    created: number;
    updated: number;
    skipped_no_reference: number;
    orders_synced: number;
  } | null;
  import_report?: EmsShippingImportReport | null;
  import_batch?: EmsShippingImportBatch | null;
  batches?: EmsShippingImportBatch[];
  tracking_refresh_job_id?: string | null;
  pagination?: EmsShippingListPagination | null;
  rows: EmsShippingImportRow[];
}

export interface EmsTrackingRefreshJob {
  job_id: string;
  status: 'queued' | 'running' | 'completed' | 'failed';
  source?: string | null;
  total: number;
  processed: number;
  ok: number;
  errors: number;
  message: string;
  created_at?: string | null;
  updated_at?: string | null;
  started_at?: string | null;
  finished_at?: string | null;
  seconds_since_update?: number | null;
  is_stale?: boolean;
  resume_ok?: boolean | null;
  resume_message?: string | null;
}

export type EmsShippingListParams = {
  skip?: number;
  limit?: number;
  sync_status?: string;
  q?: string;
};

export const adminShippingAPI = {
  listEmsRecords: (params: EmsShippingListParams = {}) => {
    const qs = new URLSearchParams();
    if (params.skip != null && params.skip > 0) qs.set('skip', String(params.skip));
    if (params.limit != null) qs.set('limit', String(params.limit));
    if (params.sync_status && params.sync_status !== 'all') qs.set('sync_status', params.sync_status);
    if (params.q?.trim()) qs.set('q', params.q.trim());
    const query = qs.toString();
    return fetchAdmin<EmsShippingImportResult>(
      `/orders/admin/shipping/ems-records${query ? `?${query}` : ''}`,
    );
  },

  getOperationsStats: () =>
    fetchAdmin<EmsShippingOperationsStats>('/orders/admin/shipping/operations-stats'),

  getTimelineStats: async (params: EmsShippingTimelineParams = {}) => {
    const qs = new URLSearchParams();
    if (params.granularity) qs.set('granularity', params.granularity);
    if (params.limit != null) qs.set('limit', String(params.limit));
    if (params.date_from) qs.set('date_from', params.date_from);
    if (params.date_to) qs.set('date_to', params.date_to);
    if (params.preset) qs.set('preset', params.preset);
    if (params.year != null) qs.set('year', String(params.year));
    const data = await fetchAdmin<EmsShippingTimelineStats>(
      `/orders/admin/shipping/operations-stats/timeline?${qs.toString()}`,
    );
    if (!Array.isArray(data.items) || typeof data.granularity !== 'string') {
      throw new Error(
        'Backend chưa cập nhật API thống kê timeline. Restart FastAPI (port 8001) rồi thử lại.',
      );
    }
    return data;
  },

  getReceivedTimelineStats: async (params: EmsShippingTimelineParams = {}) => {
    const qs = new URLSearchParams();
    if (params.granularity) qs.set('granularity', params.granularity);
    if (params.limit != null) qs.set('limit', String(params.limit));
    if (params.date_from) qs.set('date_from', params.date_from);
    if (params.date_to) qs.set('date_to', params.date_to);
    if (params.preset) qs.set('preset', params.preset);
    if (params.year != null) qs.set('year', String(params.year));
    const data = await fetchAdmin<EmsShippingReceivedTimelineStats>(
      `/orders/admin/shipping/operations-stats/received-timeline?${qs.toString()}`,
    );
    if (!Array.isArray(data.items) || typeof data.granularity !== 'string') {
      throw new Error(
        'Backend chưa cập nhật API thống kê thực nhận. Restart FastAPI (port 8001) rồi thử lại.',
      );
    }
    return data;
  },

  listOperationsRecords: (params: { bucket: string; skip?: number; limit?: number }) => {
    const qs = new URLSearchParams();
    qs.set('bucket', params.bucket);
    if (params.skip != null && params.skip > 0) qs.set('skip', String(params.skip));
    if (params.limit != null) qs.set('limit', String(params.limit));
    return fetchAdmin<EmsShippingOperationsRecords>(
      `/orders/admin/shipping/operations-stats/records?${qs.toString()}`,
    );
  },

  listTimelineRecords: (params: EmsShippingTimelineRecordsParams) => {
    const qs = new URLSearchParams();
    qs.set('bucket', params.bucket);
    if (params.granularity) qs.set('granularity', params.granularity);
    if (params.period_key) qs.set('period_key', params.period_key);
    if (params.date_from) qs.set('date_from', params.date_from);
    if (params.date_to) qs.set('date_to', params.date_to);
    if (params.preset) qs.set('preset', params.preset);
    if (params.year != null) qs.set('year', String(params.year));
    if (params.skip != null && params.skip > 0) qs.set('skip', String(params.skip));
    if (params.limit != null) qs.set('limit', String(params.limit));
    return fetchAdmin<EmsShippingOperationsRecords>(
      `/orders/admin/shipping/operations-stats/timeline/records?${qs.toString()}`,
    );
  },

  listReceivedTimelineRecords: (params: EmsShippingTimelineRecordsParams) => {
    const qs = new URLSearchParams();
    qs.set('bucket', params.bucket);
    if (params.granularity) qs.set('granularity', params.granularity);
    if (params.period_key) qs.set('period_key', params.period_key);
    if (params.date_from) qs.set('date_from', params.date_from);
    if (params.date_to) qs.set('date_to', params.date_to);
    if (params.preset) qs.set('preset', params.preset);
    if (params.year != null) qs.set('year', String(params.year));
    if (params.skip != null && params.skip > 0) qs.set('skip', String(params.skip));
    if (params.limit != null) qs.set('limit', String(params.limit));
    return fetchAdmin<EmsShippingOperationsRecords>(
      `/orders/admin/shipping/operations-stats/received-timeline/records?${qs.toString()}`,
    );
  },

  listEmsImportBatches: (limit = 30) =>
    fetchAdmin<EmsShippingImportBatchesResult>(
      `/orders/admin/shipping/ems-import-batches?limit=${encodeURIComponent(String(limit))}`,
    ),

  downloadEmsImportSample: () =>
    downloadAdminGetXlsx('/orders/admin/shipping/ems-import/sample', 'file_gui_ems_mau.xlsx'),

  importEmsExcel: async (file: File): Promise<EmsShippingImportResult> => {
    const token = getAdminToken();
    if (!token) throw new Error('Chưa đăng nhập admin');
    const form = new FormData();
    form.append('file', file);
    const url = `${getApiBaseUrl()}/orders/admin/shipping/ems-import`;
    const res = await fetch(url, {
      method: 'POST',
      headers: { Authorization: `Bearer ${token}`, ...ngrokFetchHeaders() },
      body: form,
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(formatFastApiDetail(err?.detail ?? err) || 'Import EMS thất bại');
    }
    return res.json();
  },

  deleteEmsRecords: (ids: number[]) =>
    fetchAdmin<{ ok: boolean; deleted: number }>('/orders/admin/shipping/ems-records', {
      method: 'DELETE',
      body: JSON.stringify({ ids }),
    }),

  getEmsTrackingRefreshJob: (jobId: string) =>
    fetchAdmin<EmsTrackingRefreshJob>(`/orders/admin/shipping/ems-tracking-refresh/job/${encodeURIComponent(jobId)}`),

  resumeEmsTrackingRefreshJob: (jobId: string) =>
    fetchAdmin<EmsTrackingRefreshJob>(
      `/orders/admin/shipping/ems-tracking-refresh/resume/${encodeURIComponent(jobId)}`,
      { method: 'POST' },
    ),

  getActiveEmsTrackingRefreshJob: async (): Promise<EmsTrackingRefreshJob | null> => {
    try {
      const res = await fetchAdmin<{ active: boolean; job: EmsTrackingRefreshJob | null }>(
        '/orders/admin/shipping/ems-tracking-refresh/active',
      );
      if (res && typeof res === 'object' && 'active' in res) {
        return res.active && res.job?.job_id ? res.job : null;
      }
      return (res as EmsTrackingRefreshJob)?.job_id ? (res as EmsTrackingRefreshJob) : null;
    } catch {
      return null;
    }
  },

  enqueueEmsTrackingRefresh: (payload: {
    ids?: number[];
    q?: string;
    sync_status?: string;
    non_terminal_only?: boolean;
  }) =>
    fetchAdmin<{ ok: boolean; job_id?: string | null; queued: number; message: string }>(
      '/orders/admin/shipping/ems-tracking-refresh',
      { method: 'POST', body: JSON.stringify(payload) },
    ),

  previewShopReturns: (payload: { text?: string; order_codes?: string[] }) =>
    fetchAdmin<ShopReturnConfirmResult>('/orders/admin/shipping/shop-return-preview', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  confirmShopReturns: (payload: { text?: string; order_codes?: string[]; note?: string }) =>
    fetchAdmin<ShopReturnConfirmResult>('/orders/admin/shipping/shop-return-confirm', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  resolveReturnWarehouseSku: (code: string) =>
    fetchAdmin<ResolveReturnWarehouseSkuResult>(
      `/orders/admin/shipping/resolve-return-warehouse-sku?code=${encodeURIComponent(code.trim())}`,
    ),

  returnWarehouseLookup: (sku: string) =>
    fetchAdmin<ReturnWarehouseLookupResult>(
      `/orders/admin/shipping/return-warehouse-lookup?sku=${encodeURIComponent(sku.trim())}`,
    ),

  returnWarehouseIntake: (payload: {
    sku: string;
    warehouse_product_id?: string | null;
    color?: string | null;
    color_label?: string | null;
    color_index?: number | null;
    color_image?: string | null;
    size?: string;
    quantity: number;
    note?: string;
    chinese_name?: string | null;
    price?: number | null;
  }) =>
    fetchAdmin<ReturnWarehouseIntakeResult>('/orders/admin/shipping/return-warehouse-intake', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  publishReturnWarehouseParent: (payload: {
    base_sku: string;
    chinese_name: string;
    price: number;
    size: string;
    color_image?: string | null;
    color_name?: string;
  }) =>
    fetchAdmin<ReturnWarehousePublishParentResult>(
      '/orders/admin/shipping/return-warehouse-publish-parent',
      {
        method: 'POST',
        body: JSON.stringify(payload),
      },
    ),

  downloadShopReturnConfirmSample: () =>
    downloadAdminGetXlsx(
      '/orders/admin/shipping/shop-return-confirm-import/sample',
      'xac_nhan_don_hoan_mau.xlsx',
    ),

  confirmShopReturnsExcel: async (file: File, note?: string): Promise<ShopReturnConfirmResult> => {
    const token = getAdminToken();
    if (!token) throw new Error('Chưa đăng nhập admin');
    const form = new FormData();
    form.append('file', file);
    if (note?.trim()) form.append('note', note.trim());
    const url = `${getApiBaseUrl()}/orders/admin/shipping/shop-return-confirm-import`;
    const res = await fetch(url, {
      method: 'POST',
      headers: { Authorization: `Bearer ${token}`, ...ngrokFetchHeaders() },
      body: form,
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(formatFastApiDetail(err?.detail ?? err) || 'Import xác nhận hoàn thất bại');
    }
    return res.json();
  },
};

export type ReturnWarehouseColorOption = {
  key: string;
  name: string;
  image?: string | null;
  color_index?: number | null;
};

export type ReturnWarehouseVariantRow = {
  product_id: string;
  color?: string | null;
  size?: string | null;
  available: number;
  is_active: boolean;
  price: number;
};

export type ResolveReturnWarehouseSkuResult = {
  ok: boolean;
  sku?: string | null;
  order_code?: string | null;
  source?: string | null;
  message?: string | null;
};

export type ReturnWarehouseLookupResult = {
  ok: boolean;
  base_sku: string;
  input: string;
  has_parent: boolean;
  needs_parent_publish?: boolean;
  listing_source?: {
    platform: string;
    listing_prefix: string;
    offer_id: string;
    link_default: string;
    origin: string;
  } | null;
  parent?: {
    id: number;
    product_id: string;
    name: string;
    price: number;
    slug?: string | null;
    chinese_name?: string | null;
    category?: string | null;
    subcategory?: string | null;
    sub_subcategory?: string | null;
    link_default?: string | null;
    main_image?: string | null;
    listing_prefix_matched?: boolean;
  } | null;
  colors: ReturnWarehouseColorOption[];
  sizes: string[];
  variants: ReturnWarehouseVariantRow[];
  warehouse_row_count: number;
  warehouse_product_id?: string | null;
  parsed_size?: string | null;
  parsed_color_key?: string | null;
  parsed_color_image_index?: number | null;
};

export type ReturnWarehousePublishParentResult = {
  ok: boolean;
  product_id: string;
  name: string;
  slug?: string | null;
  category?: string | null;
  subcategory?: string | null;
  sub_subcategory?: string | null;
  link_default?: string | null;
  warnings?: string[];
  message: string;
};

export type ReturnWarehouseIntakeResult = {
  ok: boolean;
  action: 'created' | 'updated' | string;
  product_id: string;
  slug?: string | null;
  available_before: number;
  available_after: number;
  quantity_added: number;
  message: string;
};

export type ShopReturnConfirmRowStatus =
  | 'confirmed'
  | 'ready_to_confirm'
  | 'not_found'
  | 'invalid_code'
  | 'already_returned'
  | 'invalid_status'
  | 'ems_not_return'
  | 'ems_not_linked'
  | 'duplicate'
  | 'order_not_found';

export interface ShopReturnConfirmRow {
  row_number: number;
  raw: string;
  order_code?: string | null;
  order_id?: number | null;
  status: ShopReturnConfirmRowStatus;
  message: string;
  ems_status?: string | null;
  ems_phase?: string | null;
  ems_tracking_code?: string | null;
  order_status?: string | null;
  can_confirm?: boolean;
  can_show_warehouse?: boolean;
  warehouse_sku?: string | null;
  ems_record_id?: number | null;
}

export interface ShopReturnConfirmResult {
  ok: boolean;
  preview?: boolean;
  source: string;
  total_rows: number;
  confirmed_count: number;
  confirmable_count?: number;
  warehouse_eligible_count?: number;
  error_count: number;
  not_found_count: number;
  invalid_code_count: number;
  already_returned_count: number;
  invalid_status_count: number;
  duplicate_count: number;
  ems_not_return_count?: number;
  ems_not_linked_count?: number;
  rows: ShopReturnConfirmRow[];
  warnings: string[];
}

export interface EmsShippingOperationsStats {
  total_ems_records: number;
  total_with_cod: number;
  in_transit_count: number;
  delivered_count: number;
  returned_count: number;
  return_shop_received_count?: number;
  pending_status_count: number;
  cod_in_transit_unpaid_count: number;
  cod_delivered_unpaid_count: number;
  cod_paid_count: number;
  cod_manual_confirmed_count?: number;
  cod_manual_confirmed_total?: number;
  cod_edited_count?: number;
  cod_edited_total?: number;
  cod_returned_unpaid_count: number;
  cod_pending_unpaid_count: number;
  cod_in_transit_unpaid_total: number;
  cod_delivered_unpaid_total: number;
  cod_paid_total: number;
  cod_returned_unpaid_total?: number;
  cod_pending_unpaid_total?: number;
  total_cod_sum?: number;
  total_cod_amount?: number;
  in_transit_cod_total?: number;
  delivered_cod_total?: number;
  returned_cod_total?: number;
  return_shop_received_cod_total?: number;
  pending_cod_total?: number;
  shop_linked_count: number;
  shop_return_received_count: number;
  freight_unsettled_count: number;
  shop_shipping_orders: number;
  shop_delivered_orders: number;
  shop_returned_orders: number;
  /** @deprecated legacy aliases */
  shipping_orders: number;
  delivered_success_orders: number;
  returned_orders: number;
  cod_success_unpaid_count: number;
  cod_success_unpaid_total: number;
  cod_success_paid_count: number;
  cod_success_paid_total: number;
  shipping_cod_unpaid_count: number;
}

export type EmsShippingTimelineGranularity = 'year' | 'month' | 'week' | 'day';

export type EmsShippingTimelinePreset = 'this_week' | 'last_week' | 'this_month' | 'last_month';

export interface EmsShippingTimelineParams {
  granularity?: EmsShippingTimelineGranularity;
  limit?: number;
  date_from?: string;
  date_to?: string;
  preset?: EmsShippingTimelinePreset;
  year?: number;
}

export interface EmsShippingTimelineItem {
  period_key: string;
  period_label: string;
  period_start: string;
  period_end: string;
  total: number;
  in_transit_count: number;
  delivered_count: number;
  returned_count: number;
  return_shop_received_count?: number;
  pending_status_count: number;
  total_cod_sum?: number;
  in_transit_cod_total?: number;
  delivered_cod_total?: number;
  returned_cod_total?: number;
  return_shop_received_cod_total?: number;
  pending_cod_total?: number;
  total_with_cod: number;
  cod_in_transit_unpaid_count?: number;
  cod_in_transit_unpaid_total?: number;
  cod_delivered_unpaid_count: number;
  cod_delivered_unpaid_total: number;
  cod_returned_unpaid_count?: number;
  cod_returned_unpaid_total?: number;
  cod_paid_count: number;
  total_cod_amount: number;
  cod_paid_total: number;
}

export interface EmsShippingTimelineStats {
  granularity: EmsShippingTimelineGranularity;
  timezone: string;
  date_field: string;
  limit: number;
  filter_from?: string | null;
  filter_to?: string | null;
  filter_label?: string | null;
  preset?: string | null;
  year?: number | null;
  available_years: number[];
  items: EmsShippingTimelineItem[];
  totals: Pick<
    EmsShippingTimelineItem,
    | 'total'
    | 'in_transit_count'
    | 'delivered_count'
    | 'returned_count'
    | 'return_shop_received_count'
    | 'pending_status_count'
    | 'total_cod_sum'
    | 'in_transit_cod_total'
    | 'delivered_cod_total'
    | 'returned_cod_total'
    | 'return_shop_received_cod_total'
    | 'pending_cod_total'
    | 'total_with_cod'
    | 'cod_in_transit_unpaid_count'
    | 'cod_in_transit_unpaid_total'
    | 'cod_delivered_unpaid_count'
    | 'cod_delivered_unpaid_total'
    | 'cod_returned_unpaid_count'
    | 'cod_returned_unpaid_total'
    | 'cod_paid_count'
    | 'total_cod_amount'
    | 'cod_paid_total'
  >;
}

export interface EmsShippingReceivedTimelineItem {
  period_key: string;
  period_label: string;
  period_start: string;
  period_end: string;
  cod_received_count: number;
  cod_received_total: number;
  return_received_count: number;
  return_received_cod_total: number;
}

export interface EmsShippingReceivedTimelineStats {
  granularity: EmsShippingTimelineGranularity;
  timezone: string;
  date_field: string;
  limit: number;
  filter_from?: string | null;
  filter_to?: string | null;
  filter_label?: string | null;
  preset?: string | null;
  year?: number | null;
  available_years: number[];
  items: EmsShippingReceivedTimelineItem[];
  totals: Pick<
    EmsShippingReceivedTimelineItem,
    | 'cod_received_count'
    | 'cod_received_total'
    | 'return_received_count'
    | 'return_received_cod_total'
  >;
}

export type OpsBucketKey =
  | 'total'
  | 'in_transit'
  | 'delivered'
  | 'returned'
  | 'pending'
  | 'has_cod'
  | 'cod_in_transit_unpaid'
  | 'cod_delivered_unpaid'
  | 'cod_paid'
  | 'cod_manual_confirmed'
  | 'cod_edited'
  | 'cod_received_in_period'
  | 'cod_returned_unpaid'
  | 'cod_pending_unpaid'
  | 'freight_unsettled'
  | 'shop_linked'
  | 'shop_return_received'
  | 'shop_shipping';

export type ReceivedOpsBucketKey = 'cod_received_in_period' | 'shop_return_received';

export interface EmsShippingOperationsRecords {
  ok: boolean;
  bucket: OpsBucketKey;
  bucket_label: string;
  period_key?: string | null;
  granularity?: string | null;
  pagination: EmsShippingListPagination;
  rows: EmsShippingImportRow[];
}

export type EmsShippingTimelineRecordsParams = {
  bucket: OpsBucketKey;
  granularity?: EmsShippingTimelineGranularity;
  period_key?: string;
  date_from?: string;
  date_to?: string;
  preset?: EmsShippingTimelinePreset;
  year?: number;
  skip?: number;
  limit?: number;
};

export type EmsCodReconcileStatus = 'matched' | 'amount_mismatch' | 'record_not_found' | 'parse_error';

export interface EmsCodSettlementRow {
  id?: number | null;
  batch_id?: number | null;
  row_number: number;
  ems_reference_code?: string | null;
  ems_tracking_code?: string | null;
  paid_amount?: number | null;
  ems_shipping_record_id?: number | null;
  db_cod_amount?: number | null;
  amount_difference?: number | null;
  reconcile_status: EmsCodReconcileStatus | string;
  reconcile_message: string;
}

export interface EmsCodSettlementImportResult {
  ok: boolean;
  warnings: string[];
  summary: {
    total_rows: number;
    matched: number;
    amount_mismatch: number;
    record_not_found: number;
    parse_error: number;
    total_paid_amount: number;
    total_db_cod_amount: number;
    total_amount_difference: number;
    breakdown?: Array<{ key: string; count: number; paid_total: number; db_cod_total: number }>;
  };
  import_batch?: {
    id: number;
    payment_date?: string | null;
    source_filename?: string | null;
    total_rows: number;
    matched_count: number;
    amount_mismatch_count: number;
    record_not_found_count: number;
    parse_error_count: number;
    total_paid_amount: number;
    total_db_cod_amount: number;
    total_amount_difference: number;
    rows: EmsCodSettlementRow[];
  } | null;
  batches: Array<{
    id: number;
    payment_date?: string | null;
    source_filename?: string | null;
    total_rows: number;
    matched_count: number;
    amount_mismatch_count: number;
    record_not_found_count: number;
    parse_error_count: number;
    total_paid_amount: number;
    total_db_cod_amount: number;
    total_amount_difference: number;
    created_at?: string | null;
    rows: EmsCodSettlementRow[];
  }>;
}

export const adminCodSettlementAPI = {
  listBatches: () =>
    fetchAdmin<EmsCodSettlementImportResult>('/orders/admin/shipping/cod-settlement-batches'),

  downloadImportSample: () =>
    downloadAdminGetXlsx(
      '/orders/admin/shipping/cod-settlement-import/sample',
      'doi_soat_cod_mau.xlsx',
    ),

  importExcel: async (file: File): Promise<EmsCodSettlementImportResult> => {
    const token = getAdminToken();
    if (!token) throw new Error('Chưa đăng nhập admin');
    const form = new FormData();
    form.append('file', file);
    const url = `${getApiBaseUrl()}/orders/admin/shipping/cod-settlement-import`;
    const res = await fetch(url, {
      method: 'POST',
      headers: { Authorization: `Bearer ${token}`, ...ngrokFetchHeaders() },
      body: form,
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(formatFastApiDetail(err?.detail ?? err) || 'Import đối soát COD thất bại');
    }
    return res.json();
  },

  confirmPaidInFull: (recordId: number) =>
    fetchAdmin<{ ok: boolean; row: EmsShippingImportRow }>('/orders/admin/shipping/cod-confirm-full', {
      method: 'POST',
      body: JSON.stringify({ record_id: recordId }),
    }),

  saveUnpaidReason: (recordId: number, reason: string) =>
    fetchAdmin<{ ok: boolean; row: EmsShippingImportRow }>('/orders/admin/shipping/cod-unpaid-reason', {
      method: 'POST',
      body: JSON.stringify({ record_id: recordId, reason }),
    }),

  confirmManualPaid: (recordId: number) =>
    fetchAdmin<{ ok: boolean; row: EmsShippingImportRow }>('/orders/admin/shipping/cod-manual-confirm', {
      method: 'POST',
      body: JSON.stringify({ record_id: recordId }),
    }),

  editCod: (recordId: number, codAmount: number, note = '') =>
    fetchAdmin<{ ok: boolean; row: EmsShippingImportRow }>('/orders/admin/shipping/cod-edit', {
      method: 'POST',
      body: JSON.stringify({ record_id: recordId, cod_amount: codAmount, note }),
    }),
};

export type EmsFreightReconcileStatus = 'settled' | 'already_settled' | 'record_not_found' | 'parse_error';

export interface EmsFreightSettlementRow {
  id?: number | null;
  batch_id?: number | null;
  row_number: number;
  ems_tracking_code?: string | null;
  freight_amount?: number | null;
  ems_shipping_record_id?: number | null;
  high_fee_warning?: string | null;
  reconcile_status: EmsFreightReconcileStatus | string;
  reconcile_message: string;
}

export interface EmsFreightSettlementImportResult {
  ok: boolean;
  warnings: string[];
  summary: {
    total_rows: number;
    settled: number;
    already_settled: number;
    record_not_found: number;
    parse_error: number;
    high_fee_warning_count: number;
    total_freight_amount: number;
    breakdown?: Array<{ key: string; count: number; freight_total: number }>;
  };
  import_batch?: {
    id: number;
    settlement_date?: string | null;
    source_filename?: string | null;
    total_rows: number;
    settled_count: number;
    record_not_found_count: number;
    already_settled_count: number;
    parse_error_count: number;
    high_fee_warning_count: number;
    total_freight_amount: number;
    rows: EmsFreightSettlementRow[];
  } | null;
  batches: Array<{
    id: number;
    settlement_date?: string | null;
    source_filename?: string | null;
    total_rows: number;
    settled_count: number;
    record_not_found_count: number;
    already_settled_count: number;
    parse_error_count: number;
    high_fee_warning_count: number;
    total_freight_amount: number;
    created_at?: string | null;
    rows: EmsFreightSettlementRow[];
  }>;
}

export const adminFreightSettlementAPI = {
  listBatches: () =>
    fetchAdmin<EmsFreightSettlementImportResult>('/orders/admin/shipping/freight-settlement-batches'),

  downloadImportSample: () =>
    downloadAdminGetXlsx(
      '/orders/admin/shipping/freight-settlement-import/sample',
      'doi_soat_cuoc_mau.xlsx',
    ),

  importExcel: async (file: File): Promise<EmsFreightSettlementImportResult> => {
    const token = getAdminToken();
    if (!token) throw new Error('Chưa đăng nhập admin');
    const form = new FormData();
    form.append('file', file);
    const url = `${getApiBaseUrl()}/orders/admin/shipping/freight-settlement-import`;
    const res = await fetch(url, {
      method: 'POST',
      headers: { Authorization: `Bearer ${token}`, ...ngrokFetchHeaders() },
      body: form,
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(formatFastApiDetail(err?.detail ?? err) || 'Import đối soát cước thất bại');
    }
    return res.json();
  },
};

export interface AdminLoginResponse {
  access_token?: string | null;
  token_type?: string;
  admin_id?: number;
  username?: string;
  role?: string | null;
  modules?: string[] | null;
  otp_required?: boolean;
  challenge_id?: string | null;
  message?: string | null;
}

export async function adminLogin(username: string, password: string): Promise<AdminLoginResponse> {
  const res = await fetch(`${getApiBaseUrl()}/admin/login`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...ngrokFetchHeaders() },
    body: JSON.stringify({ username, password }),
    credentials: 'include',
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    const msg = formatFastApiDetail((err as { detail?: unknown }).detail) || 'Đăng nhập thất bại';
    throw new Error(msg);
  }
  return res.json();
}

export async function adminLoginVerifyOtp(
  challengeId: string,
  otp: string,
  rememberDevice: boolean,
): Promise<AdminLoginResponse> {
  const res = await fetch(`${getApiBaseUrl()}/admin/login/verify-otp`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...ngrokFetchHeaders() },
    body: JSON.stringify({
      challenge_id: challengeId,
      otp,
      remember_device: rememberDevice,
    }),
    credentials: 'include',
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    const msg = formatFastApiDetail((err as { detail?: unknown }).detail) || 'Mã OTP không hợp lệ';
    throw new Error(msg);
  }
  return res.json();
}

export const adminStepUpAPI = {
  request: (resend = false) =>
    fetchAdmin<{
      challenge_id: string;
      expires_in_minutes: number;
      message: string;
      recipient_email?: string;
      reused?: boolean;
      resend_available_in_seconds?: number;
    }>('/admin/step-up/request', {
      method: 'POST',
      body: JSON.stringify({ resend }),
    }),
  verify: (challengeId: string, otp: string) =>
    fetchAdmin<{ expires_in_minutes: number; message: string; step_up_token?: string }>(
      '/admin/step-up/verify',
      {
        method: 'POST',
        body: JSON.stringify({ challenge_id: challengeId, otp, remember_device: false }),
      },
    ),
};

/* ============================================================================
 * Ladipage AI — landing page bán hàng tạo bởi Gemini (theo danh mục / sản phẩm)
 * ========================================================================== */

export type LadipageSectionType = 'hero' | 'highlights' | 'material' | 'products_grid' | 'trust_cta' | 'faq';
export type LadipageSectionStatus = 'pending' | 'generating' | 'ready' | 'error';
export type LadipageStatus = 'draft' | 'published';
export type LadipageSourceType = 'category' | 'products';
export type LadipageListKind = 'category' | 'product_single' | 'products_multi';
export type LadipageRegenerateTarget = 'all' | 'text' | 'image';

export interface LadipageSection {
  id: number;
  section_type: LadipageSectionType;
  order_index: number;
  status: LadipageSectionStatus;
  data: Record<string, unknown>;
  prompt_used?: string | null;
  error_message?: string | null;
  updated_at?: string | null;
}

export interface Ladipage {
  id: number;
  slug: string;
  title: string;
  status: LadipageStatus;
  source_type: LadipageSourceType;
  category_id?: number | null;
  category_name?: string | null;
  product_ids: number[];
  admin_brief?: string | null;
  include_material: boolean;
  include_faq: boolean;
  products_limit: number;
  /** Lọc SP theo chất liệu — chỉ ladipage danh mục */
  material_filter?: string | null;
  meta_title?: string | null;
  meta_description?: string | null;
  created_at?: string | null;
  updated_at?: string | null;
  published_at?: string | null;
  public_url?: string | null;
}

export interface LadipageDetail extends Ladipage {
  sections: LadipageSection[];
  resolved_product_ids: number[];
  category_catalog_path?: string | null;
  category_seo_path?: string | null;
  seo_collision_warning?: string | null;
}

export interface LadipageListResponse {
  total: number;
  items: Ladipage[];
}

export interface LadipageAdminStats {
  kind: LadipageListKind;
  active_products_total?: number | null;
  products_with_ladipage?: number | null;
  products_with_published_ladipage?: number | null;
  products_without_ladipage?: number | null;
  category_l3_total?: number | null;
  categories_with_ladipage?: number | null;
  categories_without_ladipage?: number | null;
  products_in_multi_ladipages?: number | null;
  ladipage_pages_total?: number | null;
}

export type MaterialImageSource = 'ai' | 'product';

export interface LadipageCreatePayload {
  title: string;
  source_type: LadipageSourceType;
  category_id?: number | null;
  product_ids?: number[];
  admin_brief?: string;
  include_material?: boolean;
  include_faq?: boolean;
  products_limit?: number;
  /** Ladipage danh mục — lọc SP theo chất liệu */
  material_filter?: string | null;
  /** Ladipage 1 SP — cách lấy ảnh chất liệu */
  material_image_source?: MaterialImageSource;
}

export interface LadipageUpdatePayload {
  title?: string;
  slug?: string;
  status?: LadipageStatus;
  admin_brief?: string;
  meta_title?: string;
  meta_description?: string;
  products_limit?: number;
  product_ids?: number[];
  material_filter?: string | null;
}

export interface LadipageCategoryMaterialItem {
  material: string;
  count: number;
}

export interface LadipageCategoryMaterialsResponse {
  category_id: number;
  items: LadipageCategoryMaterialItem[];
}

export const ladipageAdminAPI = {
  list: (params?: { skip?: number; limit?: number; status?: LadipageStatus; kind?: LadipageListKind }) => {
    const sp = new URLSearchParams();
    sp.set('skip', String(params?.skip ?? 0));
    sp.set('limit', String(params?.limit ?? 50));
    if (params?.status) sp.set('status', params.status);
    if (params?.kind) sp.set('kind', params.kind);
    return fetchAdmin<LadipageListResponse>(`/admin/ladipages/?${sp.toString()}`);
  },

  stats: (kind: LadipageListKind) =>
    fetchAdmin<LadipageAdminStats>(`/admin/ladipages/stats?kind=${encodeURIComponent(kind)}`),

  listCategoryMaterials: (categoryId: number) =>
    fetchAdmin<LadipageCategoryMaterialsResponse>(
      `/admin/ladipages/materials?category_id=${encodeURIComponent(String(categoryId))}`,
    ),

  get: (id: number) => fetchAdmin<LadipageDetail>(`/admin/ladipages/${id}`),

  create: (payload: LadipageCreatePayload) =>
    fetchAdmin<LadipageDetail>('/admin/ladipages/', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  update: (id: number, payload: LadipageUpdatePayload) =>
    fetchAdmin<LadipageDetail>(`/admin/ladipages/${id}`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),

  remove: (id: number) =>
    fetchAdmin<{ ok: boolean; deleted_id: number }>(`/admin/ladipages/${id}`, { method: 'DELETE' }),

  publish: (id: number) => ladipageAdminAPI.update(id, { status: 'published' }),
  unpublish: (id: number) => ladipageAdminAPI.update(id, { status: 'draft' }),

  generateSection: (ladipageId: number, sectionId: number) =>
    fetchAdmin<LadipageSection>(`/admin/ladipages/${ladipageId}/sections/${sectionId}/generate`, {
      method: 'POST',
      timeoutMs: 180_000,
    }),

  generateSeo: (ladipageId: number, opts?: { onlyMissing?: boolean }) =>
    fetchAdmin<LadipageDetail>(
      `/admin/ladipages/${ladipageId}/generate-seo${opts?.onlyMissing ? '?only_missing=true' : ''}`,
      {
        method: 'POST',
        timeoutMs: 60_000,
      },
    ),

  regenerateSection: (
    ladipageId: number,
    sectionId: number,
    payload: { target?: LadipageRegenerateTarget; custom_prompt?: string },
  ) =>
    fetchAdmin<LadipageSection>(`/admin/ladipages/${ladipageId}/sections/${sectionId}/regenerate`, {
      method: 'POST',
      body: JSON.stringify(payload),
      timeoutMs: 180_000,
    }),

  updateSection: (ladipageId: number, sectionId: number, data: Record<string, unknown>) =>
    fetchAdmin<LadipageSection>(`/admin/ladipages/${ladipageId}/sections/${sectionId}`, {
      method: 'PATCH',
      body: JSON.stringify({ data }),
    }),
};
