"""Chạy API trên máy dev: tự nạp lại khi sửa code, KHÔNG chạy tác vụ nền chạm dịch vụ thật.

backend/.env trên máy dev dùng chung khoá với bản thật, nên phải tắt: tự điền / đồng bộ Google Sheet,
backup Drive, email nhắc, kéo–đẩy đơn đối tác, tra cứu EMS.

Chạy: python backend/dev_local_app.py  (cổng 8001, chỉ nghe trên máy này)
"""
import os
from pathlib import Path

for _name in (
    "GOOGLE_SHEETS_HANG_DAT_MOI_AUTOFILL_ENABLED",
    "GOOGLE_SHEETS_PRODUCT_CATALOG_SYNC_ENABLED",
    "GOOGLE_SHEETS_PURCHASE_ORDERS_SYNC_ENABLED",
    "EXTERNAL_ORDER_SYNC_ENABLED",
    "PARTNER_FULFILLMENT_PUSH_ENABLED",
    "EMS_TRACKING_REFRESH_ENABLED",
    "EMS_TRACKING_INTERNAL_SCHEDULER_ENABLED",
    "REVIEW_REMINDER_ENABLED",
    "SOURCE_STOCK_CHECK_ENABLED",
    "VPS_BACKUP_SCHEDULER_ENABLED",
    "VPS_BACKUP_DRIVE_ENABLED",
):
    os.environ[_name] = "false"

BACKEND_DIR = Path(__file__).resolve().parent

if __name__ == "__main__":
    import uvicorn

    os.chdir(BACKEND_DIR)
    uvicorn.run(
        "dev_local_app:app",
        host="127.0.0.1",
        port=8001,
        reload=True,
        reload_dirs=[str(BACKEND_DIR / "app")],
        app_dir=str(BACKEND_DIR),
    )
else:
    import main

    main._start_api_singleton_daemons = lambda: print("   ⏸️  DEV LOCAL: không chạy tác vụ nền.")
    app = main.app
