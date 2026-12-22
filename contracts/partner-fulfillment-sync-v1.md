# Cổng đồng bộ đơn đã gửi & trạng thái xử lý — v1 (188.com.vn → Shop NanoAI / Đối tác)

Bổ sung chiều ngược lại cho `contracts/deposited-orders-export-v1.md` để hai hệ thống giao tiếp
2 chiều mọi trạng thái đơn hàng: từ lúc đặt hàng TQ, có mã vận chuyển TQ, hàng về kho VN, đang
đóng hàng, **đã gửi hàng EMS**, giao thành công, đơn hoàn, hết hàng hoặc huỷ đơn.

File này giống hệt ở hai repo (`188-com-vn/contracts/` và `nanoai.vn/contracts/`). Sửa một bên
thì chép sang bên kia.

## 1. Hai phương thức đồng bộ (dùng chung 1 định dạng dữ liệu)

### 1A. Cổng kéo (Pull Portal — 188 mở cho đối tác / NanoAI)

```
GET https://admin.188.com.vn/api/v1/orders/partner-fulfillment/export/<token>?updated_since=<ISO-8601-UTC>&page=1&limit=100
```

- `<token>`: chuỗi bí mật `fs_...` (≥ 32 ký tự) sinh riêng cho mỗi **Nguồn đơn** (`ExternalOrderSource`)
  trong mục **Quản lý đơn đặt và gửi → Kết nối nguồn đơn** của 188.
- Bên đối tác (NanoAI → **Tích hợp API → Cổng nhận đơn đã gửi**) dán link này để tự động kéo
  định kỳ hoặc bấm **Đồng bộ ngay / Kéo lại toàn bộ**.
- Tham số:
  - `updated_since` (tuỳ chọn): ISO-8601 UTC; chỉ trả các đơn có `updated_at >= updated_since`.
  - `only_shipped` (tuỳ chọn, `true|false`, mặc định `false`): nếu `true`, chỉ trả đơn đã gửi EMS / giao / hoàn.
  - `page` (mặc định 1), `limit` (mặc định 100, tối đa 200).
- Sắp xếp ổn định: `updated_at ASC, id ASC`.
- Lỗi: token sai/đã thu hồi → `404`; cổng đang tắt → `403`; tham số sai → `400`.

### 1B. Đẩy tức thời (Push Webhook — 188 gọi sang NanoAI ngay khi bấm Gửi hàng / đổi trạng thái)

```
POST <link-cổng-xuất-đơn-NanoAI>/fulfillment-sync
```

Ví dụ: `POST https://nanoai.vn/api/shop-orders/export/<ox_token>/fulfillment-sync`

- Dùng chính `<ox_token>` bí mật của shop trên NanoAI (188 đã lưu sẵn khi kết nối nguồn đơn) —
  không cần cấu hình thêm mật khẩu phụ.
- 188 tự động đẩy ngay (chạy nền, không chặn thao tác admin) khi:
  - Admin bấm **Gửi hàng (EMS)** cho lô có đơn của shop đối tác.
  - Cập nhật trạng thái mua hàng TQ / mã VC TQ / hàng về kho VN / hết hàng / đang đóng hàng.
  - Cập nhật trạng thái đơn (`shipping`, `delivered`, `returned`, `cancelled`) hoặc cập nhật tracking EMS.
- Body POST:
  ```json
  {
    "contract": "partner-fulfillment-sync",
    "version": 1,
    "hub_name": "188.com.vn",
    "sent_at": "2026-12-19T01:00:00Z",
    "data": [ /* danh sách FulfillmentOrderSyncItem */ ]
  }
  ```
- Mỗi lần POST tối đa **500** đơn (NanoAI trả `400` nếu vượt); 188 tự chia lô **200 đơn/POST** khi
  đẩy hàng loạt (nút «Đẩy toàn bộ»).
- Response `200`: `{ "success": true, "shop": {...}, "stats": { received, updated, unchanged, ems_imported, notified, skipped, errors[] } }`.
  Push lỗi không cần retry riêng: NanoAI tự kéo cổng 1A định kỳ (~15 phút) nên không mất trạng thái.

### 1C. Báo đơn thay đổi (Notify — NanoAI gọi sang 188 để 188 kéo đơn ngay)

```
POST https://admin.188.com.vn/api/v1/orders/partner-fulfillment/export/<token>/notify
```

- Dùng chính `<token>` `fs_...` của cổng 1A (NanoAI đã lưu khi dán link cổng đơn đã gửi) — không cần
  cấu hình thêm.
- NanoAI tự gọi (chạy nền, gộp các thay đổi trong 2 giây) khi:
  - Đơn **vừa đủ điều kiện xuất**: khách cọc đủ / shop xác nhận cọc / đơn sản phẩm **không cần cọc** vừa tạo.
  - Đơn **bị huỷ**.
- Body (tuỳ chọn, 188 không dùng dữ liệu đơn trong body):
  `{ "contract": "deposited-orders-export", "version": 1, "event": "orders_changed", "sent_at": "..." }`
- 188 trả `202` `{ "success": true, "accepted": true, "queued": "started" | "merged" }` rồi kéo
  `deposited-orders-export` của nguồn đó ngay ở luồng nền (báo dồn dập chỉ chạy 1 luồng + 1 lượt bù).
  Vì 188 luôn tự kéo lại nên gọi lặp hay giả mạo cũng chỉ làm 188 kéo thêm một lần.
- Lỗi: token sai → `404`; cổng hoặc nguồn đang tắt → `403`.
- Notify hỏng (mạng, 188 bảo trì…) không ảnh hưởng: 188 vẫn kéo định kỳ 10 phút/lần.
- Tắt: NanoAI `PARTNER_HUB_ORDER_NOTIFY_ENABLED=false`; 188 `EXTERNAL_ORDER_NOTIFY_ENABLED=false`.

### Bản đồ cổng API hai chiều

| # | Chiều | Cổng | Ai gọi | Khi nào |
|---|---|---|---|---|
| 1 | NanoAI → 188 (kéo) | `GET nanoai.vn/api/shop-orders/export/<ox_token>` | 188 | 10 phút/lần + «Đồng bộ ngay» + khi nhận Notify |
| 2 | NanoAI → 188 (báo) | `POST admin.188.com.vn/api/v1/orders/partner-fulfillment/export/<fs_token>/notify` | NanoAI | Đơn vừa đã cọc / không cần cọc / huỷ |
| 3 | 188 → NanoAI (đẩy) | `POST nanoai.vn/api/shop-orders/export/<ox_token>/fulfillment-sync` | 188 | Bấm Gửi hàng EMS, đổi trạng thái mua TQ / về kho / đóng hàng / tracking EMS / giao / hoàn / huỷ |
| 4 | 188 → NanoAI (kéo) | `GET admin.188.com.vn/api/v1/orders/partner-fulfillment/export/<fs_token>` | NanoAI | ~15 phút/lần + «Đồng bộ ngay / Kéo lại toàn bộ» |

## 2. Cấu trúc một bản ghi đơn trong `data[]`

```json
{
  "external_order_id": "05fabe20-02b3-4a7f-8e28-5453a049a338",
  "partner_order_code": "GUDOVN37",
  "hub_order_code": "DH2427",
  "fulfillment_stage": "shipping",
  "order_status": "shipping",
  "updated_at": "2026-12-19T01:00:00Z",
  "shipped_at": "2026-12-19T01:00:00Z",
  "delivered_at": null,
  "returned_at": null,
  "cancelled_at": null,
  "cancelled_reason": null,
  "shipping_weight_grams": 850,
  "total_amount": 646000,
  "deposit_paid": 193800,
  "cod_amount": 452200,
  "admin_tags": [],
  "ems": {
    "reference_code": "H19122601",
    "ems_tracking_code": "EB123456789VN",
    "ems_reference_code": "H19122601",
    "shipping_provider": "EMS",
    "ems_status": "Đã tạo đơn gửi EMS (H19122601)",
    "ems_phase": "posted",
    "cod_amount": 452200,
    "weight_grams": 850,
    "recipient_label": "Nguyễn Ngọc Kiều Anh shop188 DH2427",
    "product_code": "CI0870",
    "source_filename": "HÀNG GỬI NGÀY 19-12-2026 - ĐỢT 1 (3 ĐƠN).xlsx",
    "dispatched_at": "2026-12-19T01:00:00Z",
    "shop_return_received_at": null
  },
  "items": [
    {
      "sku": "CI0870",
      "product_name": "Giày bóng đá trẻ em...",
      "color": "Trắng cam tháng",
      "size": "33",
      "quantity": 1,
      "tq_order_no": "4291827361",
      "tq_tracking_no": "YT88392019283",
      "purchase_status": null,
      "purchased_at": "2026-12-12T05:00:00Z",
      "received_at": "2026-12-18T08:30:00Z"
    }
  ]
}
```

### Giá trị `fulfillment_stage`

| Giá trị | Ý nghĩa trên 188 | Hành động bên NanoAI |
|---|---|---|
| `need_purchase` | Chưa đặt hàng TQ | Đảm bảo timeline đã khởi tạo, giữ `confirmed` |
| `purchased` | Đã đặt hàng TQ (`tq_order_no`) | Ghi nhận mốc đã đặt TQ + cập nhật timeline |
| `in_transit_cn` | Đã có mã VC TQ (`tq_tracking_no`) | Đẩy timeline tới vận chuyển quốc tế |
| `arrived_vn` | Đủ hàng về kho VN | Tự động qua bước thông quan (`at_customs`) → `packing` |
| `packing` | Đang đóng hàng (tag `đang đóng hàng`) | Đổi `shipping_status = 'packing'`, chuẩn bị gửi EMS |
| `shipping` | Đã bấm **Gửi hàng EMS** | Import bản ghi vào `messaging_partner_ems_shipping_records`, đổi `shipping_status = 'shipping'`, lưu mã vận đơn, qua bước thông quan → `awaiting_confirm`, **gửi email + thông báo web-app cho khách** |
| `delivered` | Giao hàng thành công | Cập nhật EMS + `shipping_status = 'delivered'`, hoàn tất timeline, chạy hook giao thành công (nhắc đánh giá + affiliate) |
| `returned` | Đơn hoàn / shop đã nhận hoàn | Cập nhật EMS + `shipping_status = 'returned'` |
| `cancelled` | Đơn bị huỷ | Đổi `shipping_status = 'cancelled'`, gửi thông báo huỷ cho khách |
| `out_of_stock` | Kho báo hết hàng | Ghi sự kiện cảnh báo hết hàng vào lịch sử đơn để shop xử lý |

## 3. Tính bất biến & chống lặp vòng

- Mọi thao tác bên NanoAI là **idempotent** theo `(partner_id, external_order_id)` và `(partner_id, reference_code)`: gọi Push hay Pull nhiều lần không tạo bản ghi EMS trùng và không gửi email trùng cho khách nếu trạng thái/mã vận đơn không đổi.
- Khi NanoAI cập nhật `shipping_status = 'shipping'` / `delivered`, 188 khi kéo lại cổng `deposited-orders-export` sẽ giữ nguyên đơn đã gửi trên 188 (`unchanged`) — không gây vòng lặp đồng bộ.
- Nếu NanoAI báo `shipping` / `delivered` / `returned` mà **188 chưa gửi** đơn đó (shop tự gửi), 188 gắn tag
  **«Shop đã tự gửi»** + ghi chú một lần để không đặt TQ / gửi trùng; không tự huỷ hay đổi trạng thái đơn 188.
