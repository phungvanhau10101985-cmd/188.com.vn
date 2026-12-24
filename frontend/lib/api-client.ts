// frontend/lib/api-client.ts - FIXED VERSION

import { 
  Product, 
  ProductListResponse, 
  ProductQuestionItem,
  ProductReviewItem,
  Category, 
  CategoryLevel1,
  CategoryLevel2,
  CategoryLevel3,
  CategoryByPath,
  Cart,
  ProductSearchParams,
  AuthResponse,
  UserAddress,
  AddressCreateInput,
  AddressUpdateInput,
  NanoaiSearchResponse,
  PdpOutfitResponse,
  SameAgeGenderCohortMode,
  HomeRecommendationBlockResponse,
  HomeRecommendationSnapshotResponse,
  FlashSaleBlockResponse,
  PopularCategoryForProfile,
  PopularCategoryHeroSource,
  HeroCategoryTilesResponse,
  CategoryCatalogTilesResponse,
  InferredCategoryGenderResponse,
} from '@/types/api';

import { getApiBaseUrl, ngrokFetchHeaders } from '@/lib/api-base';
import { getGuestSessionId } from '@/lib/guest-session';
import { humanizeNanoaiImageSearchError } from '@/lib/nanoai-search-errors';
import { maybeNotifyRateLimitFromResponse } from '@/lib/rate-limit-notice';

const IS_PRODUCTION = process.env.NODE_ENV === 'production';

const API_FIELD_LABELS: Record<string, string> = {
  full_name: 'Họ và tên',
  phone: 'Số điện thoại',
  province: 'Tỉnh / thành phố',
  district: 'Quận / huyện',
  ward: 'Phường / xã',
  street_address: 'Địa chỉ cụ thể',
};

function formatApiErrorDetail(detail: unknown): string {
  if (typeof detail === 'string' && detail.trim()) return detail;
  if (detail && typeof detail === 'object' && !Array.isArray(detail)) {
    const message = (detail as { message?: unknown }).message;
    if (typeof message === 'string' && message.trim()) return message;
  }
  if (!Array.isArray(detail)) return '';
  const parts = detail
    .map((item) => {
      if (!item || typeof item !== 'object') return '';
      const loc = Array.isArray((item as { loc?: unknown }).loc)
        ? (item as { loc: unknown[] }).loc.filter((part) => part !== 'body' && part !== 'query').join('.')
        : '';
      const raw = typeof (item as { msg?: unknown }).msg === 'string' ? (item as { msg: string }).msg : '';
      const msg = raw.replace(/^Value error,\s*/i, '');
      if (!msg) return '';
      const label = API_FIELD_LABELS[loc] || '';
      return label ? `${label}: ${msg}` : msg;
    })
    .filter(Boolean);
  return parts.join('. ');
}

export class ApiRequestError extends Error {
  constructor(
    message: string,
    public readonly status: number,
    public readonly code?: string,
  ) {
    super(message);
    this.name = 'ApiRequestError';
  }
}

/** Node từ GET /categories/tree-v2 (taxonomy DB). */
interface TaxonomyTreeV2Node {
  name: string;
  slug?: string;
  cluster_slug?: string | null;
  children?: TaxonomyTreeV2Node[];
}

function taxonomyTreeV2ToCategoryLevel1(raw: unknown): CategoryLevel1[] {
  if (!Array.isArray(raw)) return [];
  const mapL3 = (n: TaxonomyTreeV2Node): CategoryLevel3 => ({
    name: String(n?.name ?? '').trim(),
    slug: n?.slug != null && String(n.slug).trim() ? String(n.slug).trim() : undefined,
    cluster_slug:
      n?.cluster_slug != null && String(n.cluster_slug).trim()
        ? String(n.cluster_slug).trim()
        : null,
  });
  const mapL2 = (n: TaxonomyTreeV2Node): CategoryLevel2 => ({
    name: String(n?.name ?? '').trim(),
    slug: n?.slug != null && String(n.slug).trim() ? String(n.slug).trim() : undefined,
    children: Array.isArray(n?.children)
      ? n.children
          .filter((c) => String(c?.name ?? '').trim().length > 0)
          .map(mapL3)
      : [],
  });
  return (raw as TaxonomyTreeV2Node[])
    .filter((c) => String(c?.name ?? '').trim().length > 0)
    .map((c1) => ({
      name: String(c1?.name ?? '').trim(),
      slug: c1?.slug != null && String(c1.slug).trim() ? String(c1.slug).trim() : undefined,
      children: Array.isArray(c1?.children)
        ? c1.children
            .filter((c) => String(c?.name ?? '').trim().length > 0)
            .map(mapL2)
        : [],
    }));
}

/** Giới hạn mỗi lần gọi text-search NanoAI (khớp backend `le=100`). */
export const NANOAI_TEXT_SEARCH_LIMIT = 100;

/** Giới hạn mỗi lần gọi image-search NanoAI (khớp backend). */
export const NANOAI_IMAGE_SEARCH_LIMIT = 100;

export interface CreateOrderRequest {
  shipping_address: string;
  payment_method: string;
  note?: string;
  shipping_phone?: string;
  shipping_name?: string;
}

export interface WelcomePromoStatus {
  eligible: boolean;
  code: string;
  name: string;
  description?: string | null;
  discount_percent: number;
  max_discount_amount: number;
  eligible_within_days?: number | null;
  show_days_remaining: boolean;
  days_remaining?: number | null;
  expires_at?: string | null;
  reason?: string | null;
  is_active: boolean;
}

export interface PromotionVoucherItem extends WelcomePromoStatus {
  grant_id?: number | null;
  granted_at?: string | null;
  source?: string | null;
  is_new?: boolean;
  estimated_discount?: number | null;
}

export interface PromotionVoucherListResponse {
  items: PromotionVoucherItem[];
}

export interface NanoAiCustomerTokenResponse {
  token: string | null;
  expires_at?: number | null;
}

/** Payload đúng schema backend OrderCreate */
export interface OrderCreateRequest {
  customer_name: string;
  customer_phone: string;
  customer_email: string;
  customer_address: string;
  customer_note?: string;
  payment_method: 'cod' | 'bank_transfer' | 'vnpay' | 'momo' | 'zalopay';
  shipping_method?: string;
  items: { product_id: number; quantity: number; selected_size?: string; selected_color?: string }[];
  deposit_type?: 'none' | 'percent_30' | 'percent_100';
  wallet_amount?: number;
  referral_code?: string;
  promo_code?: string;
  /** Meta CAPI — lưu fbp/fbc vào đơn để Purchase server-side (webhook cọc) vẫn khớp click. */
  meta_fbp?: string;
  meta_fbc?: string;
  shipping_province?: string;
  shipping_district?: string;
}

export interface OrderResponse {
  id: number;
  order_code?: string;
  total_amount: number;
  status: string;
  customer_phone?: string;
  deposit_amount?: number;
  requires_deposit?: boolean;
  fulfillment_source?: 'china' | 'vietnam';
  checkout_group_id?: string | null;
  split_index?: number;
  message?: string;
}

export interface OrderCreateResponse {
  orders: OrderResponse[];
  checkout_group_id: string;
  charged_shipping_fee: number;
  next_action_order_id?: number | null;
}

export interface BankAccountInfo {
  id: number;
  bank_name: string;
  account_number: string;
  account_holder: string;
  bank_code?: string | null;
  qr_template_url?: string | null;
  branch?: string | null;
  note?: string | null;
  /** Alias VietQR: dùng bank_code nếu có */
  bank_short_name?: string | null;
}

export type SearchHistoryItem = {
  id: number;
  search_query: string;
};

export interface AnalyticsEventCreate {
  event_name: string;
  session_id?: string | null;
  page_url?: string | null;
  referrer?: string | null;
  properties?: Record<string, any>;
}

/** Tuỳ chọn mở rộng cho `fetch` nội bộ — không đưa xuống `global fetch`. */
type ApiFetchOptions = RequestInit & { quiet?: boolean };

class ApiClient {
  private static readonly RETRYABLE_STATUSES = new Set([502, 503, 504]);
  /** Retry lỗi DB/pool tạm thời — khách không thấy treo khi API trả 503 ngắn. */
  private static readonly MAX_TRANSIENT_RETRIES = 2;
  private trackViewQueue = new Map<number, Record<string, unknown> | undefined>();
  private trackViewFlushTimer: ReturnType<typeof setTimeout> | null = null;
  private trackViewFlushBound = false;

  private sleep(ms: number): Promise<void> {
    return new Promise((resolve) => setTimeout(resolve, ms));
  }

  private compactErrorText(errorText: string, status: number): string {
    const raw = (errorText || '').trim();
    if (!raw) return `API Error: ${status}`;
    if (/^\s*</.test(raw)) {
      const title = raw.match(/<title[^>]*>([\s\S]*?)<\/title>/i)?.[1]?.replace(/\s+/g, ' ').trim();
      return title || `HTTP ${status} HTML error response`;
    }
    return raw.length > 500 ? `${raw.slice(0, 500)}...` : raw;
  }

  private isAdminPageContext(): boolean {
    if (typeof window === 'undefined') return false;
    return (
      window.location.pathname.startsWith('/admin') ||
      window.location.hostname.toLowerCase() === 'admin.188.com.vn'
    );
  }

  private async fetchAdmin<T>(endpoint: string, options: ApiFetchOptions = {}): Promise<T> {
    const { quiet, ...restInit } = options;
    const url = endpoint.startsWith('http') ? endpoint : `${getApiBaseUrl()}${endpoint}`;
    const adminToken = typeof window !== 'undefined' ? localStorage.getItem('admin_token') : null;
    const headers: Record<string, string> = {
      'Content-Type': 'application/json',
      ...ngrokFetchHeaders(),
      ...((restInit.headers as Record<string, string>) || {}),
    };
    if (adminToken) {
      headers['Authorization'] = `Bearer ${adminToken}`;
    }
    const method = (restInit.method || 'GET').toUpperCase();
    const canRetryTransient = method === 'GET' || method === 'HEAD';
    const maxAttempts = canRetryTransient ? 1 + ApiClient.MAX_TRANSIENT_RETRIES : 1;

    for (let attempt = 0; attempt < maxAttempts; attempt++) {
      const response = await fetch(url, {
        ...restInit,
        headers,
        credentials: 'include',
      });
      if (response.status === 401 || response.status === 403) {
        const errorText = await response.text().catch(() => '');
        throw new ApiRequestError(
          this.compactErrorText(errorText, response.status) || 'Cần đăng nhập quản trị để thao tác',
          response.status,
        );
      }
      if (
        !response.ok &&
        canRetryTransient &&
        ApiClient.RETRYABLE_STATUSES.has(response.status) &&
        attempt < maxAttempts - 1
      ) {
        const retryAfterSec = Number(response.headers.get('Retry-After') || '0');
        const delayMs =
          retryAfterSec > 0 ? Math.min(retryAfterSec * 1000, 4000) : 600 * (attempt + 1);
        await this.sleep(delayMs);
        continue;
      }
      if (!response.ok) {
        const errorText = await response.text().catch(() => '');
        const compactErrorText = this.compactErrorText(errorText, response.status);
        if (!quiet) {
          console.error(`❌ Admin API Error ${response.status}:`, compactErrorText);
        }
        let errorData: { detail?: unknown } = {};
        try {
          errorData = JSON.parse(errorText);
        } catch {
          errorData = { detail: compactErrorText };
        }
        const message = formatApiErrorDetail(errorData.detail) || `API Error: ${response.status}`;
        throw new ApiRequestError(message, response.status);
      }
      return (await response.json()) as T;
    }
    throw new ApiRequestError('Không tải được dữ liệu quản trị sau nhiều lần thử', 503);
  }

  private async fetch<T>(endpoint: string, options: ApiFetchOptions = {}): Promise<T> {
    const { quiet, ...restInit } = options;
    const url = endpoint.startsWith('http') ? endpoint : `${getApiBaseUrl()}${endpoint}`;
    const token = typeof window !== 'undefined' ? localStorage.getItem('access_token') : null;
    
    const headers: Record<string, string> = {
      'Content-Type': 'application/json',
      ...ngrokFetchHeaders(),
      ...(restInit.headers as Record<string, string> || {}),
    };

    if (token) {
      headers['Authorization'] = `Bearer ${token}`;
    }

    // Khi đang ở trang quản trị gọi API phụ (vd xem sản phẩm/đánh giá), gửi kèm X-Admin-Token
    // để backend miễn rate-limit và ưu tiên pool DB quản trị mà không đụng Authorization của khách.
    if (this.isAdminPageContext()) {
      const adminToken = localStorage.getItem('admin_token');
      if (adminToken && (!endpoint.startsWith('http') || url.startsWith(window.location.origin))) {
        headers['X-Admin-Token'] = adminToken;
      }
    }

    const guestSid = typeof window !== 'undefined' ? getGuestSessionId() : null;
    if (guestSid) {
      headers['X-Guest-Session-Id'] = guestSid;
    }

    if (!IS_PRODUCTION && !quiet) {
      console.log(`🔍 API Call: ${url}`, { headers: { ...headers, Authorization: 'Bearer ***' } });
    }

    const maxAttempts = 1 + ApiClient.MAX_TRANSIENT_RETRIES;
    let lastError: unknown;

    for (let attempt = 0; attempt < maxAttempts; attempt++) {
      try {
        const response = await fetch(url, {
          ...restInit,
          headers,
          credentials: 'include',
        });

        if (!IS_PRODUCTION && !quiet) {
          console.log(`📡 Response: ${response.status} ${response.statusText}`);
        }

        if (response.status === 401) {
          console.error('❌ 401 Unauthorized - Token invalid or missing');
          if (typeof window !== 'undefined') {
            localStorage.removeItem('access_token');
            // Chỉ xoá user khi request từng gửi Bearer — tránh mất phiên chỉ-cookie / race sau đăng nhập
            if (token) {
              localStorage.removeItem('user');
            }
          }
          throw new Error('Authentication required');
        }

        if (!response.ok) {
          const errorText = await response.text();
          const compactErrorText = this.compactErrorText(errorText, response.status);
          if (
            ApiClient.RETRYABLE_STATUSES.has(response.status) &&
            attempt < maxAttempts - 1
          ) {
            const retryAfterSec = Number(response.headers.get('Retry-After') || '0');
            const delayMs =
              retryAfterSec > 0
                ? Math.min(retryAfterSec * 1000, 5000)
                : 700 * (attempt + 1);
            if (!quiet) {
              console.warn(
                `↻ API tạm thời ${response.status}, thử lại ${attempt + 1}/${ApiClient.MAX_TRANSIENT_RETRIES} sau ${delayMs}ms: ${endpoint}`,
              );
            }
            await this.sleep(delayMs);
            continue;
          }
          if (!quiet) {
            console.error(`❌ API Error ${response.status}:`, compactErrorText);
          }
          let errorData;
          try {
            errorData = JSON.parse(errorText);
          } catch {
            errorData = { detail: compactErrorText };
          }
          const detailStr =
            typeof errorData.detail === 'string'
              ? errorData.detail
              : compactErrorText;
          if (!this.isAdminPageContext()) {
            maybeNotifyRateLimitFromResponse(
              response.status,
              detailStr,
              response.headers.get('Retry-After'),
              errorData,
            );
          }
          const detail = errorData.detail;
          const message = formatApiErrorDetail(detail) || `API Error: ${response.status}`;
          const code = typeof detail?.code === 'string' ? detail.code : undefined;
          throw new ApiRequestError(message, response.status, code);
        }

        const raw = await response.text();
        let data: T;
        if (!raw.trim()) {
          data = null as T;
        } else {
          try {
            data = JSON.parse(raw) as T;
          } catch {
            throw new Error(`Phản hồi không phải JSON hợp lệ từ ${endpoint}`);
          }
        }
        if (!IS_PRODUCTION && !quiet) {
          console.log('✅ API Success:', data);
        }
        return data;
      } catch (error) {
        lastError = error;
        const msg = error instanceof Error ? error.message : String(error);
        const isNetwork =
          error instanceof TypeError ||
          /failed to fetch|network|load failed/i.test(msg);
        if (isNetwork && attempt < maxAttempts - 1) {
          const delayMs = 700 * (attempt + 1);
          if (!quiet) {
            console.warn(
              `↻ Lỗi mạng, thử lại ${attempt + 1}/${ApiClient.MAX_TRANSIENT_RETRIES} sau ${delayMs}ms: ${endpoint}`,
            );
          }
          await this.sleep(delayMs);
          continue;
        }
        if (!quiet) {
          console.error(`🔥 Fetch error at ${url}:`, error);
        }
        throw error;
      }
    }

    if (!quiet && lastError) {
      console.error(`🔥 Fetch error at ${url}:`, lastError);
    }
    throw lastError instanceof Error ? lastError : new Error(String(lastError ?? 'API request failed'));
  }

  // PRODUCT
  async getProducts(params?: ProductSearchParams): Promise<ProductListResponse> {
    const query = new URLSearchParams();
    query.append('include_warehouse_clearance', 'true');
    if (params) {
      Object.entries(params).forEach(([key, value]) => {
        if (value !== undefined && value !== null && value !== '') query.append(key, String(value));
      });
    }
    return this.fetch<ProductListResponse>(`/products/?${query.toString()}`);
  }

  /** Facets (size/màu/giá) cho tập kết quả tìm `q` — `GET /products/search-facets`. */
  async getSearchProductFacets(
    params: Record<string, string | undefined | null>
  ): Promise<import('@/lib/category-seo').CategoryProductFacets> {
    const query = new URLSearchParams();
    Object.entries(params).forEach(([key, value]) => {
      if (value !== undefined && value !== null && String(value).trim() !== '') {
        query.append(key, String(value));
      }
    });
    const data = await this.fetch<{
      sizes?: unknown;
      colors?: unknown;
      style_tags?: unknown;
      price_min?: unknown;
      price_max?: unknown;
    }>(`/products/search-facets?${query.toString()}`);
    return {
      sizes: Array.isArray(data.sizes) ? (data.sizes as string[]) : [],
      colors: Array.isArray(data.colors) ? (data.colors as string[]) : [],
      style_tags: Array.isArray(data.style_tags) ? (data.style_tags as string[]) : [],
      price_min: typeof data.price_min === 'number' ? data.price_min : null,
      price_max: typeof data.price_max === 'number' ? data.price_max : null,
    };
  }

  /** Facets cho `/?style=…`, `/?category=…` (cùng loại) — `GET /products/listing-facets`, `q` tùy chọn. */
  async getProductListingFacets(
    params: Record<string, string | undefined | null>
  ): Promise<import('@/lib/category-seo').CategoryProductFacets> {
    const query = new URLSearchParams();
    Object.entries(params).forEach(([key, value]) => {
      if (value !== undefined && value !== null && String(value).trim() !== '') {
        query.append(key, String(value));
      }
    });
    const data = await this.fetch<{
      sizes?: unknown;
      colors?: unknown;
      style_tags?: unknown;
      price_min?: unknown;
      price_max?: unknown;
    }>(`/products/listing-facets?${query.toString()}`);
    return {
      sizes: Array.isArray(data.sizes) ? (data.sizes as string[]) : [],
      colors: Array.isArray(data.colors) ? (data.colors as string[]) : [],
      style_tags: Array.isArray(data.style_tags) ? (data.style_tags as string[]) : [],
      price_min: typeof data.price_min === 'number' ? data.price_min : null,
      price_max: typeof data.price_max === 'number' ? data.price_max : null,
    };
  }

  async getProductBySlug(slug: string): Promise<Product> {
    const encoded = encodeURIComponent(slug);
    try {
      return await this.fetch<Product>(`/products/by-slug/${encoded}`, { quiet: true });
    } catch {
      return this.fetch<Product>(`/products/by-slug/?slug=${encoded}`);
    }
  }
  
  async searchProducts(keyword: string): Promise<ProductListResponse> {
    return this.fetch<ProductListResponse>(`/products/search/?q=${encodeURIComponent(keyword)}`);
  }

  async getProductById(id: number): Promise<Product> {
    return this.fetch<Product>(`/products/by-id/${id}`);
  }

  /** Nhiều SP storefront — một request (giỏ / yêu thích / đã xem). */
  async getProductsByIds(ids: number[]): Promise<Product[]> {
    const unique = [...new Set(ids.filter((id) => Number.isFinite(id) && id > 0))];
    if (unique.length === 0) return [];
    if (unique.length === 1) {
      try {
        return [await this.getProductById(unique[0])];
      } catch {
        return [];
      }
    }
    const res = await this.fetch<{ products?: Product[] }>(
      `/products/by-ids?ids=${unique.map(String).join(',')}`,
      { quiet: true }
    ).catch(() => ({ products: [] as Product[] }));
    return Array.isArray(res?.products) ? res.products : [];
  }

  /** SP liên quan PDP — gom main + shop group, một session DB. */
  async getPdpRelatedProducts(
    productId: number,
    tab: 'bestselling' | 'same_price' | 'lower_price' | 'higher_price',
    limit = 20
  ): Promise<{ related_products: Product[]; shop_group_products: Product[]; sidebar_products: Product[] }> {
    const params = new URLSearchParams({
      product_id: String(productId),
      tab,
      limit: String(limit),
    });
    const empty = {
      related_products: [] as Product[],
      shop_group_products: [] as Product[],
      sidebar_products: [] as Product[],
    };
    return this.fetch<{
      related_products?: Product[];
      shop_group_products?: Product[];
      sidebar_products?: Product[];
    }>(`/products/pdp-related?${params}`, { quiet: true })
      .then((res) => ({
        related_products: res?.related_products ?? [],
        shop_group_products: res?.shop_group_products ?? [],
        sidebar_products: res?.sidebar_products ?? [],
      }))
      .catch(() => empty);
  }

  /** Gợi ý món phối (khác loại) cho SP đang xem. */
  async getPdpOutfitSuggestions(
    productId: number,
    opts?: { limit?: number; slot?: string }
  ): Promise<PdpOutfitResponse> {
    const params = new URLSearchParams({
      product_id: String(productId),
      limit: String(opts?.limit ?? 6),
    });
    if (opts?.slot) params.set('slot', opts.slot);
    const empty: PdpOutfitResponse = { applicable: false, reason: 'error', anchor: null, slots: [] };
    return this.fetch<PdpOutfitResponse>(`/products/pdp-outfit?${params}`, { quiet: true }).catch(() => empty);
  }

  async getProductByProductId(productId: string): Promise<Product> {
    return this.fetch<Product>(`/products/${encodeURIComponent(productId)}`);
  }

  /** Tra SP theo product_id, slug hoặc code (SKU NanoAI). */
  async getProductBySku(sku: string): Promise<Product> {
    return this.getProductByProductId(sku);
  }

  // CATEGORY
  async getCategories(): Promise<Category[]> {
    return this.fetch<Category[]>('/categories/');
  }

  async getCategoryBySlug(slug: string): Promise<Category> {
    return this.fetch<Category>(`/categories/slug/${slug}`);
  }

  /** Cây danh mục 3 cấp từ sản phẩm (AB, AC, AD) */
  async getCategoryTreeFromProducts(): Promise<CategoryLevel1[]> {
    const data = await this.fetch<CategoryLevel1[] | { data?: CategoryLevel1[] }>('/categories/from-products');
    if (Array.isArray(data)) return data;
    if (data && Array.isArray((data as { data?: CategoryLevel1[] }).data)) return (data as { data: CategoryLevel1[] }).data;
    return [];
  }

  /**
   * Cây 3 cấp từ bảng `categories` (sau import taxonomy tại /admin/taxonomy).
   * Dùng cho admin mapping / menu chuẩn; slug khớp URL taxonomy.
   */
  async getCategoryTreeV2(options?: { isActiveOnly?: boolean }): Promise<CategoryLevel1[]> {
    const sp = new URLSearchParams();
    sp.set('is_active_only', options?.isActiveOnly === false ? 'false' : 'true');
    const raw = await this.fetch<unknown>(`/categories/tree-v2?${sp.toString()}`);
    return taxonomyTreeV2ToCategoryLevel1(raw);
  }

  /** Nhánh c1/c2/c3 có ≥1 SP (khóa \\x1f). Dùng lọc cột Nguồn khi tạo mapping. */
  async getProductCategoryBranchKeys(options?: { isActiveOnly?: boolean }): Promise<{
    level2_keys: string[];
    level3_keys: string[];
  }> {
    const sp = new URLSearchParams();
    if (options?.isActiveOnly === false) sp.set('is_active', 'false');
    return this.fetch<{ level2_keys: string[]; level3_keys: string[] }>(
      `/categories/product-branch-keys?${sp.toString()}`
    );
  }

  /** Resolve path slugs → thông tin danh mục (SEO). level2, level3 optional. */
  async getCategoryByPath(
    level1: string,
    level2?: string | null,
    level3?: string | null
  ): Promise<CategoryByPath> {
    const params = new URLSearchParams({ level1: level1 });
    if (level2) params.set('level2', level2);
    if (level3) params.set('level3', level3);
    return this.fetch<CategoryByPath>(`/categories/from-products/by-path?${params.toString()}`);
  }

  // ========== CART - FIXED ENDPOINTS ==========
  async getCart(): Promise<Cart> {
    return this.fetch<Cart>('/cart/');  // FIXED: '/cart/' not '/cart/cart'
  }

  async addToCart(productId: number, quantity: number = 1, size?: string, color?: string): Promise<Cart> {
    return this.fetch<Cart>('/cart/items', {  // FIXED: '/cart/items' not '/cart/cart/items'
      method: 'POST',
      body: JSON.stringify({ 
        product_id: productId, 
        quantity, 
        selected_size: size, 
        selected_color: color 
      })
    });
  }

  async updateCartItem(itemId: number, quantity: number): Promise<Cart> {
    return this.fetch<Cart>(`/cart/items/${itemId}`, {  // FIXED
      method: 'PUT',
      body: JSON.stringify({ quantity })
    });
  }

  async removeFromCart(itemId: number): Promise<Cart> {
    return this.fetch<Cart>(`/cart/items/${itemId}`, {  // FIXED
      method: 'DELETE' 
    });
  }

  async clearCart(): Promise<any> {
    return this.fetch('/cart/', { method: 'DELETE' });  // FIXED
  }
  
  async migrateGuestCart(guestItems: any[]): Promise<any> {
    return this.fetch('/cart/migrate-guest', {  // FIXED
      method: 'POST',
      body: JSON.stringify({ guest_items: guestItems })
    });
  }

  // ORDER
  async createOrder(orderData: CreateOrderRequest): Promise<OrderCreateResponse> {
    return this.fetch<OrderCreateResponse>('/orders/', {
      method: 'POST',
      body: JSON.stringify(orderData)
    });
  }

  /** Tạo đơn với payload đầy đủ (customer_*, items) - dùng từ giỏ hàng/checkout */
  async createOrderFull(orderData: OrderCreateRequest): Promise<OrderCreateResponse> {
    return this.fetch<OrderCreateResponse>('/orders/', {
      method: 'POST',
      body: JSON.stringify(orderData)
    });
  }

  /** Sau đăng nhập: gộp xem / yêu thích / lịch sử tìm kiếm từ phiên khách vào tài khoản. */
  async mergeGuestBehaviorSession(): Promise<void> {
    await this.fetch('/user-behavior/session/merge', { method: 'POST' }).catch(() => {});
  }

  async getOrders(params?: { status?: string; skip?: number; limit?: number }): Promise<any[]> {
    const sp = new URLSearchParams();
    if (params?.status) sp.set('status', params.status);
    if (params?.skip != null) sp.set('skip', String(params.skip));
    if (params?.limit != null) sp.set('limit', String(params.limit));
    const q = sp.toString();
    return this.fetch<any[]>(q ? `/orders/?${q}` : '/orders/');
  }

  async getOrder(orderId: number): Promise<any> {
    return this.fetch<any>(`/orders/${orderId}`);
  }

  async getOrderShipmentTimeline(orderId: number): Promise<{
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
  }> {
    return this.fetch(`/orders/${orderId}/shipment-timeline`);
  }

  async cancelOrder(orderId: number, reason: string): Promise<any> {
    return this.fetch<any>(`/orders/${orderId}/cancel?reason=${encodeURIComponent(reason)}`, { method: 'POST' });
  }

  async confirmReceived(orderId: number): Promise<any> {
    return this.fetch<any>(`/orders/${orderId}/confirm-received`, { method: 'POST' });
  }

  async updateOrderDepositType(orderId: number, depositType: 'percent_30' | 'percent_100'): Promise<any> {
    return this.fetch<any>(`/orders/${orderId}/deposit-type`, {
      method: 'PATCH',
      body: JSON.stringify({ deposit_type: depositType }),
    });
  }

  /** QR SePay (qr.sepay.vn) + nội dung CK — backend đọc SEPAY_QR_* */
  async getOrderSepayDepositInfo(orderId: number): Promise<{
    enabled: boolean;
    transfer_content: string;
    amount: string | number;
    qr_image_url?: string | null;
    bank_code?: string | null;
    account_number?: string | null;
    register_webhook_url?: string | null;
  }> {
    return this.fetch(`/orders/${orderId}/sepay-deposit-info`);
  }

  /** Tải file QR cọc qua backend (tránh CORS). */
  async downloadOrderDepositQr(orderId: number): Promise<Blob> {
    const url = `${getApiBaseUrl()}/orders/${orderId}/deposit-qr-image`;
    const token = typeof window !== 'undefined' ? localStorage.getItem('access_token') : null;
    const headers: Record<string, string> = {
      Accept: 'image/png,image/*',
      ...ngrokFetchHeaders(),
    };
    if (token) headers.Authorization = `Bearer ${token}`;
    const guestSid = typeof window !== 'undefined' ? getGuestSessionId() : null;
    if (guestSid) headers['X-Guest-Session-Id'] = guestSid;

    const res = await fetch(url, { headers, credentials: 'include' });
    if (!res.ok) {
      const errText = await res.text().catch(() => '');
      throw new Error(errText || `Không tải được mã QR (${res.status})`);
    }
    return res.blob();
  }

  // USER BEHAVIOR
  private ensureTrackViewFlushOnHide(): void {
    if (typeof window === 'undefined' || this.trackViewFlushBound) return;
    this.trackViewFlushBound = true;
    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState === 'hidden') {
        void this.flushTrackProductViews();
      }
    });
  }

  private async flushTrackProductViews(): Promise<void> {
    if (this.trackViewFlushTimer) {
      clearTimeout(this.trackViewFlushTimer);
      this.trackViewFlushTimer = null;
    }
    if (this.trackViewQueue.size === 0) return;
    const entries = [...this.trackViewQueue.entries()];
    this.trackViewQueue.clear();
    for (const [productId, productData] of entries) {
      await this.fetch('/user-behavior/products/view', {
        method: 'POST',
        body: JSON.stringify({
          product_id: productId,
          product_data: productData,
        }),
        quiet: true,
      })
        .then(() => {
          if (typeof window !== 'undefined') {
            window.dispatchEvent(new CustomEvent('188-product-viewed'));
          }
        })
        .catch(() => {});
    }
  }

  async trackProductView(productId: number, productData?: Record<string, unknown>): Promise<void> {
    this.ensureTrackViewFlushOnHide();
    this.trackViewQueue.set(productId, productData);
    if (this.trackViewFlushTimer) return;
    this.trackViewFlushTimer = setTimeout(() => {
      void this.flushTrackProductViews();
    }, 2500);
  }

  /** Danh sách sản phẩm đã xem (tài khoản hoặc phiên khách qua X-Guest-Session-Id). */
  async getViewedProducts(limit = 24): Promise<any[]> {
    return this.fetch<any[]>(`/user-behavior/products/viewed?limit=${limit}`);
  }

  /** Đếm SP đã xem — nhẹ, dùng badge header. */
  async getViewedProductsCount(): Promise<number> {
    const res = await this.fetch<{ count?: number }>('/user-behavior/products/viewed/count').catch(() => ({
      count: 0,
    }));
    return Math.max(0, Number(res?.count) || 0);
  }

  /** Đề xuất tuổi/giới: pool 100 SP peer (cache DB), mỗi lần shuffle; cần đăng nhập + hồ sơ. */
  async getProductsViewedBySameAgeGender(limit = 24): Promise<{
    products: Product[];
    cohort_mode: SameAgeGenderCohortMode;
  }> {
    const res = await this.fetch<{ products?: Product[]; cohort_mode?: SameAgeGenderCohortMode }>(
      `/user-behavior/products/viewed-by-same-age-gender?limit=${limit}`
    ).catch(() => ({ products: [], cohort_mode: 'requires_login' as SameAgeGenderCohortMode }));
    return {
      products: res?.products ?? [],
      cohort_mode: res?.cohort_mode ?? 'exact_cohort',
    };
  }

  /**
   * Lưới «Tất cả sản phẩm» trang chủ (không lọc): ưu tiên theo danh mục/shop từ lượt xem + thích.
   * Khách và đăng nhập đều dùng header Bearer / X-Guest-Session-Id như mọi request.
   */
  async getPersonalizedHomeFeed(skip = 0, limit = 48): Promise<ProductListResponse> {
    const params = new URLSearchParams({ skip: String(skip), limit: String(limit) });
    return this.fetch<ProductListResponse>(`/user-behavior/products/home-feed?${params}`);
  }

  /** Snapshot trang chủ đã tính sẵn (away ≥2 phút). */
  async getHomeRecommendationSnapshot(): Promise<HomeRecommendationSnapshotResponse> {
    const empty: HomeRecommendationSnapshotResponse = { found: false };
    return this.fetch<HomeRecommendationSnapshotResponse>(
      '/user-behavior/home/recommendation-snapshot'
    ).catch(() => empty);
  }

  /** Rebuild snapshot nền khi idle ≥2 phút — chỉ user đăng nhập (khách lưu IndexedDB). */
  async rebuildHomeRecommendationSnapshot(): Promise<{ queued: boolean; reason?: string }> {
    if (typeof window !== 'undefined' && !localStorage.getItem('access_token')) {
      return { queued: false, reason: 'guest_client_cache' };
    }
    return this.fetch<{ queued: boolean; reason?: string }>(
      '/user-behavior/home/recommendation-snapshot/rebuild',
      { method: 'POST', quiet: true }
    ).catch(() => ({ queued: false }));
  }

  /** Rebuild khi đóng tab / thoát PWA — fetch keepalive để request không bị hủy. */
  rebuildHomeRecommendationSnapshotOnUnload(): void {
    if (typeof window === 'undefined') return;
    const token = localStorage.getItem('access_token');
    if (!token) return;
    const url = `${getApiBaseUrl()}/user-behavior/home/recommendation-snapshot/rebuild`;
    const headers: Record<string, string> = {
      'Content-Type': 'application/json',
      ...ngrokFetchHeaders(),
    };
    if (token) headers.Authorization = `Bearer ${token}`;
    const guestSid = getGuestSessionId();
    if (guestSid) headers['X-Guest-Session-Id'] = guestSid;
    void fetch(url, {
      method: 'POST',
      headers,
      credentials: 'include',
      keepalive: true,
    }).catch(() => {});
  }

  /** Khối «CÓ THỂ BẠN THÍCH»: same-shop + cohort + lưới trộn — một request, dữ liệu tươi. */
  async getHomeRecommendationBlock(
    shopLimit = 24,
    cohortLimit = 30
  ): Promise<HomeRecommendationBlockResponse> {
    const params = new URLSearchParams({
      shop_limit: String(shopLimit),
      cohort_limit: String(cohortLimit),
    });
    const empty: HomeRecommendationBlockResponse = {
      same_shop_products: [],
      same_shop_total: 0,
      same_shop_seed: null,
      same_shop_can_load_more: false,
      same_age_gender_products: [],
      same_age_gender_cohort_mode: 'requires_login',
      mixed_recommendation_products: [],
      cohort_badge_product_ids: [],
    };
    const res = await this.fetch<Partial<HomeRecommendationBlockResponse>>(
      `/user-behavior/products/home-recommendation-block?${params}`
    ).catch(() => empty);
    return {
      same_shop_products: res?.same_shop_products ?? [],
      same_shop_total: res?.same_shop_total ?? 0,
      same_shop_seed: res?.same_shop_seed ?? null,
      same_shop_can_load_more: Boolean(res?.same_shop_can_load_more),
      same_age_gender_products: res?.same_age_gender_products ?? [],
      same_age_gender_cohort_mode: res?.same_age_gender_cohort_mode ?? 'requires_login',
      mixed_recommendation_products: res?.mixed_recommendation_products ?? [],
      cohort_badge_product_ids: res?.cohort_badge_product_ids ?? [],
    };
  }

  /** Khối Flash sale trang chủ — shop 8 SP vừa xem, 8–12 SP/lượt, giảm 5–6%. */
  async getFlashSaleBlock(): Promise<FlashSaleBlockResponse> {
    const empty: FlashSaleBlockResponse = {
      products: [],
      countdown_to: null,
      slot_start_at: null,
      slot_end_at: null,
      slot_key: null,
    };
    const res = await this.fetch<Partial<FlashSaleBlockResponse>>(
      '/user-behavior/products/flash-sale-block'
    ).catch(() => empty);
    return {
      products: res?.products ?? [],
      countdown_to: res?.countdown_to ?? null,
      slot_start_at: res?.slot_start_at ?? null,
      slot_end_at: res?.slot_end_at ?? null,
      slot_key: res?.slot_key ?? null,
    };
  }

  /**
   * Khách chưa đăng nhập tự khai giới tính (+ năm sinh tùy chọn) — không cần tài khoản —
   * để nhận gợi ý theo cohort giống user đã đăng nhập ở khối «CÓ THỂ BẠN THÍCH».
   */
  async setGuestProfileHint(hint: {
    gender: 'male' | 'female';
    birth_year?: number | null;
  }): Promise<{ message: string; gender: string; birth_year: number | null }> {
    return this.fetch('/user-behavior/guest-profile-hint', {
      method: 'POST',
      body: JSON.stringify({
        gender: hint.gender,
        birth_year: hint.birth_year ?? null,
      }),
    });
  }

  /** Sản phẩm cùng shop TQ (AM): round-robin theo shop, tối đa 8 SP/shop/trang, ưu tiên subcategory (AC). */
  async getProductsSameShopAsRecentViews(
    limit = 60,
    offset = 0,
    seed?: number | null,
    requireVideo = false
  ): Promise<{ products: Product[]; total: number; seed: number | null }> {
    const params = new URLSearchParams({ limit: String(limit), offset: String(offset) });
    if (seed != null) params.set('seed', String(seed));
    if (requireVideo) params.set('require_video', 'true');
    const res = await this.fetch<{ products?: Product[]; total?: number; seed?: number | null }>(
      `/user-behavior/products/same-shop-as-recent-views?${params}`
    ).catch(() => ({ products: [], total: 0, seed: null }));
    return {
      products: res?.products ?? [],
      total: res?.total ?? 0,
      seed: res?.seed ?? null,
    };
  }

  async addToFavorites(productId: number, productData?: any): Promise<any> {
    const result = await this.fetch('/user-behavior/products/favorite', {
      method: 'POST',
      body: JSON.stringify({ 
        product_id: productId,
        product_data: productData 
      })
    });
    if (typeof window !== 'undefined') {
      void import('@/lib/meta-pixel')
        .then((m) => m.trackMetaAddToWishlistFromFavorite(productId, productData))
        .catch(() => {});
    }
    return result;
  }

  async removeFromFavorites(productId: number): Promise<any> {
    return this.fetch(`/user-behavior/products/favorite/${productId}`, {
      method: 'DELETE'
    });
  }

  async getFavorites(): Promise<any[]> {
    return this.fetch<any[]>('/user-behavior/products/favorites');
  }

  /** Đếm SP yêu thích — nhẹ, dùng badge. */
  async getFavoritesCount(): Promise<number> {
    const res = await this.fetch<{ count?: number }>('/user-behavior/products/favorites/count').catch(() => ({
      count: 0,
    }));
    return Math.max(0, Number(res?.count) || 0);
  }

  async isProductFavorited(productId: number): Promise<{ is_favorited: boolean }> {
    return this.fetch<{ is_favorited: boolean }>(`/user-behavior/products/${productId}/is-favorited`);
  }

  /** Gợi ý từ khóa tìm kiếm (3 đầu = gần đây, còn lại = cùng giới tính + năm sinh). */
  async getSearchSuggestions(limit = 12): Promise<{ suggestions: string[] }> {
    return this.fetch<{ suggestions: string[] }>(`/user-behavior/search/suggestions?limit=${limit}`);
  }

  /** Lưu lịch sử tìm kiếm (cần đăng nhập). */
  async addSearchHistory(searchQuery: string): Promise<void> {
    return this.fetch('/user-behavior/search/history', {
      method: 'POST',
      body: JSON.stringify({ search_query: searchQuery.trim() }),
    });
  }

  /** Giới tính ưu tiên menu danh mục (8 SP xem gần nhất hoặc hồ sơ). */
  async getInferredCategoryGender(recentLimit = 8): Promise<InferredCategoryGenderResponse> {
    const empty: InferredCategoryGenderResponse = {
      gender_suffix: null,
      gender_label: null,
      source: 'recent_views',
      recent_view_count: 0,
    };
    const res = await this.fetch<InferredCategoryGenderResponse>(
      `/user-behavior/categories/inferred-gender?recent_limit=${recentLimit}`,
    ).catch(() => empty);
    const suffix = res?.gender_suffix === 'Nam' || res?.gender_suffix === 'Nữ' ? res.gender_suffix : null;
    const label = res?.gender_label === 'Nam' || res?.gender_label === 'Nữ' ? res.gender_label : null;
    return {
      gender_suffix: suffix,
      gender_label: label,
      source: res?.source === 'profile_gender' ? 'profile_gender' : 'recent_views',
      recent_view_count: typeof res?.recent_view_count === 'number' ? res.recent_view_count : 0,
    };
  }

  /** Lưới L2/L3 kèm số SP — trang /danh-muc (cache server 120s). */
  async getCategoryCatalogTiles(limit = 120): Promise<CategoryCatalogTilesResponse> {
    const params = new URLSearchParams({ limit: String(limit) });
    const res = await this.fetch<CategoryCatalogTilesResponse>(
      `/categories/from-products/catalog-tiles?${params}`,
    );
    return { tiles: Array.isArray(res?.tiles) ? res.tiles : [] };
  }

  /** Tile hero đã cache DB (public, nhanh) — mặc định Nam. */
  async getHeroCategoryTilesCached(
    gender: 'Nam' | 'Nữ' = 'Nam',
    limit = 16,
  ): Promise<HeroCategoryTilesResponse> {
    const params = new URLSearchParams({ gender, limit: String(limit) });
    const empty: HeroCategoryTilesResponse = {
      tiles: [],
      gender_label: gender,
      heading: null,
      subtitle: null,
      anchor_category: null,
      source: 'cached_db',
    };
    const res = await this.fetch<HeroCategoryTilesResponse>(
      `/categories/from-products/hero-tiles-cached?${params}`,
    ).catch(() => empty);
    return {
      tiles: Array.isArray(res?.tiles) ? res.tiles : [],
      gender_label: res?.gender_label ?? gender,
      heading: res?.heading ?? null,
      subtitle: res?.subtitle ?? null,
      anchor_category: res?.anchor_category ?? null,
      source: res?.source ?? 'cached_db',
    };
  }

  /** Tile danh mục cấp 1/2/3 cho hero (giới tính hồ sơ hoặc từ SP xem gần nhất). */
  async getHeroCategoryTiles(limit = 8, recentLimit = 8): Promise<HeroCategoryTilesResponse> {
    const params = new URLSearchParams({
      limit: String(limit),
      recent_limit: String(recentLimit),
    });
    const empty: HeroCategoryTilesResponse = {
      tiles: [],
      gender_label: null,
      heading: null,
      subtitle: null,
      anchor_category: null,
      source: 'recent_views',
    };
    const res = await this.fetch<HeroCategoryTilesResponse>(
      `/user-behavior/categories/hero-tiles?${params}`
    ).catch(() => empty);
    return {
      tiles: Array.isArray(res?.tiles) ? res.tiles : [],
      gender_label: res?.gender_label ?? null,
      heading: res?.heading ?? null,
      subtitle: res?.subtitle ?? null,
      anchor_category: res?.anchor_category ?? null,
      source: res?.source ?? 'recent_views',
    };
  }

  /** Lịch sử tìm kiếm (tài khoản hoặc phiên khách qua X-Guest-Session-Id). */
  async getSearchHistory(limit = 20): Promise<SearchHistoryItem[]> {
    const rows = await this.fetch<SearchHistoryItem[]>(
      `/user-behavior/search/history?limit=${limit}`
    ).catch(() => []);
    if (!Array.isArray(rows)) return [];
    return rows
      .map((r) => ({
        id: Number(r.id),
        search_query: (r.search_query ?? '').trim(),
      }))
      .filter((r) => Number.isFinite(r.id) && r.search_query.length > 0);
  }

  async deleteSearchHistoryItem(searchQuery: string): Promise<void> {
    const q = encodeURIComponent(searchQuery.trim());
    await this.fetch(`/user-behavior/search/history/item?search_query=${q}`, {
      method: 'DELETE',
    });
  }

  async clearSearchHistory(): Promise<void> {
    await this.fetch('/user-behavior/search/history', { method: 'DELETE' });
  }

  // ANALYTICS EVENTS (conversion funnel)
  async trackEvent(eventData: AnalyticsEventCreate): Promise<void> {
    await this.fetch('/analytics/events', {
      method: 'POST',
      body: JSON.stringify(eventData),
    });
  }

  // PRODUCT QUESTIONS (câu hỏi câu trả lời sản phẩm)
  async getProductQuestions(
    productId: number,
    opts?: { highlightQuestionId?: number | null }
  ): Promise<ProductQuestionItem[]> {
    const sp = new URLSearchParams();
    sp.set('product_id', String(productId));
    sp.set('limit', '200');
    if (opts?.highlightQuestionId != null && opts.highlightQuestionId > 0) {
      sp.set('highlight_question_id', String(opts.highlightQuestionId));
    }
    return this.fetch<ProductQuestionItem[]>(`/product-questions/for-product?${sp.toString()}`);
  }

  async askProductQuestion(productId: number, content: string): Promise<ProductQuestionItem> {
    return this.fetch<ProductQuestionItem>('/product-questions/ask', {
      method: 'POST',
      body: JSON.stringify({ product_id: productId, content: content.trim() }),
    });
  }

  /** Người đã mua hàng trả lời câu hỏi (cần đăng nhập và đã mua sản phẩm). */
  async replyToQuestion(questionId: number, content: string): Promise<ProductQuestionItem> {
    return this.fetch<ProductQuestionItem>(`/product-questions/reply/${questionId}`, {
      method: 'POST',
      body: JSON.stringify({ content: content.trim() }),
    });
  }

  /** Bấm/bỏ bấm nút Hữu ích (cần đăng nhập). Trả về { useful, user_has_voted }. */
  async toggleQuestionUseful(questionId: number): Promise<{ useful: number; user_has_voted: boolean }> {
    return this.fetch<{ useful: number; user_has_voted: boolean }>(
      `/product-questions/useful/${questionId}/toggle`,
      { method: 'POST' }
    );
  }

  // PRODUCT REVIEWS (đánh giá - chỉ admin trả lời)
  async getProductReviews(productId: number): Promise<ProductReviewItem[]> {
    return this.fetch<ProductReviewItem[]>(
      `/product-reviews/for-product?product_id=${productId}&limit=100`
    );
  }

  async toggleReviewUseful(reviewId: number): Promise<{ useful: number; user_has_voted: boolean }> {
    return this.fetch<{ useful: number; user_has_voted: boolean }>(
      `/product-reviews/useful/${reviewId}/toggle`,
      { method: 'POST' }
    );
  }

  /** Lấy danh sách product_id mà user đã đánh giá. */
  async getUserReviewedProductIds(productIds: number[]): Promise<{ product_ids: number[] }> {
    if (productIds.length === 0) return { product_ids: [] };
    return this.fetch<{ product_ids: number[] }>(
      `/product-reviews/user-reviewed-ids?product_ids=${productIds.join(',')}`
    );
  }

  /** Kiểm tra user có được phép đánh giá sản phẩm (đã mua và nhận hàng). */
  async canReviewProduct(productId: number): Promise<{ can_review: boolean; reason?: string }> {
    try {
      return await this.fetch<{ can_review: boolean; reason?: string }>(
        `/product-reviews/can-review?product_id=${productId}`,
        { quiet: true },
      );
    } catch {
      return { can_review: false, reason: 'Không kiểm tra được quyền đánh giá' };
    }
  }

  async submitProductReview(data: { product_id: number; star: number; title?: string; content: string; images?: string[] }): Promise<ProductReviewItem> {
    return this.fetch<ProductReviewItem>('/product-reviews/submit', {
      method: 'POST',
      body: JSON.stringify({
        product_id: data.product_id,
        star: data.star,
        title: data.title || '',
        content: data.content.trim(),
        images: data.images || [],
      }),
    });
  }

  // AUTH
  async login(credentials: any): Promise<AuthResponse> {
    // Format đúng cho backend
    const payload = {
      phone: credentials.phone,
      date_of_birth: credentials.date_of_birth || credentials.password
    };
    
    console.log('🔐 Login payload:', payload);
    
    const result = await this.fetch<AuthResponse>('/auth/login', {
      method: 'POST',
      body: JSON.stringify(payload)
    });
    
    // Lưu token
    if (result.access_token && typeof window !== 'undefined') {
      localStorage.setItem('access_token', result.access_token);
      console.log('💾 Token saved to localStorage');
    }
    
    return result;
  }

  async register(userData: any): Promise<any> {
    return this.fetch('/auth/register', {
      method: 'POST',
      body: JSON.stringify(userData)
    });
  }

  async getProfile(): Promise<any> {
    return this.fetch('/auth/me');
  }

  /** Link hộp thư NanoAI — chỉ tài khoản shop đã gán quản trị. */
  async getLinkedAdminNanoAiInbox(): Promise<{ url: string }> {
    return this.fetch<{ url: string }>('/auth/nanoai-inbox-link');
  }

  async requestStepUp(
    purpose: 'sensitive_action' | 'admin_elevation',
    resend = false,
  ): Promise<{
    challenge_id: string;
    expires_in_minutes: number;
    message: string;
    reused?: boolean;
    resend_available_in_seconds?: number;
  }> {
    return this.fetch('/auth/step-up/request', {
      method: 'POST',
      body: JSON.stringify({ purpose, resend }),
    });
  }

  async verifyStepUp(
    challengeId: string,
    otp: string,
  ): Promise<{ ok: boolean; expires_in_minutes: number; message: string }> {
    return this.fetch('/auth/step-up/verify', {
      method: 'POST',
      body: JSON.stringify({ challenge_id: challengeId, otp }),
    });
  }

  /** Phiên khách đã đăng nhập + admin được liên kết → JWT admin (lưu vào admin_token). */
  async exchangeLinkedAdminSession(): Promise<{
    access_token: string;
    token_type: string;
    admin_id: number;
    username: string;
    role: string;
    modules?: string[] | null;
  }> {
    return this.fetch('/auth/admin-session-token', {
      method: 'POST',
      body: '{}',
    });
  }

  // ADDRESSES (Sổ địa chỉ)
  async getAddresses(): Promise<UserAddress[]> {
    return this.fetch<UserAddress[]>('/addresses/');
  }

  async getDefaultAddress(): Promise<UserAddress | null> {
    return this.fetch<UserAddress | null>('/addresses/default');
  }

  async getAddress(id: number): Promise<UserAddress> {
    return this.fetch<UserAddress>(`/addresses/${id}`);
  }

  async createAddress(data: AddressCreateInput): Promise<UserAddress> {
    return this.fetch<UserAddress>('/addresses/', {
      method: 'POST',
      body: JSON.stringify(data),
    });
  }

  async updateAddress(id: number, data: AddressUpdateInput): Promise<UserAddress> {
    return this.fetch<UserAddress>(`/addresses/${id}`, {
      method: 'PUT',
      body: JSON.stringify(data),
    });
  }

  async setDefaultAddress(id: number): Promise<UserAddress> {
    return this.fetch<UserAddress>(`/addresses/${id}/set-default`, {
      method: 'POST',
    });
  }

  async deleteAddress(id: number): Promise<void> {
    return this.fetch(`/addresses/${id}`, { method: 'DELETE' });
  }

  // BANK ACCOUNTS (public - cho trang đặt cọc)
  async getDepositPolicy(): Promise<{
    partial_percent: number;
    min_amount: number;
    high_order_amount?: number;
    high_order_percent?: number;
  }> {
    return this.fetch<{
      partial_percent: number;
      min_amount: number;
      high_order_amount?: number;
      high_order_percent?: number;
    }>('/bank-accounts/deposit-percent', { quiet: true });
  }

  async getDepositPercent(): Promise<number> {
    const data = await this.getDepositPolicy();
    return Number(data?.partial_percent);
  }

  async getBankAccounts(): Promise<BankAccountInfo[]> {
    const rows = await this.fetch<BankAccountInfo[]>('/bank-accounts/');
    return rows.map((r) => ({
      ...r,
      bank_short_name: r.bank_short_name ?? r.bank_code ?? null,
    }));
  }

  // LOYALTY
  async getMyLoyaltyStatus(): Promise<any> {
    return this.fetch('/loyalty/my-status');
  }

  async getMyBirthdayPromoStatus(): Promise<{
    active: boolean;
    percent: number;
    days_until: number | null;
    next_birthday: string | null;
  }> {
    return this.fetch('/birthday-promo/me');
  }

  async getSiteSaleCalendar(): Promise<import('@/types/api').SiteSaleCalendarState> {
    return this.fetch('/sale-calendar/current');
  }

  async getCurrentMarketingBanners(): Promise<import('@/types/api').MarketingBannerCurrentResponse> {
    return this.fetch('/marketing-banners/current', { quiet: true });
  }

  async getCurrentAppWebIcon(): Promise<import('@/types/api').CurrentAppWebIconResponse> {
    return this.fetch('/marketing-icons/current', { quiet: true });
  }

  async getWelcomePromoEligibility(): Promise<WelcomePromoStatus> {
    return this.fetch('/promotions/welcome-eligibility');
  }

  async getWelcomePromoProgram(): Promise<PromotionVoucherListResponse> {
    return this.fetch('/promotions/welcome');
  }

  async getMyPromoVouchers(subtotal?: number): Promise<PromotionVoucherListResponse> {
    const sp = new URLSearchParams();
    if (subtotal != null && subtotal > 0) sp.set('subtotal', String(subtotal));
    const qs = sp.toString();
    return this.fetch(`/promotions/my-vouchers${qs ? `?${qs}` : ''}`);
  }

  async validatePromoCode(payload: {
    code: string;
    subtotal?: number;
  }): Promise<{
    valid: boolean;
    code: string;
    discount_percent: number;
    max_discount_amount: number;
    estimated_discount: number;
    message: string;
  }> {
    return this.fetch('/promotions/validate', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  }

  async getLoyaltyTiers(): Promise<any[]> {
    return this.fetch<any[]>('/loyalty/tiers');
  }

  async getAffiliateMe(): Promise<{
    referral_code: string;
    referral_link: string;
    referred_by_user_id: number | null;
    balance: number;
    pending_balance: number;
    affiliate_enabled: boolean;
    commission_percent: number;
    min_withdrawal: number;
    ref_cookie_days: number;
    commission_policy?: string | null;
    affiliate_status: string;
    affiliate_application?: {
      id: number;
      user_id: number;
      status: string;
      social_links: string[];
      note?: string | null;
      admin_note?: string | null;
      submitted_at: string;
      reviewed_at?: string | null;
    } | null;
    total_commissions_confirmed: number;
    total_commissions_pending: number;
    total_orders_referred: number;
  }> {
    return this.fetch('/affiliate/me');
  }

  async attributeAffiliateReferral(referralCode: string): Promise<{ ok: boolean; referred_by_user_id: number | null }> {
    return this.fetch('/affiliate/attribute', {
      method: 'POST',
      body: JSON.stringify({ referral_code: referralCode }),
    });
  }

  async submitAffiliateApplication(data: { social_links: string[]; note?: string | null }): Promise<any> {
    return this.fetch('/affiliate/application', {
      method: 'POST',
      body: JSON.stringify(data),
    });
  }

  async getAffiliateReferredOrders(skip = 0, limit = 50): Promise<Array<{
    order_id: number;
    order_code: string | null;
    buyer_label: string;
    buyer_name: string;
    buyer_phone: string;
    buyer_address: string;
    product_summary: string;
    order_total: number;
    order_status: string;
    order_status_label: string;
    commission_amount: number;
    commission_percent: number;
    commission_status: string;
    commission_status_label: string;
    withdrawable: boolean;
    order_created_at: string;
    commission_created_at: string | null;
    commission_confirmed_at: string | null;
  }>> {
    return this.fetch(`/affiliate/referred-orders?skip=${skip}&limit=${limit}`);
  }

  async getWalletTransactions(skip = 0, limit = 50): Promise<Array<{
    id: number;
    tx_type: string;
    tx_type_label?: string | null;
    amount: number;
    balance_after: number;
    pending_after: number;
    description?: string | null;
    reference_type?: string | null;
    reference_id?: number | null;
    order_code?: string | null;
    order_status?: string | null;
    order_status_label?: string | null;
    product_summary?: string | null;
    affects_bucket?: 'withdrawable' | 'pending' | 'both' | null;
    created_at: string;
  }>> {
    return this.fetch(`/affiliate/wallet/transactions?skip=${skip}&limit=${limit}`);
  }

  async getAffiliateBankAccount(): Promise<{
    bank_name: string;
    bank_account: string;
    account_holder: string;
    updated_at?: string;
  } | null> {
    return this.fetch('/affiliate/bank-account');
  }

  async saveAffiliateBankAccount(data: {
    bank_name: string;
    bank_account: string;
    account_holder: string;
    otp: string;
  }): Promise<any> {
    return this.fetch('/affiliate/bank-account', {
      method: 'PUT',
      body: JSON.stringify(data),
    });
  }

  async requestAffiliateBankAccountOtp(data: {
    bank_name: string;
    bank_account: string;
    account_holder: string;
  }): Promise<{ ok: boolean; email: string; expires_in_minutes: number; message: string }> {
    return this.fetch('/affiliate/bank-account/otp', {
      method: 'POST',
      body: JSON.stringify(data),
    });
  }

  async requestWalletWithdraw(amount: number): Promise<any> {
    return this.fetch('/affiliate/wallet/withdraw', {
      method: 'POST',
      body: JSON.stringify({ amount }),
    });
  }

  async getMyWalletWithdrawals(skip = 0, limit = 50): Promise<any[]> {
    return this.fetch(`/affiliate/wallet/withdrawals?skip=${skip}&limit=${limit}`);
  }

  async updateProfile(userData: any): Promise<any> {
    return this.fetch('/auth/me', {
      method: 'PUT',
      body: JSON.stringify(userData)
    });
  }

  async sendForgotDobOtp(phone: string): Promise<{ message: string; phone: string; provider: string }> {
    return this.fetch('/auth/send-forgot-dob-otp', {
      method: 'POST',
      body: JSON.stringify({ phone: phone.trim() })
    });
  }

  async forgotDateOfBirth(phone: string, otpCode: string): Promise<any> {
    return this.fetch('/auth/forgot-date-of-birth', {
      method: 'POST',
      body: JSON.stringify({ phone: phone.trim(), otp_code: otpCode.trim() })
    });
  }

  // DEBUG: Kiểm tra token
  async debugCheckToken(): Promise<any> {
    const token = typeof window !== 'undefined' ? localStorage.getItem('access_token') : null;
    console.log('🔍 Debug token:', token);
    
    if (!token) {
      return { error: 'No token' };
    }
    
    try {
      // Test token bằng cách gọi profile
      const profile = await this.getProfile();
      return { token: token.substring(0, 50) + '...', valid: true, profile };
    } catch (error) {
      return { token: token.substring(0, 50) + '...', valid: false, error };
    }
  }

  // COMPATIBILITY
  simple = {
    getProductBySlug: async (slug: string) => {
        try {
            const product = await this.getProductBySlug(slug);
            return { found: true, product };
        } catch {
            return { found: false };
        }
    }
  };

  // ========== CATEGORY SEO ==========
  
  /** Kiểm tra danh mục: redirect hay noindex. Mỗi ý định chỉ SEO một trang. */
  async checkCategoryRedirect(path: string): Promise<{
    should_redirect: boolean;
    redirect_to: string | null;
    seo_indexable?: boolean;
    canonical_url?: string | null;
  }> {
    try {
      const url = `${getApiBaseUrl()}/category-seo/check-redirect?path=${encodeURIComponent(path)}`;
      const res = await fetch(url);
      if (!res.ok) return { should_redirect: false, redirect_to: null };
      return await res.json();
    } catch {
      return { should_redirect: false, redirect_to: null };
    }
  }

  /** Lấy tất cả redirects đã approved */
  async getCategorySeoRedirects(): Promise<{ total: number; redirects: Array<{ from: string; to: string; source_name: string; canonical_name: string }> }> {
    try {
      const url = `${getApiBaseUrl()}/category-seo/redirects`;
      const res = await fetch(url);
      if (!res.ok) return { total: 0, redirects: [] };
      return await res.json();
    } catch {
      return { total: 0, redirects: [] };
    }
  }

  /** Chạy scan SEO danh mục (phát hiện trùng, tạo mapping, tự duyệt nếu confidence cao) */
  async runCategorySeoScan(forceRescan = false): Promise<{
    status: string;
    message: string;
    total_categories?: number;
    duplicates_found?: number;
    auto_approved?: number;
    details?: Array<{ category: string; path: string; is_duplicate: boolean; canonical?: string; status: string }>;
  }> {
    return this.fetchAdmin(`/category-seo/scan${forceRescan ? '?force_rescan=true' : ''}`);
  }

  /** Gộp sản phẩm từ danh mục không SEO (redirect/noindex) vào danh mục canonical. Cần gọi sau khi đã approve mappings. */
  async runCategorySeoMerge(): Promise<{
    status: string;
    message: string;
    merged_mappings: number;
    products_updated: number;
    details?: Array<{ source_path: string; canonical_path: string; products_updated: number }>;
  }> {
    return this.fetchAdmin(`/category-seo/merge-non-seo`, { method: 'POST' });
  }

  /** Lấy tổng quan SEO danh mục */
  async getCategorySeoSummary(): Promise<{
    total_categories: number;
    total_mappings: number;
    pending_review: number;
    approved: number;
    rejected: number;
    active_redirects: number;
    coverage: string;
  }> {
    try {
      return await this.fetchAdmin(`/category-seo/summary`);
    } catch {
      return {
        total_categories: 0,
        total_mappings: 0,
        pending_review: 0,
        approved: 0,
        rejected: 0,
        active_redirects: 0,
        coverage: '0%'
      };
    }
  }

  // ========== CATEGORY MANAGEMENT ==========

  /** Chuyển danh mục cấp 2 xuống cấp 3 */
  async moveLevel2ToLevel3(params: {
    category: string;
    subcategory: string;
    target_subcategory: string;
    new_sub_subcategory_name?: string;
  }): Promise<{
    status: string;
    message: string;
    products_updated: number;
    from: string;
    to: string;
  }> {
    const query = new URLSearchParams();
    query.append('category', params.category);
    query.append('subcategory', params.subcategory);
    query.append('target_subcategory', params.target_subcategory);
    if (params.new_sub_subcategory_name) {
      query.append('new_sub_subcategory_name', params.new_sub_subcategory_name);
    }
    
    return this.fetchAdmin(`/category-seo/move-level2-to-level3?${query.toString()}`, {
      method: 'POST'
    });
  }

  /** Chuyển danh mục cấp 3 lên cấp 2 */
  async moveLevel3ToLevel2(params: {
    category: string;
    subcategory: string;
    sub_subcategory: string;
    new_subcategory_name?: string;
  }): Promise<{
    status: string;
    message: string;
    products_updated: number;
    from: string;
    to: string;
  }> {
    const query = new URLSearchParams();
    query.append('category', params.category);
    query.append('subcategory', params.subcategory);
    query.append('sub_subcategory', params.sub_subcategory);
    if (params.new_subcategory_name) {
      query.append('new_subcategory_name', params.new_subcategory_name);
    }
    
    return this.fetchAdmin(`/category-seo/move-level3-to-level2?${query.toString()}`, {
      method: 'POST'
    });
  }

  /** Đổi cấp danh mục giữa cấp 2 và cấp 3 */
  async swapLevel2Level3(params: {
    category: string;
    subcategory: string;
    sub_subcategory: string;
  }): Promise<{
    status: string;
    message: string;
    products_updated: number;
    from: string;
    to: string;
  }> {
    const query = new URLSearchParams();
    query.append('category', params.category);
    query.append('subcategory', params.subcategory);
    query.append('sub_subcategory', params.sub_subcategory);

    return this.fetchAdmin(`/category-seo/swap-level2-level3?${query.toString()}`, {
      method: 'POST'
    });
  }

  /** Đổi tên danh mục cấp 2 hoặc cấp 3 */
  async renameCategory(params: {
    level: 2 | 3;
    category: string;
    subcategory?: string;
    sub_subcategory?: string;
    new_name: string;
  }): Promise<{
    status: string;
    message: string;
    products_updated: number;
  }> {
    const query = new URLSearchParams();
    query.append('level', String(params.level));
    query.append('category', params.category);
    if (params.subcategory) query.append('subcategory', params.subcategory);
    if (params.sub_subcategory) query.append('sub_subcategory', params.sub_subcategory);
    query.append('new_name', params.new_name);

    return this.fetchAdmin(`/category-seo/rename-category?${query.toString()}`, {
      method: 'POST'
    });
  }

  /** Tạo lại SEO body cho danh mục */
  async generateSeoBodies(params?: {
    force?: boolean;
    dry_run?: boolean;
    path?: string;
    delay?: number;
  }): Promise<any> {
    const query = new URLSearchParams();
    if (params?.force) query.append('force', 'true');
    if (params?.dry_run) query.append('dry_run', 'true');
    if (params?.path) query.append('path', params.path);
    if (params?.delay !== undefined) query.append('delay', String(params.delay));

    return this.fetchAdmin(`/category-seo/seo-bodies/generate?${query.toString()}`, {
      method: 'POST'
    });
  }

  /** Lấy trạng thái chạy SEO body */
  async getSeoBodiesStatus(): Promise<any> {
    return this.fetchAdmin(`/category-seo/seo-bodies/status`);
  }

  /** Cài đặt chế độ tự động / tay (Gemini danh mục sau import API) — lưu DB */
  async getCategorySeoAppSettings(): Promise<{
    gemini_auto_enabled_admin: boolean;
    env_allows_gemini_auto: boolean;
    gemini_auto_effective: boolean;
    gemini_whitelist_only_env: boolean;
  }> {
    return this.fetchAdmin(`/category-seo/app-settings`);
  }

  async putCategorySeoAppSettings(payload: { gemini_auto_enabled: boolean }): Promise<any> {
    return this.fetchAdmin(`/category-seo/app-settings`, {
      method: 'PUT',
      body: JSON.stringify(payload),
    });
  }

  /** Catalog danh mục + thống kê Gemini đích */
  async getGeminiTargetsCatalog(): Promise<any> {
    return this.fetchAdmin(`/category-seo/gemini-targets/catalog`);
  }

  /** Bật/tắt danh mục trong whitelist Gemini SEO */
  async setGeminiTargets(payload: { paths: string[]; enabled: boolean }): Promise<{ status: string; affected: number }> {
    return this.fetchAdmin(`/category-seo/gemini-targets`, {
      method: 'PUT',
      body: JSON.stringify(payload),
    });
  }

  /** Chạy Gemini meta description + seo_body cho paths (hoặc toàn bộ whitelist nếu paths rỗng) */
  async runGeminiTargets(payload?: {
    paths?: string[];
    force_description?: boolean;
    force_body?: boolean;
    delay?: number;
  }): Promise<any> {
    return this.fetchAdmin(`/category-seo/gemini-targets/run`, {
      method: 'POST',
      body: JSON.stringify(payload || {}),
    });
  }

  async getGeminiTargetsJobStatus(): Promise<any> {
    return this.fetchAdmin(`/category-seo/gemini-targets/status`);
  }

  /** Lấy danh sách rules */
  async getCategoryRules(): Promise<{ total: number; rules: any[] }> {
    return this.fetchAdmin(`/category-seo/rules`);
  }

  /** Tạo rule mới */
  async createCategoryRule(params: {
    rule_type: string;
    level?: number;
    category: string;
    subcategory?: string;
    sub_subcategory?: string;
    source_subcategories?: string[];
    target_name?: string;
  }): Promise<{ status: string; rule_id: number }> {
    const query = new URLSearchParams();
    query.append('rule_type', params.rule_type);
    if (params.level !== undefined) query.append('level', String(params.level));
    query.append('category', params.category);
    if (params.subcategory) query.append('subcategory', params.subcategory);
    if (params.sub_subcategory) query.append('sub_subcategory', params.sub_subcategory);
    if (params.source_subcategories && params.source_subcategories.length > 0) {
      query.append('source_subcategories', params.source_subcategories.join(','));
    }
    if (params.target_name) query.append('target_name', params.target_name);
    return this.fetchAdmin(`/category-seo/rules?${query.toString()}`, { method: 'POST' });
  }

  /** Cập nhật rule */
  async updateCategoryRule(ruleId: number, payload: any): Promise<{ status: string; rule_id: number }> {
    return this.fetchAdmin(`/category-seo/rules/${ruleId}`, {
      method: 'PUT',
      body: JSON.stringify(payload),
    });
  }

  /** Xóa rule */
  async deleteCategoryRule(ruleId: number): Promise<{ status: string }> {
    return this.fetchAdmin(`/category-seo/rules/${ruleId}`, { method: 'DELETE' });
  }

  /** Áp dụng rule cho sản phẩm cũ */
  async applyCategoryRules(): Promise<{ status: string; updated: number }> {
    return this.fetchAdmin(`/category-seo/rules/apply`, { method: 'POST' });
  }

  /** Export rules */
  async exportCategoryRules(): Promise<{ rules: any[] }> {
    return this.fetchAdmin(`/category-seo/rules/export`);
  }

  /** Import rules */
  async importCategoryRules(payload: { rules: any[]; replace?: boolean }): Promise<{ status: string; created: number; replaced: boolean }> {
    const query = new URLSearchParams();
    if (payload.replace) query.append('replace', 'true');
    return this.fetchAdmin(`/category-seo/rules/import?${query.toString()}`, {
      method: 'POST',
      body: JSON.stringify({ rules: payload.rules }),
    });
  }

  /** Lấy mapping đầu→cuối */
  async getFinalMappings(): Promise<{ total: number; mappings: any[] }> {
    return this.fetchAdmin(`/category-seo/mappings-final`);
  }

  /** Tạo mapping */
  async createFinalMapping(payload: any): Promise<{ status: string; mapping_id: number; products_updated?: number }> {
    return this.fetchAdmin(`/category-seo/mappings-final`, {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  }

  /** Cập nhật mapping */
  async updateFinalMapping(id: number, payload: any): Promise<{ status: string; mapping_id: number; products_updated?: number }> {
    return this.fetchAdmin(`/category-seo/mappings-final/${id}`, {
      method: 'PUT',
      body: JSON.stringify(payload),
    });
  }

  /** Xóa mapping */
  async deleteFinalMapping(id: number): Promise<{ status: string }> {
    return this.fetchAdmin(`/category-seo/mappings-final/${id}`, { method: 'DELETE' });
  }

  /** Áp dụng mapping cho sản phẩm cũ */
  async applyFinalMappings(): Promise<{
    status: string;
    updated: number;
    category_ids_resynced?: number;
  }> {
    return this.fetchAdmin(`/category-seo/mappings-final/apply`, { method: 'POST' });
  }

  /** Gán lại category_id (FK cat3) từ 3 cột tên — cluster `/c/<slug>` đếm SP theo FK */
  async resyncFinalMappingProductCategoryIds(isActiveOnly = true): Promise<{
    status: string;
    products_updated: number;
  }> {
    const sp = new URLSearchParams();
    if (!isActiveOnly) sp.set('is_active_only', 'false');
    const q = sp.toString();
    return this.fetchAdmin(`/category-seo/mappings-final/resync-product-category-ids${q ? `?${q}` : ''}`, {
      method: 'POST',
    });
  }

  /** Export mapping */
  async exportFinalMappings(): Promise<{ mappings: any[] }> {
    return this.fetchAdmin(`/category-seo/mappings-final/export`);
  }

  /** Import mapping */
  async importFinalMappings(payload: { mappings: any[]; replace?: boolean }): Promise<{
    status: string;
    created: number;
    replaced: boolean;
    products_updated?: number;
    category_ids_resynced?: number;
  }> {
    const query = new URLSearchParams();
    if (payload.replace) query.append('replace', 'true');
    return this.fetchAdmin(`/category-seo/mappings-final/import?${query.toString()}`, {
      method: 'POST',
      body: JSON.stringify({ mappings: payload.mappings }),
    });
  }

  /** Gộp các danh mục cấp 2 */
  async mergeLevel2Categories(params: {
    category: string;
    source_subcategories: string[];
    target_subcategory?: string;
    new_target_name?: string;
  }): Promise<{
    status: string;
    message: string;
    products_updated: number;
    merged_categories: string[];
    target_category: string;
  }> {
    const query = new URLSearchParams();
    query.append('category', params.category);
    params.source_subcategories.forEach(sub => {
      query.append('source_subcategories', sub);
    });
    if (params.target_subcategory) {
      query.append('target_subcategory', params.target_subcategory);
    }
    if (params.new_target_name) {
      query.append('new_target_name', params.new_target_name);
    }
    
    return this.fetchAdmin(`/category-seo/merge-level2?${query.toString()}`, {
      method: 'POST'
    });
  }

  /** Gộp các danh mục cấp 3 */
  async mergeLevel3Categories(params: {
    category: string;
    subcategory: string;
    source_sub_subcategories: string[];
    target_sub_subcategory?: string;
    new_target_name?: string;
  }): Promise<{
    status: string;
    message: string;
    products_updated: number;
    merged_categories: string[];
    target_category: string;
  }> {
    const query = new URLSearchParams();
    query.append('category', params.category);
    query.append('subcategory', params.subcategory);
    params.source_sub_subcategories.forEach(sub => {
      query.append('source_sub_subcategories', sub);
    });
    if (params.target_sub_subcategory) {
      query.append('target_sub_subcategory', params.target_sub_subcategory);
    }
    if (params.new_target_name) {
      query.append('new_target_name', params.new_target_name);
    }
    
    return this.fetchAdmin(`/category-seo/merge-level3?${query.toString()}`, {
      method: 'POST'
    });
  }

  // NOTIFICATIONS
  async getMyNotifications(skip = 0, limit = 100): Promise<any[]> {
    return this.fetch<any[]>(`/notifications/?skip=${skip}&limit=${limit}`);
  }

  async getMyNotificationsPage(skip = 0, limit = 20): Promise<{
    items: any[];
    total: number;
    skip: number;
    limit: number;
    has_more: boolean;
  }> {
    return this.fetch(`/notifications/page?skip=${skip}&limit=${limit}`);
  }

  async subscribeNewsletter(email: string): Promise<{ ok: boolean; message: string }> {
    return this.fetch<{ ok: boolean; message: string }>('/newsletter/subscribe', {
      method: 'POST',
      body: JSON.stringify({ email: email.trim(), source: 'footer' }),
    });
  }

  async getUnreadNotificationCount(): Promise<number> {
    const call = async () => {
      const n = await this.fetch<number | null>('/notifications/unread-count', { quiet: true });
      if (n == null || n === undefined) return 0;
      const parsed = typeof n === 'number' ? n : Number(n);
      return Number.isFinite(parsed) ? parsed : 0;
    };
    try {
      return await call();
    } catch {
      await new Promise((r) => setTimeout(r, 650));
      try {
        return await call();
      } catch {
        return 0;
      }
    }
  }

  async markNotificationAsRead(id: number): Promise<any> {
    return this.fetch(`/notifications/${id}/read`, { method: 'PUT' });
  }

  async markAllNotificationsAsRead(): Promise<any> {
    return this.fetch('/notifications/read-all', { method: 'PUT' });
  }

  async getPushVapidKey(): Promise<{ public_key: string }> {
    return this.fetch<{ public_key: string }>('/push/vapid-public-key', { method: 'GET', quiet: true });
  }

  async registerPushSubscription(body: {
    endpoint: string;
    keys: { p256dh: string; auth: string };
    user_agent?: string;
  }): Promise<{ ok: boolean; message?: string }> {
    return this.fetch('/push/subscribe', {
      method: 'POST',
      body: JSON.stringify(body),
      quiet: true,
    });
  }

  async unregisterPushSubscription(endpoint: string): Promise<{ ok: boolean }> {
    return this.fetch('/push/unsubscribe', {
      method: 'POST',
      body: JSON.stringify({ endpoint }),
    });
  }

  async importNotifications(file: File): Promise<any> {
    const formData = new FormData();
    formData.append('file', file);
    
    const token = typeof window !== 'undefined' ? localStorage.getItem('access_token') : null;
    const headers: Record<string, string> = {};
    if (token) headers['Authorization'] = `Bearer ${token}`;

    const response = await fetch(`${getApiBaseUrl()}/notifications/import`, {
      method: 'POST',
      headers,
      body: formData
    });

    if (!response.ok) {
      const errorText = await response.text();
      let errorData;
      try {
        errorData = JSON.parse(errorText);
      } catch {
        errorData = { detail: errorText };
      }
      throw new Error(errorData.detail || errorText);
    }
    return await response.json();
  }

  /** Tìm sản phẩm theo ảnh (proxy backend → NanoAI; không gửi khóa NanoAI từ trình duyệt). */
  async nanoaiImageSearch(file: File, limit = NANOAI_IMAGE_SEARCH_LIMIT): Promise<NanoaiSearchResponse> {
    const url = `${getApiBaseUrl()}/nanoai/image-search`;
    const headers: Record<string, string> = { ...ngrokFetchHeaders() };
    const token = typeof window !== 'undefined' ? localStorage.getItem('access_token') : null;
    if (token) headers['Authorization'] = `Bearer ${token}`;
    const guestSid = typeof window !== 'undefined' ? getGuestSessionId() : null;
    if (guestSid) headers['X-Guest-Session-Id'] = guestSid;

    const formData = new FormData();
    formData.append('file', file);
    formData.append('limit', String(limit));

    const response = await fetch(url, {
      method: 'POST',
      headers,
      body: formData,
      credentials: 'include',
    });
    const raw = await response.text();
    let data: unknown;
    try {
      data = raw ? JSON.parse(raw) : {};
    } catch {
      data = { detail: raw || `HTTP ${response.status}` };
    }
    if (!response.ok) {
      const d = data as { detail?: string | string[]; error?: string };
      const detail = d.detail;
      const msg =
        typeof detail === 'string'
          ? detail
          : Array.isArray(detail)
            ? detail.join(', ')
            : d.error || `Lỗi ${response.status}`;
      throw new Error(humanizeNanoaiImageSearchError(msg) || msg);
    }
    const out = data as NanoaiSearchResponse;
    if (!Array.isArray(out.products)) {
      out.products = [];
    }
    if (out.error) {
      out.error = humanizeNanoaiImageSearchError(String(out.error)) || out.error;
    }
    return out;
  }

  /**
   * Tìm sản phẩm theo chữ (vector NanoAI) — proxy backend; `q` tối thiểu 2 ký tự trên server.
   * `limit` tối đa 100 (khớp backend); số thẻ hiển thị = độ dài `products` trả về; lazy load chỉ bóc dần danh sách đã tải.
   */
  async nanoaiTextSearch(q: string, limit = NANOAI_TEXT_SEARCH_LIMIT): Promise<NanoaiSearchResponse> {
    const trimmed = (q || '').trim();
    if (trimmed.length < 2) {
      return { ok: true, products: [], error: null };
    }
    return this.fetch<NanoaiSearchResponse>('/nanoai/text-search', {
      method: 'POST',
      body: JSON.stringify({ q: trimmed, limit }),
    }).catch((error) => ({
      ok: false,
      products: [],
      error: error instanceof Error ? error.message : 'NanoAI tạm thời không phản hồi.',
    }));
  }

  /** Token ngắn hạn để widget NanoAI tự đăng nhập theo user shop hiện tại. */
  async nanoaiCustomerToken(): Promise<NanoAiCustomerTokenResponse> {
    return this.fetch<NanoAiCustomerTokenResponse>('/nanoai/customer-token', {
      method: 'GET',
      quiet: true,
    });
  }
}

export const apiClient = new ApiClient();