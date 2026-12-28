from datetime import date, datetime, timezone, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.secret_hygiene import secret_equals
from app.core.security import get_current_user, require_privileged_admin
from app.db.session import get_db
from app.models.admin import AdminUser
from app.models.admin_feature_test import AdminFeatureTestSetting
from app.models.birthday_promo import BirthdayPromoEmailLog
from app.models.user import User
from app.services.birthday_discount import (
    BIRTHDAY_EMAIL_SEND_DAYS_BEFORE,
    birthday_campaign_key,
    get_birthday_discount,
    get_birthday_discount_for_user,
)
from app.services.email_service import send_birthday_promo_email
from app.services.admin_feature_test_site_sale import (
    get_site_sale_test_settings_row,
    site_sale_test_settings_payload,
    upsert_site_sale_test_settings,
)
from app.utils.display_timeline import db_datetime_to_utc


router = APIRouter()
TEST_DURATION_MINUTES = 10


class BirthdayPromoTestSettingsIn(BaseModel):
    birthday_promo_enabled: bool
    test_email: str | None = None


class SiteSaleTestSettingsIn(BaseModel):
    site_sale_test_enabled: bool
    site_sale_test_phase: Literal["teaser", "active"] = "active"
    test_email: str | None = None


def _require_cron_secret(authorization: str | None) -> None:
    expected = (settings.BIRTHDAY_PROMO_CRON_SECRET or "").strip()
    if not expected:
        raise HTTPException(status_code=503, detail="BIRTHDAY_PROMO_CRON_SECRET is not configured")
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not secret_equals(token, expected):
        raise HTTPException(status_code=401, detail="Unauthorized")


def _test_settings_payload(admin: AdminUser, row: AdminFeatureTestSetting | None) -> dict:
    test_email = ((row.test_email if row else None) or admin.email or "").strip()
    expires_at = row.birthday_promo_expires_at if row else None
    expires_at_utc = db_datetime_to_utc(expires_at)
    is_enabled = bool(row.birthday_promo_enabled) if row else False
    if is_enabled and (
        not expires_at_utc or expires_at_utc <= datetime.now(timezone.utc)
    ):
        is_enabled = False
    return {
        "birthday_promo_enabled": is_enabled,
        "birthday_promo_expires_at": expires_at.isoformat() if expires_at else None,
        "test_duration_minutes": TEST_DURATION_MINUTES,
        "admin_email": admin.email,
        "test_email": test_email,
        "linked_user_id": admin.linked_user_id,
        "can_apply_on_web": bool(test_email),
    }


@router.get("/admin/test-settings")
def get_birthday_promo_test_settings(
    db: Session = Depends(get_db),
    current_admin: AdminUser = Depends(require_privileged_admin),
):
    row = (
        db.query(AdminFeatureTestSetting)
        .filter(AdminFeatureTestSetting.admin_id == current_admin.id)
        .first()
    )
    return _test_settings_payload(current_admin, row)


@router.get("/admin/site-sale-test-settings")
def get_site_sale_test_settings_alias(
    db: Session = Depends(get_db),
    current_admin: AdminUser = Depends(require_privileged_admin),
):
    row = get_site_sale_test_settings_row(db, current_admin.id)
    return site_sale_test_settings_payload(current_admin, row)


@router.put("/admin/site-sale-test-settings")
def update_site_sale_test_settings_alias(
    payload: SiteSaleTestSettingsIn,
    db: Session = Depends(get_db),
    current_admin: AdminUser = Depends(require_privileged_admin),
):
    try:
        return upsert_site_sale_test_settings(
            db,
            current_admin,
            site_sale_test_enabled=payload.site_sale_test_enabled,
            site_sale_test_phase=payload.site_sale_test_phase,
            test_email=payload.test_email,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/me")
def get_my_birthday_promo_status(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    promo = get_birthday_discount_for_user(db, current_user)
    return {
        "active": promo.active,
        "percent": promo.percent,
        "days_until": promo.days_until,
        "next_birthday": promo.next_birthday.isoformat() if promo.next_birthday else None,
    }


@router.put("/admin/test-settings")
def update_birthday_promo_test_settings(
    payload: BirthdayPromoTestSettingsIn,
    db: Session = Depends(get_db),
    current_admin: AdminUser = Depends(require_privileged_admin),
):
    was_enabled = False
    row = (
        db.query(AdminFeatureTestSetting)
        .filter(AdminFeatureTestSetting.admin_id == current_admin.id)
        .first()
    )
    if not row:
        row = AdminFeatureTestSetting(admin_id=current_admin.id)
        db.add(row)
    else:
        was_enabled = bool(row.birthday_promo_enabled)
    test_email = (payload.test_email or current_admin.email or "").strip().lower()
    if payload.birthday_promo_enabled and not test_email:
        raise HTTPException(status_code=400, detail="Vui lòng nhập email tài khoản test.")
    row.test_email = test_email or None
    row.birthday_promo_enabled = bool(payload.birthday_promo_enabled)
    row.birthday_promo_expires_at = (
        datetime.now(timezone.utc) + timedelta(minutes=TEST_DURATION_MINUTES)
        if payload.birthday_promo_enabled
        else None
    )
    db.commit()
    db.refresh(row)
    out = _test_settings_payload(current_admin, row)
    out["test_email_sent"] = False
    out["test_email_error"] = None

    if row.birthday_promo_enabled and not was_enabled:
        email = (row.test_email or current_admin.email or "").strip()
        if email:
            try:
                today = date.today()
                send_birthday_promo_email(
                    email,
                    current_admin.full_name or current_admin.username or "Tài khoản test",
                    10,
                    today.isoformat(),
                    settings.FRONTEND_BASE_URL,
                    immediate=True,
                )
                out["test_email_sent"] = True
            except Exception as exc:
                out["test_email_error"] = str(exc)

    return out


@router.get("/cron/send-emails")
def send_birthday_promo_emails(
    db: Session = Depends(get_db),
    authorization: str | None = Header(default=None, alias="Authorization"),
):
    """
    Gửi email CMSN đúng 7 ngày trước sinh nhật. Log theo user + campaign_key để không gửi trùng.
    (Cron gộp: GET /api/v1/promotions/cron/daily-all)
    """
    _require_cron_secret(authorization)
    from app.services.birthday_promo_jobs import run_birthday_promo_email_batch

    return run_birthday_promo_email_batch(db)
