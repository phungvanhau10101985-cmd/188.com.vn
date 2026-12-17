"""Read-only production snapshot. Do not commit."""
from datetime import datetime, timezone

from app.db.session import SessionLocal
from app.models.image_localization_job import ImageLocalizationJob
from app.models.source_stock_worker_state import SourceStockWorkerState
from app.services.source_stock_checker import source_stock_worker_heartbeat_age_seconds

db = SessionLocal()
try:
    row = (
        db.query(ImageLocalizationJob)
        .filter(ImageLocalizationJob.status.in_(("queued", "running")))
        .order_by(ImageLocalizationJob.updated_at.desc())
        .first()
    )
    if row is None:
        print("imgloc none")
    else:
        msg = " ".join(str(row.message or "").split())[:180]
        print(
            "imgloc",
            row.status,
            row.phase,
            f"{row.current}/{row.total}",
            f"done={row.done}",
            f"failed={row.failed}",
            f"skipped={row.skipped}",
        )
        print("imgloc_msg", msg)
        print("imgloc_updated", row.updated_at)
    stock = db.query(SourceStockWorkerState).filter(SourceStockWorkerState.id == 1).first()
    age = source_stock_worker_heartbeat_age_seconds()
    if stock is None:
        print("stock none")
    else:
        print(
            "stock",
            f"paused={bool(stock.paused)}",
            f"checking={stock.checking_product_db_id or 0}",
            f"heartbeat_age={None if age is None else round(age, 1)}",
        )
    print("checked", datetime.now(timezone.utc).isoformat())
finally:
    db.close()
