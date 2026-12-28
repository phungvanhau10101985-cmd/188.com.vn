# backend/main.py - FIXED VERSION WITH IMPORT/EXPORT DEBUG
from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.requests import Request
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import request_validation_exception_handler
from datetime import datetime
from pathlib import Path
from typing import Optional
import logging
import uvicorn
import sys
import os
import traceback

sys.path.append(os.path.dirname(os.path.abspath(__file__)))

# Load config sớm để dùng cho CORS và docs
def _get_app_config():
    from app.core.config import settings
    return settings

_settings = _get_app_config()

try:
    from app.core.secret_hygiene import install_secret_log_redaction, register_settings_secrets

    install_secret_log_redaction()
    register_settings_secrets(_settings)
except Exception as _redact_exc:
    print(f"⚠️  Không bật che secret trong log: {type(_redact_exc).__name__}")

try:
    from app.services.ai_usage_tracker import install_ai_usage_tracking

    install_ai_usage_tracking()
except Exception as _ai_usage_exc:
    print(f"⚠️  Không bật ghi log chi phí API AI: {_ai_usage_exc}")

try:
    from app.services.gemini_http import install_gemini_key_header_transport

    install_gemini_key_header_transport()
except Exception as _gemini_key_exc:
    print(f"⚠️  Không chuyển Gemini API key sang header: {type(_gemini_key_exc).__name__}")


def _setup_file_logging() -> None:
    """Ghi log ra LOG_FILE (.env) — trước đây biến này tồn tại nhưng không được gắn handler."""
    rel = (getattr(_settings, "LOG_FILE", "") or "").strip()
    if not rel:
        return
    backend_root = Path(__file__).resolve().parent
    path = Path(rel)
    if not path.is_absolute():
        path = backend_root / path
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return
    log_file = str(path.resolve())
    root = logging.getLogger()
    for h in root.handlers:
        if isinstance(h, logging.FileHandler) and getattr(h, "baseFilename", None):
            try:
                if os.path.abspath(str(h.baseFilename)) == log_file:
                    return
            except (TypeError, ValueError):
                pass
    lvl_name = (getattr(_settings, "LOG_LEVEL", None) or "INFO").upper()
    level = getattr(logging, lvl_name, logging.INFO)
    root.setLevel(level)
    fh = logging.FileHandler(path, encoding="utf-8")
    fh.setLevel(level)
    fh.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    )
    root.addHandler(fh)


_setup_file_logging()

try:
    from app.services.site_error_log import install_site_error_logging

    install_site_error_logging()
except Exception as _site_err_exc:
    print(f"⚠️  Không bật ghi log lỗi site: {_site_err_exc}")

# Production: mặc định tắt Swagger/ReDoc/OpenAPI để tránh lộ danh sách endpoint nội bộ
# (chỉ mở lại khi đặt ENABLE_DOCS=true; ở dev có thể tắt bằng DISABLE_DOCS=true).
_is_prod_env = (getattr(_settings, "ENVIRONMENT", "") or os.getenv("ENVIRONMENT", "")).strip().lower() == "production"
_disable_docs = (
    os.getenv("DISABLE_DOCS", "").strip().lower() == "true"
    or (_is_prod_env and os.getenv("ENABLE_DOCS", "").strip().lower() != "true")
)
_docs_url = None if _disable_docs else "/docs"
_redoc_url = None if _disable_docs else "/redoc"
_openapi_url = None if _disable_docs else "/openapi.json"

app = FastAPI(
    title="188.com.vn API",
    description="E-commerce Platform API",
    version="2.0.0",
    docs_url=_docs_url,
    redoc_url=_redoc_url,
    openapi_url=_openapi_url,
    # Tắt redirect /products → /products/ (Starlette mặc định bật) — qua proxy/ngrok dễ 502
    redirect_slashes=False,
)

# KHÔNG đăng ký lặp products/categories/cart/user_behavior ở đây:
# cùng các router được load lại trong load_api_routes() → trùng route, Starlette/ redirect 308, proxy Next 502.
# Mọi route API qua load_api_routes() + block products riêng bên dưới.

# Chỉ mount /static/templates (file Excel mẫu) — KHÔNG mount /static/uploads công khai
# để tránh lộ file export_products_*.xlsx (chứa giá nhập cost_cny, link 1688, tên shop TQ).
import os
_templates_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "app", "static", "templates")
os.makedirs(_templates_dir, exist_ok=True)
app.mount("/static/templates", StaticFiles(directory=_templates_dir), name="static-templates")

# CORS: dùng BACKEND_CORS_ORIGINS từ .env khi deploy (không dùng allow_origins=["*"])
_cors_kwargs = dict(
    allow_origins=_settings.BACKEND_CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
if getattr(_settings, "BACKEND_CORS_ORIGIN_REGEX", None):
    _cors_kwargs["allow_origin_regex"] = _settings.BACKEND_CORS_ORIGIN_REGEX
app.add_middleware(CORSMiddleware, **_cors_kwargs)

# Nén gzip response > 1KB — giảm băng thông cho payload JSON nặng (admin list images/gallery,
# danh sách sản phẩm, PDP) mà không phải đổi cấu trúc dữ liệu hay tính năng edit-inline hiện có.
app.add_middleware(GZipMiddleware, minimum_size=1024)


from app.middleware.http_safe import (
    AuthLoginBodyMiddleware,
    ClientDisconnectSafeMiddleware,
    LastResortJsonMiddleware,
)
from app.middleware.rate_limit import RateLimitMiddleware
from app.middleware.request_gate import RequestGateMiddleware

# Thứ tự: thêm sau = chạy trước (ngoài cùng). RateLimit chặn sớm; ClientDisconnectSafe bọc send.
# Cổng nằm trong RateLimit (đã biết phiên admin) và trong bước đọc body đăng nhập.
app.add_middleware(
    RequestGateMiddleware,
    max_in_flight=_settings.API_MAX_IN_FLIGHT_REQUESTS,
    max_wait_seconds=_settings.API_QUEUE_WAIT_SECONDS,
    max_queue=_settings.API_QUEUE_MAX_REQUESTS,
)
app.add_middleware(LastResortJsonMiddleware)
app.add_middleware(AuthLoginBodyMiddleware)
app.add_middleware(ClientDisconnectSafeMiddleware)
app.add_middleware(RateLimitMiddleware)
from app.services.site_error_log import SiteErrorRequestContextMiddleware

app.add_middleware(SiteErrorRequestContextMiddleware)

# ========== DATABASE INITIALIZATION ==========
def init_database_tables():
    """Tạo database tables nếu chưa có."""
    strict = os.getenv("DEPLOY_STRICT_DB_INIT", "").strip().lower() in ("1", "true", "yes")
    try:
        from sqlalchemy import create_engine
        from app.db.base import Base
        from app.core.config import settings

        print("🔧 CHECKING DATABASE TABLES...")
        url = settings.DATABASE_URL
        kwargs = {}
        if not url.startswith("sqlite"):
            kwargs = dict(
                pool_pre_ping=True,
                pool_size=settings.DATABASE_POOL_SIZE,
                max_overflow=settings.DATABASE_MAX_OVERFLOW,
                pool_recycle=settings.DATABASE_POOL_RECYCLE,
                pool_timeout=settings.DATABASE_POOL_TIMEOUT,
            )
        else:
            kwargs = dict(connect_args={"check_same_thread": False})
        engine = create_engine(url, **kwargs)
        
        # Import all models so they register with Base.metadata
        from app import models  # noqa: F401
        _ = models
        
        # Kiểm tra tables hiện có
        existing_tables = Base.metadata.tables.keys()
        print(f"📊 Existing tables in metadata: {list(existing_tables)}")
        
        # Tạo tables nếu chưa có
        Base.metadata.create_all(bind=engine)
        print("✅ Database tables ready!")
        # Chạy migrations (thêm cột mới vào bảng đã tồn tại, ví dụ order_code)
        try:
            from app.db.migrations import run_migrations
            run_migrations()
        except Exception as mig_err:
            print(f"⚠️  Migrations warning: {mig_err}")
            if strict:
                raise
        try:
            from app.db.session import SessionLocal
            from app.crud.site_embed_code import ensure_default_embed_codes, deactivate_nanoai_try_on_embeds
            from app.crud import shop_video_fab as shop_video_fab_crud
            from app.crud import holiday_theme as holiday_theme_crud
            from app.crud import deposit_settings as deposit_settings_crud
            _s = SessionLocal()
            try:
                shop_video_fab_crud.get_or_create_singleton(_s)
                holiday_theme_crud.get_or_create_singleton(_s)
                deposit_settings_crud.get_or_create_singleton(_s)
                n = ensure_default_embed_codes(_s)
                tn = deactivate_nanoai_try_on_embeds(_s)
                if n:
                    print(f"✅ Seeded {n} site embed placeholders (Google/Facebook/Zalo…)")
                if tn:
                    print(f"✅ Removed {tn} NanoAI try-on embed row(s)")
            finally:
                _s.close()
        except Exception as seed_err:
            print(f"⚠️  Site embed defaults warning: {seed_err}")
        
    except Exception as e:
        print(f"⚠️  Database initialization warning: {e}")
        print("   Some features may not work without proper database setup.")
        if strict:
            raise RuntimeError(f"DEPLOY_STRICT_DB_INIT: database init failed: {e}") from e


def _should_run_db_init_on_startup() -> bool:
    """
    PM2 restart không nên chạy lại migration (deploy/update-vps.sh đã gọi init_database_tables).
    Chặn startup → curl /health = 000 cho đến khi migrate xong (có thể vài phút trên bảng products lớn).
    Bật lại chỉ khi cần: RUN_DB_INIT_ON_STARTUP=1 trong backend/.env
    """
    flag = (os.getenv("RUN_DB_INIT_ON_STARTUP") or "").strip().lower()
    if flag in ("1", "true", "yes", "on"):
        return True
    if flag in ("0", "false", "no", "off"):
        return False
    return False


def _uvicorn_worker_count() -> int:
    try:
        return max(1, int((os.getenv("UVICORN_WORKERS") or "1").strip() or "1"))
    except ValueError:
        return 1


def _owns_api_singleton_daemons() -> bool:
    """
    uvicorn --workers N chạy startup trong mỗi process.
    Pool relief / self-heal giữ theo process (mỗi worker một SQLAlchemy pool).
    Backup, cron nội bộ, queue resume chỉ chạy ở 1 worker — flock trên Linux.
    """
    if _uvicorn_worker_count() <= 1:
        return True
    try:
        import fcntl
    except ImportError:
        return True
    lock_path = (os.getenv("API_SINGLETON_LOCK_PATH") or "/tmp/188-api-singleton.lock").strip()
    try:
        fp = open(lock_path, "w")
        fcntl.flock(fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fp.write(str(os.getpid()))
        fp.flush()
        _owns_api_singleton_daemons._lock_fp = fp  # type: ignore[attr-defined]
        return True
    except OSError:
        return False

# ========== LOAD API ROUTES ==========
def load_api_routes():
    """Load API routes với error handling"""
    print("\n🔧 LOADING API ROUTES...")
    
    routes_config = [
        ("auth", "/auth", "authentication"),
        ("addresses", "/addresses", "addresses"),
        ("bank_accounts", "/bank-accounts", "bank-accounts"),
        ("admin", "/admin", "admin"),
        ("vps_backup_admin", "/admin/vps-backup", "admin-vps-backup"),
        ("ad_spend_admin", "/admin/ad-spend", "admin-ad-spend"),
        ("api_stats_admin", "/admin/api-stats", "admin-api-stats"),
        ("embed_codes", "/embed-codes", "embed-codes"),
        ("shop_video_fab", "/shop-video-fab", "shop-video-fab"),
        ("holiday_theme", "/holiday-theme", "holiday-theme"),
        ("categories", "/categories", "categories"),
        ("category_seo", "/category-seo", "category-seo"),
        ("taxonomy_admin", "/taxonomy", "taxonomy-admin"),
        ("seo_clusters", "/seo-clusters", "seo-clusters"),
        ("cart", "/cart", "cart"),
        ("orders", "/orders", "orders"),
        ("shipping_lookup", "/shipping", "shipping-lookup"),
        ("import_export", "/import-export", "import-export"),  # ĐẶC BIỆT DEBUG
        ("import_1688", "/import-1688", "import-1688"),
        ("image_localization", "/image-localization", "image-localization"),
        ("manual_product_create", "/manual-products", "manual-products"),
        ("user_behavior", "/user-behavior", "user-behavior"),
        ("analytics", "/analytics", "analytics"),
        ("birthday_promo", "/birthday-promo", "birthday-promo"),
        ("promotions", "/promotions", "promotions"),
        ("sale_calendar", "/sale-calendar", "sale-calendar"),
        ("marketing_banners", "/marketing-banners", "marketing-banners"),
        ("nanoai_search", "/nanoai", "nanoai"),
        ("sepay_webhook", "/sepay", "sepay"),
        ("debug", "/debug", "debug"),
        ("fallback", "/fallback", "fallback"),
        ("filters", "/filters", "filters"),
        ("product_questions", "/product-questions", "product-questions"),
        ("product_reviews", "/product-reviews", "product-reviews"),
        ("loyalty", "/loyalty", "loyalty"),
        ("affiliate", "/affiliate", "affiliate"),
        ("notifications", "/notifications", "notifications"),
        ("site_errors", "/site-errors", "site-errors"),
        ("newsletter", "/newsletter", "newsletter"),  # CMSN + warm-up + marketing
        ("push", "/push", "push"),
        ("ladipage_admin", "/admin/ladipages", "ladipage-admin"),
        ("ladipage_public", "/ladipages", "ladipage-public"),
    ]
    
    loaded = []
    failed = []
    
    for module_name, prefix, tag in routes_config:
        try:
            print(f"\n📦 {'='*50}")
            print(f"📦 ATTEMPTING TO LOAD: {module_name.upper()}")
            print(f"   Import path: app.api.endpoints.{module_name}")
            
            # Import module với đầy đủ path
            full_module_path = f"app.api.endpoints.{module_name}"
            print(f"   Full path: {full_module_path}")
            
            # Import thử
            module = __import__(full_module_path, fromlist=["router"])
            print(f"   ✓ Module imported successfully: {module}")
            
            # Kiểm tra attributes
            print(f"   Module file: {module.__file__}")
            print(f"   Available attributes: {[a for a in dir(module) if not a.startswith('_')][:10]}...")
            
            if hasattr(module, 'router'):
                print(f"   ✓ Found router attribute")
                
                # Include router
                full_prefix = f"/api/v1{prefix}"
                app.include_router(module.router, prefix=full_prefix, tags=[tag])
                loaded.append((module_name, full_prefix))
                print(f"  ✅ {module_name}: {full_prefix}")
                
                # Test thêm: print router endpoints
                try:
                    routes = module.router.routes
                    print(f"   Routes in {module_name}: {len(routes)} endpoints")
                    for route in routes[:3]:  # Show first 3
                        if hasattr(route, 'path'):
                            print(f"     - {route.path}")
                except:
                    pass
                    
            else:
                error_msg = f"No router attribute in module!"
                print(f"  ❌ {module_name}: {error_msg}")
                failed.append((module_name, error_msg))
                
        except ImportError as e:
            error_msg = f"Import error: {str(e)}"
            print(f"  ❌ {module_name}: {error_msg}")
            print(f"     Traceback:")
            traceback.print_exc()
            failed.append((module_name, error_msg))
            
        except Exception as e:
            error_msg = f"Unexpected error: {str(e)}"
            print(f"  ❌ {module_name}: {error_msg}")
            print(f"     Traceback:")
            traceback.print_exc()
            failed.append((module_name, error_msg))
    
    # Thử load products riêng (có thể lỗi)
    print(f"\n📦 {'='*50}")
    print("📦 ATTEMPTING TO LOAD: PRODUCTS")
    try:
        module = __import__("app.api.endpoints.products", fromlist=["router"])
        if hasattr(module, 'router'):
            # Catch-all GET /{product_id:path} trên products nuốt mọi path sau prefix.
            # Route tĩnh (báo cáo hàng giả) phải đăng ký TRƯỚC router products.
            from app.api.endpoints import counterfeit_report as _counterfeit_report

            app.include_router(_counterfeit_report.router, prefix="/api/v1/products", tags=["products"])
            print("  ✅ counterfeit report: /api/v1/products/admin/counterfeit-report")
            app.include_router(module.router, prefix="/api/v1/products", tags=["products"])
            loaded.append(("products", "/api/v1/products"))
            print(f"  ✅ products: /api/v1/products")
        else:
            print(f"  ⚠️  products: No router attribute")
            failed.append(("products", "No router attribute"))
    except Exception as e:
        print(f"  ❌ products: FAILED TO LOAD - {e}")
        traceback.print_exc()
        failed.append(("products", str(e)))
    
    # Alias SePay: nhiều deploy gửi toàn bộ /api/* vào FastAPI — SePay đăng ký .../api/sepay-webhook (Next)
    # thì vẫn cần endpoint này trên backend.
    try:
        from app.api.endpoints import sepay_webhook as _sepay_wh

        app.add_api_route(
            "/api/sepay-webhook",
            _sepay_wh.sepay_webhook_public_path,
            methods=["POST"],
            tags=["sepay"],
        )
        loaded.append(("sepay_webhook_alias", "/api/sepay-webhook"))
        print("  ✅ sepay_webhook_alias: POST /api/sepay-webhook")
    except Exception as e:
        print(f"  ⚠️  sepay_webhook_alias: {str(e)[:80]}")
        failed.append(("sepay_webhook_alias", str(e)))
    
    print(f"\n📊 {'='*50}")
    print(f"📊 ROUTE LOADING SUMMARY")
    print(f"   ✅ Loaded: {len(loaded)} routes")
    print(f"   ❌ Failed: {len(failed)} routes")
    
    if loaded:
        print(f"\n🎯 LOADED ENDPOINTS:")
        for name, path in loaded:
            print(f"   🌐 {path}")
    
    if failed:
        print(f"\n⚠️  FAILED TO LOAD:")
        for name, error in failed:
            print(f"   ❌ {name}: {error[:80]}")
    
    print(f"{'='*50}\n")
    return loaded, failed


# ========== BASIC ROUTES ==========
@app.get("/")
async def root():
    return {
        "app": "188.com.vn API",
        "version": "2.0.0",
        "status": "running",
        "timestamp": datetime.now().isoformat(),
        "docs": "/docs",
        "health": "/health"
    }

@app.get("/health")
async def health_check():
    newsletter_paths = [
        getattr(r, "path", "")
        for r in app.routes
        if getattr(r, "path", "") and "/newsletter/" in getattr(r, "path", "")
    ]
    vps_backup_paths = [
        getattr(r, "path", "")
        for r in app.routes
        if getattr(r, "path", "") and "/admin/vps-backup/" in getattr(r, "path", "")
    ]
    admin_paths = [
        getattr(r, "path", "")
        for r in app.routes
        if getattr(r, "path", "") and r.path.startswith("/api/v1/admin/")
    ]
    failed_vps = next(
        (err for name, err in API_FAILED_ROUTES if name == "vps_backup_admin"),
        None,
    )
    return {
        "status": "healthy",
        "timestamp": datetime.now().isoformat(),
        "newsletter_routes": len(newsletter_paths),
        "newsletter_ok": len(newsletter_paths) > 0,
        "admin_routes": len(admin_paths),
        "admin_ok": len(admin_paths) > 0,
        "vps_backup_routes": len(vps_backup_paths),
        "vps_backup_ok": len(vps_backup_paths) > 0,
        "vps_backup_load_error": failed_vps[:240] if failed_vps else None,
    }


@app.get("/health/db")
async def health_db_check():
    """Ping Postgres — phát hiện API sống nhưng DB pool kẹt / chậm."""
    from sqlalchemy import text
    from app.db.session import engine

    started = datetime.now()
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        elapsed_ms = int((datetime.now() - started).total_seconds() * 1000)
        return {
            "status": "ok",
            "db": "connected",
            "latency_ms": elapsed_ms,
            "timestamp": datetime.now().isoformat(),
        }
    except Exception as exc:
        elapsed_ms = int((datetime.now() - started).total_seconds() * 1000)
        return JSONResponse(
            status_code=503,
            content={
                "status": "error",
                "db": "unavailable",
                "latency_ms": elapsed_ms,
                "detail": str(exc)[:500],
                "timestamp": datetime.now().isoformat(),
            },
        )


@app.get("/health/storefront")
async def health_storefront_check():
    """
    Sức khỏe storefront thật (DB pool + ping) — dùng UptimeRobot / monitor VPS.
    Khác /health (chỉ process sống): trả 503 khi pool kẹt → khách sắp treo.
    """
    from app.db.pool_self_heal import get_pool_usage_snapshot, probe_db_pool

    started = datetime.now()
    snap = get_pool_usage_snapshot()
    db_ok = probe_db_pool(3.0)
    elapsed_ms = int((datetime.now() - started).total_seconds() * 1000)
    near_full = bool(snap.get("near_full"))
    ok = db_ok and not near_full

    payload = {
        "status": "ok" if ok else "unavailable",
        "storefront": ok,
        "db_pool": snap,
        "latency_ms": elapsed_ms,
        "timestamp": datetime.now().isoformat(),
    }
    if ok:
        return payload
    return JSONResponse(status_code=503, content=payload)


@app.post("/health/ops-alert")
async def health_ops_alert_manual(
    authorization: Optional[str] = Header(None, alias="Authorization"),
):
    """
    Gửi email cảnh báo admin — KHÔNG cần DB (chỉ SMTP + OPS_HEALTH_ALERT_EMAILS).
    Dùng khi monitor phát hiện storefront 503: curl từ VPS với CRON_SECRET.
    """
    from app.db.pool_self_heal import get_pool_usage_snapshot, probe_db_pool
    from app.core.secret_hygiene import bearer_matches
    from app.services.ops_health_alert import collect_heavy_process_hints, notify_ops_health_alert

    secret = (getattr(_settings, "CRON_SECRET", None) or "").strip()
    if not secret:
        raise HTTPException(status_code=503, detail="CRON_SECRET chưa cấu hình")
    if not bearer_matches(authorization, secret):
        raise HTTPException(status_code=403, detail="Forbidden")

    snap = get_pool_usage_snapshot()
    db_ok = probe_db_pool(2.0)
    notify_ops_health_alert(
        "manual_ops_alert",
        "Cảnh báo thủ công / monitor — storefront hoặc pool DB bất thường",
        detail=f"Gọi POST /health/ops-alert. db_probe={db_ok} pool={snap}",
        pool_snap=snap,
        heavy_hints=collect_heavy_process_hints(),
        action="Chạy block lệnh SSH trong email (free-api-now + health-check).",
        force=True,
        env_recipients_only=True,
    )
    return {"ok": True, "message": "Đã xếp hàng gửi email admin (SMTP)."}

@app.get("/api")
async def api_root():
    return {
        "api": "v1",
        "endpoints": [
            {"auth": "/api/v1/auth"},
            {"products": "/api/v1/products"},
            {"categories": "/api/v1/categories"},
            {"cart": "/api/v1/cart"},
            {"orders": "/api/v1/orders"},
            {"import-export": "/api/v1/import-export"},
            {"user-behavior": "/api/v1/user-behavior"},
            {"push": "/api/v1/push"},
        ]
    }

@app.get("/api/v1")
async def api_v1_root():
    return {
        "api": "v1",
        "status": "active",
        "endpoints": {
            "import_export": {
                "import_sync": "POST /api/v1/import-export/import/excel",
                "import_async": "POST /api/v1/import-export/import/excel/async",
                "import_job": "GET /api/v1/import-export/import/excel/job/{job_id}",
                "export": "GET /api/v1/import-export/export/excel",
                "sample": "GET /api/v1/import-export/export/sample",
                "template_download": "GET /api/v1/import-export/download/sample",
                "latest": "GET /api/v1/import-export/download/latest-export",
            },
            "products": "GET /api/v1/products",
            "categories": "GET /api/v1/categories",
            "auth": "POST /api/v1/auth/login"
        }
    }

# ========== TEST ENDPOINT FOR IMPORT/EXPORT ==========
@app.post("/api/test-import")
async def test_import_endpoint():
    """Test endpoint để kiểm tra import/export system"""
    return {
        "status": "test",
        "import_endpoint": "POST /api/v1/import-export/import/excel",
        "note": "Use this to verify endpoint exists"
    }

# Đăng ký router /api/v1/* ngay khi import module (không chờ startup) để luôn có
# GET /api/v1/user-behavior/search/suggestions, /api/v1/push/vapid-public-key, v.v.
API_LOADED_ROUTES, API_FAILED_ROUTES = load_api_routes()


def _ensure_newsletter_router() -> None:
    """Đảm bảo /api/v1/newsletter luôn được mount (CMSN warm-up admin)."""
    loaded_prefixes = {path for _, path in API_LOADED_ROUTES}
    if "/api/v1/newsletter" in loaded_prefixes:
        return
    try:
        from app.api.endpoints import newsletter as newsletter_ep

        app.include_router(newsletter_ep.router, prefix="/api/v1/newsletter", tags=["newsletter"])
        API_LOADED_ROUTES.append(("newsletter", "/api/v1/newsletter"))
        print("✅ newsletter router mounted (ensure fallback)")
    except Exception as exc:
        print(f"⚠️  newsletter router ensure failed: {exc}")


def _start_api_singleton_daemons() -> None:
    """Backup, queue resume, email — chỉ 1 uvicorn worker khi --workers > 1."""
    try:
        from app.services.order_image_search import start_order_image_vector_daemon_if_enabled

        if start_order_image_vector_daemon_if_enabled():
            print("   🖼️  Vector ảnh sản phẩm trong đơn: tự tạo cho ảnh mới mỗi ~20s.")
    except Exception as _e_oiv:
        print(f"   ⚠️  order image vector startup: {_e_oiv}")

    try:
        from app.api.endpoints.import_1688 import start_import_batch_resume_daemon_if_enabled

        start_import_batch_resume_daemon_if_enabled()
        from app.core.config import settings as _irs
        if getattr(_irs, "IMPORT_1688_BATCH_RESUME_ON_STARTUP", False):
            print("   📎 IMPORT_1688_BATCH_RESUME_ON_STARTUP: sẽ quét batch Excel link còn pending sau ~3s (thread daemon).")
    except Exception as _e_ir:
        print(f"   ⚠️  import_1688 batch resume startup: {_e_ir}")

    try:
        from app.api.endpoints.image_localization import (
            start_image_localization_job_resume_daemon_if_enabled,
        )
        from app.services.image_localization_temp_cleanup import (
            start_periodic_image_localization_temp_cleanup_daemon_if_enabled,
        )

        start_image_localization_job_resume_daemon_if_enabled()
        start_periodic_image_localization_temp_cleanup_daemon_if_enabled()
        from app.core.config import settings as _ilr

        if not getattr(_ilr, "IMAGE_LOCALIZATION_EMBEDDED_IN_API", False):
            print(
                "   🖼️  Job bản địa hóa ảnh chạy ở process 188-imgloc-worker, không trong uvicorn."
            )
        elif getattr(_ilr, "IMAGE_LOCALIZATION_JOB_RESUME_ON_STARTUP", True):
            print(
                "   🖼️  IMAGE_LOCALIZATION_JOB_RESUME_ON_STARTUP: "
                "sẽ tiếp tục job queued/running trong DB sau ~2.5s."
            )
        if getattr(_ilr, "IMAGE_LOCALIZATION_TEMP_CLEANUP_SCHEDULER_ENABLED", True):
            print(
                "   🧹 IMAGE_LOCALIZATION_TEMP_CLEANUP_SCHEDULER_ENABLED: "
                f"dọn temp định kỳ mỗi ~{getattr(_ilr, 'IMAGE_LOCALIZATION_TEMP_CLEANUP_INTERVAL_MINUTES', 10)} phút."
            )
    except Exception as _e_ilr:
        print(f"   ⚠️  image localization job resume startup: {_e_ilr}")

    try:
        from app.services.counterfeit_gemini_batch import start_counterfeit_batch_poller

        start_counterfeit_batch_poller()
        print("   🔎 Kiểm hàng giả: một file batch Gemini 3.8 Flash, đối soát mỗi 3 phút.")
    except Exception as _e_cf:
        print(f"   ⚠️  counterfeit gemini batch poller: {_e_cf}")

    try:
        from app.services.listing_import_queue import reconcile_all_queues_on_startup
        from app.core.config import settings as _liq_settings

        reconcile_all_queues_on_startup()
        if getattr(_liq_settings, "LISTING_IMPORT_QUEUE_RESUME_ON_STARTUP", True):
            print(
                "   📋 LISTING_IMPORT_QUEUE_RESUME_ON_STARTUP: "
                "dọn snapshot kẹt + tự tiếp tục đợt Parse thẻ còn pending (~3s)."
            )
        else:
            print(
                "   📋 Listing import queue: đã dọn snapshot kẹt "
                "(auto-resume tắt — admin bấm «Tiếp tục»)."
            )
    except Exception as _e_liq:
        print(f"   ⚠️  listing import queue startup reconcile: {_e_liq}")

    try:
        from app.services.ladipage_on_view_worker import start_ladipage_on_view_worker_if_enabled

        start_ladipage_on_view_worker_if_enabled()
        from app.core.config import settings as _lpov_settings
        if getattr(_lpov_settings, "LADIPAGE_ON_VIEW_ENABLED", False):
            print(
                "   📄 LADIPAGE_ON_VIEW_ENABLED: sinh ladipage 1 SP khi khách xem PDP "
                f"(quét backlog mỗi {_lpov_settings.LADIPAGE_ON_VIEW_SCAN_INTERVAL_SECONDS}s)."
            )
    except Exception as _e_lpov:
        print(f"   ⚠️  ladipage on-view worker startup: {_e_lpov}")

    try:
        from app.services.external_order_sync import start_external_order_sync_daemon_if_enabled

        start_external_order_sync_daemon_if_enabled()
    except Exception as _e_eos:
        print(f"   ⚠️  external order sync daemon startup: {_e_eos}")

    try:
        from app.services.source_stock_checker import start_source_stock_checker_daemon_if_enabled

        start_source_stock_checker_daemon_if_enabled()
        from app.core.config import settings as _ssc_settings
        if getattr(_ssc_settings, "SOURCE_STOCK_CHECK_ENABLED", False):
            if getattr(_ssc_settings, "SOURCE_STOCK_CHECK_RUN_DAEMON", True):
                print(
                    "   📦 SOURCE_STOCK_CHECK_ENABLED: daemon trong process API "
                    f"mỗi {_ssc_settings.SOURCE_STOCK_CHECK_INTERVAL_SECONDS}s."
                )
            else:
                print(
                    "   📦 SOURCE_STOCK_CHECK: API chỉ xếp hàng DB. "
                    "Chromium chạy ở PM2 188-stock-worker."
                )
    except Exception as _e_ssc:
        print(f"   ⚠️  source stock checker startup: {_e_ssc}")

    try:
        from app.services.ems_tracking_refresh import start_ems_tracking_refresh_worker_if_enabled

        start_ems_tracking_refresh_worker_if_enabled()
        from app.core.config import settings as _ems_refresh_settings
        if getattr(_ems_refresh_settings, "EMS_TRACKING_REFRESH_ENABLED", True):
            print(
                "   📦 EMS_TRACKING_REFRESH: worker tra EMS nền sau import + cron hàng ngày "
                f"(delay {_ems_refresh_settings.EMS_TRACKING_REFRESH_DELAY_SECONDS}s/dòng)."
            )
            if getattr(_ems_refresh_settings, "EMS_TRACKING_INTERNAL_SCHEDULER_ENABLED", True):
                print(
                    "   ⏱️  EMS internal scheduler: tự enqueue tra EMS mỗi "
                    f"{_ems_refresh_settings.EMS_TRACKING_INTERNAL_INTERVAL_MINUTES} phút."
                )
            if not (_ems_refresh_settings.CRON_SECRET or "").strip():
                print("   ⚠️  CRON_SECRET chưa cấu hình — cron endpoint sẽ yêu cầu cấu hình secret.")
    except Exception as _e_ems_r:
        print(f"   ⚠️  EMS tracking refresh worker startup: {_e_ems_r}")

    try:
        from app.services.email_outbox import start_email_outbox_worker_if_enabled

        if start_email_outbox_worker_if_enabled():
            print("   ✉️  EMAIL_OUTBOX: mail đơn hàng tự gửi lại, mail nhắc gửi giãn cách.")
    except Exception as _e_outbox:
        print(f"   ⚠️  email outbox worker startup: {_e_outbox}")

    try:
        from app.services.review_reminder import start_review_reminder_scheduler_if_enabled

        start_review_reminder_scheduler_if_enabled()
        from app.core.config import settings as _review_reminder_settings

        if getattr(_review_reminder_settings, "REVIEW_REMINDER_ENABLED", True):
            if getattr(_review_reminder_settings, "REVIEW_REMINDER_INTERNAL_SCHEDULER_ENABLED", True):
                print(
                    "   ⭐ REVIEW_REMINDER: nhắc đánh giá đơn giao 3–7 ngày chưa review "
                    f"(scheduler mỗi {_review_reminder_settings.REVIEW_REMINDER_INTERNAL_INTERVAL_HOURS}h)."
                )
            else:
                print(
                    "   ⭐ REVIEW_REMINDER: bật, scheduler nội bộ tắt — dùng cron "
                    "/api/v1/orders/cron/send-review-reminders hoặc /promotions/cron/daily-all."
                )
        else:
            print("   ⭐ REVIEW_REMINDER: tắt (REVIEW_REMINDER_ENABLED=false).")
    except Exception as _e_rr:
        print(f"   ⚠️  review reminder scheduler startup: {_e_rr}")

    try:
        from app.services.home_hero_category_startup import start_home_hero_cache_daemon_if_needed

        start_home_hero_cache_daemon_if_needed(delay_seconds=4.0)
        print("   🏷️  home_hero_category_groups: sẽ rebuild nếu DB trống sau ~4s (thread daemon).")
    except Exception as _e_hhc:
        print(f"   ⚠️  home hero category cache startup: {_e_hhc}")

    try:
        from app.core.config import settings as _menu_cache_settings
        from app.services.category_menu_cache_startup import start_category_menu_cache_daemon_if_needed

        if getattr(_menu_cache_settings, "CATEGORY_MENU_WARM_ON_STARTUP", True):
            start_category_menu_cache_daemon_if_needed(delay_seconds=3.0)
            _menu_iv = float(
                getattr(_menu_cache_settings, "CATEGORY_MENU_PRECOMPUTE_INTERVAL_SECONDS", 900) or 0
            )
            if _menu_iv > 0:
                print(
                    f"   📂 category menu cache: warm sau ~3s + precompute mỗi {int(_menu_iv)}s "
                    "(stale-first, không block request)."
                )
            else:
                print("   📂 category menu cache: warm sau ~3s (precompute định kỳ tắt).")
        else:
            print("   📂 category menu cache: warm startup tắt (CATEGORY_MENU_WARM_ON_STARTUP=false).")
    except Exception as _e_menu_cache:
        print(f"   ⚠️  category menu cache startup: {_e_menu_cache}")

    try:
        from app.db.session import SessionLocal
        from app.services.product_image_visibility import deactivate_products_without_storefront_image

        _img_db = SessionLocal()
        try:
            _removed = deactivate_products_without_storefront_image(_img_db, limit=500)
            if _removed:
                print(f"   🖼️  Gỡ { _removed } SP không có ảnh khỏi storefront (is_active=false).")
        finally:
            _img_db.close()
    except Exception as _e_no_img:
        print(f"   ⚠️  No-image product cleanup startup: {_e_no_img}")

    try:
        from app.services.product_reply_notify import start_product_reply_email_daemon_if_needed

        start_product_reply_email_daemon_if_needed()
        print(
            "   ✉️  Product reply email: debounce qua DB, daemon quét hàng đợi mỗi ~15s."
        )
    except Exception as _e_pre:
        print(f"   ⚠️  Product reply email daemon startup: {_e_pre}")

    try:
        from app.services.vps_backup_service import start_vps_backup_scheduler_daemon_if_enabled

        start_vps_backup_scheduler_daemon_if_enabled()
        print("   💾 VPS backup scheduler: kiểm tra lịch mỗi 60s (VPS_BACKUP_SCHEDULER_ENABLED).")
    except Exception as _e_vps_bk:
        print(f"   ⚠️  VPS backup scheduler startup: {_e_vps_bk}")

    try:
        from app.services.google_sheets_hang_dat_moi_autofill import (
            start_hang_dat_moi_autofill_daemon_if_enabled,
        )
        from app.core.config import settings as _hdm_settings

        start_hang_dat_moi_autofill_daemon_if_enabled()
        if getattr(_hdm_settings, "GOOGLE_SHEETS_HANG_DAT_MOI_AUTOFILL_ENABLED", False):
            print(
                "   📋 Hàng Đặt Mới autofill: Q→S/T/U/W/AB mỗi "
                f"{getattr(_hdm_settings, 'GOOGLE_SHEETS_HANG_DAT_MOI_POLL_SECONDS', 2)}s."
            )
    except Exception as _e_hdm:
        print(f"   ⚠️  Hàng Đặt Mới autofill startup: {_e_hdm}")
    try:
        from app.services.google_sheets_purchase_orders_sync import (
            start_purchase_orders_sheet_sync_daemon_if_enabled,
        )

        if start_purchase_orders_sheet_sync_daemon_if_enabled():
            print("   📊 Đồng bộ Google Sheet «Quản lý đơn đặt và gửi»: BẬT (real-time + định kỳ).")
    except Exception as _e_pos:
        print(f"   ⚠️  Purchase orders Google Sheet sync startup: {_e_pos}")


_ensure_newsletter_router()


@app.on_event("startup")
async def startup_event():
    from app.middleware.request_gate import raise_threadpool_limit

    raise_threadpool_limit(_settings.API_THREADPOOL_SIZE)
    try:
        from app.services.site_error_log import ensure_site_error_table, install_site_error_logging

        install_site_error_logging()
        ensure_site_error_table()
    except Exception as _site_err_exc:
        print(f"⚠️  Không bật ghi log lỗi site: {_site_err_exc}")

    print("\n" + "="*60)
    print("🚀 188.com.vn API Server Starting...")
    print("="*60)
    _singleton = _owns_api_singleton_daemons()
    print(
        f"   ⚙️  pid={os.getpid()} UVICORN_WORKERS={_uvicorn_worker_count()} "
        f"singleton_daemons={'yes' if _singleton else 'no (HTTP only)'}"
    )

    if _should_run_db_init_on_startup():
        init_database_tables()
    else:
        print(
            "⏭️  Bỏ qua init DB lúc startup (mặc định). "
            "Deploy script đã chạy init_database_tables. "
            "Cần bật lại: RUN_DB_INIT_ON_STARTUP=1 trong backend/.env"
        )

    print("🔍 IMPORT/EXPORT ENDPOINTS (if loaded):")
    for name, path in API_LOADED_ROUTES:
        if "import-export" in name or "import" in name or "export" in name:
            print(f"   📤 {path}")

    print("\n📌 IMPORTANT ENDPOINTS TO TEST:")
    print("   POST   /api/v1/import-export/import/excel          (đồng bộ, cần Bearer admin)")
    print("   POST   /api/v1/import-export/import/excel/async    (202 + job_id)")
    print("   GET    /api/v1/import-export/import/excel/job/{job_id}")
    print("   GET    /api/v1/import-export/export/excel")
    print("   GET    /api/v1/import-export/export/sample")
    print("   GET    /api/v1/import-export/download/sample       (file mẫu import — UI admin)")
    print("   GET    /api/v1/import-export/download/latest-export")

    if _singleton:
        _start_api_singleton_daemons()
    else:
        print("   ⏭️  Bỏ daemon toàn cục trên worker này (backup/queue/scheduler chỉ 1 process).")

    try:
        from app.db.pool_relief import start_pool_relief_daemon_if_enabled

        start_pool_relief_daemon_if_enabled()
        from app.core.config import settings as _pool_settings

        if getattr(_pool_settings, "IS_POSTGRESQL", False) and getattr(
            _pool_settings, "DATABASE_POOL_RELIEF_ENABLED", True
        ):
            _pool_max = (
                _pool_settings.DATABASE_POOL_SIZE + _pool_settings.DATABASE_MAX_OVERFLOW
            )
            print(
                "   🔄 DB pool relief: pool max "
                f"{_pool_max}, idle-in-xact timeout "
                f"{_pool_settings.DATABASE_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS}s, "
                f"daemon {_pool_settings.DATABASE_POOL_RELIEF_INTERVAL_SECONDS}s "
                "(chỉ cắt aborted hoặc idle mở ≥ 60s, không cắt query đang chạy)."
            )
    except Exception as _e_pool:
        print(f"   ⚠️  DB pool relief startup: {_e_pool}")

    try:
        from app.db.pool_self_heal import start_pool_self_heal_daemon_if_enabled

        start_pool_self_heal_daemon_if_enabled()
        from app.core.config import settings as _self_heal_settings

        if getattr(_self_heal_settings, "IS_POSTGRESQL", False) and getattr(
            _self_heal_settings, "DATABASE_POOL_SELF_HEAL_ENABLED", True
        ):
            print(
                "   🩺 DB pool self-heal: probe mỗi "
                f"{_self_heal_settings.DATABASE_POOL_SELF_HEAL_INTERVAL_SECONDS}s, "
                f"tự dispose pool hoặc thoát để PM2 restart khi pool kẹt "
                f"(không cần cron watchdog 5 phút)."
            )
    except Exception as _e_self_heal:
        print(f"   ⚠️  DB pool self-heal startup: {_e_self_heal}")

    from app.core.config import settings as _startup_settings
    _db_url = (_startup_settings.DATABASE_URL or "").lower()
    if _db_url.startswith("postgresql"):
        _db_quick = "PostgreSQL (DATABASE_URL)"
    elif _db_url.startswith("sqlite"):
        _db_quick = "SQLite (DATABASE_URL)"
    else:
        _db_quick = "Configured via DATABASE_URL"

    _p = _startup_settings.SERVER_PORT
    print("\n📌 QUICK ACCESS:")
    print(f"   📄 API Documentation: http://localhost:{_p}/docs")
    print(f"   📊 Database: {_db_quick}")
    print(f"   🏃 Server: http://localhost:{_p}")
    if API_FAILED_ROUTES:
        print(f"\n⚠️  ROUTERS KHÔNG LOAD được ({len(API_FAILED_ROUTES)}) — kiểm tra log phía trên:")
        for name, err in API_FAILED_ROUTES[:12]:
            print(f"   ❌ {name}: {err[:120]}")
    print("="*60)


# ========== ERROR HANDLING ==========
logger = logging.getLogger(__name__)


@app.exception_handler(Exception)
async def global_unhandled_exception(request: Request, exc: Exception):
    """
    Mặc định uvicorn/Starlette có thể trả HTML/text cho 500 — admin XHR (import Excel) chỉ parse JSON
    → báo 'Phản hồi không hợp lệ'. Handler này bắt phần còn lại sau HTTPException / RequestValidationError, v.v.
    """
    from app.db.retry import TransientDbError, is_transient_db_error
    from app.services.auth_failure_alert import maybe_notify_auth_login_failure

    if isinstance(exc, TransientDbError) or is_transient_db_error(exc):
        logger.warning(
            "Transient DB error %s %s: %s",
            request.method,
            request.url.path,
            exc,
        )
        return JSONResponse(
            status_code=503,
            content={
                "detail": "Cơ sở dữ liệu tạm thời không phản hồi — vui lòng thử lại sau vài giây"
            },
            headers={"Retry-After": "3"},
        )

    logger.exception("Unhandled exception %s %s", request.method, request.url.path)
    msg = str(exc).strip() or exc.__class__.__name__
    maybe_notify_auth_login_failure(request, status_code=500, detail=msg)
    return JSONResponse(status_code=500, content={"detail": msg})


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    from app.services.auth_failure_alert import maybe_notify_auth_login_failure

    maybe_notify_auth_login_failure(request, status_code=422, detail=exc.errors())
    return await request_validation_exception_handler(request, exc)


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    """Giữ detail từ HTTPException (vd. Product not found) — không ghi đè Endpoint not found."""
    from app.core.http_errors import business_404_content
    from app.services.auth_failure_alert import maybe_notify_auth_login_failure

    if exc.status_code >= 400:
        maybe_notify_auth_login_failure(request, status_code=exc.status_code, detail=exc.detail)
    if exc.status_code == 404:
        content = business_404_content(exc) or {"detail": exc.detail if exc.detail else "Not found"}
        return JSONResponse(status_code=404, content=content, headers=exc.headers)
    if exc.status_code == 400 and isinstance(exc.detail, (str, dict)):
        content = exc.detail if isinstance(exc.detail, dict) else {"detail": exc.detail}
        return JSONResponse(status_code=400, content=content, headers=exc.headers)
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail}, headers=exc.headers)


@app.exception_handler(404)
async def not_found_exception_handler(request: Request, exc):
    """Starlette ưu tiên handler(404) hơn HTTPException — phải giữ detail nghiệp vụ.

    Tra cứu SĐT/mã đơn không có dữ liệu là HTTP 404 tiếng Việt, không phải «Endpoint not found».
    """
    from fastapi.responses import JSONResponse

    from app.core.http_errors import business_404_content

    business = business_404_content(exc)
    if business is not None:
        return JSONResponse(status_code=404, content=business)

    paths = sorted(
        {route.path for route in app.routes if hasattr(route, "path") and route.path},
    )
    return JSONResponse(
        status_code=404,
        content={
            "error": "Endpoint not found",
            "requested": str(request.url),
            "available_paths_sample": paths[:80],
            "docs": "/docs",
            "note": "Đầy đủ trong OpenAPI /docs. Import async: POST /api/v1/import-export/import/excel/async — poll GET /api/v1/import-export/import/excel/job/{job_id}",
        },
    )

if __name__ == "__main__":
    from app.core.config import settings as _cli_settings
    _port = _cli_settings.SERVER_PORT
    print("🔄 Starting server with debug mode...")
    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=_port,
        reload=True,
        log_level="debug",
    )