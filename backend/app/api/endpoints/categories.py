from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session
from typing import List, Any, Dict, Optional
import logging
from app.db.session import SessionLocal, get_db
from app.db.retry import TransientDbError, is_transient_db_error
from app.schemas.category import Category, CategoryCreate, CategoryUpdate
from app.crud import category as crud_category
from app.crud import product as crud_product
from app.crud import category_hero_suggestions
from app.crud import home_hero_category_cache
from app.models.category import Category as CategoryModel
from app.models.seo_cluster import SeoCluster
from app.utils.ttl_cache import cache as ttl_cache
from app.core.config import settings
from app.models.admin import AdminUser
from app.core.security import require_module_permission

router = APIRouter()
_log = logging.getLogger(__name__)


@router.get("/from-products", response_model=List[Any])
@router.get("/from-products/", response_model=List[Any])
def read_category_tree_from_products(is_active: bool = True):
    """
    Cây danh mục 3 cấp sinh từ sản phẩm:
    - Cấp 1 (cột AB): category
    - Cấp 2 (cột AC): subcategory
    - Cấp 3 (cột AD): sub_subcategory
    Trả về [{ name, slug, children: [{ name, slug, children: [{ name, slug }] }] }]

    Cache in-process (mặc định 300s) — dùng chung implementation với resolve GET /from-products/by-path.
    """
    try:
        return crud_product.get_cached_menu_category_tree(is_active)
    except TransientDbError as exc:
        raise HTTPException(
            status_code=503,
            detail="Cơ sở dữ liệu tạm thời không phản hồi — vui lòng thử lại sau vài giây",
            headers={"Retry-After": "5"},
        ) from exc
    except Exception:
        _log.exception("GET /categories/from-products failed (is_active=%s)", is_active)
        # Menu trống vẫn tốt hơn 500/plain text cho SSR + Navigation
        return []


def _catalog_tiles_ttl() -> float:
    try:
        return max(60.0, float(getattr(settings, "CATEGORY_CATALOG_TILES_TTL_SECONDS", 300)))
    except (TypeError, ValueError):
        return 300.0


_HOME_HERO_CACHED_TTL = 300.0


@router.get("/from-products/hero-tiles-cached")
@router.get("/from-products/hero-tiles-cached/")
def read_home_hero_tiles_cached(
    response: Response,
    gender: str = Query("Nam", description="Nam hoặc Nữ"),
    limit: int = Query(16, ge=8, le=24),
):
    """
    Tile danh mục hero đã tính sẵn trong DB (2 nhóm Nam + 2 nhóm Nữ).
    Public cache — trang chủ SSR / load tức thì.
    """
    response.headers["Cache-Control"] = "public, max-age=300, stale-while-revalidate=600"
    gl = "Nữ" if (gender or "").strip().lower() in ("nữ", "nu", "female", "f") else "Nam"
    cache_key = f"home_hero_cached:gender={gl}:limit={limit}"

    def _fetch() -> Dict[str, Any]:
        db = SessionLocal()
        try:
            return home_hero_category_cache.get_cached_home_hero_payload(
                db, gender_label=gl, limit=limit
            )
        finally:
            db.close()

    try:
        return ttl_cache.get_or_fetch(cache_key, _HOME_HERO_CACHED_TTL, _fetch)
    except Exception:
        _log.exception("GET hero-tiles-cached failed (gender=%s)", gl)
        return {
            "tiles": [],
            "gender_label": gl,
            "heading": None,
            "subtitle": None,
            "anchor_category": None,
            "source": "cached_db",
        }


@router.get("/from-products/catalog-tiles")
@router.get("/from-products/catalog-tiles/")
def read_category_catalog_tiles(
    limit: int = Query(120, ge=16, le=200),
):
    """
    Lưới danh mục L2/L3 kèm product_count và ảnh đại diện — trang /danh-muc.
    Cache mặc định 300s (public, không phụ thuộc phiên).
    """
    cache_key = f"category_catalog_tiles:limit={limit}"

    def _fetch() -> Dict[str, Any]:
        db = SessionLocal()
        try:
            return category_hero_suggestions.get_category_catalog_tiles(db, limit=limit)
        finally:
            db.close()

    try:
        from app.services.seo_cluster_index import with_cluster_slugs_on_tiles

        payload = ttl_cache.get_or_fetch(cache_key, _catalog_tiles_ttl(), _fetch)
        tiles = payload.get("tiles") if isinstance(payload, dict) else None
        if isinstance(payload, dict) and isinstance(tiles, list):
            return {**payload, "tiles": with_cluster_slugs_on_tiles(tiles)}
        return payload
    except Exception:
        _log.exception("GET /categories/from-products/catalog-tiles failed (limit=%s)", limit)
        return {"tiles": []}


# ----- Tree v2: trả từ bảng `categories` (sau khi import taxonomy) -----
_TREE_V2_TTL = 60.0
_TREE_V2_KEY_ACTIVE = "category_tree_v2:active=true"
_TREE_V2_KEY_ALL = "category_tree_v2:active=false"


def _fetch_category_tree_v2(is_active_only: bool) -> List[Dict[str, Any]]:
    """
    Cây 3 cấp dựng từ bảng `categories`. Mỗi cat3 kèm `cluster_slug` để menu
    link thẳng sang `/c/<cluster_slug>` (cat3 đã noindex, không vào URL `/danh-muc/.../<cat3>`).
    """
    db = SessionLocal()
    try:
        q = db.query(
            CategoryModel.id,
            CategoryModel.parent_id,
            CategoryModel.level,
            CategoryModel.name,
            CategoryModel.slug,
            CategoryModel.full_slug,
            CategoryModel.sort_order,
            CategoryModel.is_active,
            CategoryModel.seo_index,
            SeoCluster.slug.label("cluster_slug"),
        ).outerjoin(SeoCluster, CategoryModel.seo_cluster_id == SeoCluster.id)
        if is_active_only:
            q = q.filter(CategoryModel.is_active.is_(True))
        rows = q.order_by(CategoryModel.level, CategoryModel.sort_order, CategoryModel.id).all()
    finally:
        db.close()

    by_id: Dict[int, Dict[str, Any]] = {}
    for r in rows:
        by_id[r.id] = {
            "id": r.id,
            "parent_id": r.parent_id,
            "level": r.level,
            "name": r.name,
            "slug": r.slug,
            "full_slug": r.full_slug,
            "sort_order": r.sort_order,
            "is_active": r.is_active,
            "seo_index": r.seo_index,
            "cluster_slug": r.cluster_slug,
            "children": [],
        }
    roots: List[Dict[str, Any]] = []
    for node in by_id.values():
        pid = node["parent_id"]
        if pid and pid in by_id:
            by_id[pid]["children"].append(node)
        elif node["level"] == 1:
            roots.append(node)
    return roots


@router.get("/tree-v2")
def read_category_tree_v2(is_active_only: bool = True):
    """
    Cây danh mục 3 cấp đọc trực tiếp từ bảng `categories` (nguồn taxonomy chính sau khi
    `/admin/taxonomy/import`). Mỗi cat3 trả thêm `cluster_slug` → frontend menu link `/c/<slug>`.
    Cache 60s.
    """
    key = _TREE_V2_KEY_ACTIVE if is_active_only else _TREE_V2_KEY_ALL
    return ttl_cache.get_or_fetch(key, _TREE_V2_TTL, lambda: _fetch_category_tree_v2(is_active_only))


@router.get("/product-branch-keys")
def read_product_category_branch_keys(
    is_active: bool = Query(True, description="Chỉ đếm sản phẩm đang active"),
    db: Session = Depends(get_db),
):
    """
    Các nhánh (c1/c2/c3) có ít nhất một sản phẩm — dùng lọc UI chọn nguồn mapping.
    Khóa tách bằng U+001F (\\x1f) giống admin /admin/danh-muc-seo.
    """
    return crud_product.get_product_category_branch_keys(db, is_active=is_active)


@router.get("/from-products/by-path")
def read_category_by_path(
    level1: str = Query(..., description="Slug danh mục cấp 1"),
    level2: Optional[str] = Query(None, description="Slug danh mục cấp 2"),
    level3: Optional[str] = Query(None, description="Slug danh mục cấp 3"),
    is_active: bool = True,
    db: Session = Depends(get_db),
):
    """
    Resolve path slugs thành thông tin danh mục cho SEO.
    Trả về: { level, name, full_name, breadcrumb_names, product_count }
    """
    try:
        info = crud_product.get_category_by_path(
            db, level1_slug=level1, level2_slug=level2, level3_slug=level3, is_active=is_active
        )
    except TransientDbError as exc:
        raise HTTPException(
            status_code=503,
            detail="Cơ sở dữ liệu tạm thời không phản hồi — vui lòng thử lại sau vài giây",
            headers={"Retry-After": "5"},
        ) from exc
    if info is None:
        raise HTTPException(status_code=404, detail="Không tìm thấy danh mục")
    return info


@router.get("/from-products/seo-data")
def read_category_seo_data(
    level1: str = Query(..., description="Slug danh mục cấp 1"),
    level2: Optional[str] = Query(None, description="Slug danh mục cấp 2"),
    level3: Optional[str] = Query(None, description="Slug danh mục cấp 3"),
    is_active: bool = True,
    db: Session = Depends(get_db),
):
    """
    Lấy dữ liệu SEO đầy đủ cho danh mục:
    - Thông tin cơ bản (level, name, full_name, breadcrumb_names, product_count)
    - Ảnh (ưu tiên category_seo_meta, không thì từ sản phẩm)
    - seo_description / seo_body nếu đã có trong DB — **không** gọi Gemini tự động.

    Để có đoạn văn SEO (Gemini): dùng admin «Quản lý danh mục SEO» → chạy tạo SEO body, hoặc script/job chủ động.

    Lưu ý: đây là route hay bị "Không thể tải danh mục" ở trang /danh-muc khi DB pool bận
    (COUNT sản phẩm chạy qua `get_category_by_path`) — trả 503 + Retry-After cho lỗi hạ tầng tạm
    thời (giống `/from-products/by-path`) thay vì để lỗi 500 trần rơi thẳng ra frontend, vì frontend
    chỉ tự retry khi nhận diện được đây là lỗi tạm.
    """
    try:
        data = crud_product.get_category_seo_data(
            db, level1_slug=level1, level2_slug=level2, level3_slug=level3,
            is_active=is_active, image_limit=4
        )
    except Exception as exc:
        if is_transient_db_error(exc):
            raise HTTPException(
                status_code=503,
                detail="Cơ sở dữ liệu tạm thời không phản hồi — vui lòng thử lại sau vài giây",
                headers={"Retry-After": "5"},
            ) from exc
        _log.exception(
            "GET /categories/from-products/seo-data failed (level1=%s level2=%s level3=%s)",
            level1, level2, level3,
        )
        raise
    if data is None:
        raise HTTPException(status_code=404, detail="Không tìm thấy danh mục")

    return {
        "level": data.get("level"),
        "name": data.get("name"),
        "full_name": data.get("full_name"),
        "breadcrumb_names": data.get("breadcrumb_names"),
        "product_count": data.get("product_count"),
        "images": data.get("images", []),
        "seo_description": data.get("seo_description"),
        "seo_body": data.get("seo_body"),
    }


@router.get("", response_model=List[Category], include_in_schema=False)
@router.get("/", response_model=List[Category])
def read_categories(skip: int = 0, limit: int = 100, db: Session = Depends(get_db)):
    """
    Lấy danh sách danh mục
    """
    categories = crud_category.get_categories(db, skip=skip, limit=limit)
    return categories

@router.get("/{category_id}", response_model=Category)
def read_category(category_id: int, db: Session = Depends(get_db)):
    """
    Lấy thông tin chi tiết danh mục
    """
    db_category = crud_category.get_category(db, category_id=category_id)
    if db_category is None:
        raise HTTPException(status_code=404, detail="Không tìm thấy danh mục")
    return db_category

@router.get("/slug/{slug}", response_model=Category)
def read_category_by_slug(slug: str, db: Session = Depends(get_db)):
    """
    Lấy thông tin danh mục theo slug
    """
    db_category = crud_category.get_category_by_slug(db, slug=slug)
    if db_category is None:
        raise HTTPException(status_code=404, detail="Không tìm thấy danh mục")
    return db_category

@router.post("", response_model=Category, include_in_schema=False)
@router.post("/", response_model=Category)
def create_category(
    category: CategoryCreate,
    db: Session = Depends(get_db),
    _: AdminUser = Depends(require_module_permission("taxonomy")),
):
    """
    Tạo danh mục mới
    """
    return crud_category.create_category(db=db, category=category)

@router.put("/{category_id}", response_model=Category)
def update_category(
    category_id: int,
    category: CategoryUpdate,
    db: Session = Depends(get_db),
    _: AdminUser = Depends(require_module_permission("taxonomy")),
):
    """
    Cập nhật thông tin danh mục
    """
    db_category = crud_category.update_category(db, category_id=category_id, category_update=category)
    if db_category is None:
        raise HTTPException(status_code=404, detail="Không tìm thấy danh mục")
    return db_category

@router.delete("/{category_id}")
def delete_category(
    category_id: int,
    db: Session = Depends(get_db),
    _: AdminUser = Depends(require_module_permission("taxonomy", need="delete")),
):
    """
    Xóa danh mục
    """
    db_category = crud_category.delete_category(db, category_id=category_id)
    if db_category is None:
        raise HTTPException(status_code=404, detail="Không tìm thấy danh mục")
    return {"message": "Đã xóa danh mục thành công"}
