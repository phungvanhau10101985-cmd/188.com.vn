from datetime import datetime, timezone
from typing import Optional
from fastapi import APIRouter, Depends, Request
from app.db.session import SessionLocal, _dispose_session, is_sqlite
from app.core.security import get_current_user_optional
from app.schemas.analytics import AnalyticsEventCreate, AnalyticsEventResponse
from app.crud.analytics import create_event
from app.models.user import User

router = APIRouter()

_BOT_UA_MARKERS = (
    "bot",
    "spider",
    "crawler",
    "meta-externalads",
    "facebookexternalhit",
    "facebookcatalog",
    "headlesschrome",
    "uptime",
    "curl/",
    "python-requests",
)


def _synthetic_event(payload: AnalyticsEventCreate, user_id: Optional[int], user_agent: Optional[str]) -> dict:
    return {
        "id": 0,
        "event_name": payload.event_name,
        "session_id": payload.session_id,
        "page_url": payload.page_url,
        "referrer": payload.referrer,
        "properties": payload.properties,
        "user_id": user_id,
        "user_agent": user_agent,
        "created_at": datetime.now(timezone.utc),
    }


@router.post("/events", response_model=AnalyticsEventResponse)
def track_event(
    payload: AnalyticsEventCreate,
    request: Request,
    current_user: Optional[User] = Depends(get_current_user_optional),
):
    user_agent = request.headers.get("user-agent")
    user_id = current_user.id if current_user else None
    ua_low = (user_agent or "").lower()
    if any(m in ua_low for m in _BOT_UA_MARKERS):
        return _synthetic_event(payload, user_id, user_agent)

    if not is_sqlite:
        try:
            from app.db.pool_self_heal import get_pool_usage_snapshot

            if get_pool_usage_snapshot().get("near_full"):
                # Ưu tiên nhường kết nối DB cho trang sản phẩm & đặt hàng khi pool đang căng.
                return _synthetic_event(payload, user_id, user_agent)
        except Exception:
            pass

    db = SessionLocal()
    try:
        return create_event(db, user_id, payload, user_agent)
    except Exception:
        return _synthetic_event(payload, user_id, user_agent)
    finally:
        _dispose_session(db)
