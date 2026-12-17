from app.db.session import SessionLocal
from app.models.marketing_banner import MarketingBannerAsset

db = SessionLocal()
rows = (
    db.query(MarketingBannerAsset)
    .filter(MarketingBannerAsset.kind == "holiday")
    .order_by(MarketingBannerAsset.campaign_key)
    .all()
)
print("count", len(rows))
for r in rows:
    print(
        r.id,
        r.campaign_key,
        r.status,
        bool(r.image_url),
        (r.image_url or "")[:90],
        (r.error_message or "")[:120],
    )
db.close()
