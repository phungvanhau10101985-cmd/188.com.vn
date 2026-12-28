"""
Feed trang chủ cá nhân hóa từ lượt xem + yêu thích (đăng nhập hoặc phiên khách).
Không tín hiệu → sắp xếp theo độ phổ biến (purchases).
"""
from __future__ import annotations

from typing import List, Optional, Tuple

from sqlalchemy import and_, false, not_, or_
from sqlalchemy.orm import Session
from sqlalchemy.sql import func as sql_func

from app.models.product import Product
from app.models.user import UserProductView, UserFavorite
from app.crud.product import _count_products_query, category_field_equals_ci
from app.services.storefront_card_listing import (
    card_listing_query_options,
    recommendation_scan_query_options,
)
from app.crud import guest_behavior as guest_behavior_crud


def _merge_signal_product_ids(view_ids: List[int], fav_ids: List[int], max_n: int = 40) -> List[int]:
    seen = set()
    out: List[int] = []
    for pid in view_ids + fav_ids:
        if pid in seen:
            continue
        seen.add(pid)
        out.append(pid)
        if len(out) >= max_n:
            break
    return out


def _signal_ids_for_user(db: Session, user_id: int) -> List[int]:
    view_rows = (
        db.query(UserProductView.product_id)
        .filter(UserProductView.user_id == user_id)
        .order_by(UserProductView.viewed_at.desc())
        .limit(28)
        .all()
    )
    view_ids = [r[0] for r in view_rows]
    fav_rows = (
        db.query(UserFavorite.product_id)
        .filter(UserFavorite.user_id == user_id)
        .order_by(UserFavorite.created_at.desc())
        .limit(28)
        .all()
    )
    fav_ids = [r[0] for r in fav_rows]
    return _merge_signal_product_ids(view_ids, fav_ids)


def _signal_ids_for_guest(db: Session, guest_session_id: str) -> List[int]:
    sid = (guest_session_id or "").strip()
    if not sid:
        return []
    view_ids = guest_behavior_crud.recent_guest_view_product_ids(db, sid, limit=28)
    fav_ids = guest_behavior_crud.recent_guest_favorite_product_ids(db, sid, limit=28)
    return _merge_signal_product_ids(view_ids, fav_ids)


# Thứ tự «phổ biến» giống nhau cho mọi khách chưa có tín hiệu — query quét ~50k SP (~2–4s),
# nên cache danh sách id theo trang; tải lại SP theo PK (rẻ) để giá/tồn vẫn mới.
_POPULARITY_IDS_TTL_SEC = 120


def _popularity_page_ids(db: Session, skip: int, limit: int) -> List[int]:
    from app.services.warehouse_clearance import apply_catalog_visibility_filter

    base = apply_catalog_visibility_filter(db.query(Product.id).filter(Product.is_active == True))  # noqa: E712
    rows = (
        base.order_by(Product.purchases.desc().nullslast(), Product.id)
        .offset(skip)
        .limit(limit)
        .all()
    )
    return [int(r[0]) for r in rows]


def _fallback_popularity(db: Session, skip: int, limit: int) -> Tuple[List[Product], int, bool]:
    from app.utils.ttl_cache import cache as ttl_cache

    ids: List[int] = ttl_cache.get_or_fetch(
        f"home_feed_popularity_ids:{int(skip)}:{int(limit)}",
        _POPULARITY_IDS_TTL_SEC,
        lambda: _popularity_page_ids(db, skip, limit),
    )
    if not ids:
        return [], -1, False
    loaded = (
        db.query(Product)
        .options(*card_listing_query_options())
        .populate_existing()
        .filter(Product.id.in_(ids), Product.is_active == True)  # noqa: E712
        .all()
    )
    by_id = {p.id: p for p in loaded}
    products = [by_id[i] for i in ids if i in by_id]
    # Không COUNT(*) toàn catalog — tránh giữ transaction lâu khi pool DB đầy (trang chủ / home-feed).
    total = -1
    return products, total, False


# Tổng catalog chỉ dùng để biết còn trang sau hay không; đếm hết bảng mất ~4s.
_CATALOG_TOTAL_TTL_SEC = 600


def _tiered_page_ids(base, tiers: list, skip: int, limit: int) -> List[int]:
    """Id của một trang, xếp theo nhóm ưu tiên (tiers[0] cao nhất) rồi tới độ bán chạy.

    Lấy từng nhóm và dừng khi đủ trang, thay vì xếp hạng cả catalog bằng CASE:
    trang đầu gần như luôn nằm trọn trong nhóm đầu và dùng được index danh mục.
    """
    need = skip + limit
    ids: List[int] = []
    higher: list = []
    for tier in [*tiers, None]:
        q = base.with_entities(Product.id)
        if tier is not None:
            q = q.filter(tier)
        for cond in higher:
            q = q.filter(not_(sql_func.coalesce(cond, false())))
        rows = q.order_by(Product.purchases.desc().nullslast(), Product.id).limit(need - len(ids)).all()
        ids.extend(int(r[0]) for r in rows)
        if len(ids) >= need:
            break
        if tier is not None:
            higher.append(tier)
    return ids[skip:need]


def get_personalized_home_products(
    db: Session,
    *,
    user_id: Optional[int],
    guest_session_id: Optional[str],
    skip: int = 0,
    limit: int = 48,
) -> Tuple[List[Product], int, bool]:
    """
    Trả về (products, total, personalized).
    personalized=True khi có tín hiệu hành vi và áp xếp hạng tier (danh mục / shop).
    """
    try:
        signal_ids: List[int] = []
        if user_id is not None:
            signal_ids = _signal_ids_for_user(db, user_id)
        elif guest_session_id and str(guest_session_id).strip():
            signal_ids = _signal_ids_for_guest(db, str(guest_session_id).strip())

        if not signal_ids:
            return _fallback_popularity(db, skip, limit)

        sig_products = (
            db.query(Product)
            .options(*recommendation_scan_query_options())
            .filter(Product.id.in_(signal_ids))
            .all()
        )
        if not sig_products:
            return _fallback_popularity(db, skip, limit)

        pair_conditions = []
        seen_pairs = set()
        cat_conditions = []
        seen_cats = set()
        shops_lower = set()

        for p in sig_products:
            sn = (p.shop_name or "").strip()
            if sn:
                shops_lower.add(sn.lower())

            cat = (p.category or "").strip()
            sub = (p.subcategory or "").strip()
            if cat:
                cl = cat.lower()
                if cl not in seen_cats:
                    seen_cats.add(cl)
                    ce = category_field_equals_ci(Product.category, cat)
                    if ce is not None:
                        cat_conditions.append(ce)
                if sub:
                    pl = (cat.lower(), sub.lower())
                    if pl not in seen_pairs:
                        seen_pairs.add(pl)
                        ce = category_field_equals_ci(Product.category, cat)
                        se = category_field_equals_ci(Product.subcategory, sub)
                        if ce is not None and se is not None:
                            pair_conditions.append(and_(ce, se))

        shop_conditions = []
        for sl in shops_lower:
            shop_conditions.append(sql_func.lower(sql_func.trim(Product.shop_name)) == sl)

        if not pair_conditions and not cat_conditions and not shop_conditions:
            return _fallback_popularity(db, skip, limit)

        tiers = [or_(*conds) for conds in (pair_conditions, cat_conditions, shop_conditions) if conds]

        from app.services.warehouse_clearance import apply_catalog_visibility_filter

        base = apply_catalog_visibility_filter(db.query(Product).filter(Product.is_active == True))  # noqa: E712
        total = _count_products_query(base, cache_seconds=_CATALOG_TOTAL_TTL_SEC)
        ids = _tiered_page_ids(base, tiers, skip, limit)
        if not ids:
            return [], total, True
        loaded = (
            db.query(Product)
            .options(*card_listing_query_options())
            .populate_existing()
            .filter(Product.id.in_(ids), Product.is_active == True)  # noqa: E712
            .all()
        )
        by_id = {p.id: p for p in loaded}
        return [by_id[i] for i in ids if i in by_id], total, True
    except Exception:
        return _fallback_popularity(db, skip, limit)
