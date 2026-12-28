# backend/app/api/endpoints/user_behavior.py - COMPLETE VERSION
import math
import logging
from datetime import date, datetime
from typing import Any, Optional
from fastapi import APIRouter, Depends, HTTPException, Header, Query, Response, BackgroundTasks
from sqlalchemy.orm import Session
from app.db.session import SessionLocal, _dispose_session, get_db, is_sqlite
from app.utils.ttl_cache import cache as ttl_cache
from app.models.user import User
from app.core.security import (
    get_current_user,
    get_current_user_optional,
    get_raw_token_optional,
    optional_user_id_from_token,
    resolve_optional_user,
)
from app.schemas.user import (
    ProductViewCreate, ProductViewResponse, FavoriteCreate, 
    FavoriteResponse, CategoryViewCreate, CategoryViewResponse,
    BrandViewCreate, BrandViewResponse, SearchHistoryCreate,
    SearchHistoryResponse, ShopInteractionCreate, ShopInteractionResponse,
    UserBehaviorStats, GuestProfileHintCreate
)
from app.crud import guest_behavior as guest_behavior_crud
from app.crud.personalized_feed import get_personalized_home_products
from app.models.product import Product as ProductRow
from app.schemas.product import Product as ProductSchema
from app.crud.category_hero_suggestions import get_hero_category_tiles, infer_category_gender_priority
from app.crud.home_hero_category_cache import get_home_hero_tiles_fast
from app.crud.home_recommendation_block import (
    HOME_RECOMMENDATION_COHORT_LIMIT_DEFAULT,
    HOME_RECOMMENDATION_SHOP_LIMIT_DEFAULT,
    build_home_recommendation_block_rows,
    serialize_home_recommendation_block,
)
from app.crud.home_recommendation_snapshot import (
    build_and_save_home_snapshot,
    get_user_home_snapshot,
    home_snapshot_version_key,
)
from app.crud.user import (
    add_product_view_with_data, get_user_viewed_products, count_user_viewed_products,
    get_products_viewed_by_same_age_gender, get_products_same_shop_as_recent_views,
    add_favorite_product_with_data, remove_favorite_product,
    get_user_favorites, count_user_favorites, is_product_favorited,
    add_category_view_with_name, get_user_viewed_categories,
    add_brand_view, get_user_viewed_brands,
    add_search_history,
    get_user_search_history,
    clear_search_history,
    delete_user_search_history_by_query,
    get_search_suggestions,
    get_popular_categories_for_gender,
    get_popular_categories_from_recent_views,
    add_shop_interaction, get_user_shop_interactions,
    get_user_shop_interactions_by_type, get_user_behavior_stats,
)

router = APIRouter()
logger = logging.getLogger(__name__)

_BEHAVIOR_SHORT_TTL_SEC = 20.0


def _no_eager_db() -> None:
    return None


def _behavior_actor_key(current_user: Optional[User], sid: str) -> Optional[str]:
    if current_user is not None:
        return f"u:{int(current_user.id)}"
    clean = (sid or "").strip()
    if clean:
        return f"g:{clean}"
    return None


def _invalidate_actor_behavior_cache(
    *,
    user_id: Optional[int] = None,
    guest_session_id: Optional[str] = None,
) -> None:
    actors = []
    if user_id is not None:
        actors.append(f"u:{int(user_id)}")
    clean_sid = (guest_session_id or "").strip()
    if clean_sid:
        actors.append(f"g:{clean_sid}")
    for actor in actors:
        ttl_cache.invalidate(f"ub:fav_count:v1:{actor}")
        ttl_cache.invalidate(f"ub:view_count:v1:{actor}")
        ttl_cache.invalidate_prefix(f"ub:inferred_gender:v1:{actor}:")


def _with_behavior_db(db: Optional[Session], fn):
    if db is not None:
        return fn(db)
    own_db = SessionLocal()
    try:
        return fn(own_db)
    finally:
        _dispose_session(own_db)


def _json_safe_for_response(val: Any) -> Any:
    """Tránh float NaN/Inf làm json.dumps / client lỗi."""
    if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
        return None
    if isinstance(val, dict):
        return {k: _json_safe_for_response(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_json_safe_for_response(v) for v in val]
    return val


def _product_row_to_api_dict(product: Any, *, sale_state=None, db: Session | None = None) -> dict:
    """
    ORM Product → dict trả về API. Không append trực tiếp ORM hoặc __dict__
    (relationship `category_rel` join sẵn → không JSON-safe → 500).
    """
    try:
        d = ProductSchema.model_validate(product).model_dump(mode="json")
        d = _json_safe_for_response(d)
    except Exception:
        out: dict = {}
        for col in ProductRow.__table__.columns:
            val = getattr(product, col.key, None)
            if isinstance(val, (datetime, date)):
                out[col.key] = val.isoformat() if val is not None else None
            else:
                out[col.key] = _json_safe_for_response(val)
        d = out
    if sale_state is not None and not getattr(product, "is_warehouse_clearance", False):
        from app.services import sale_calendar as sale_calendar_svc

        sale_calendar_svc.enrich_product_payload_with_site_sale(d, sale_state)
    if db is not None and not getattr(product, "is_warehouse_clearance", False):
        from app.services.warehouse_clearance import enrich_parent_with_warehouse_clearance

        enrich_parent_with_warehouse_clearance(db, d, product)
    return d


def _serialize_product_rows_for_api(db: Session, products: list, user: User | None = None) -> list[dict]:
    from app.services import sale_calendar as sale_calendar_svc
    from app.services.product_image_visibility import apply_library_cover_to_payload
    from app.services.storefront_card_listing import build_storefront_card_payload
    from app.services.warehouse_clearance import enrich_listing_product_payloads_batched

    sale_state = sale_calendar_svc.resolve_sale_calendar_state(db, user=user)
    pairs: list[tuple[Any, dict]] = []
    for product in products:
        payload = build_storefront_card_payload(product)
        apply_library_cover_to_payload(payload)
        if sale_state is not None and not getattr(product, "is_warehouse_clearance", False):
            sale_calendar_svc.enrich_product_payload_with_site_sale(payload, sale_state)
        pairs.append((product, payload))
    enrich_listing_product_payloads_batched(db, pairs)
    from app.services.flash_sale import enrich_product_payloads_with_flash_sale

    enrich_product_payloads_with_flash_sale(db, pairs, user=user)
    return [payload for _row, payload in pairs]


# Product Views
@router.post("/products/view", response_model=dict)
def track_product_view(
    view_data: ProductViewCreate,
    current_user: Optional[User] = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
    x_guest_session_id: Optional[str] = Header(None, alias="X-Guest-Session-Id"),
):
    """Theo dõi sản phẩm đã xem với dữ liệu chi tiết (đăng nhập hoặc phiên khách)."""
    if current_user:
        add_product_view_with_data(db, current_user.id, view_data)
        _invalidate_actor_behavior_cache(user_id=current_user.id)
    else:
        sid = (x_guest_session_id or "").strip()
        if not sid:
            raise HTTPException(status_code=400, detail="Cần đăng nhập hoặc gửi header X-Guest-Session-Id")
        guest_behavior_crud.add_guest_product_view(db, sid, view_data)
        _invalidate_actor_behavior_cache(guest_session_id=sid)

    try:
        from app.services.ladipage_on_view_worker import enqueue_ladipage_on_view_if_needed

        enqueue_ladipage_on_view_if_needed(int(view_data.product_id), reason="product_view")
    except Exception as exc:
        logger.debug("ladipage on-view enqueue skipped: %s", exc)

    if current_user:
        return {"message": "Đã lưu lịch sử xem sản phẩm"}
    return {"message": "Đã lưu lịch sử xem sản phẩm (phiên khách)"}


@router.post("/guest-profile-hint", response_model=dict)
def set_guest_profile_hint(
    hint: GuestProfileHintCreate,
    db: Session = Depends(get_db),
    x_guest_session_id: Optional[str] = Header(None, alias="X-Guest-Session-Id"),
):
    """
    Khách chưa đăng nhập tự khai giới tính (+ năm sinh tùy chọn) — không cần tài khoản —
    để nhận gợi ý theo cohort giống user đã đăng nhập ở khối «CÓ THỂ BẠN THÍCH».
    """
    sid = (x_guest_session_id or "").strip()
    if not sid:
        raise HTTPException(status_code=400, detail="Cần gửi header X-Guest-Session-Id")
    guest_behavior_crud.upsert_guest_profile_hint(
        db, sid, gender=hint.gender, birth_year=hint.birth_year
    )
    return {"message": "Đã lưu lựa chọn", "gender": hint.gender, "birth_year": hint.birth_year}


def _enrich_behavior_rows(db: Session, rows: list) -> dict[int, Any]:
    """Enrich product_data theo lô — một query Product + batch warehouse."""
    from app.services.warehouse_clearance import enrich_snapshot_product_data_batch

    items = [(int(r.product_id), r.product_data) for r in rows]
    return enrich_snapshot_product_data_batch(db, items)


@router.get("/products/viewed", response_model=list[ProductViewResponse])
def get_viewed_products(
    limit: int = 20,
    current_user: Optional[User] = Depends(get_current_user_optional),
    db: Optional[Session] = Depends(_no_eager_db),
    x_guest_session_id: Optional[str] = Header(None, alias="X-Guest-Session-Id"),
):
    """Lấy danh sách sản phẩm đã xem"""
    sid = (x_guest_session_id or "").strip()
    if not current_user and not sid:
        return []

    def _run(sess: Session) -> list[ProductViewResponse]:
        if current_user:
            rows = get_user_viewed_products(sess, current_user.id, limit)
            enriched = _enrich_behavior_rows(sess, rows)
            return [
                ProductViewResponse(
                    id=r.id,
                    user_id=r.user_id,
                    product_id=r.product_id,
                    product_data=enriched.get(int(r.product_id), r.product_data or {}),
                    time_spent_seconds=r.time_spent_seconds or 0,
                    viewed_at=r.viewed_at,
                )
                for r in rows
            ]
        rows = guest_behavior_crud.get_guest_viewed_products(sess, sid, limit)
        enriched = _enrich_behavior_rows(sess, rows)
        return [
            ProductViewResponse(
                id=r.id,
                user_id=None,
                product_id=r.product_id,
                product_data=enriched.get(int(r.product_id), r.product_data or {}),
                time_spent_seconds=r.time_spent_seconds or 0,
                viewed_at=r.viewed_at,
            )
            for r in rows
        ]

    return _with_behavior_db(db, _run)


@router.get("/products/viewed/count", response_model=dict)
def get_viewed_products_count(
    current_user: Optional[User] = Depends(get_current_user_optional),
    db: Optional[Session] = Depends(_no_eager_db),
    x_guest_session_id: Optional[str] = Header(None, alias="X-Guest-Session-Id"),
):
    """Đếm số SP đã xem — nhẹ, dùng cho badge header (không enrich)."""
    sid = (x_guest_session_id or "").strip()
    actor = _behavior_actor_key(current_user, sid)
    if actor is None:
        return {"count": 0}

    def _compute(sess: Session) -> dict:
        if current_user:
            return {"count": count_user_viewed_products(sess, current_user.id)}
        return {"count": guest_behavior_crud.count_guest_viewed_products(sess, sid)}

    if db is not None:
        return _compute(db)
    return ttl_cache.get_or_fetch(
        f"ub:view_count:v1:{actor}",
        _BEHAVIOR_SHORT_TTL_SEC,
        lambda: _with_behavior_db(None, _compute),
    )


@router.get("/products/viewed-by-same-age-gender", response_model=dict)
def get_products_viewed_by_same_age_gender_endpoint(
    response: Response,
    limit: int = 24,
    current_user: Optional[User] = Depends(get_current_user_optional),
    db: Optional[Session] = Depends(_no_eager_db),
):
    """
    Gợi ý theo nhóm tuổi + giới (đã đăng nhập và đã cập nhật ngày sinh + giới tính trong hồ sơ).

    cohort_mode:
    - requires_login: chưa đăng nhập
    - profile_incomplete: thiếu ngày sinh hoặc giới tính → cập nhật tại /account/profile
    - exact_cohort: random trong pool 100 SP xem gần nhất của khách khác cùng năm sinh & giới tính
    - gender_peers: random trong pool 100 SP xem gần nhất của khách khác cùng giới tính
    - popular_fallback: hiển thị SP phổ biến khi chưa có lượt xem để suy luận

    Pool 100 SP peer (cache DB ~6h); mỗi lần gọi shuffle trong pool (trộn trang chủ vẫn random).
    """
    if not current_user:
        return {"products": [], "cohort_mode": "requires_login"}
    response.headers["Cache-Control"] = "private, no-store"

    def _run(sess: Session) -> dict:
        try:
            products, cohort_mode = get_products_viewed_by_same_age_gender(sess, current_user.id, limit=limit)
            products_list = _serialize_product_rows_for_api(sess, products, current_user)
            return {"products": products_list, "cohort_mode": cohort_mode}
        except Exception:
            logger.exception("Failed to build same-age/gender recommendations")
            sess.rollback()
            return {"products": [], "cohort_mode": "popular_fallback"}

    return _with_behavior_db(db, _run)


def _background_rebuild_home_recommendation_snapshot(
    user_id: Optional[int],
    guest_session_id: Optional[str],
) -> None:
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        user = None
        if user_id is not None:
            user = db.query(User).filter(User.id == user_id).first()
            if not user:
                return
        elif not (guest_session_id or "").strip():
            return
        # Khách: snapshot nằm IndexedDB trên máy họ — không ghi DB.
        if user is None:
            return
        build_and_save_home_snapshot(
            db,
            user=user,
            guest_session_id=None,
            serialize_products=_serialize_product_rows_for_api,
        )
    except Exception:
        logger.exception("Failed to rebuild home recommendation snapshot")
        db.rollback()
    finally:
        db.close()


@router.get("/home/recommendation-snapshot", response_model=dict)
def get_home_recommendation_snapshot_endpoint(
    response: Response,
    current_user: Optional[User] = Depends(get_current_user_optional),
    db: Optional[Session] = Depends(_no_eager_db),
    _x_guest_session_id: Optional[str] = Header(None, alias="X-Guest-Session-Id"),
):
    """
    Snapshot trang chủ đã tính sẵn (user: DB; khách: IndexedDB trên máy — API luôn found=false).
    """
    response.headers["Cache-Control"] = "private, no-store"
    if not current_user:
        return {"found": False}

    def _run(sess: Session) -> dict:
        expected_key = home_snapshot_version_key(current_user)
        snap = get_user_home_snapshot(sess, current_user.id)
        if not snap or snap.get("version_key") != expected_key:
            return {"found": False}
        payload = snap.get("snapshot") or {}
        return {
            "found": True,
            "computed_at": snap.get("computed_at"),
            "recommendation": payload.get("recommendation") or {},
            "main_feed": payload.get("main_feed"),
        }

    return _with_behavior_db(db, _run)


@router.post("/home/recommendation-snapshot/rebuild", response_model=dict)
def rebuild_home_recommendation_snapshot_endpoint(
    background_tasks: BackgroundTasks,
    current_user: Optional[User] = Depends(get_current_user_optional),
    _x_guest_session_id: Optional[str] = Header(None, alias="X-Guest-Session-Id"),
):
    """Tính lại snapshot nền (chỉ user đăng nhập). Khách lưu trên trình duyệt."""
    uid = current_user.id if current_user else None
    if uid is None:
        return {"queued": False, "reason": "guest_client_cache"}
    background_tasks.add_task(_background_rebuild_home_recommendation_snapshot, uid, None)
    return {"queued": True}


@router.get("/products/home-recommendation-block", response_model=dict)
def get_home_recommendation_block_endpoint(
    response: Response,
    shop_limit: int = HOME_RECOMMENDATION_SHOP_LIMIT_DEFAULT,
    cohort_limit: int = HOME_RECOMMENDATION_COHORT_LIMIT_DEFAULT,
    current_user: Optional[User] = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
    x_guest_session_id: Optional[str] = Header(None, alias="X-Guest-Session-Id"),
):
    """
    Khối «CÓ THỂ BẠN THÍCH»: same-shop + cohort + lưới đã trộn — một request, dữ liệu tươi.
    Same-shop và cohort query song song; serialize sale calendar một lần.
    «Xem thêm» vẫn dùng GET /products/same-shop-as-recent-views với seed/offset.
    """
    response.headers["Cache-Control"] = "private, no-store"
    sid = (x_guest_session_id or "").strip() or None
    uid = current_user.id if current_user else None
    from app.services.flash_sale import set_flash_sale_identity

    set_flash_sale_identity(uid, sid)
    try:
        block = build_home_recommendation_block_rows(
            db,
            user_id=uid,
            guest_session_id=sid,
            shop_limit=shop_limit,
            cohort_limit=cohort_limit,
        )
        return serialize_home_recommendation_block(
            db,
            block,
            serialize_products=_serialize_product_rows_for_api,
            user=current_user,
        )
    except Exception:
        logger.exception("Failed to build home recommendation block")
        db.rollback()
        return {
            "same_shop_products": [],
            "same_shop_total": 0,
            "same_shop_seed": None,
            "same_shop_can_load_more": False,
            "same_age_gender_products": [],
            "same_age_gender_cohort_mode": "requires_login" if not uid else "popular_fallback",
            "mixed_recommendation_products": [],
            "cohort_badge_product_ids": [],
        }


def _close_request_session(db: Session) -> None:
    try:
        db.rollback()
        db.close()
    except Exception:
        try:
            db.invalidate()
        except Exception:
            pass


@router.get("/products/flash-sale-block", response_model=dict)
def get_flash_sale_block_endpoint(
    response: Response,
    token: Optional[str] = Depends(get_raw_token_optional),
    x_guest_session_id: Optional[str] = Header(None, alias="X-Guest-Session-Id"),
):
    """
    Khối Flash sale trang chủ: shop Trung Quốc của 8 SP vừa xem,
    8–12 SP trộn đều mỗi lượt (không tua hết shop này sang shop kia), giảm 5–6%.
    Hàng kho thanh lý không vào nhóm và không đổi % kho.

    Bản vừa dựng (30 giây, theo user/khách + lượt) trả thẳng, không mở pool.
    """
    response.headers["Cache-Control"] = "private, no-store"
    sid = (x_guest_session_id or "").strip() or None
    uid_hint = optional_user_id_from_token(token)
    from app.services.flash_sale import (
        list_flash_sale_products,
        peek_flash_sale_block,
        remember_flash_sale_block,
        set_flash_sale_identity,
    )

    # Token không có user_id phải tra DB — không lấy nhầm cache khách.
    if not token or uid_hint is not None:
        cached = peek_flash_sale_block(uid_hint, sid)
        if cached is not None:
            return cached

    from app.core.admin_request_context import is_admin_db_priority_request

    if not is_sqlite and not is_admin_db_priority_request():
        try:
            from app.db.pool_self_heal import get_pool_usage_snapshot

            snap = get_pool_usage_snapshot()
            checked_out = int(snap.get("checked_out") or 0)
            pool_max = int(snap.get("pool_max") or 0)
            if pool_max > 0 and checked_out >= pool_max:
                raise HTTPException(
                    status_code=503,
                    detail="Cơ sở dữ liệu tạm thời không phản hồi — vui lòng thử lại sau vài giây",
                    headers={"Retry-After": "3"},
                )
        except HTTPException:
            raise
        except Exception:
            pass

    db = SessionLocal()
    try:
        current_user = resolve_optional_user(db, token)
        uid = current_user.id if current_user else None
        set_flash_sale_identity(uid, sid)
        payload = list_flash_sale_products(
            db,
            user_id=uid,
            guest_session_id=sid,
            serialize_products=_serialize_product_rows_for_api,
            user=current_user,
        )
        if current_user is not None or not token:
            remember_flash_sale_block(uid, sid, payload)
        return payload
    except Exception:
        logger.exception("Failed to build flash sale block")
        try:
            db.rollback()
        except Exception:
            pass
        return {
            "products": [],
            "countdown_to": None,
            "slot_start_at": None,
            "slot_end_at": None,
            "slot_key": None,
        }
    finally:
        _close_request_session(db)


@router.get("/products/same-shop-as-recent-views", response_model=dict)
def get_products_same_shop_as_recent_views_endpoint(
    response: Response,
    limit: int = 60,
    offset: int = 0,
    seed: Optional[int] = None,
    require_video: bool = False,
    current_user: Optional[User] = Depends(get_current_user_optional),
    db: Optional[Session] = Depends(_no_eager_db),
    x_guest_session_id: Optional[str] = Header(None, alias="X-Guest-Session-Id"),
):
    """
    Sản phẩm cùng shop Trung Quốc và cùng danh mục cấp 3 với 8 SP vừa xem.
    8 SP liên tiếp cùng shop: ưu tiên shop đó nhưng vẫn xen shop khác đã xem (cũng phải khớp cấp 3).
    Không gửi seed: mỗi lần tạo seed mới ⇒ thứ tự khác nhau mỗi lần tải.

    Phân trang: limit (mặc định 60), offset, seed («Xem thêm» giữ cùng thứ tự).
    Khách: X-Guest-Session-Id và đã có lượt xem trong phiên.
    require_video=true: chỉ SP có video phát được (YouTube / `.mp4`), không chỉ cột video_link rỗng.
    """
    response.headers["Cache-Control"] = "private, no-store"
    sid = (x_guest_session_id or "").strip()
    if not current_user and not sid:
        return {"products": [], "total": 0, "seed": None}

    def _run(sess: Session) -> dict:
        try:
            if current_user:
                products, total, returned_seed = get_products_same_shop_as_recent_views(
                    sess, user_id=current_user.id, limit=limit, offset=offset, seed=seed, require_video=require_video
                )
            else:
                products, total, returned_seed = get_products_same_shop_as_recent_views(
                    sess,
                    user_id=None,
                    limit=limit,
                    offset=offset,
                    seed=seed,
                    guest_session_id=sid,
                    require_video=require_video,
                )
            products_list = _serialize_product_rows_for_api(sess, products, current_user)
            return {"products": products_list, "total": total, "seed": returned_seed}
        except Exception:
            return {"products": [], "total": 0, "seed": None}

    return _with_behavior_db(db, _run)


@router.get("/products/home-feed", response_model=dict)
def get_home_feed_products(
    response: Response,
    skip: int = 0,
    limit: int = 48,
    current_user: Optional[User] = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
    x_guest_session_id: Optional[str] = Header(None, alias="X-Guest-Session-Id"),
):
    """
    Danh sách trang chủ (không lọc): ưu tiên danh mục / shop trùng với sản phẩm đã xem & đã thích.
    Khách: header X-Guest-Session-Id (frontend luôn gửi). Không tín hiệu → sắp xếp theo purchases.
    """
    response.headers["Cache-Control"] = "private, no-store"
    lim = max(1, min(limit, 100))
    sk = max(0, skip)
    uid = current_user.id if current_user else None
    sid = None if uid else (x_guest_session_id or "").strip() or None

    try:
        products, total, personalized = get_personalized_home_products(
            db,
            user_id=uid,
            guest_session_id=sid,
            skip=sk,
            limit=lim,
        )
        products_list = _serialize_product_rows_for_api(db, products, current_user)
    except Exception:
        logger.exception("Failed to build personalized home feed")
        db.rollback()
        try:
            from app.services.storefront_card_listing import card_listing_query_options

            base = (
                db.query(ProductRow)
                .options(*card_listing_query_options())
                .filter(ProductRow.is_active == True)  # noqa: E712
            )
            products = (
                base.order_by(ProductRow.purchases.desc().nullslast(), ProductRow.id)
                .offset(sk)
                .limit(lim)
                .all()
            )
            total = -1
            products_list = _serialize_product_rows_for_api(db, products, current_user)
            personalized = False
        except Exception:
            logger.exception("Failed to build fallback home feed")
            db.rollback()
            total = 0
            products_list = []
            personalized = False

    page = sk // lim + 1 if lim > 0 else 1
    if total < 0:
        total_pages = page + (1 if len(products_list) >= lim and lim > 0 else 0)
    else:
        total_pages = math.ceil(total / lim) if lim > 0 else 1
    return {
        "products": products_list,
        "total": total,
        "page": page,
        "size": lim,
        "total_pages": total_pages,
        "personalized": personalized,
    }


# Favorites
@router.post("/products/favorite", response_model=FavoriteResponse)
def add_to_favorites(
    favorite_data: FavoriteCreate,
    current_user: Optional[User] = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
    x_guest_session_id: Optional[str] = Header(None, alias="X-Guest-Session-Id"),
):
    """Thêm sản phẩm vào danh sách yêu thích với dữ liệu sản phẩm"""
    if current_user:
        res = add_favorite_product_with_data(db, current_user.id, favorite_data)
        _invalidate_actor_behavior_cache(user_id=current_user.id)
        return res
    sid = (x_guest_session_id or "").strip()
    if not sid:
        raise HTTPException(status_code=400, detail="Cần đăng nhập hoặc gửi header X-Guest-Session-Id")
    r = guest_behavior_crud.add_guest_favorite(db, sid, favorite_data)
    _invalidate_actor_behavior_cache(guest_session_id=sid)
    return FavoriteResponse(
        id=r.id,
        user_id=None,
        product_id=r.product_id,
        product_data=r.product_data,
        created_at=r.created_at,
    )

@router.delete("/products/favorite/{product_id}")
def remove_from_favorites(
    product_id: int,
    current_user: Optional[User] = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
    x_guest_session_id: Optional[str] = Header(None, alias="X-Guest-Session-Id"),
):
    """Xóa sản phẩm khỏi danh sách yêu thích"""
    if current_user:
        success = remove_favorite_product(db, current_user.id, product_id)
        if not success:
            raise HTTPException(status_code=404, detail="Sản phẩm không có trong danh sách yêu thích")
        _invalidate_actor_behavior_cache(user_id=current_user.id)
        return {"message": "Đã xóa khỏi danh sách yêu thích"}
    sid = (x_guest_session_id or "").strip()
    if not sid:
        raise HTTPException(status_code=400, detail="Cần đăng nhập hoặc gửi header X-Guest-Session-Id")
    if not guest_behavior_crud.remove_guest_favorite(db, sid, product_id):
        raise HTTPException(status_code=404, detail="Sản phẩm không có trong danh sách yêu thích")
    _invalidate_actor_behavior_cache(guest_session_id=sid)
    return {"message": "Đã xóa khỏi danh sách yêu thích"}

@router.get("/products/favorites", response_model=list[FavoriteResponse])
def get_favorite_products(
    limit: int = 50,
    current_user: Optional[User] = Depends(get_current_user_optional),
    db: Optional[Session] = Depends(_no_eager_db),
    x_guest_session_id: Optional[str] = Header(None, alias="X-Guest-Session-Id"),
):
    """Lấy danh sách sản phẩm yêu thích"""
    sid = (x_guest_session_id or "").strip()
    if not current_user and not sid:
        return []

    def _run(sess: Session) -> list[FavoriteResponse]:
        if current_user:
            rows = get_user_favorites(sess, current_user.id, limit)
            enriched = _enrich_behavior_rows(sess, rows)
            return [
                FavoriteResponse(
                    id=r.id,
                    user_id=r.user_id,
                    product_id=r.product_id,
                    product_data=enriched.get(int(r.product_id), r.product_data or {}),
                    created_at=r.created_at,
                )
                for r in rows
            ]
        rows = guest_behavior_crud.get_guest_favorites(sess, sid, limit)
        enriched = _enrich_behavior_rows(sess, rows)
        return [
            FavoriteResponse(
                id=r.id,
                user_id=None,
                product_id=r.product_id,
                product_data=enriched.get(int(r.product_id), r.product_data or {}),
                created_at=r.created_at,
            )
            for r in rows
        ]

    return _with_behavior_db(db, _run)


@router.get("/products/favorites/count", response_model=dict)
def get_favorite_products_count(
    current_user: Optional[User] = Depends(get_current_user_optional),
    db: Optional[Session] = Depends(_no_eager_db),
    x_guest_session_id: Optional[str] = Header(None, alias="X-Guest-Session-Id"),
):
    """Đếm số SP yêu thích — nhẹ, dùng cho badge (không enrich)."""
    sid = (x_guest_session_id or "").strip()
    actor = _behavior_actor_key(current_user, sid)
    if actor is None:
        return {"count": 0}

    def _compute(sess: Session) -> dict:
        if current_user:
            return {"count": count_user_favorites(sess, current_user.id)}
        return {"count": guest_behavior_crud.count_guest_favorites(sess, sid)}

    if db is not None:
        return _compute(db)
    return ttl_cache.get_or_fetch(
        f"ub:fav_count:v1:{actor}",
        _BEHAVIOR_SHORT_TTL_SEC,
        lambda: _with_behavior_db(None, _compute),
    )

@router.get("/products/{product_id}/is-favorited")
def check_product_favorited(
    product_id: int,
    current_user: Optional[User] = Depends(get_current_user_optional),
    db: Optional[Session] = Depends(_no_eager_db),
    x_guest_session_id: Optional[str] = Header(None, alias="X-Guest-Session-Id"),
):
    """Kiểm tra sản phẩm có trong danh sách yêu thích không"""
    sid = (x_guest_session_id or "").strip()
    if not current_user and not sid:
        return {"is_favorited": False}

    def _run(sess: Session) -> dict:
        if current_user:
            return {"is_favorited": is_product_favorited(sess, current_user.id, product_id)}
        return {"is_favorited": guest_behavior_crud.is_guest_product_favorited(sess, sid, product_id)}

    return _with_behavior_db(db, _run)

# Category Views
@router.post("/categories/view", response_model=dict)
def track_category_view(
    category_data: CategoryViewCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Theo dõi danh mục đã xem"""
    add_category_view_with_name(db, current_user.id, category_data)
    return {"message": "Đã lưu lịch sử xem danh mục"}

@router.get("/categories/viewed", response_model=list[CategoryViewResponse])
def get_viewed_categories(
    limit: int = 10,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Lấy danh sách danh mục đã xem"""
    return get_user_viewed_categories(db, current_user.id, limit)

# Brand Views
@router.post("/brands/view", response_model=dict)
def track_brand_view(
    brand_data: BrandViewCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Theo dõi thương hiệu đã xem"""
    add_brand_view(db, current_user.id, brand_data.brand_name)
    return {"message": "Đã lưu lịch sử xem thương hiệu"}

@router.get("/brands/viewed", response_model=list[BrandViewResponse])
def get_viewed_brands(
    limit: int = 10,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Lấy danh sách thương hiệu đã xem"""
    return get_user_viewed_brands(db, current_user.id, limit)

# Search History
@router.post("/search/history", response_model=SearchHistoryResponse)
def add_search(
    search_data: SearchHistoryCreate,
    current_user: Optional[User] = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
    x_guest_session_id: Optional[str] = Header(None, alias="X-Guest-Session-Id"),
):
    """Lưu lịch sử tìm kiếm"""
    if current_user:
        return add_search_history(db, current_user.id, search_data)
    sid = (x_guest_session_id or "").strip()
    if not sid:
        raise HTTPException(status_code=400, detail="Cần đăng nhập hoặc gửi header X-Guest-Session-Id")
    r = guest_behavior_crud.add_guest_search_history(db, sid, search_data)
    return SearchHistoryResponse(
        id=r.id,
        user_id=None,
        search_query=r.search_query,
        search_filters=r.search_filters,
        search_results_count=r.search_results_count or 0,
        searched_at=r.searched_at,
    )

@router.get("/search/history", response_model=list[SearchHistoryResponse])
def get_search_history(
    limit: int = 20,
    current_user: Optional[User] = Depends(get_current_user_optional),
    db: Optional[Session] = Depends(_no_eager_db),
    x_guest_session_id: Optional[str] = Header(None, alias="X-Guest-Session-Id"),
):
    """Lấy lịch sử tìm kiếm"""
    sid = (x_guest_session_id or "").strip()
    if not current_user and not sid:
        return []

    def _run(sess: Session) -> list[SearchHistoryResponse]:
        if current_user:
            # Dựng schema khi phiên DB còn mở; trả ORM ra ngoài sẽ lỗi DetachedInstanceError (500).
            return [
                SearchHistoryResponse.model_validate(row)
                for row in get_user_search_history(sess, current_user.id, limit)
            ]
        rows = guest_behavior_crud.get_guest_search_history(sess, sid, limit)
        return [
            SearchHistoryResponse(
                id=r.id,
                user_id=None,
                search_query=r.search_query,
                search_filters=r.search_filters,
                search_results_count=r.search_results_count or 0,
                searched_at=r.searched_at,
            )
            for r in rows
        ]

    return _with_behavior_db(db, _run)

@router.delete("/search/history")
def clear_user_search_history(
    current_user: Optional[User] = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
    x_guest_session_id: Optional[str] = Header(None, alias="X-Guest-Session-Id"),
):
    """Xóa lịch sử tìm kiếm"""
    if current_user:
        clear_search_history(db, current_user.id)
        return {"message": "Đã xóa lịch sử tìm kiếm"}
    sid = (x_guest_session_id or "").strip()
    if not sid:
        raise HTTPException(status_code=400, detail="Cần đăng nhập hoặc gửi header X-Guest-Session-Id")
    guest_behavior_crud.clear_guest_search_history(db, sid)
    return {"message": "Đã xóa lịch sử tìm kiếm"}


@router.delete("/search/history/item")
def delete_search_history_item(
    search_query: str = Query(..., min_length=1, max_length=500, description="Từ khóa cần xóa"),
    current_user: Optional[User] = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
    x_guest_session_id: Optional[str] = Header(None, alias="X-Guest-Session-Id"),
):
    """Xóa một từ khóa khỏi lịch sử (mọi bản ghi trùng từ khóa)."""
    q = search_query.strip()
    if not q:
        raise HTTPException(status_code=400, detail="Từ khóa không hợp lệ")
    if current_user:
        delete_user_search_history_by_query(db, current_user.id, q)
        return {"message": "Đã xóa từ khóa"}
    sid = (x_guest_session_id or "").strip()
    if not sid:
        raise HTTPException(status_code=400, detail="Cần đăng nhập hoặc gửi header X-Guest-Session-Id")
    guest_behavior_crud.delete_guest_search_history_by_query(db, sid, q)
    return {"message": "Đã xóa từ khóa"}


@router.get("/categories/inferred-gender")
def get_inferred_category_gender_endpoint(
    response: Response,
    recent_limit: int = 8,
    current_user: Optional[User] = Depends(get_current_user_optional),
    db: Optional[Session] = Depends(_no_eager_db),
    x_guest_session_id: Optional[str] = Header(None, alias="X-Guest-Session-Id"),
):
    """
    Giới tính ưu tiên cho sắp xếp menu danh mục (8 SP xem gần nhất hoặc hồ sơ).
  """
    response.headers["Cache-Control"] = "private, no-store"
    sid = (x_guest_session_id or "").strip()
    actor = _behavior_actor_key(current_user, sid)
    if actor is None:
        return {
            "gender_suffix": None,
            "gender_label": None,
            "source": "recent_views",
            "recent_view_count": 0,
        }
    profile_gender = getattr(current_user, "gender", None) if current_user else None

    def _compute(sess: Session) -> dict:
        if current_user:
            return infer_category_gender_priority(
                sess,
                user_id=current_user.id,
                profile_gender=profile_gender,
                recent_limit=recent_limit,
            )
        return infer_category_gender_priority(
            sess,
            guest_session_id=sid,
            profile_gender=None,
            recent_limit=recent_limit,
        )

    if db is not None:
        return _compute(db)
    cache_key = f"ub:inferred_gender:v1:{actor}:{int(recent_limit)}:{profile_gender or ''}"
    return ttl_cache.get_or_fetch(
        cache_key,
        _BEHAVIOR_SHORT_TTL_SEC,
        lambda: _with_behavior_db(None, _compute),
    )


@router.get("/categories/hero-tiles")
def get_hero_category_tiles_endpoint(
    response: Response,
    limit: int = 8,
    recent_limit: int = 8,
    current_user: Optional[User] = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
    x_guest_session_id: Optional[str] = Header(None, alias="X-Guest-Session-Id"),
):
    """
    Tile danh mục cấp 1/2/3 theo giới (hồ sơ hoặc suy từ SP xem gần nhất).
    Khách: X-Guest-Session-Id + lượt xem. Đăng nhập: ưu tiên giới tính hồ sơ.
    """
    response.headers["Cache-Control"] = "private, max-age=60, stale-while-revalidate=120"
    sid = (x_guest_session_id or "").strip()
    profile_gender = getattr(current_user, "gender", None) if current_user else None
    if current_user:
        return get_home_hero_tiles_fast(
            db,
            user_id=current_user.id,
            profile_gender=profile_gender,
            recent_limit=recent_limit,
            limit=limit,
        )
    if sid:
        return get_home_hero_tiles_fast(
            db,
            guest_session_id=sid,
            profile_gender=None,
            recent_limit=recent_limit,
            limit=limit,
        )
    from app.crud.home_hero_category_cache import get_cached_home_hero_payload

    return get_cached_home_hero_payload(db, gender_label="Nam", limit=limit)


@router.get("/categories/popular-for-profile")
def get_popular_categories_for_profile_endpoint(
    limit: int = 8,
    recent_limit: int = 8,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Tương thích cũ — trả hero tiles theo giới tính hồ sơ."""
    return get_hero_category_tiles(
        db,
        user_id=current_user.id,
        profile_gender=getattr(current_user, "gender", None),
        recent_limit=recent_limit,
        limit=limit,
    )


@router.get("/categories/popular-from-recent-views")
def get_popular_categories_from_recent_views_endpoint(
    response: Response,
    limit: int = 8,
    recent_limit: int = 8,
    current_user: Optional[User] = Depends(get_current_user_optional),
    db: Optional[Session] = Depends(_no_eager_db),
    x_guest_session_id: Optional[str] = Header(None, alias="X-Guest-Session-Id"),
):
    """Tương thích cũ — alias hero-tiles (khách hoặc tài khoản)."""
    response.headers["Cache-Control"] = "private, no-store"
    sid = (x_guest_session_id or "").strip()
    if not current_user and not sid:
        return {
            "tiles": [],
            "gender_label": None,
            "heading": None,
            "subtitle": None,
            "anchor_category": None,
            "source": "recent_views",
        }

    def _run(sess: Session) -> dict:
        if current_user:
            return get_hero_category_tiles(
                sess,
                user_id=current_user.id,
                profile_gender=getattr(current_user, "gender", None),
                recent_limit=recent_limit,
                limit=limit,
            )
        return get_hero_category_tiles(
            sess,
            guest_session_id=sid,
            profile_gender=None,
            recent_limit=recent_limit,
            limit=limit,
        )

    return _with_behavior_db(db, _run)


@router.get("/search/suggestions")
def get_search_suggestions_endpoint(
    limit: int = 12,
    current_user: Optional[User] = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
    x_guest_session_id: Optional[str] = Header(None, alias="X-Guest-Session-Id"),
):
    """
    Gợi ý từ khóa: 3 đầu = tìm kiếm gần đây của user, còn lại = tìm kiếm của khách cùng giới tính + năm sinh.
    Khách (có X-Guest-Session-Id): 3 đầu lấy từ lịch sử phiên khách.
    Nếu chưa đăng nhập hoặc không có gender/birth: trả về popular từ tất cả.
    """
    user_id = current_user.id if current_user else None
    gender = getattr(current_user, "gender", None) if current_user else None
    birth_year = None
    if current_user and hasattr(current_user, "date_of_birth") and current_user.date_of_birth:
        birth_year = current_user.date_of_birth.year
    guest_sid = None if current_user else (x_guest_session_id or "").strip() or None
    terms = get_search_suggestions(
        db,
        user_id=user_id,
        gender=gender,
        birth_year=birth_year,
        limit=limit,
        guest_session_id=guest_sid,
    )
    return {"suggestions": terms}


@router.post("/session/merge", response_model=dict)
def merge_guest_behavior_session(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    x_guest_session_id: Optional[str] = Header(None, alias="X-Guest-Session-Id"),
):
    """Sau đăng nhập: gộp hành vi đã lưu theo phiên khách vào tài khoản."""
    sid = (x_guest_session_id or "").strip()
    if not sid:
        return {"message": "Không có phiên khách", "merged_views": 0, "merged_favorites": 0, "merged_searches": 0}
    stats = guest_behavior_crud.merge_guest_session_to_user(db, current_user.id, sid)
    _invalidate_actor_behavior_cache(user_id=current_user.id, guest_session_id=sid)
    return {"message": "Đã gộp hành vi phiên khách", **stats}


# Shop Interactions
@router.post("/shop/interaction", response_model=ShopInteractionResponse)
def track_shop_interaction(
    interaction_data: ShopInteractionCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Theo dõi tương tác với shop"""
    return add_shop_interaction(db, current_user.id, interaction_data)

@router.get("/shop/interactions", response_model=list[ShopInteractionResponse])
def get_shop_interactions(
    limit: int = 20,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Lấy lịch sử tương tác với shop"""
    return get_user_shop_interactions(db, current_user.id, limit)

@router.get("/shop/interactions/{interaction_type}", response_model=list[ShopInteractionResponse])
def get_shop_interactions_by_type(
    interaction_type: str,
    limit: int = 20,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Lấy tương tác với shop theo loại"""
    return get_user_shop_interactions_by_type(db, current_user.id, interaction_type, limit)

# Behavior Stats
@router.get("/behavior/stats", response_model=UserBehaviorStats)
def get_behavior_stats(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Lấy thống kê hành vi người dùng đầy đủ"""
    return get_user_behavior_stats(db, current_user.id)