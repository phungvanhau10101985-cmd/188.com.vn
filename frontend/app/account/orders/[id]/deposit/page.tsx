'use client';

import { useState, useEffect, useMemo, useRef } from 'react';
import Link from 'next/link';
import { useParams } from 'next/navigation';
import { apiClient } from '@/lib/api-client';
import type { BankAccountInfo } from '@/lib/api-client';
import { useToast } from '@/components/ToastProvider';
import { buildQrFromTemplate } from '@/lib/deposit-qr';
import DepositBankPaySheet from '@/components/deposit/DepositBankPaySheet';
import { buildSepayTransferContent } from '@/lib/sepay-transfer-content';
import { detectInAppBrowser, getInAppBrowserSaveHint, getInAppBrowserShortName, isLikelyMobile, type InAppBrowserKind } from '@/lib/in-app-browser';
import { saveImageBlob, trySaveFilePicker, trySyncBlobDownload } from '@/lib/save-image-blob';
import { trackEvent } from '@/lib/analytics';
import {
  trackMetaDepositPageView,
  trackMetaOrderAwaitingDeposit,
  trackMetaPurchase,
  trackMetaPageView,
  trackMetaViewDepositPayment,
  cartItemsFromOrderLines,
  cartItemsFromOrderOrFallback,
  type OrderApiLineForMeta,
} from '@/lib/meta-pixel';
import {
  trackTikTokCompletePayment,
  trackTikTokDepositCheckoutPage,
  trackTikTokPageView,
  trackTikTokPlaceAnOrder,
} from '@/lib/tiktok-pixel';
import {
  trackGoogleAdsDepositCheckoutPage,
  trackGoogleAdsOrderAwaitingDeposit,
  trackGoogleAdsPurchase,
  peekGoogleAdsConversionSendTo,
} from '@/lib/google-ads-gtag';
import OrderGoogleCustomerReviews from '@/components/OrderGoogleCustomerReviews';
import { markGoogleCustomerReviewsForOrder } from '@/lib/google-customer-reviews';
import { useGoogleCustomerReviewsMerchantId } from '@/lib/use-google-customer-reviews-merchant-id';
import { partialPercentForGoods } from '@/lib/order-deposit';
import { useDepositPolicy } from '@/lib/use-deposit-percent';
import { BUSINESS_ZALO } from '@/lib/business-info';
import { fetchPublicSiteEmbeds, resolveZaloClickUrl } from '@/lib/site-embeds-public';
import { DepositReassure, WhyDepositDisclosure } from '@/components/deposit/DepositTrust';

const META_OD_AWAITING_LS = (orderId: number) => `meta_order_awaiting_deposit_${orderId}`;

interface Order {
  id: number;
  order_code: string;
  customer_email?: string;
  customer_phone?: string;
  created_at?: string;
  estimated_delivery?: string | null;
  deposit_amount?: number | string;
  deposit_paid?: number | string;
  remaining_amount?: number | string;
  total_amount?: number | string;
  subtotal?: number | string;
  shipping_fee?: number | string;
  discount_amount?: number | string;
  deposit_offer_amount?: number | string | null;
  deposit_offer_expires_at?: string | null;
  deposit_offer_applied_at?: string | null;
  status: string;
  requires_deposit?: boolean;
  deposit_type?: string;
  deposit_percentage?: number;
  items?: OrderApiLineForMeta[];
}

function orderMoney(
  order: Order,
  key: 'total_amount' | 'deposit_amount' | 'deposit_paid' | 'remaining_amount'
): number {
  const v = order[key];
  if (v == null) return 0;
  if (typeof v === 'number') return Number.isFinite(v) ? v : 0;
  const n = Number(v);
  return Number.isFinite(n) ? n : 0;
}

const POST_DEPOSIT_STATUSES = new Set([
  'deposit_paid',
  'confirmed',
  'processing',
  'shipping',
  'delivered',
  'completed',
]);

/** Đơn đã cọc xong — kể cả khi timeline đẩy status sang processing ngay sau webhook. */
function shouldShowDepositSuccessPage(order: Order): boolean {
  if (!order.requires_deposit) return false;
  if (order.status === 'cancelled' || order.status === 'pending') return false;
  if (orderMoney(order, 'deposit_paid') > 0) return true;
  return POST_DEPOSIT_STATUSES.has(order.status);
}

function depositSuccessStatusLabel(order: Order): string {
  if (order.status === 'confirmed') return 'Đã xác nhận đơn (cọc 100%)';
  if (order.status === 'processing') return 'Đã đặt cọc — đang xử lý đơn';
  return 'Đã đặt cọc';
}

// --- Helper Components ---

const InfoRow = ({ label, value, valueClass }: { label: string; value: string; valueClass?: string }) => (
  <div className="flex justify-between items-center text-sm">
    <span className="text-gray-500">{label}</span>
    <span className={`font-medium text-gray-800 ${valueClass}`}>{value}</span>
  </div>
);

const CopyButton = ({ textToCopy, children }: { textToCopy: string; children: React.ReactNode }) => {
  const [copied, setCopied] = useState(false);

  useEffect(() => {
    if (!copied) return;
    const timer = setTimeout(() => setCopied(false), 2000);
    return () => clearTimeout(timer);
  }, [copied]);

  const handleCopy = () => {
    if (typeof navigator !== 'undefined' && navigator.clipboard) {
      navigator.clipboard.writeText(textToCopy);
      setCopied(true);
    }
  };

  return (
    <button
      type="button"
      onClick={handleCopy}
      className="shrink-0 px-4 py-2 bg-orange-600 text-white text-sm font-semibold rounded-lg hover:bg-orange-700 transition-all duration-200 disabled:opacity-50 disabled:cursor-not-allowed flex items-center gap-2"
    >
      {copied ? (
        <>
          <svg xmlns="http://www.w3.org/2000/svg" className="h-4 w-4" viewBox="0 0 20 20" fill="currentColor"><path fillRule="evenodd" d="M16.707 5.293a1 1 0 010 1.414l-8 8a1 1 0 01-1.414 0l-4-4a1 1 0 011.414-1.414L8 12.586l7.293-7.293a1 1 0 011.414 0z" clipRule="evenodd" /></svg>
          <span>Đã chép</span>
        </>
      ) : (
        children
      )}
    </button>
  );
};


// --- Main Component ---

export default function OrderDepositPage() {
  const params = useParams();
  const id = Number(params?.id);
  const [order, setOrder] = useState<Order | null>(null);
  const [bankAccounts, setBankAccounts] = useState<BankAccountInfo[]>([]);
  const [loading, setLoading] = useState(true);
  const [selectedAccount, setSelectedAccount] = useState<BankAccountInfo | null>(null);
  const [depositOption, setDepositOption] = useState<'30' | '100'>('30');
  const [updatingDeposit, setUpdatingDeposit] = useState(false);
  const [sepayInfo, setSepayInfo] = useState<{
    enabled: boolean;
    transfer_content: string;
    qr_image_url?: string | null;
    register_webhook_url?: string | null;
    bank_code?: string | null;
    account_number?: string | null;
  } | null>(null);
  const { pushToast } = useToast();
  const {
    percent: configuredDepositPercent,
    highOrderAmount,
    highOrderPercent,
  } = useDepositPolicy();
  const gcrMerchantId = useGoogleCustomerReviewsMerchantId();
  const prevStatusRef = useRef<string | null>(null);
  /** Tách ref: lần render `order` null vẫn bắn PageView; không được chặn ViewDepositPayment khi đơn load xong. */
  const depositPageViewTrackedForIdRef = useRef<number | null>(null);
  const depositViewPaymentTrackedForIdRef = useRef<number | null>(null);
  /** Chuyển đổi Ads «trang cọc» — có thể bắn lại khi admin thêm send_to sau khi đã load trang (key id+label). */
  const googleDepositCheckoutTrackedKeyRef = useRef<string>('');
  const [qrDownloading, setQrDownloading] = useState(false);
  const [qrSavePreviewUrl, setQrSavePreviewUrl] = useState<string | null>(null);
  const [qrSaveFilename, setQrSaveFilename] = useState('qr-chuyen-khoan.png');
  const qrBlobRef = useRef<Blob | null>(null);
  const [qrBlobReady, setQrBlobReady] = useState(false);
  const [inAppKind, setInAppKind] = useState<InAppBrowserKind | null>(null);
  const [bankPayOpen, setBankPayOpen] = useState(false);
  const [zaloUrl, setZaloUrl] = useState(BUSINESS_ZALO);
  const inAppBrowser = inAppKind != null;

  const formatVnd = (n: number) => new Intl.NumberFormat('vi-VN', { style: 'currency', currency: 'VND' }).format(n);
  
  // Nội dung CK: từ API (trùng `des` QR + webhook). Fallback hiển thị SEVQR + mã đơn (mặc định backend).
  const transferContent = useMemo(() => {
    if (sepayInfo?.transfer_content) return sepayInfo.transfer_content;
    if (!order) return '';
    return buildSepayTransferContent(order.order_code);
  }, [order, sepayInfo?.transfer_content]);

  const qrValue = useMemo(() => {
    if (sepayInfo?.enabled && sepayInfo.qr_image_url) return sepayInfo.qr_image_url;
    if (!order || !selectedAccount) return '';
    const tpl = selectedAccount.qr_template_url;
    const bankId = (selectedAccount.bank_code || selectedAccount.bank_short_name || '').trim();
    if (tpl && bankId) {
      const built = buildQrFromTemplate(tpl, {
        bank_acc: selectedAccount.account_number,
        bank_id: bankId,
        amount: order.deposit_amount ?? 0,
        des: transferContent,
      });
      if (built) return built;
    }
    return `https://img.vietqr.io/image/${selectedAccount.bank_short_name}-${selectedAccount.account_number}-compact2.png?amount=${order.deposit_amount}&addInfo=${encodeURIComponent(transferContent)}&accountName=${encodeURIComponent(selectedAccount.account_holder || '')}`;
  }, [sepayInfo, order, selectedAccount, transferContent]);

  const depositPayTarget = useMemo(() => {
    const amount = order ? Math.round(orderMoney(order, 'deposit_amount')) : 0;
    const sepayAccount = sepayInfo?.enabled ? (sepayInfo.account_number || '').replace(/\s/g, '') : '';
    const sepayBank = sepayInfo?.enabled ? (sepayInfo.bank_code || '').trim() : '';
    const accountNumber = sepayAccount || (selectedAccount?.account_number || '').replace(/\s/g, '');
    const beneficiaryBank = sepayBank || (selectedAccount?.bank_code || selectedAccount?.bank_short_name || '').trim();
    return { amount, accountNumber, beneficiaryBank };
  }, [order, sepayInfo, selectedAccount]);

  useEffect(() => {
    setInAppKind(detectInAppBrowser());
  }, []);

  useEffect(() => {
    let cancelled = false;
    fetchPublicSiteEmbeds()
      .then((embeds) => {
        if (!cancelled) setZaloUrl(resolveZaloClickUrl(embeds));
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, []);

  const contactShopZalo = () => {
    const orderCode = order?.order_code || '';
    const message = orderCode
      ? `Em cần nhắn shop về đặt cọc đơn #${orderCode} trên 188.com.vn.`
      : 'Em cần nhắn shop về đặt cọc trên 188.com.vn.';
    trackEvent('deposit_zalo_click', {
      order_id: order?.id,
      has_order_code: Boolean(orderCode),
    });
    window.open(zaloUrl, '_blank', 'noopener,noreferrer');
    const clipboard = typeof navigator !== 'undefined' ? navigator.clipboard : undefined;
    if (!clipboard?.writeText) {
      pushToast({
        title: 'Đã mở Zalo',
        description: message,
        variant: 'info',
        durationMs: 6000,
      });
      return;
    }
    void clipboard.writeText(message).then(
      () => {
        pushToast({
          title: 'Đã chép tin nhắn',
          description: orderCode
            ? 'Dán vào ô chat Zalo rồi gửi. Tin đã kèm mã đơn.'
            : 'Dán vào ô chat Zalo rồi gửi.',
          variant: 'success',
          durationMs: 4000,
        });
      },
      () => {
        pushToast({
          title: 'Đã mở Zalo',
          description: message,
          variant: 'info',
          durationMs: 6000,
        });
      },
    );
  };

  useEffect(() => {
    return () => {
      if (qrSavePreviewUrl) URL.revokeObjectURL(qrSavePreviewUrl);
    };
  }, [qrSavePreviewUrl]);

  const closeQrSavePreview = () => {
    setQrSavePreviewUrl((prev) => {
      if (prev) URL.revokeObjectURL(prev);
      return null;
    });
  };

  const openQrSavePreview = (blob: Blob, filename: string) => {
    const url = URL.createObjectURL(blob);
    setQrSaveFilename(filename);
    setQrSavePreviewUrl((prev) => {
      if (prev) URL.revokeObjectURL(prev);
      return url;
    });
  };

  const buildQrFilename = () => {
    const safeCode = String(order?.order_code || `don-${id}`).replace(/[^\da-zA-Z._-]+/g, '_') || String(id);
    return `qr-chuyen-khoan-${safeCode}.png`;
  };

  const fetchQrBlob = async (): Promise<Blob> => {
    if (qrBlobRef.current) return qrBlobRef.current;
    try {
      const blob = await apiClient.downloadOrderDepositQr(id);
      qrBlobRef.current = blob;
      return blob;
    } catch {
      if (!qrValue) throw new Error('no_qr');
      const res = await fetch(qrValue, { mode: 'cors' });
      if (!res.ok) throw new Error('no_qr');
      const blob = await res.blob();
      qrBlobRef.current = blob;
      return blob;
    }
  };

  const handleDownloadQr = async () => {
    if (!order) return;
    setQrDownloading(true);
    const filename = buildQrFilename();

    try {
      const blob = qrBlobRef.current ?? (await fetchQrBlob());

      if (!isLikelyMobile() && !inAppBrowser) {
        try {
          if (await trySaveFilePicker(blob, filename)) {
            pushToast({ title: 'Đã lưu mã QR vào máy', variant: 'success', durationMs: 2500 });
            return;
          }
        } catch (e) {
          if ((e as Error)?.name === 'AbortError') return;
        }
      }

      if (trySyncBlobDownload(blob, filename)) {
        pushToast({ title: 'Đã lưu mã QR vào máy', variant: 'success', durationMs: 2500 });
        return;
      }

      const result = await saveImageBlob(blob, filename, {
        shareTitle: 'Mã QR chuyển khoản 188.com.vn',
        preferShareOnMobile: true,
      });

      if (result === 'download') {
        pushToast({ title: 'Đã lưu mã QR vào máy', variant: 'success', durationMs: 2500 });
        return;
      }

      if (result === 'share') {
        pushToast({
          title: 'Chọn «Lưu ảnh» hoặc «Lưu vào Tệp»',
          variant: 'info',
          durationMs: 4500,
        });
        return;
      }

      openQrSavePreview(blob, filename);
      pushToast({
        title: inAppBrowser ? 'Nhấn giữ ảnh QR để lưu' : 'Chọn «Tải về máy» trong hộp thoại',
        description: inAppBrowser ? getInAppBrowserSaveHint(detectInAppBrowser()) : undefined,
        variant: 'info',
        durationMs: 5500,
      });
    } catch {
      pushToast({
        title: 'Không tải được mã QR',
        description: 'Thử lại sau vài giây hoặc chụp màn hình mã QR trên trang.',
        variant: 'error',
        durationMs: 4000,
      });
    } finally {
      setQrDownloading(false);
    }
  };

  useEffect(() => {
    if (!id) return;
    depositPageViewTrackedForIdRef.current = null;
    depositViewPaymentTrackedForIdRef.current = null;
    googleDepositCheckoutTrackedKeyRef.current = '';
    setLoading(true);
    apiClient
      .getOrder(id)
      .then(setOrder)
      .catch(() => setOrder(null))
      .finally(() => setLoading(false));
  }, [id]);

  useEffect(() => {
    qrBlobRef.current = null;
    setQrBlobReady(false);
    if (!Number.isFinite(id) || id <= 0) return;
    if (!order || order.id !== id || order.status !== 'waiting_deposit') return;

    let cancelled = false;
    const markQrReady = () => {
      if (!cancelled) setQrBlobReady(true);
    };

    apiClient
      .downloadOrderDepositQr(id)
      .then((blob) => {
        if (!cancelled) {
          qrBlobRef.current = blob;
          markQrReady();
        }
      })
      .catch(() => {
        if (cancelled) return;
        if (!qrValue) {
          markQrReady();
          return;
        }
        fetch(qrValue, { mode: 'cors' })
          .then((res) => (res.ok ? res.blob() : null))
          .then((blob) => {
            if (!cancelled && blob) qrBlobRef.current = blob;
          })
          .catch(() => {})
          .finally(markQrReady);
      });

    return () => {
      cancelled = true;
    };
  }, [id, order?.id, order?.status, qrValue]);

  const depositPageConversionSendTo = peekGoogleAdsConversionSendTo('deposit_page') ?? '';

  /** Pixel: PageView + ViewDepositPayment sau khi load (fbq đã có nhờ SiteEmbeds useLayoutEffect). */
  /** Google Ads conversion «trang cọc»: tách khóa id+send_to — bắn lại khi admin bổ sung mã sau khi mở trang. */
  useEffect(() => {
    if (loading || !Number.isFinite(id) || id <= 0) return;
    if (order != null && order.id !== id) return;

    if (typeof window !== 'undefined' && depositPageViewTrackedForIdRef.current !== id) {
      depositPageViewTrackedForIdRef.current = id;
      const path = `${window.location.pathname}${window.location.search}`;
      trackMetaPageView(path, { skipDedupe: true });
      trackTikTokPageView(path, { skipDedupe: true });
    }

    if (
      order?.requires_deposit &&
      order.status === 'waiting_deposit' &&
      order.id === id &&
      depositViewPaymentTrackedForIdRef.current !== id
    ) {
      depositViewPaymentTrackedForIdRef.current = id;
      const cartLike = cartItemsFromOrderOrFallback(order, order.items);
      const value = orderMoney(order, 'total_amount');
      const depositEvent = {
        orderId: order.id,
        orderCode: order.order_code,
        value,
        depositAmount: orderMoney(order, 'deposit_amount'),
        orderStatus: order.status,
      };
      trackMetaDepositPageView({ ...depositEvent, items: cartLike });
      trackMetaViewDepositPayment(depositEvent);
      trackTikTokDepositCheckoutPage({
        items: cartLike,
        value,
        orderId: order.id,
        depositAmount: orderMoney(order, 'deposit_amount'),
      });
    }

    if (
      order?.requires_deposit &&
      order.status === 'waiting_deposit' &&
      order.id === id
    ) {
      const cartLike = cartItemsFromOrderOrFallback(order, order.items);
      const value = orderMoney(order, 'total_amount');
      const gKey = `${id}|${depositPageConversionSendTo}`;
      if (googleDepositCheckoutTrackedKeyRef.current !== gKey) {
        googleDepositCheckoutTrackedKeyRef.current = gKey;
        trackGoogleAdsDepositCheckoutPage({ items: cartLike, value, orderId: order.id });
      }
    }
  }, [loading, id, order, depositPageConversionSendTo]);

  useEffect(() => {
    if (!id || !order || order.status !== 'waiting_deposit' || !order.requires_deposit) {
      setSepayInfo(null);
      return;
    }
    apiClient
      .getOrderSepayDepositInfo(id)
      .then(setSepayInfo)
      .catch(() => setSepayInfo(null));
  }, [id, order?.id, order?.status, order?.requires_deposit]);

  useEffect(() => {
    if (!order) return;
    const t = (order as { deposit_type?: string }).deposit_type ?? '';
    setDepositOption(t === 'percent_100' ? '100' : '30');
  }, [order]);

  /** Chờ cọc: bắn OrderAwaitingDeposit khi không đi qua giỏ (link trực tiếp); trùng luồng giỏ thì LS đã gắn — bỏ qua. */
  useEffect(() => {
    if (!order || !id) return;
    if (!order.requires_deposit || order.status !== 'waiting_deposit') return;
    const rawItems = order.items;
    if (!rawItems?.length) return;
    const lsKey = META_OD_AWAITING_LS(order.id);
    try {
      if (typeof localStorage !== 'undefined' && localStorage.getItem(lsKey) === '1') return;
    } catch {
      /* private mode */
    }
    const cartLike = cartItemsFromOrderLines(rawItems);
    if (!cartLike.length) return;
    const fromOrderTotal = orderMoney(order, 'total_amount');
    const fromLines = rawItems.reduce(
      (s, i) => s + (typeof i.total_price === 'number' ? i.total_price : Number(i.total_price ?? 0)),
      0
    );
    const value = fromOrderTotal > 0 ? fromOrderTotal : fromLines;
    trackMetaOrderAwaitingDeposit({
      items: cartLike,
      value,
      depositAmount: order.deposit_amount,
      orderId: order.id,
    });
    trackTikTokPlaceAnOrder({
      items: cartLike,
      value,
      depositAmount: order.deposit_amount,
      orderId: order.id,
    });
    trackGoogleAdsOrderAwaitingDeposit({
      items: cartLike,
      value,
      depositAmount: order.deposit_amount,
      orderId: order.id,
    });
    trackEvent('order_awaiting_deposit', {
      order_id: order.id,
      value,
      deposit_amount: orderMoney(order, 'deposit_amount'),
      item_count: rawItems.length,
      product_ids: rawItems.map((i) => i.product_id),
      source: 'deposit_page',
    });
    try {
      if (typeof localStorage !== 'undefined') localStorage.setItem(lsKey, '1');
    } catch {
      /* ignore */
    }
  }, [order, id]);

  useEffect(() => {
    if (!order) return;
    const prev = prevStatusRef.current;
    const depositSettled = shouldShowDepositSuccessPage(order);
    const nowDone =
      depositSettled &&
      (order.status === 'deposit_paid' ||
        order.status === 'confirmed' ||
        order.status === 'processing');
    const wasWaiting = prev === 'waiting_deposit';
    /** Vào trang khi đơn đã cọc (refresh / link): prev chưa từng là waiting trong phiên — vẫn cần bắn purchase. */
    const landedAlreadyPaid = nowDone && (prev === null || prev === '');

    if (nowDone && (wasWaiting || landedAlreadyPaid)) {
      markGoogleCustomerReviewsForOrder(order.id);
    }

    if (wasWaiting && nowDone) {
      pushToast({
        title: 'Đã xác nhận thanh toán cọc',
        description: 'Cảm ơn quý khách. Email xác nhận đã được gửi tới hộp thư của bạn (nếu có).',
        variant: 'success',
        durationMs: 6000,
      });
    }

    if (nowDone && (wasWaiting || landedAlreadyPaid)) {
      const rawItems = order.items;
      const key = `purchase_tracked_order_${order.id}`;
      let alreadyTracked = false;
      try {
        alreadyTracked = typeof localStorage !== 'undefined' && localStorage.getItem(key) === '1';
      } catch {
        /* private mode */
      }

      if (!alreadyTracked) {
        const cartLike = cartItemsFromOrderOrFallback(order, rawItems);
        if (cartLike.length) {
          const fromOrderTotal = orderMoney(order, 'total_amount');
          const fromLines =
            rawItems?.reduce(
              (s, i) => s + (typeof i.total_price === 'number' ? i.total_price : Number(i.total_price ?? 0)),
              0
            ) ?? 0;
          const value = fromOrderTotal > 0 ? fromOrderTotal : fromLines > 0 ? fromLines : cartLike[0]!.total_price;

          try {
            if (typeof localStorage !== 'undefined') localStorage.setItem(key, '1');
          } catch {
            /* ignore */
          }

          trackMetaPurchase({ items: cartLike, value, orderId: order.id });
          trackTikTokCompletePayment({ items: cartLike, value, orderId: order.id });
          trackGoogleAdsPurchase({ items: cartLike, value, orderId: order.id });
          trackEvent('purchase', {
            order_id: order.id,
            value,
            item_count: rawItems?.length ?? cartLike.reduce((n, l) => n + l.quantity, 0),
            product_ids: (rawItems ?? []).map((i) => i.product_id).filter((p) => Number.isFinite(Number(p))),
            items: (rawItems ?? []).map((i) => ({
              order_item_id: i.id,
              product_id: i.product_id,
              product_code: i.product_code,
              product_sku: i.product_sku,
              quantity: i.quantity,
              unit_price: typeof i.unit_price === 'number' ? i.unit_price : Number(i.unit_price),
            })),
            source: 'deposit_confirmed',
          });
        }
      }
    }

    prevStatusRef.current = order.status;
  }, [order, pushToast]);

  useEffect(() => {
    if (!id || !order || order.status !== 'waiting_deposit' || !order.requires_deposit) return;
    const iv = setInterval(() => {
      apiClient
        .getOrder(id)
        .then((o) => setOrder(o as Order))
        .catch(() => {});
    }, 4000);
    return () => clearInterval(iv);
  }, [id, order?.status, order?.requires_deposit]);

  useEffect(() => {
    if (order?.requires_deposit && order?.status === 'waiting_deposit') {
      apiClient.getBankAccounts()
        .then(accounts => {
          setBankAccounts(accounts);
          if (accounts.length > 0) {
            setSelectedAccount(accounts[0]);
          }
        })
        .catch(() => setBankAccounts([]));
    }
  }, [order]);

  const handleDepositTypeChange = async (option: '30' | '100') => {
    if (!order || order.status !== 'waiting_deposit' || option === depositOption) return;
    setUpdatingDeposit(true);
    try {
      await apiClient.updateOrderDepositType(order.id, option === '100' ? 'percent_100' : 'percent_30');
      setDepositOption(option);
      const updated = await apiClient.getOrder(order.id);
      setOrder(updated as Order);
      try {
        const s = await apiClient.getOrderSepayDepositInfo(order.id);
        setSepayInfo(s);
      } catch {
        setSepayInfo(null);
      }
      pushToast({ title: 'Đã cập nhật mức cọc', variant: 'success', durationMs: 2500 });
    } catch (e) {
      pushToast({ title: 'Không thể đổi mức cọc', description: (e as Error).message || 'Vui lòng thử lại', variant: 'error', durationMs: 3000 });
    } finally {
      setUpdatingDeposit(false);
    }
  };

  // --- Render Logic ---

  if (loading) {
    return (
      <div className="min-h-[50vh] flex items-center justify-center bg-gray-50">
        <div className="text-center">
          <div className="w-12 h-12 border-4 border-orange-500 border-t-transparent rounded-full animate-spin mx-auto" />
          <p className="text-gray-600 mt-4">Đang tải thông tin đơn hàng...</p>
        </div>
      </div>
    );
  }

  if (!order) {
    return (
      <div className="py-16 text-center bg-gray-50">
        <p className="text-gray-600 text-lg">Không tìm thấy đơn hàng.</p>
        <Link href="/account/orders" className="text-orange-600 hover:underline mt-4 inline-block font-medium">
          Quay lại danh sách đơn hàng
        </Link>
      </div>
    );
  }

  if (!order.requires_deposit) {
    return (
      <div className="py-16 text-center bg-gray-50 px-4">
        <p className="text-gray-600 text-lg">Đơn hàng này không yêu cầu đặt cọc.</p>
        <Link href={`/account/orders/${order.id}`} className="text-orange-600 hover:underline mt-4 inline-block font-medium">
          Xem chi tiết đơn hàng
        </Link>
      </div>
    );
  }

  const depositConfirmed = shouldShowDepositSuccessPage(order);

  if (depositConfirmed) {
    const statusLabel = depositSuccessStatusLabel(order);
    return (
      <div className="bg-gray-50 min-h-0 pt-0 pb-6 md:pb-8">
        <OrderGoogleCustomerReviews order={order} showAfterDepositSuccess />
        <div className="mx-auto px-3 sm:px-4 max-w-2xl">
          <div className="bg-white rounded-xl shadow-md border border-gray-200 overflow-hidden">
            <div className="bg-gradient-to-r from-emerald-600 to-teal-600 text-white px-4 py-5 md:px-6">
              <div className="flex items-start gap-3">
                <span className="flex h-10 w-10 shrink-0 items-center justify-center rounded-full bg-white/20" aria-hidden>
                  <svg className="h-6 w-6" fill="none" viewBox="0 0 24 24" stroke="currentColor" strokeWidth={2}>
                    <path strokeLinecap="round" strokeLinejoin="round" d="M5 13l4 4L19 7" />
                  </svg>
                </span>
                <div>
                  <h1 className="text-lg md:text-xl font-bold">Xác nhận đơn hàng</h1>
                  <p className="text-emerald-50 text-sm mt-1">
                    Cảm ơn quý khách đã thanh toán đặt cọc. Chúng tôi đã ghi nhận và gửi email xác nhận tới bạn.
                  </p>
                </div>
              </div>
            </div>
            <div className="p-4 md:p-6 space-y-4">
              <div className="rounded-lg border border-emerald-100 bg-emerald-50/80 px-4 py-3 text-sm text-emerald-950">
                <p className="font-semibold">Mã đơn: #{order.order_code}</p>
                <p className="mt-1">Trạng thái: <strong>{statusLabel}</strong></p>
                <p className="mt-1 tabular-nums">
                  Số tiền cọc đã nhận:{' '}
                  <strong>
                    {formatVnd(
                      orderMoney(order, 'deposit_paid') > 0
                        ? orderMoney(order, 'deposit_paid')
                        : orderMoney(order, 'deposit_amount')
                    )}
                  </strong>
                  {order.status === 'deposit_paid' || order.status === 'processing' ? (
                    <span className="block text-emerald-900/90 mt-0.5 text-xs">
                      Số còn lại khi nhận hàng: {formatVnd(orderMoney(order, 'remaining_amount'))}
                    </span>
                  ) : null}
                </p>
              </div>
              <p className="text-sm text-gray-600 leading-relaxed">
                Đội ngũ 188.com.vn sẽ xử lý đơn và liên hệ khi cần. Quý khách có thể theo dõi tiến độ trong mục chi tiết đơn hàng.
              </p>
              {gcrMerchantId ? (
                <div className="rounded-lg border border-sky-100 bg-sky-50/80 px-4 py-3 text-sm text-sky-950">
                  <p className="font-medium text-sky-900">Đánh giá khách hàng qua Google (tùy chọn)</p>
                  <p className="mt-1 text-sky-900/90 leading-relaxed">
                    Google có thể hiện hộp thoại xác nhận — chọn tham gia để sau khi nhận hàng Google gửi email khảo sát.
                    Nếu không thấy, thử tắt chặn quảng cáo hoặc mở trang bằng Chrome/Safari.
                  </p>
                </div>
              ) : null}
              <div className="flex flex-col sm:flex-row gap-2 pt-2">
                <Link
                  href={`/account/orders/${order.id}`}
                  className="inline-flex justify-center items-center px-4 py-2.5 rounded-lg bg-orange-600 text-white text-sm font-semibold hover:bg-orange-700"
                >
                  Xem chi tiết đơn hàng
                </Link>
                <Link
                  href="/account/orders"
                  className="inline-flex justify-center items-center px-4 py-2.5 rounded-lg border border-gray-300 text-gray-800 text-sm font-medium hover:bg-gray-50"
                >
                  Danh sách đơn hàng
                </Link>
              </div>
            </div>
          </div>
        </div>
      </div>
    );
  }

  if (order.status !== 'waiting_deposit') {
    return (
      <div className="py-16 text-center bg-gray-50 px-4">
        <p className="text-gray-600 text-lg">Đơn hàng không ở trạng thái chờ cọc.</p>
        <Link href={`/account/orders/${order.id}`} className="text-orange-600 hover:underline mt-4 inline-block font-medium">
          Xem chi tiết đơn hàng
        </Link>
      </div>
    );
  }

  return (
    <>
    <div className="bg-gray-50 min-h-0 pt-0 pb-3 md:pb-4">
      <div className="mx-auto px-0 sm:px-1 max-w-5xl">
        <div className="bg-white rounded-xl shadow-md border border-gray-200 overflow-hidden">
          {/* Header */}
          <div className="bg-gradient-to-r from-orange-600 to-amber-500 text-white px-4 py-3 md:px-5">
            <h1 className="text-lg md:text-xl font-bold leading-tight">Thanh toán cọc đơn hàng</h1>
            <p className="text-orange-100 text-xs md:text-sm mt-0.5">Mã đơn: #{order.order_code}</p>
          </div>

          {/* Tóm tắt tiền — gọn, một khối */}
          <div className="px-3 py-2.5 md:px-5 md:py-3 bg-amber-50/90 border-b border-amber-100/90">
            <div className="rounded-lg border border-amber-200/70 bg-white/80 grid grid-cols-1 sm:grid-cols-3 divide-y sm:divide-y-0 sm:divide-x divide-amber-100 overflow-hidden">
              <div className="px-3 py-2 text-center sm:text-left">
                <p className="text-[10px] sm:text-xs text-amber-900/70 font-medium uppercase tracking-wide">Tổng đơn</p>
                <p className="text-base sm:text-lg font-bold text-gray-900 tabular-nums leading-tight">
                  {formatVnd(orderMoney(order, 'total_amount'))}
                </p>
                <p className="text-[10px] text-gray-500 mt-0.5 hidden sm:block">Gồm ship nếu có</p>
              </div>
              <div className="px-3 py-2 text-center sm:text-left bg-orange-50/40">
                <p className="text-[10px] sm:text-xs text-orange-900/80 font-medium uppercase tracking-wide">Cần cọc</p>
                <p className="text-base sm:text-lg font-bold text-orange-600 tabular-nums leading-tight">
                  {formatVnd(orderMoney(order, 'deposit_amount'))}
                </p>
                <p className="text-[10px] text-orange-800/80 mt-0.5 hidden sm:block">Chuyển khoản ngay</p>
              </div>
              <div className="px-3 py-2 text-center sm:text-left">
                <p className="text-[10px] sm:text-xs text-amber-900/70 font-medium uppercase tracking-wide">Khi nhận hàng</p>
                <p className="text-base sm:text-lg font-bold text-gray-900 tabular-nums leading-tight">
                  {formatVnd(orderMoney(order, 'remaining_amount'))}
                </p>
                <p className="text-[10px] text-gray-500 mt-0.5 hidden sm:block">Còn lại sau cọc</p>
              </div>
            </div>
          </div>

          {Number(order.deposit_offer_amount || 0) > 0 &&
          !order.deposit_offer_applied_at &&
          order.deposit_offer_expires_at &&
          new Date(order.deposit_offer_expires_at).getTime() > Date.now() ? (
            <div className="mx-3 my-3 rounded-lg border border-orange-200 bg-orange-50 px-4 py-3 text-sm text-orange-950 md:mx-4">
              <p className="font-semibold">
                Giảm {formatVnd(Number(order.deposit_offer_amount))} nếu cọc trước{' '}
                {new Date(order.deposit_offer_expires_at).toLocaleString('vi-VN', {
                  timeZone: 'Asia/Ho_Chi_Minh',
                  hour: '2-digit',
                  minute: '2-digit',
                  day: '2-digit',
                  month: '2-digit',
                })}
              </p>
              <p className="mt-1">
                Tiền cọc giữ nguyên, phần giảm trừ vào tiền trả khi nhận hàng. Chỉ áp dụng khi cọc một phần.
              </p>
            </div>
          ) : null}

          <DepositReassure mode={depositOption === '100' ? 'full' : 'partial'} />

          <div className="grid grid-cols-1 lg:grid-cols-12 gap-0 lg:divide-x lg:divide-gray-100">
            {/* Cột trái: mức cọc + chọn NH + STK + nội dung CK (lấp khoảng trắng) */}
            <div className="lg:col-span-5 p-3 md:p-4 space-y-3 order-2 lg:order-1 border-t lg:border-t-0 border-gray-100">
              <div className="rounded-lg border border-gray-200 p-3 bg-white">
                <p className="text-gray-800 font-semibold text-sm mb-2">Chọn mức cọc</p>
                <div className="flex flex-wrap gap-4">
                  <label className="flex min-h-[44px] items-center gap-2 cursor-pointer">
                    <input
                      type="radio"
                      name="deposit_option"
                      checked={depositOption === '30'}
                      onChange={() => handleDepositTypeChange('30')}
                      disabled={updatingDeposit}
                      className="text-orange-600"
                    />
                    <span className="text-gray-800">
                      Cọc{' '}
                      {order.deposit_percentage && order.deposit_percentage > 0 && order.deposit_percentage < 100
                        ? order.deposit_percentage
                        : partialPercentForGoods(
                            configuredDepositPercent,
                            Math.max(0, Number(order.subtotal || 0) - Number(order.discount_amount || 0)),
                            highOrderAmount,
                            highOrderPercent,
                          )}
                      %
                    </span>
                  </label>
                  <label className="flex min-h-[44px] items-center gap-2 cursor-pointer">
                    <input
                      type="radio"
                      name="deposit_option"
                      checked={depositOption === '100'}
                      onChange={() => handleDepositTypeChange('100')}
                      disabled={updatingDeposit}
                      className="text-orange-600"
                    />
                    <span className="text-gray-800">Cọc 100%, gồm phí ship</span>
                  </label>
                </div>
                {updatingDeposit && <p className="text-xs text-orange-600 mt-1.5">Đang cập nhật...</p>}
              </div>

              <div>
                <p className="text-gray-800 font-semibold text-sm mb-2">Ngân hàng thụ hưởng</p>

                <div className="md:hidden mb-2">
                  <select
                    onChange={(e) => setSelectedAccount(bankAccounts.find(acc => acc.id === Number(e.target.value)) || null)}
                    className="w-full py-2 px-3 border border-gray-200 rounded-lg bg-white text-gray-900 text-sm"
                    aria-label="Chọn ngân hàng"
                  >
                    {bankAccounts.map(acc => (
                      <option key={acc.id} value={acc.id}>{acc.bank_name} — {acc.account_number}</option>
                    ))}
                  </select>
                </div>

                <div className="hidden md:flex flex-wrap gap-1.5 mb-2">
                  {bankAccounts.map(acc => (
                    <button
                      key={acc.id}
                      type="button"
                      onClick={() => setSelectedAccount(acc)}
                      className={`px-2.5 py-1.5 text-sm rounded-lg border transition-colors ${
                        selectedAccount?.id === acc.id
                          ? 'bg-orange-600 text-white border-orange-600 shadow-sm'
                          : 'bg-white text-gray-700 border-gray-200 hover:border-orange-300'
                      }`}
                    >
                      {acc.bank_short_name || acc.bank_name}
                    </button>
                  ))}
                </div>

                {sepayInfo?.enabled && sepayInfo.account_number && (
                  <div className="mb-2 p-2 rounded-lg bg-amber-50 border border-amber-200 text-xs text-amber-950 leading-snug">
                    Tài khoản trên mã QR: <span className="font-mono font-semibold">{sepayInfo.bank_code} · {sepayInfo.account_number}</span>
                    {selectedAccount && selectedAccount.account_number !== sepayInfo.account_number && (
                      <span className="block mt-0.5 text-amber-900">Chuyển đúng số tài khoản trên QR.</span>
                    )}
                  </div>
                )}

                <div className="rounded-lg bg-blue-50/90 border border-blue-100 px-3 py-2">
                  <p className="text-blue-900 text-xs leading-snug">
                    Quét mã QR, đối chiếu số tài khoản và nội dung chuyển khoản. Đúng nội dung thì hệ thống xác nhận nhanh.
                  </p>
                </div>
              </div>

              <div className="space-y-3 min-w-0">
                {selectedAccount ? (
                  <div className="rounded-lg border border-gray-200 bg-white p-3 space-y-1.5">
                    <InfoRow label="Ngân hàng" value={selectedAccount.bank_name} />
                    <InfoRow label="Số tài khoản" value={selectedAccount.account_number} valueClass="font-mono" />
                    <InfoRow label="Chủ tài khoản" value={selectedAccount.account_holder} />
                    {selectedAccount.branch ? <InfoRow label="Chi nhánh" value={selectedAccount.branch} /> : null}
                    <div className="pt-1">
                      <CopyButton textToCopy={selectedAccount.account_number}>
                        <span className="text-sm">Chép STK</span>
                      </CopyButton>
                    </div>
                  </div>
                ) : null}

                {transferContent ? (
                  <div className="rounded-lg border border-gray-200 bg-white p-3">
                    <p className="text-gray-800 font-semibold text-sm mb-1.5">Nội dung chuyển khoản</p>
                    <div className="flex flex-col sm:flex-row items-stretch sm:items-center gap-2">
                      <span className="font-mono text-sm md:text-base font-bold text-gray-900 bg-gray-100 px-3 py-2 rounded-lg border border-gray-100 flex-1 min-w-0 break-all">
                        {transferContent}
                      </span>
                      <CopyButton textToCopy={transferContent}>
                        <svg xmlns="http://www.w3.org/2000/svg" className="h-4 w-4" viewBox="0 0 20 20" fill="currentColor"><path d="M7 9a2 2 0 012-2h6a2 2 0 012 2v6a2 2 0 01-2 2H9a2 2 0 01-2-2V9z" /><path d="M5 3a2 2 0 00-2 2v6a2 2 0 002 2V5h6a2 2 0 00-2-2H5z" /></svg>
                        <span>Chép</span>
                      </CopyButton>
                    </div>
                    <p className="text-[11px] text-gray-500 mt-1.5 leading-snug">
                      Ghi đúng nội dung này khi chuyển khoản để shop xác nhận tự động.
                    </p>
                  </div>
                ) : null}
              </div>
            </div>

            {/* Cột phải: chỉ QR */}
            <div className="lg:col-span-7 p-3 md:p-4 order-1 lg:order-2 bg-gray-50/50 lg:bg-white flex flex-col items-center justify-start">
              <p className="text-gray-800 font-semibold text-sm mb-3 w-full text-center lg:text-left">Mã QR chuyển khoản</p>
              {qrValue ? (
                <>
                  <div className="rounded-xl bg-white p-2 md:p-3 shadow border border-gray-200">
                    <img
                      src={qrValue}
                      data-allow-png
                      alt="Mã QR chuyển khoản"
                      className="w-[min(100%,240px)] h-[min(100%,240px)] sm:w-64 sm:h-64 md:w-72 md:h-72 object-contain"
                      width={288}
                      height={288}
                    />
                  </div>
                  <p className="text-[11px] text-gray-500 mt-1.5 text-center max-w-[280px] leading-snug">
                    Bấm thanh toán để mở app ngân hàng, số tiền và nội dung đã điền sẵn, kèm mã QR để quét.
                  </p>
                  <button
                    type="button"
                    onClick={() => setBankPayOpen(true)}
                    disabled={depositPayTarget.amount <= 0 || !depositPayTarget.accountNumber}
                    className="mt-3 inline-flex min-h-[44px] w-full max-w-[280px] items-center justify-center gap-2 rounded-xl bg-orange-600 px-4 py-3 text-sm font-semibold text-white shadow-sm hover:bg-orange-700 disabled:opacity-60 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-orange-600"
                  >
                    Thanh toán cọc qua ngân hàng
                  </button>
                  <p className="mt-2 max-w-[280px] text-center text-[11px] leading-snug text-gray-500">
                    Đúng nội dung chuyển khoản thì hệ thống xác nhận nhanh, không cần chờ tin nhắn.
                  </p>
                  <div className="mt-2 flex w-full max-w-[280px] items-stretch gap-2">
                    <button
                      type="button"
                      onClick={() => void handleDownloadQr()}
                      disabled={qrDownloading || !qrBlobReady}
                      className="inline-flex min-h-[44px] min-w-0 flex-1 items-center justify-center gap-1.5 rounded-xl border border-gray-300 bg-white px-3 py-2.5 text-sm font-semibold text-gray-800 shadow-sm hover:bg-gray-50 disabled:opacity-60 transition-colors focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-orange-600"
                    >
                      {qrDownloading ? (
                        <>
                          <span className="inline-block h-4 w-4 shrink-0 animate-spin rounded-full border-2 border-gray-400 border-t-transparent" />
                          <span className="truncate">Đang tải…</span>
                        </>
                      ) : !qrBlobReady ? (
                        <>
                          <span className="inline-block h-4 w-4 shrink-0 animate-spin rounded-full border-2 border-gray-400 border-t-transparent" />
                          <span className="truncate">Đang chuẩn bị…</span>
                        </>
                      ) : (
                        <>
                          <svg xmlns="http://www.w3.org/2000/svg" className="h-4 w-4 shrink-0" viewBox="0 0 20 20" fill="currentColor" aria-hidden>
                            <path
                              fillRule="evenodd"
                              d="M3 17a1 1 0 011-1h12a1 1 0 110 2H4a1 1 0 01-1-1zm3.293-7.707a1 1 0 011.414 0L9 10.586V3a1 1 0 112 0v7.586l1.293-1.293a1 1 0 111.414 1.414l-3 3a1 1 0 01-1.414 0l-3-3a1 1 0 010-1.414z"
                              clipRule="evenodd"
                            />
                          </svg>
                          <span className="truncate">{inAppBrowser ? 'Lưu mã QR' : 'Tải mã QR'}</span>
                        </>
                      )}
                    </button>
                    <button
                      type="button"
                      onClick={contactShopZalo}
                      aria-label="Nhắn tin Zalo shop"
                      className="inline-flex min-h-[44px] shrink-0 items-center justify-center gap-1.5 rounded-xl border border-[#0068FF] bg-white px-3 py-2.5 text-sm font-semibold text-[#0068FF] shadow-sm hover:bg-blue-50 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#0068FF]"
                    >
                      <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" className="h-4 w-4 shrink-0" fill="currentColor" aria-hidden>
                        <path d="M12 3C6.5 3 2 6.8 2 11.5c0 2.7 1.5 5.1 3.8 6.7L5 22l4.4-2.4c.8.2 1.7.3 2.6.3 5.5 0 10-3.8 10-8.4S17.5 3 12 3z" />
                      </svg>
                      <span className="whitespace-nowrap">Nhắn Zalo</span>
                    </button>
                  </div>
                </>
              ) : (
                <p className="text-sm text-gray-500 text-center py-8">Chọn tài khoản để hiển thị mã QR.</p>
              )}
              <WhyDepositDisclosure
                orderId={order.id}
                orderCode={order.order_code}
                mode={depositOption === '100' ? 'full' : 'partial'}
              />
            </div>
          </div>

          <div className="border-t border-gray-100 bg-gray-50 px-3 py-3 text-center md:px-4">
            <Link
              href="/account/orders"
              className="inline-flex min-h-[44px] items-center justify-center text-sm text-gray-500 underline underline-offset-2 hover:text-gray-800 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-orange-600"
            >
              Quay lại danh sách đơn hàng
            </Link>
          </div>
        </div>
      </div>
    </div>

    {bankPayOpen && qrValue && depositPayTarget.accountNumber ? (
      <DepositBankPaySheet
        open
        onClose={() => setBankPayOpen(false)}
        qrImageUrl={qrValue}
        amount={depositPayTarget.amount}
        amountLabel={formatVnd(depositPayTarget.amount)}
        accountNumber={depositPayTarget.accountNumber}
        beneficiaryBank={depositPayTarget.beneficiaryBank}
        transferContent={transferContent}
        onOpenApp={(appId) => trackEvent('deposit_bank_app_open', { order_id: order.id, app: appId })}
      />
    ) : null}
    {qrSavePreviewUrl ? (
      <div
        className="fixed inset-0 z-[120] flex items-end sm:items-center justify-center bg-black/60 p-4"
        role="dialog"
        aria-modal="true"
        aria-labelledby="qr-save-title"
        onClick={closeQrSavePreview}
      >
        <div
          className="w-full max-w-sm rounded-2xl bg-white p-4 shadow-xl"
          onClick={(e) => e.stopPropagation()}
        >
          <h2 id="qr-save-title" className="text-base font-bold text-gray-900 text-center">
            Lưu mã QR
          </h2>
          <p className="mt-2 text-sm text-gray-600 text-center leading-snug">
            {inAppKind ? (
              <>
                <strong>Nhấn giữ</strong> ảnh bên dưới → chọn <strong>Lưu vào máy</strong>
                {` (${getInAppBrowserShortName(inAppKind)} thường không tải file tự động).`}
              </>
            ) : (
              <>
                Bấm <strong>Tải về máy</strong> để lưu file PNG, hoặc nhấn giữ ảnh trên iPhone/iPad.
              </>
            )}
          </p>
          <div className="mt-4 flex justify-center rounded-xl border border-gray-200 bg-gray-50 p-3">
            {/* eslint-disable-next-line @next/next/no-img-element */}
            <img
              src={qrSavePreviewUrl}
              alt="Mã QR chuyển khoản"
              className="max-w-full w-[min(100%,280px)] h-auto touch-manipulation select-none"
              draggable={false}
            />
          </div>
          <div className="mt-4 flex flex-col gap-2">
            <button
              type="button"
              className="inline-flex w-full items-center justify-center rounded-xl bg-[#ea580c] py-3 text-sm font-semibold text-white hover:bg-[#c2410c] active:bg-[#9a3412]"
              onClick={() => {
                const blob = qrBlobRef.current;
                if (!blob) return;
                if (trySyncBlobDownload(blob, qrSaveFilename)) {
                  pushToast({ title: 'Đã lưu mã QR vào máy', variant: 'success', durationMs: 2500 });
                  closeQrSavePreview();
                  return;
                }
                void saveImageBlob(blob, qrSaveFilename, {
                  shareTitle: 'Mã QR chuyển khoản 188.com.vn',
                  preferShareOnMobile: true,
                }).then((result) => {
                  if (result === 'download') {
                    pushToast({ title: 'Đã lưu mã QR vào máy', variant: 'success', durationMs: 2500 });
                    closeQrSavePreview();
                  } else if (result === 'share') {
                    pushToast({
                      title: 'Chọn «Lưu ảnh» hoặc «Lưu vào Tệp»',
                      variant: 'info',
                      durationMs: 4500,
                    });
                  }
                });
              }}
            >
              Tải về máy
            </button>
            <button
              type="button"
              onClick={closeQrSavePreview}
              className="w-full rounded-xl bg-gray-900 py-3 text-sm font-semibold text-white active:bg-gray-800"
            >
              Đóng
            </button>
          </div>
        </div>
      </div>
    ) : null}
    </>
  );
}
