from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, status
from sqlalchemy.orm import Session
from app.db.session import SessionLocal, _dispose_session, get_db
from app.db.retry import is_transient_db_error
from app.utils.ttl_cache import cache as ttl_cache
from app.core.security import get_current_user, get_current_user_optional, require_module_permission
from app.models.user import User
from app.models.notification import Notification
from app.models.admin import AdminUser
from app.schemas.notification import (
    NotificationCreate,
    NotificationImportResponse,
    NotificationPage,
    NotificationResponse,
)
from app.crud import notification as crud_notification
from app.crud import user as crud_user
from app.services.notification_links import attach_action_urls
import pandas as pd
from datetime import datetime, timedelta
import io

router = APIRouter()


def _notifications_for_client(db: Session, items: list) -> List[NotificationResponse]:
    """Copy link đích ra model trả về, trước khi session đóng."""
    attach_action_urls(db, items)
    return [NotificationResponse.model_validate(item) for item in items]

@router.get("", response_model=List[NotificationResponse], include_in_schema=False)
@router.get("/", response_model=List[NotificationResponse])
def get_my_notifications(
    skip: int = 0,
    limit: int = 100,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    # Tự động xóa thông báo hết hạn mỗi khi user lấy danh sách
    crud_notification.delete_expired_notifications(db)
    items = crud_notification.get_user_notifications(db, user_id=current_user.id, skip=skip, limit=limit)
    return _notifications_for_client(db, items)


@router.get("/page", response_model=NotificationPage)
def get_my_notifications_page(
    skip: int = 0,
    limit: int = 20,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Paginated counterpart; legacy list endpoint remains unchanged."""
    safe_skip = max(0, skip)
    safe_limit = min(100, max(1, limit))
    crud_notification.delete_expired_notifications(db)
    total = crud_notification.count_user_notifications(db, current_user.id)
    items = crud_notification.get_user_notifications(
        db, current_user.id, safe_skip, safe_limit
    )
    return NotificationPage(
        items=_notifications_for_client(db, items),
        total=total,
        skip=safe_skip,
        limit=safe_limit,
        has_more=safe_skip + len(items) < total,
    )

_UNREAD_CACHE_TTL_SEC = 15.0


def _no_eager_db() -> None:
    return None


def _unread_cache_key(user_id: int) -> str:
    return f"notifications:unread:v1:{int(user_id)}"


def invalidate_unread_notifications_cache(user_id: int) -> None:
    ttl_cache.invalidate(_unread_cache_key(user_id))


@router.get("/unread-count", response_model=int)
def get_unread_count(
    db: Optional[Session] = Depends(_no_eager_db),
    current_user: Optional[User] = Depends(get_current_user_optional),
):
    if not current_user:
        return 0
    if db is not None:
        try:
            return crud_notification.get_unread_count(db, user_id=current_user.id)
        except Exception as exc:
            try:
                db.rollback()
            except Exception:
                pass
            if is_transient_db_error(exc):
                return 0
            return 0

    uid = int(current_user.id)

    def _fetch() -> int:
        own_db = SessionLocal()
        try:
            return int(crud_notification.get_unread_count(own_db, user_id=uid))
        except Exception:
            try:
                own_db.rollback()
            except Exception:
                pass
            return 0
        finally:
            _dispose_session(own_db)

    return int(ttl_cache.get_or_fetch(_unread_cache_key(uid), _UNREAD_CACHE_TTL_SEC, _fetch))

@router.put("/{notification_id}/read", response_model=NotificationResponse)
def mark_as_read(
    notification_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    notification = crud_notification.mark_as_read(db, notification_id, current_user.id)
    if not notification:
        raise HTTPException(status_code=404, detail="Notification not found")
    invalidate_unread_notifications_cache(current_user.id)
    return notification

@router.put("/read-all")
def mark_all_as_read(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    crud_notification.mark_all_as_read(db, current_user.id)
    invalidate_unread_notifications_cache(current_user.id)
    return {"message": "All marked as read"}

@router.post("/import", response_model=NotificationImportResponse)
async def import_notifications(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_admin: AdminUser = Depends(require_module_permission("notifications"))
):
    if not file.filename.endswith(('.xlsx', '.xls', '.csv')):
        raise HTTPException(status_code=400, detail="Invalid file format. Please upload Excel or CSV file.")

    contents = await file.read()
    try:
        if file.filename.endswith('.csv'):
            df = pd.read_csv(io.BytesIO(contents))
        else:
            df = pd.read_excel(io.BytesIO(contents))
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Error reading file: {str(e)}")

    # Chuẩn hóa tên cột (bỏ khoảng trắng thừa, lowercase)
    df.columns = df.columns.str.strip().str.lower()
    
    # Mapping cột tiếng Việt sang tiếng Anh nếu cần
    column_mapping = {
        'số điện thoại': 'phone',
        'tiêu đề': 'title',
        'nội dung': 'content',
        'thời điểm sẽ gửi': 'time_will_send'
    }
    df.rename(columns=column_mapping, inplace=True)

    required_columns = ['phone', 'title', 'content', 'time_will_send']
    missing_columns = [col for col in required_columns if col not in df.columns]
    if missing_columns:
        raise HTTPException(status_code=400, detail=f"Missing columns: {', '.join(missing_columns)}")

    success_count = 0
    error_count = 0
    errors = []

    for index, row in df.iterrows():
        phone = str(row['phone']).strip()
        # Xử lý số điện thoại (bỏ .0 nếu là float)
        if phone.endswith('.0'):
            phone = phone[:-2]
            
        title = str(row['title']).strip()
        content = str(row['content']).strip()
        time_str = str(row['time_will_send']).strip()

        # Tìm user theo phone
        user = crud_user.get_user_by_phone(db, phone=phone)
        if not user:
            error_count += 1
            errors.append(f"Row {index + 2}: User with phone {phone} not found")
            continue

        # Parse thời gian
        try:
            # Hỗ trợ nhiều định dạng ngày tháng
            scheduled_at = pd.to_datetime(time_str, dayfirst=True).to_pydatetime()
        except Exception:
            error_count += 1
            errors.append(f"Row {index + 2}: Invalid date format for {time_str}")
            continue

        # Tính thời gian hết hạn (15 ngày sau khi gửi)
        expires_at = scheduled_at + timedelta(days=15)

        # Tạo notification
        notif_create = NotificationCreate(
            user_id=user.id,
            title=title,
            content=content,
            type="system",
            scheduled_at=scheduled_at,
            expires_at=expires_at
        )
        crud_notification.create_notification(db, notif_create)
        success_count += 1

    return NotificationImportResponse(
        total_processed=len(df),
        success_count=success_count,
        error_count=error_count,
        errors=errors
    )
