# backend/app/api/endpoints/ladipage_public.py - Trang public Ladipage (/lp/<slug>)
"""Chỉ trả ladipage đã publish. Mount tại /api/v1/ladipages (xem main.py)."""
from __future__ import annotations

from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.db.session import get_db, release_read_transaction
from app.models.category import Category
from app.models.ladipage import Ladipage
from app.models.seo_cluster import SeoCluster
from app.schemas.ladipage import (
    LadipagePublicResponse,
    LadipageRelatedItem,
    LadipageRelatedResponse,
    LadipageSectionResponse,
    LadipageSitemapItem,
    LadipageSitemapResponse,
)
from app.services.ladipage_ai_service import resolve_products_for_ladipage
from app.services.ladipage_cleanup import (
    get_published_single_product_ladipage_slug,
    is_single_product_ladipage_for_product,
)
from app.services.ladipage_public_url import is_single_product_ladipage
from app.services.ladipage_seo_strategy import (
    list_related_ladipages_for_categories,
    resolve_ladipage_category_competitor,
)

router = APIRouter()


def _public_ladipage_response(db: Session, lp: Ladipage) -> LadipagePublicResponse:
    resolved = [p.id for p in resolve_products_for_ladipage(db, lp)]
    sections = [
        LadipageSectionResponse.model_validate(s)
        for s in sorted(lp.sections, key=lambda s: s.order_index)
        if s.status == "ready"
    ]
    # Danh mục liên quan: category_id thật (ladipage danh mục) hoặc danh mục chiếm đa số
    # trong SP đã chọn (ladipage nhiều SP) — dùng cho breadcrumb + link "xem toàn bộ danh mục".
    competitor = resolve_ladipage_category_competitor(db, lp, resolved)
    # Chép cột trước khi commit — commit làm expire ORM, truy cập sau đó sẽ mở transaction mới.
    page_id = lp.id
    page_slug = lp.slug
    page_title = lp.title
    page_meta_title = lp.meta_title or lp.title
    page_meta_description = lp.meta_description
    page_material_filter = lp.material_filter
    release_read_transaction(db)
    return LadipagePublicResponse(
        id=page_id,
        slug=page_slug,
        title=page_title,
        meta_title=page_meta_title,
        meta_description=page_meta_description,
        material_filter=page_material_filter,
        category_id=competitor.get("category_id"),
        category_name=competitor.get("category_name"),
        category_catalog_path=competitor.get("catalog_path"),
        category_seo_path=competitor.get("seo_path"),
        sections=sections,
        resolved_product_ids=resolved,
    )


def _related_item(lp: Ladipage) -> LadipageRelatedItem:
    return LadipageRelatedItem(
        id=lp.id,
        slug=lp.slug,
        title=lp.title,
        material_filter=lp.material_filter,
        path=f"/lp/{lp.slug}",
        meta_title=lp.meta_title,
    )


@router.get("/public/sitemap", response_model=LadipageSitemapResponse)
def list_published_ladipages_for_sitemap(db: Session = Depends(get_db)):
    """Danh sách slug ladipage đã publish — bỏ qua ladipage 1 SP (dùng URL sản phẩm)."""
    rows = (
        db.query(Ladipage)
        .filter(Ladipage.status == "published")
        .order_by(Ladipage.published_at.desc(), Ladipage.updated_at.desc())
        .all()
    )
    items = [
        LadipageSitemapItem(slug=lp.slug, updated_at=lp.updated_at, published_at=lp.published_at)
        for lp in rows
        if not is_single_product_ladipage(lp)
    ]
    release_read_transaction(db)
    return LadipageSitemapResponse(items=items)


@router.get("/public/related", response_model=LadipageRelatedResponse)
def list_related_published_ladipages(
    category_id: Optional[int] = Query(None, ge=1),
    category_path: Optional[str] = Query(
        None,
        description="full_slug danh mục, vd giay-dep-nam/.../oxford-nam",
    ),
    cluster_slug: Optional[str] = Query(None, description="slug SEO cluster /c/{slug}"),
    limit: int = Query(8, ge=1, le=24),
    exclude_id: Optional[int] = Query(None, ge=1),
    db: Session = Depends(get_db),
):
    """Ladipage danh mục đã publish — dùng link chéo từ trang danh mục/cluster."""
    cat_ids: List[int] = []
    if category_id:
        cat_ids = [int(category_id)]
    elif category_path and category_path.strip():
        path = category_path.strip().strip("/").lower()
        cat = db.query(Category).filter(Category.full_slug == path).first()
        if not cat:
            # thử khớp không lower
            cat = db.query(Category).filter(Category.full_slug == category_path.strip().strip("/")).first()
        if cat:
            cat_ids = [cat.id]
    elif cluster_slug and cluster_slug.strip():
        cluster = db.query(SeoCluster).filter(SeoCluster.slug == cluster_slug.strip()).first()
        if cluster:
            cat_ids = [
                int(row[0])
                for row in db.query(Category.id)
                .filter(Category.seo_cluster_id == cluster.id, Category.level == 3)
                .all()
            ]
    else:
        raise HTTPException(
            status_code=400,
            detail="Cần category_id hoặc category_path hoặc cluster_slug",
        )

    rows = list_related_ladipages_for_categories(
        db,
        category_ids=cat_ids,
        limit=limit,
        exclude_ladipage_id=exclude_id,
    )
    items = [_related_item(lp) for lp in rows]
    release_read_transaction(db)
    return LadipageRelatedResponse(items=items)


_PRODUCT_LADIPAGE_TTL_SEC = 180.0
_MISSING_LADIPAGE = object()


def _no_eager_db() -> None:
    return None


def _load_published_ladipage_for_product(
    db: Session, product_db_id: int
) -> Optional[LadipagePublicResponse]:
    slug = get_published_single_product_ladipage_slug(db, product_db_id)
    if not slug:
        return None
    lp = db.query(Ladipage).filter(Ladipage.slug == slug).first()
    if not lp or lp.status != "published":
        return None
    if not is_single_product_ladipage_for_product(lp, product_db_id):
        return None
    return _public_ladipage_response(db, lp)


@router.get("/public/by-product/{product_db_id}", response_model=LadipagePublicResponse)
def get_published_ladipage_for_product(
    product_db_id: int,
    db: Optional[Session] = Depends(_no_eager_db),
):
    """Ladipage 1 SP đã publish — nội dung bổ sung cho PDP ``/products/...``.

    Cache TTL 180s (kể cả kết quả 404 không có ladipage) để không mở kết nối DB lặp lại trên mỗi lượt xem PDP.
    """
    if db is not None:
        direct = _load_published_ladipage_for_product(db, product_db_id)
        if direct is None:
            raise HTTPException(status_code=404, detail="Không có ladipage publish cho sản phẩm này")
        return direct

    from app.db.session import SessionLocal, _dispose_session
    from app.utils.ttl_cache import cache as ttl_cache

    cache_key = f"ladipage_public:by_product:v1:{int(product_db_id)}"

    def _fetch() -> object:
        own_db = SessionLocal()
        try:
            loaded = _load_published_ladipage_for_product(own_db, product_db_id)
            return _MISSING_LADIPAGE if loaded is None else loaded
        finally:
            _dispose_session(own_db)

    found = ttl_cache.get_or_fetch(cache_key, _PRODUCT_LADIPAGE_TTL_SEC, _fetch)
    if found is _MISSING_LADIPAGE or found is None:
        raise HTTPException(status_code=404, detail="Không có ladipage publish cho sản phẩm này")
    return found


@router.get("/public/{slug}", response_model=LadipagePublicResponse)
def get_public_ladipage(slug: str, db: Session = Depends(get_db)):
    lp = db.query(Ladipage).filter(Ladipage.slug == slug).first()
    if not lp or lp.status != "published":
        raise HTTPException(status_code=404, detail="Không tìm thấy trang")
    return _public_ladipage_response(db, lp)
