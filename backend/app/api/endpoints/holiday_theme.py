"""Chủ đề ngày lễ storefront — public, một lần mỗi ngày."""
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.core.security import get_current_user_optional
from app.crud import holiday_theme as holiday_theme_crud
from app.db.session import SessionLocal, _dispose_session, get_db
from app.models.user import User
from app.schemas.holiday_theme import HolidayPreviewCheckOut, HolidayPreviewMineOut, HolidayThemePublicOut
from app.services.holiday_preview_grant import (
    holiday_preview_for_shop_user,
    live_holiday_preview,
    parse_holiday_preview_token,
)
from app.utils.ttl_cache import cache as ttl_cache

router = APIRouter()

_PUBLIC_TTL = 86400.0


def _fetch_public() -> HolidayThemePublicOut:
    db = SessionLocal()
    try:
        return holiday_theme_crud.public_theme_out(db=db)
    finally:
        db.close()


def _no_eager_db() -> None:
    return None


@router.get("/mine", response_model=HolidayPreviewMineOut)
def my_holiday_preview(
    db: Session | None = Depends(_no_eager_db),
    current_user: User | None = Depends(get_current_user_optional),
):
    """Bản xem trước của đúng tài khoản shop đang đăng nhập. Khách khác nhận null."""
    if current_user is None:
        return HolidayPreviewMineOut()
    if db is not None:
        found = holiday_preview_for_shop_user(db, current_user)
    else:
        own_db = SessionLocal()
        try:
            found = holiday_preview_for_shop_user(own_db, current_user)
        finally:
            _dispose_session(own_db)
    if found is None:
        return HolidayPreviewMineOut()
    code, expires_at = found
    return HolidayPreviewMineOut(active_theme=code, expires_at=expires_at)


@router.get("/preview", response_model=HolidayPreviewCheckOut)
def check_holiday_preview(
    token: str = Query(..., min_length=8, max_length=120),
    db: Session = Depends(get_db),
):
    """Xác nhận mã xem trước. Admin đã tắt hoặc hết hạn thì cửa hàng giữ giao diện thường."""
    parsed = parse_holiday_preview_token(token)
    if parsed is None:
        raise HTTPException(status_code=404, detail="Bản xem trước không còn hiệu lực")
    code, token_expires_at = parsed
    live = live_holiday_preview(db)
    if live is None or live[0] != code:
        raise HTTPException(status_code=404, detail="Bản xem trước không còn hiệu lực")
    return HolidayPreviewCheckOut(code=code, expires_at=min(token_expires_at, live[1]))


@router.get("/public", response_model=HolidayThemePublicOut)
def get_public_holiday_theme():
    """Chủ đề đang bật. null = giao diện thường. Đọc RAM trong ngày, admin lưu thì tính lại."""
    return ttl_cache.get_or_fetch(
        holiday_theme_crud.HOLIDAY_THEME_PUBLIC_CACHE_KEY,
        _PUBLIC_TTL,
        _fetch_public,
    )
