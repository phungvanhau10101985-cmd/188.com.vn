import json
import traceback
from datetime import datetime, timedelta, timezone

VN = timezone(timedelta(hours=7))
print("START", datetime.now(VN).isoformat(), flush=True)

from app.db.retry import safe_rollback
from app.db.session import SessionLocal
from app.models.marketing_banner import MarketingBannerAsset
from app.services.holiday_schedule import CATALOG
from app.services.marketing_banner import generate_banner

db = SessionLocal()
try:
    stuck = (
        db.query(MarketingBannerAsset)
        .filter(
            MarketingBannerAsset.kind == "holiday",
            MarketingBannerAsset.status == "generating",
        )
        .all()
    )
    for row in stuck:
        row.status = "failed"
        row.is_active = False
        row.error_message = "Job cũ bị cắt; chạy lại tạo banner."
    db.commit()
    print("RESET_STUCK", len(stuck), flush=True)
finally:
    db.close()

items = []
for rule in CATALOG.values():
    print("BEGIN", rule.code, datetime.now(VN).isoformat(), flush=True)
    db = SessionLocal()
    try:
        row = generate_banner(
            db,
            kind="holiday",
            occasion_code=rule.code,
            discount_percent=float(rule.sale_percent or 0),
            force=True,
            notify_admin=False,
        )
        item = {
            "code": rule.code,
            "status": getattr(row, "status", None),
            "id": getattr(row, "id", None),
            "image_url": (getattr(row, "image_url", None) or "")[:160],
        }
        print("OK", json.dumps(item, ensure_ascii=False), flush=True)
        items.append(item)
    except Exception as exc:
        safe_rollback(db)
        print("FAIL", rule.code, str(exc)[:300], flush=True)
        traceback.print_exc()
        items.append({"code": rule.code, "status": "failed", "error": str(exc)[:300]})
    finally:
        db.close()

ready = sum(1 for item in items if item.get("status") == "ready")
failed = sum(1 for item in items if item.get("status") == "failed")
print(
    "RESULT",
    json.dumps(
        {"ready": ready, "failed": failed, "items": items},
        ensure_ascii=False,
    ),
    flush=True,
)
print("DONE", datetime.now(VN).isoformat(), flush=True)
