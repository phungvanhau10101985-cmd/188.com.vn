# backend/app/api/endpoints/product_reviews.py - Đánh giá sản phẩm (chỉ admin trả lời)
import copy
import io
import json
import os
import random
import tempfile
from datetime import datetime, timezone, timedelta

import pandas as pd
from fastapi import APIRouter, BackgroundTasks, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from typing import List, Optional

from app.db.session import SessionLocal, _dispose_session, get_db
from app.utils.ttl_cache import cache as ttl_cache
from app import crud
from app.models.admin import AdminUser
from app.models.user import User
from app.schemas.product_review import (
    ProductReviewCreate,
    ProductReviewUpdate,
    ProductReviewResponse,
    ProductReviewSubmit,
    UsefulToggleResponse,
)
from app.core.admin_permissions import admin_allowed_operation
from app.core.security import get_current_user, get_current_user_optional, require_module_permission
from app.utils.display_timeline import merge_imported_display_created_at, merge_review_reply_display_times
from app.services import warehouse_clearance as warehouse_clearance_svc
from app.services.rating_group_seed_reviews import SEED_USEFUL_MAX, SEED_USEFUL_MIN
from app.services.product_reply_notify import (
    ADMIN_REPLY_EMAIL_DEBOUNCE_SECONDS,
    collect_new_review_reply,
    schedule_review_reply_email,
)

router = APIRouter()


def _dt_sort_key(dt) -> float:
    if dt is None:
        return 0.0
    try:
        return dt.timestamp()
    except (AttributeError, OSError):
        return 0.0


def _storefront_rank(item) -> tuple:
    return (
        -(getattr(item, "useful", 0) or 0),
        -_dt_sort_key(getattr(item, "display_created_at", None) or getattr(item, "created_at", None)),
        getattr(item, "id", 0) or 0,
    )


def imported_display_useful(product_id: int, review_id: int, user_has_voted: bool = False) -> int:
    """Số hữu ích hiển thị cho đánh giá import: ổn định theo sản phẩm, khác nhau giữa các sản phẩm."""
    rng = random.Random(f"review-useful:{int(product_id)}:{int(review_id)}")
    shown = rng.randint(SEED_USEFUL_MIN, SEED_USEFUL_MAX)
    if user_has_voted:
        shown += 1
    return shown


def _with_useful(item, useful: int):
    if hasattr(item, "model_copy"):
        return item.model_copy(update={"useful": int(useful)})
    cloned = copy.copy(item)
    cloned.useful = int(useful)
    return cloned


def order_storefront_reviews(items: list, product_id: int) -> list:
    """Thứ tự trên trang sản phẩm.

    Đánh giá của người đang xem và đánh giá khách thật giữ số hữu ích thật.
    Đánh giá import hiện số hữu ích riêng theo product_id, rồi xếp số cao hơn lên trên.
    """
    mine = []
    real = []
    imported = []
    for item in items:
        if getattr(item, "is_current_user", False):
            mine.append(item)
        elif getattr(item, "is_imported", False):
            shown = imported_display_useful(
                product_id,
                getattr(item, "id", 0) or 0,
                bool(getattr(item, "user_has_voted", False)),
            )
            imported.append(_with_useful(item, shown))
        else:
            real.append(item)
    mine.sort(key=_storefront_rank)
    real.sort(key=_storefront_rank)
    imported.sort(key=_storefront_rank)
    return mine + real + imported


def _serialize_shop_review(
    r,
    *,
    now: datetime,
    user_has_voted: bool,
    is_current_user: bool,
) -> ProductReviewResponse:
    """Giống _serialize_shop_question: import + luồng phản hồi trong display_timeline."""
    upd = {"user_has_voted": user_has_voted, "is_current_user": is_current_user}
    merge_imported_display_created_at(r, upd, now)
    merge_review_reply_display_times(r, upd, now)
    return ProductReviewResponse.model_validate(r).model_copy(update=upd)


@router.get("/user-reviewed-ids")
def get_user_reviewed_product_ids(
    product_ids: str = Query(..., description="Danh sách product_id cách nhau bằng dấu phẩy"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Lấy các product_id mà user đã đánh giá."""
    ids = [int(x.strip()) for x in product_ids.split(",") if x.strip().isdigit()]
    reviewed = crud.product_review.get_user_reviewed_product_ids(db, current_user.id, ids)
    return {"product_ids": list(reviewed)}


_REVIEWS_FOR_PRODUCT_TTL_SEC = 120.0
_REVIEW_PRODUCT_NOT_FOUND = object()


def _no_eager_db() -> None:
    return None


def invalidate_product_reviews_cache(product_id: Optional[int] = None) -> None:
    if product_id is not None:
        ttl_cache.invalidate_prefix(f"reviews:for_product:v1:{int(product_id)}:")
    else:
        ttl_cache.invalidate_prefix("reviews:for_product:v1:")


def _compute_reviews_for_product(
    db: Session,
    product_id: int,
    limit: int,
    current_user: Optional[User],
) -> object:
    product = crud.product.get_product(db, product_id=product_id)
    if not product:
        return _REVIEW_PRODUCT_NOT_FOUND
    if warehouse_clearance_svc.is_standalone_warehouse_without_parent(db, product):
        return []
    group_rating = getattr(product, "group_rating", 0) or 0
    items = crud.product_review.get_reviews_for_product(
        db, product_db_id=product_id, group_rating=group_rating, limit=limit
    )
    review_ids = [r.id for r in items]
    voted_ids = (
        crud.product_review.get_user_voted_review_ids(db, current_user.id, review_ids)
        if current_user else set()
    )
    now = datetime.now(timezone.utc)
    result = []
    for r in items:
        is_mine = bool(current_user and getattr(r, "user_id", None) == current_user.id)
        result.append(
            _serialize_shop_review(
                r,
                now=now,
                user_has_voted=r.id in voted_ids,
                is_current_user=is_mine,
            )
        )
    return order_storefront_reviews(result, product_id)


@router.get("/can-review")
def can_review_product(
    product_id: int = Query(..., description="ID sản phẩm"),
    db: Optional[Session] = Depends(_no_eager_db),
    current_user: Optional[User] = Depends(get_current_user_optional),
):
    """Kiểm tra user đăng nhập có được phép đánh giá sản phẩm (đã mua và nhận hàng)."""
    if not current_user:
        return {"can_review": False, "reason": "Chưa đăng nhập"}

    def _run(sess: Session) -> dict:
        product = crud.product.get_product(sess, product_id=product_id)
        if not product:
            return {"can_review": False, "reason": "Sản phẩm không tồn tại"}
        ok = crud.order.has_user_purchased_product_for_review(sess, current_user.id, product_id)
        return {"can_review": ok, "reason": None if ok else "Bạn chưa mua hoặc chưa nhận hàng sản phẩm này"}

    if db is not None:
        return _run(db)
    own_db = SessionLocal()
    try:
        return _run(own_db)
    finally:
        _dispose_session(own_db)


@router.get("/for-product", response_model=List[ProductReviewResponse])
def get_reviews_for_product(
    product_id: int = Query(..., description="ID sản phẩm"),
    limit: int = Query(100, le=200),
    db: Optional[Session] = Depends(_no_eager_db),
    current_user: Optional[User] = Depends(get_current_user_optional),
):
    """Lấy đánh giá cho trang sản phẩm. Import hiện số hữu ích riêng từng sản phẩm, số cao hơn lên trên."""
    if db is not None:
        out = _compute_reviews_for_product(db, product_id, limit, current_user)
    elif current_user is not None:
        own_db = SessionLocal()
        try:
            out = _compute_reviews_for_product(own_db, product_id, limit, current_user)
        finally:
            _dispose_session(own_db)
    else:
        cache_key = f"reviews:for_product:v1:{int(product_id)}:{int(limit)}"

        def _fetch_anon() -> object:
            own_db = SessionLocal()
            try:
                return _compute_reviews_for_product(own_db, product_id, limit, None)
            finally:
                _dispose_session(own_db)

        out = ttl_cache.get_or_fetch(cache_key, _REVIEWS_FOR_PRODUCT_TTL_SEC, _fetch_anon)

    if out is _REVIEW_PRODUCT_NOT_FOUND:
        raise HTTPException(status_code=404, detail="Sản phẩm không tồn tại")
    return out


@router.post("/submit", response_model=ProductReviewResponse)
def submit_review(
    data: ProductReviewSubmit,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Khách hàng đăng nhập gửi đánh giá thực tế. Chỉ khách đã mua và nhận hàng mới được đánh giá."""
    product = crud.product.get_product(db, product_id=data.product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Sản phẩm không tồn tại")
    if not crud.order.has_user_purchased_product_for_review(db, current_user.id, data.product_id):
        raise HTTPException(
            status_code=403,
            detail="Chỉ khách hàng đã mua và nhận hàng mới được đánh giá sản phẩm này.",
        )
    user_name = getattr(current_user, "full_name", None) or getattr(current_user, "phone", None) or "Khách"
    try:
        review = crud.product_review.create_customer_review(
            db,
            product_id=data.product_id,
            user_name=user_name,
            star=data.star,
            content=data.content.strip(),
            title=data.title.strip() if data.title else "",
            images=data.images or [],
            user_id=current_user.id,
        )
    except crud.product_review.DuplicateCustomerReviewError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    # Khi khách đánh giá 1 sản phẩm trong đơn → cập nhật đơn sang "đã đánh giá"
    crud.order.mark_order_completed_if_reviewed(db, current_user.id, data.product_id)
    invalidate_product_reviews_cache(data.product_id)
    now = datetime.now(timezone.utc)
    voted_ids = crud.product_review.get_user_voted_review_ids(db, current_user.id, [review.id])
    return _serialize_shop_review(review, now=now, user_has_voted=review.id in voted_ids, is_current_user=True)


@router.post("/useful/{review_id}/toggle", response_model=UsefulToggleResponse)
def toggle_useful(
    review_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Bấm/bỏ bấm Hữu ích."""
    res = crud.product_review.toggle_useful_vote(db, review_id=review_id, user_id=current_user.id)
    if not res:
        raise HTTPException(status_code=404, detail="Đánh giá không tồn tại")
    r, user_has_voted = res
    invalidate_product_reviews_cache()
    return UsefulToggleResponse(useful=r.useful or 0, user_has_voted=user_has_voted)


# ========== ADMIN ==========
@router.get("/admin/list")
def admin_list_reviews(
    skip: int = Query(0, ge=0),
    limit: int = Query(10, ge=1, le=100),
    search_group: Optional[str] = Query(None, description="Tìm theo mã nhóm đánh giá (group_rating)"),
    db: Session = Depends(get_db),
    current_admin: AdminUser = Depends(require_module_permission("product_reviews")),
):
    """
    Danh sách đánh giá (admin).
    - Khách đánh giá (is_imported=False): hiển thị trên sản phẩm đã mua (product_id).
    - Đánh giá import (is_imported=True): hiển thị trên sản phẩm có group_rating = group.
    """
    from app.models.product_review import ProductReview
    from app.models.product import Product

    q = db.query(ProductReview)
    if search_group is not None and search_group.strip():
        try:
            g = int(search_group.strip())
            q = q.filter(ProductReview.group == g)
        except ValueError:
            pass
    q = q.order_by(
        ProductReview.is_imported.asc(),
        ProductReview.created_at.desc(),
        ProductReview.id.desc(),
    )
    total = q.count()
    items = q.offset(skip).limit(limit).all()
    product_ids = [r.product_id for r in items if r.product_id]
    slug_map = {}
    if product_ids:
        for p in db.query(Product).filter(Product.id.in_(product_ids)).all():
            slug_map[p.id] = getattr(p, "slug", None) or ""
    group_ratings = list({r.group or 0 for r in items if not r.product_id})
    group_slug_map = {}
    if group_ratings:
        for p in db.query(Product).filter(Product.group_rating.in_(group_ratings), Product.slug.isnot(None)).limit(500).all():
            g = getattr(p, "group_rating", 0) or 0
            if g not in group_slug_map and p.slug:
                group_slug_map[g] = p.slug
    result = []
    for r in items:
        slug = slug_map.get(r.product_id) if r.product_id else group_slug_map.get(r.group or 0)
        result.append(
            ProductReviewResponse.model_validate(r).model_copy(update={"product_slug": slug})
        )
    return {"items": result, "total": total, "skip": skip, "limit": limit}


@router.get("/admin/groups-without-reviews")
def admin_groups_without_reviews(
    db: Session = Depends(get_db),
    current_admin: AdminUser = Depends(require_module_permission("product_reviews")),
):
    """Nhóm đánh giá tạo theo danh mục mới, chưa có đánh giá nào mang mã đó."""
    from app.services.rating_group_alloc import list_rating_groups_without_reviews

    items = list_rating_groups_without_reviews(db)
    return {"items": items, "total": len(items)}


@router.post("/admin/", response_model=ProductReviewResponse)
def admin_create_review(
    data: ProductReviewCreate,
    db: Session = Depends(get_db),
    current_admin: AdminUser = Depends(require_module_permission("product_reviews")),
):
    obj = crud.product_review.create_review(db, data)
    invalidate_product_reviews_cache()
    return obj


@router.put("/admin/{review_id}", response_model=ProductReviewResponse)
def admin_update_review(
    review_id: int,
    data: ProductReviewUpdate,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_admin: AdminUser = Depends(require_module_permission("product_reviews")),
):
    before = crud.product_review.get_review(db, review_id)
    if not before:
        raise HTTPException(status_code=404, detail="Đánh giá không tồn tại")
    update_data = data.model_dump(exclude_unset=True)
    obj = crud.product_review.update_review(db, review_id, data)
    if not obj:
        raise HTTPException(status_code=404, detail="Đánh giá không tồn tại")
    invalidate_product_reviews_cache()
    if collect_new_review_reply(before, update_data):
        schedule_review_reply_email(
            background_tasks,
            db,
            review_id,
            debounce_seconds=ADMIN_REPLY_EMAIL_DEBOUNCE_SECONDS,
        )
    return obj


@router.delete("/admin/delete-all")
def admin_delete_all_reviews(
    db: Session = Depends(get_db),
    current_admin: AdminUser = Depends(require_module_permission("product_reviews", need="delete")),
):
    """Xóa toàn bộ đánh giá sản phẩm."""
    if not admin_allowed_operation(current_admin, db, "product_reviews", "delete"):
        raise HTTPException(status_code=403, detail="Không được phép xóa đánh giá với quyền hiện tại.")
    deleted = crud.product_review.delete_all_reviews(db)
    invalidate_product_reviews_cache()
    return {"message": "Đã xóa toàn bộ đánh giá", "deleted": deleted}


@router.delete("/admin/{review_id}")
def admin_delete_review(
    review_id: int,
    db: Session = Depends(get_db),
    current_admin: AdminUser = Depends(require_module_permission("product_reviews")),
):
    if not admin_allowed_operation(current_admin, db, "product_reviews", "delete"):
        raise HTTPException(status_code=403, detail="Không được phép xóa đánh giá với quyền hiện tại.")
    ok = crud.product_review.delete_review(db, review_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Đánh giá không tồn tại")
    invalidate_product_reviews_cache()
    return {"message": "Đã xóa"}


# ========== IMPORT / EXPORT ==========
REVIEW_EXCEL_COLUMNS = [
    "Tên người",
    "Số sao",
    "Tiêu đề",
    "Nội dung",
    "Tên người trả lời",
    "Nội dung trả lời",
    "Số đánh giá hữu ích",
    "Nhóm đánh giá",
    "Ảnh đánh giá",
]
REVIEW_EXCEL_COLUMN_MAP = {
    "user_name": "user_name",
    "Tên người": "user_name",
    "star": "star",
    "Số sao": "star",
    "title": "title",
    "Tiêu đề": "title",
    "content": "content",
    "Nội dung": "content",
    "reply_name": "reply_name",
    "Tên người trả lời": "reply_name",
    "reply_content": "reply_content",
    "Nội dung trả lời": "reply_content",
    "useful": "useful",
    "Số đánh giá hữu ích": "useful",
    "Số đánh gi": "useful",
    "group": "group",
    "Nhóm đánh giá": "group",
    "img_fake": "images",
    "Ảnh đánh giá": "images",
}


@router.get("/admin/export/sample")
def admin_download_sample_excel(
    current_admin: AdminUser = Depends(require_module_permission("product_reviews")),
):
    """Tải file Excel mẫu để import đánh giá sản phẩm."""
    df = pd.DataFrame(
        [
            {
                "Tên người": "Anh An",
                "Số sao": 4,
                "Tiêu đề": "Hài lòng",
                "Nội dung": "Tôi đánh giá Mr.Admin",
                "Tên người trả lời": "Mr.Admin",
                "Nội dung trả lời": "Rất cảm ơn bạn đã đánh giá",
                "Số đánh giá hữu ích": 50,
                "Nhóm đánh giá": 1,
                "Ảnh đánh giá": '["https://example.com/img1.jpg"]',
            }
        ],
        columns=REVIEW_EXCEL_COLUMNS,
    )
    buffer = io.BytesIO()
    df.to_excel(buffer, index=False, engine="openpyxl")
    buffer.seek(0)
    return StreamingResponse(
        buffer,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=danh_gia_san_pham_mau.xlsx"},
    )


@router.post("/admin/import/excel")
async def admin_import_excel(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_admin: AdminUser = Depends(require_module_permission("product_reviews")),
):
    """Import đánh giá sản phẩm từ Excel. Cột: user_name, star, title, content, reply_name, reply_content, useful, group, img_fake (ảnh JSON)."""
    if not file.filename or not file.filename.lower().endswith((".xlsx", ".xls")):
        raise HTTPException(status_code=400, detail="Chỉ hỗ trợ file Excel (.xlsx, .xls)")
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=".xlsx") as tmp:
            tmp.write(await file.read())
            temp_path = tmp.name
        df = pd.read_excel(temp_path)
        created = 0
        now = datetime.now(timezone.utc)
        for _, row in df.iterrows():
            raw = row.to_dict()
            data = {}
            for col_name, value in raw.items():
                if pd.isna(value):
                    continue
                col_str = str(col_name).strip()
                if col_str in REVIEW_EXCEL_COLUMN_MAP:
                    key = REVIEW_EXCEL_COLUMN_MAP[col_str]
                    if key in ("star", "useful", "group"):
                        try:
                            data[key] = int(float(value))
                        except (ValueError, TypeError):
                            data[key] = 5 if key == "star" else 0
                    elif key == "images":
                        img_val = str(value).strip() if value is not None else "[]"
                        try:
                            parsed = json.loads(img_val) if img_val else []
                            data[key] = [str(u).strip() for u in parsed] if isinstance(parsed, list) else []
                            for i, u in enumerate(data[key]):
                                if u.startswith("//"):
                                    data[key][i] = "https:" + u
                        except (json.JSONDecodeError, TypeError):
                            data[key] = []
                    else:
                        data[key] = str(value).strip() if value is not None else ""
            content = data.get("content", "")
            if not content:
                continue
            star_val = max(1, min(5, data.get("star", 5)))
            group_val = max(0, data.get("group", 0))
            useful_val = max(0, data.get("useful", 0))
            days_ago = random.randint(1, 20)
            created_at_import = now - timedelta(days=days_ago)
            create_data = ProductReviewCreate(
                user_name=data.get("user_name", "Import") or "Import",
                star=star_val,
                title=data.get("title", ""),
                content=content,
                group=group_val,
                product_id=None,
                useful=useful_val,
                reply_name=data.get("reply_name", ""),
                reply_content=data.get("reply_content", ""),
                images=data.get("images", []),
                is_active=True,
                created_at=created_at_import,
                is_imported=True,
            )
            crud.product_review.create_review(db, create_data)
            created += 1
        invalidate_product_reviews_cache()
        return {"message": f"Đã import {created} đánh giá", "created": created}
    finally:
        if temp_path and os.path.exists(temp_path):
            try:
                os.unlink(temp_path)
            except Exception:
                pass
