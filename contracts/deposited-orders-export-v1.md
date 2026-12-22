# Cổng xuất đơn đã cọc / không cần cọc — v1 (NanoAI shop → 188.com.vn)

Shop SaaS trên nanoai.vn bật «Cổng xuất đơn đã cọc» và nhận **một link bí mật**.
Admin 188.com.vn dán link đó vào trang **Quản lý đơn đặt và gửi → Kết nối nguồn đơn**.
188 gọi link định kỳ (mặc định 10 phút/lần, hoặc bấm «Đồng bộ ngay») và đưa đơn vào luồng
Cần đặt TQ → Chờ hàng về → Đủ hàng – chờ gửi.

File này giống hệt ở hai repo (`188-com-vn/contracts/` và `nanoai.vn/contracts/`). Sửa một bên thì
chép sang bên kia.

## 1. Link xuất

```
GET https://nanoai.vn/api/shop-orders/export/<token>?updated_since=<ISO-8601-UTC>&page=1&limit=100
```

- `<token>`: chuỗi ngẫu nhiên ≥ 32 ký tự do NanoAI sinh cho **một shop**. Ai có link là đọc được
  đơn của shop đó → shop có thể «Tạo link mới» để thu hồi link cũ. NanoAI chỉ lưu hash của token.
- Không cần header xác thực khác. 188 giữ nguyên query sẵn có trong link và chỉ thêm/ghi đè
  `updated_since`, `page`, `limit`.
- `updated_since` (tuỳ chọn): trả đơn có `updated_at >= updated_since`. Bỏ trống = toàn bộ.
- `page` bắt đầu từ 1; `limit` mặc định 100, tối đa 200.
- Sắp xếp ổn định: `updated_at ASC, id ASC`.
- Lỗi: token sai/đã thu hồi → `404`; shop tắt cổng → `403`; tham số sai → `400`.
  Thân lỗi: `{ "success": false, "error": "<mô tả>" }`.

## 2. Đơn nào được trả

Đơn **sẵn sàng xử lý** — cùng quy tắc NanoAI dùng để mở lộ trình giao hàng
(`seedPartnerOrderTimelineIfReady`):
- Đơn **đã cọc**: shop đã xác nhận cọc (`paid_verified`), hoặc đã trả đủ số cọc yêu cầu.
- Đơn **sản phẩm không cần cọc**: số cọc yêu cầu = 0 (thu hết khi giao, COD).
- Đơn **đã huỷ** của hai loại trên vẫn được trả (với `status = "cancelled"`) để 188 huỷ theo.
- Đơn cần cọc mà khách chưa cọc đủ không trả.

`status` trong dữ liệu: `deposit_paid` (đã cọc) | `confirmed` (không cần cọc, chưa thu tiền) |
`shipping` | `delivered` | `returned` | `cancelled`.

## 3. Response

```json
{
  "success": true,
  "contract": "deposited-orders-export",
  "version": 1,
  "server_time": "2026-12-17T09:00:00Z",
  "shop": { "id": "42", "name": "GUDO" },
  "pagination": { "page": 1, "limit": 100, "total_records": 1, "total_pages": 1 },
  "data": [
    {
      "id": "1234",
      "order_code": "NA1234",
      "status": "deposit_paid",
      "created_at": "2026-12-16T03:10:00Z",
      "updated_at": "2026-12-16T03:15:00Z",
      "deposit_paid_at": "2026-12-16T03:15:00Z",
      "customer": {
        "name": "Chị Hòa",
        "phone": "0913284582",
        "address": "Số 1 ..., Hà Nội",
        "note": "Giao giờ hành chính"
      },
      "currency": "VND",
      "subtotal": 1180000,
      "shipping_fee": 30000,
      "discount_amount": 0,
      "total_amount": 1210000,
      "deposit_paid": 300000,
      "remaining_amount": 910000,
      "fulfillment_source": "china",
      "items": [
        {
          "id": "5678",
          "sku": "C0156",
          "name": "Áo nam ...",
          "image": "https://...jpg",
          "color": "Đen",
          "size": "XL",
          "quantity": 1,
          "unit_price": 1180000,
          "total_price": 1180000,
          "source_url": "https://detail.1688.com/offer/....html"
        }
      ]
    }
  ]
}
```

Quy ước:
- `id` (đơn và dòng hàng) là **chuỗi**, duy nhất trong shop, không đổi. 188 khoá theo
  (link nguồn, `id`) để upsert — gọi lại nhiều lần không tạo đơn trùng.
- Tiền là số nguyên VND. Thời gian là ISO-8601 UTC có hậu tố `Z`.
- `fulfillment_source`: `china` (đặt hàng TQ) | `vietnam` (có sẵn). Không rõ → `china`.
- Trường không có dữ liệu → `null` (không bỏ khoá).

## 4. 188 xử lý thế nào

- Đơn mới → tạo đơn DH trên 188, kênh `nanoai`, giữ `order_code` NanoAI trong ghi chú.
- Đơn đã có → cập nhật thông tin khách, tiền cọc, trạng thái huỷ. Dòng hàng chỉ thay khi 188
  **chưa** nhập mã đơn TQ / mã VC / đã nhận cho đơn đó (không ghi đè việc đã làm).
- `status = "cancelled"` → huỷ đơn trên 188 nếu chưa gửi EMS.
- `status` = `shipping` / `delivered` / `returned` với đơn đã có mà 188 chưa gửi → gắn tag «Shop đã tự gửi»
  (shop tự gửi, 188 không đặt TQ / gửi trùng). Đơn mới ở các trạng thái này không tạo trên 188.
- Ngoài chu kỳ 10 phút, NanoAI gọi `POST …/partner-fulfillment/export/<fs_token>/notify` (xem
  `partner-fulfillment-sync-v1.md` §1C) ngay khi đơn vừa đã cọc / không cần cọc / huỷ để 188 kéo liền.
- Mốc `updated_since` lần sau = `server_time` của lần chạy thành công trước (lưu sau khi xử lý hết
  mọi trang).
