# backend/app/core/config.py - COMPLETE VERSION (ĐÃ FIX DATABASE PATH)
import os
import re
import json
import logging
import math
import sys
from typing import List, Optional, Dict, Any, Tuple
from dotenv import load_dotenv
from pathlib import Path

from app.core.secret_hygiene import redact_database_url

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            pass

def read_dotenv_assignment(text: str, key: str) -> Optional[str]:
    """Lấy giá trị một khóa trong nội dung .env. Bỏ qua dòng trống và comment."""
    prefix = key + "="
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if line.startswith(prefix):
            return line[len(prefix) :].strip().strip('"').strip("'")
    return None


def read_dotenv_file_value(path: Path, key: str) -> Optional[str]:
    if not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    value = read_dotenv_assignment(text, key)
    if value is None or value == "":
        return None
    return value


def resolve_image_localization_worker_max_as_mb(
    env_file: Path,
    env_local_file: Path,
    *,
    process_value: Optional[str] = None,
    default: str = "4000",
) -> int:
    """Trần RAM worker lấy từ file .env, không lấy biến PM2 còn sót.

    PM2 giữ IMAGE_LOCALIZATION_WORKER_MAX_AS_MB từ lần start đầu.
    restart --update-env không đọc lại ecosystem. load_dotenv() cũng không
    ghi đè biến đã có trong process, nên file .env phải thắng.
    """
    chosen = (
        read_dotenv_file_value(env_local_file, "IMAGE_LOCALIZATION_WORKER_MAX_AS_MB")
        or read_dotenv_file_value(env_file, "IMAGE_LOCALIZATION_WORKER_MAX_AS_MB")
        or (process_value if process_value not in (None, "") else None)
        or default
    )
    return int(chosen)


# Load .env từ thư mục backend (luôn đúng dù chạy uvicorn từ repo root hay từ backend/)
_backend_root = Path(__file__).resolve().parents[2]
load_dotenv(_backend_root / ".env")
load_dotenv(_backend_root / ".env.local", override=True)  # ghi đè .env (dev/local, không commit)
load_dotenv(override=False)  # cwd .env — chỉ bổ sung biến chưa có (không đè .env.local)


# IP SePay dùng để bắn webhook / IPN. Để trống SEPAY_WEBHOOK_IP_ALLOWLIST = dùng bộ này.
# Nguồn: https://developer.sepay.vn/vi/dia-chi-ip — SePay có thể gọi từ bất kỳ IP nào trong danh sách.
SEPAY_DEFAULT_WEBHOOK_IPS: Tuple[str, ...] = (
    "172.236.138.20",
    "172.233.83.68",
    "171.244.35.2",
    "151.158.108.68",
    "151.158.109.79",
    "103.255.238.139",
    "45.57.137.67",
    "2400:8905::2000:8cff:fe98:45cd",
    "2600:3c15::2000:8aff:fedd:874b",
)


def _normalize_gemini_model(raw: Optional[str]) -> Tuple[str, bool]:
    """
    Chuẩn hoá model Gemini trong Settings.
    gemini-2.0-flash* trong .env cũ → gemini-2.5-flash (Google deprecates / hay lỗi 429).
    Trả về (model, đã đổi so với chuỗi đầu vào không rỗng).
    """
    n = (raw or "").strip()
    if not n:
        return ("gemini-2.5-flash", False)
    low = n.lower()
    if re.match(r"^gemini-2\.0-flash", low):
        return ("gemini-2.5-flash", True)
    return (n, False)


_settings_logger = logging.getLogger(__name__)


class Settings:
    def __init__(self):
        # ========================
        # PROJECT CONFIGURATION
        # ========================
        self.PROJECT_NAME: str = os.getenv("PROJECT_NAME", "188-com-vn")
        self.API_V1_STR: str = os.getenv("API_V1_STR", "/api/v1")
        self.SERVER_NAME: str = os.getenv("SERVER_NAME", "188.com.vn")
        self.SERVER_HOST: str = os.getenv("SERVER_HOST", "0.0.0.0")
        self.SERVER_PORT: int = int(os.getenv("SERVER_PORT", "8001"))
        self.ENVIRONMENT: str = os.getenv("ENVIRONMENT", "development")  # development/staging/production
        self.DEBUG: bool = os.getenv("DEBUG", "True").lower() == "true"
        
        # ========================
        # DATABASE CONFIGURATION - PostgreSQL / SQLite
        # ========================
        current_dir = Path(__file__).parent.parent.parent  # backend/app/core -> backend
        env_url = os.getenv("DATABASE_URL", "").strip()
        
        if env_url and ("postgresql://" in env_url or "postgres://" in env_url):
            # PostgreSQL: dùng DATABASE_URL từ .env
            self.DATABASE_URL = env_url.replace("postgres://", "postgresql://", 1)  # postgres:// -> postgresql://
            self.ACTUAL_DATABASE_PATH = None  # Không áp dụng cho PostgreSQL
            self.IS_POSTGRESQL = True
        elif env_url and "sqlite" in env_url:
            # SQLite từ .env
            if "./" in env_url or "app.db" in env_url:
                rest = env_url.replace("sqlite:///", "").strip().lstrip("./")
                abs_path = (current_dir / rest).resolve().as_posix()
                self.DATABASE_URL = f"sqlite:///{abs_path}"
                self.ACTUAL_DATABASE_PATH = Path(abs_path)
            else:
                self.DATABASE_URL = env_url
                self.ACTUAL_DATABASE_PATH = Path(env_url.replace("sqlite:///", ""))
            self.IS_POSTGRESQL = False
        else:
            # Fallback: SQLite local (development)
            actual_db_path = current_dir / "app.db"
            self.DATABASE_URL = f"sqlite:///{actual_db_path.resolve().as_posix()}"
            self.ACTUAL_DATABASE_PATH = actual_db_path
            self.IS_POSTGRESQL = False
        
        # PostgreSQL QueuePool — VPS chia sẻ nanoai: 10+15 (tối đa 25 / 188-api).
        # Tổng connection mọi app < Postgres max_connections (mặc định 100).
        self.DATABASE_POOL_SIZE: int = int(os.getenv("DATABASE_POOL_SIZE", "10"))
        self.DATABASE_MAX_OVERFLOW: int = int(os.getenv("DATABASE_MAX_OVERFLOW", "15"))
        self.DATABASE_POOL_RECYCLE: int = int(os.getenv("DATABASE_POOL_RECYCLE", "1800"))
        self.DATABASE_POOL_TIMEOUT: int = int(os.getenv("DATABASE_POOL_TIMEOUT", "8"))
        # Số request khách xử lý cùng lúc mỗi worker; phần dư xếp hàng ngoài cổng, không giữ luồng/kết nối.
        # Phải nhỏ hơn API_THREADPOOL_SIZE (phần chênh dành cho admin, webhook tiền). 0 = tắt cổng.
        self.API_MAX_IN_FLIGHT_REQUESTS: int = int(os.getenv("API_MAX_IN_FLIGHT_REQUESTS", "40"))
        self.API_QUEUE_MAX_REQUESTS: int = int(os.getenv("API_QUEUE_MAX_REQUESTS", "400"))
        self.API_QUEUE_WAIT_SECONDS: float = float(os.getenv("API_QUEUE_WAIT_SECONDS", "10"))
        self.API_THREADPOOL_SIZE: int = int(os.getenv("API_THREADPOOL_SIZE", "64"))
        # Postgres tự đóng session kẹt. 12s > request storefront (vài trăm ms)
        # và ngắn hơn khoảng watchdog đợi /health, để pool được trả trước khi restart API.
        self.DATABASE_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS: int = int(
            os.getenv("DATABASE_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS", "12")
        )
        # 0 = tắt — tránh cắt import/export admin chạy query dài.
        self.DATABASE_STATEMENT_TIMEOUT_SECONDS: int = int(
            os.getenv("DATABASE_STATEMENT_TIMEOUT_SECONDS", "0")
        )
        # Khi pool gần đầy: terminate query «active» quá lâu (không cắt export admin ngắn).
        self.DATABASE_ACTIVE_QUERY_KILL_SECONDS: int = int(
            os.getenv("DATABASE_ACTIVE_QUERY_KILL_SECONDS", "45")
        )
        self.DATABASE_POOL_RELIEF_ENABLED: bool = os.getenv(
            "DATABASE_POOL_RELIEF_ENABLED", "true"
        ).lower() in ("1", "true", "yes")
        self.DATABASE_POOL_RELIEF_INTERVAL_SECONDS: int = int(
            os.getenv("DATABASE_POOL_RELIEF_INTERVAL_SECONDS", "15")
        )
        self.DATABASE_POOL_RELIEF_MIN_IDLE_SECONDS: int = int(
            os.getenv("DATABASE_POOL_RELIEF_MIN_IDLE_SECONDS", "10")
        )
        self.DATABASE_POOL_RELIEF_TRIGGER_IDLE_COUNT: int = int(
            os.getenv("DATABASE_POOL_RELIEF_TRIGGER_IDLE_COUNT", "14")
        )
        self.DATABASE_POOL_RELIEF_AGGRESSIVE_MIN_IDLE_SECONDS: int = int(
            os.getenv("DATABASE_POOL_RELIEF_AGGRESSIVE_MIN_IDLE_SECONDS", "8")
        )
        self.DATABASE_POOL_RELIEF_AGGRESSIVE_WHEN_IDLE_COUNT: int = int(
            os.getenv("DATABASE_POOL_RELIEF_AGGRESSIVE_WHEN_IDLE_COUNT", "0")
        )
        # Tự phục hồi pool trong process API (~20s) — không cần cron watchdog 5 phút.
        self.DATABASE_POOL_SELF_HEAL_ENABLED: bool = os.getenv(
            "DATABASE_POOL_SELF_HEAL_ENABLED", "true"
        ).lower() in ("1", "true", "yes")
        self.DATABASE_POOL_SELF_HEAL_INTERVAL_SECONDS: int = int(
            os.getenv("DATABASE_POOL_SELF_HEAL_INTERVAL_SECONDS", "15")
        )
        self.DATABASE_POOL_SELF_HEAL_PROBE_TIMEOUT_SECONDS: float = float(
            os.getenv("DATABASE_POOL_SELF_HEAL_PROBE_TIMEOUT_SECONDS", "3")
        )
        self.DATABASE_POOL_SELF_HEAL_STARTUP_GRACE_SECONDS: int = int(
            os.getenv("DATABASE_POOL_SELF_HEAL_STARTUP_GRACE_SECONDS", "45")
        )
        self.DATABASE_POOL_SELF_HEAL_MAX_FAILURES: int = int(
            os.getenv("DATABASE_POOL_SELF_HEAL_MAX_FAILURES", "1")
        )
        self.DATABASE_POOL_SELF_HEAL_EXIT_ON_FAILURE: bool = os.getenv(
            "DATABASE_POOL_SELF_HEAL_EXIT_ON_FAILURE", "true"
        ).lower() in ("1", "true", "yes")
        self.DATABASE_APPLY_PG_IDLE_TIMEOUT_ON_STARTUP: bool = os.getenv(
            "DATABASE_APPLY_PG_IDLE_TIMEOUT_ON_STARTUP", "true"
        ).lower() in ("1", "true", "yes")
        # Cache menu / catalog — giảm bão COUNT khi SSR; dữ liệu giống, chỉ refresh chậm hơn vài phút.
        self.CATEGORY_MENU_TREE_TTL_SECONDS: float = float(
            os.getenv("CATEGORY_MENU_TREE_TTL_SECONDS", "600")
        )
        self.CATEGORY_CATALOG_TILES_TTL_SECONDS: float = float(
            os.getenv("CATEGORY_CATALOG_TILES_TTL_SECONDS", "600")
        )
        _env = os.getenv("ENVIRONMENT", "development").lower()
        _probe_env = os.getenv("SETTINGS_DB_PROBE_ON_LOAD", "").strip().lower()
        self.SETTINGS_DB_PROBE_ON_LOAD: bool = (
            _probe_env in ("1", "true", "yes")
            if _probe_env
            else _env != "production"
        )
        # 0 = cache JSON kết quả tìm vĩnh viễn; invalidate khi SP liên quan thêm/xóa.
        self.PRODUCT_SEARCH_CACHE_TTL_SECONDS: int = int(
            os.getenv("PRODUCT_SEARCH_CACHE_TTL_SECONDS", "0")
        )
        # Listing lọc storefront (PDP related, danh mục có filter) — cache query thô in-process.
        self.STOREFRONT_LISTING_FILTER_CACHE_TTL_SECONDS: float = float(
            os.getenv("STOREFRONT_LISTING_FILTER_CACHE_TTL_SECONDS", "600")
        )
        
        # Cây danh mục /menu (GET /categories/from-products): chỉ giữ nhánh có số SP active **lớn hơn** ngưỡng này.
        # 0 = hành vi cũ (ẩn nhánh 0 SP). Mặc định 10 → hiển thị khi có ≥11 SP; ≤10 SP thì ẩn khỏi menu/sitemap dùng cây này.
        self.CATEGORY_MENU_MIN_PRODUCT_COUNT: int = int(os.getenv("CATEGORY_MENU_MIN_PRODUCT_COUNT", "10"))
        # Precompute prune menu nền (stale-first). 0 = chỉ warm lúc startup, không force định kỳ.
        self.CATEGORY_MENU_PRECOMPUTE_INTERVAL_SECONDS: float = float(
            os.getenv("CATEGORY_MENU_PRECOMPUTE_INTERVAL_SECONDS", "900")
        )
        self.CATEGORY_MENU_WARM_ON_STARTUP: bool = os.getenv(
            "CATEGORY_MENU_WARM_ON_STARTUP", "true"
        ).lower() in ("1", "true", "yes")
        
        # ========================
        # SECURITY CONFIGURATION
        # ========================
        self.SECRET_KEY: str = os.getenv("SECRET_KEY", "").strip()
        self.ALGORITHM: str = os.getenv("ALGORITHM", "HS256")
        self.ACCESS_TOKEN_EXPIRE_MINUTES: int = int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", "10080"))  # 7 days
        self.ADMIN_ACCESS_TOKEN_EXPIRE_MINUTES: int = int(os.getenv("ADMIN_ACCESS_TOKEN_EXPIRE_MINUTES", "480"))
        # Phiên OTP email không dài hơn thời gian tin cậy thiết bị mặc định.
        self.EMAIL_OTP_REMEMBER_DAYS: int = int(os.getenv("EMAIL_OTP_REMEMBER_DAYS", "30"))
        self.STEP_UP_OTP_EXPIRE_MINUTES: int = int(os.getenv("STEP_UP_OTP_EXPIRE_MINUTES", "10"))
        self.STEP_UP_OTP_MAX_ATTEMPTS: int = int(os.getenv("STEP_UP_OTP_MAX_ATTEMPTS", "5"))
        self.STEP_UP_RECENT_MINUTES: int = int(os.getenv("STEP_UP_RECENT_MINUTES", "10"))
        self.ADMIN_TRUSTED_DEVICE_DAYS: int = int(os.getenv("ADMIN_TRUSTED_DEVICE_DAYS", "30"))
        # Cookie httpOnly cho JWT (luồng /auth/email/*)
        self.AUTH_JWT_COOKIE_NAME: str = os.getenv("AUTH_JWT_COOKIE_NAME", "188_access_token").strip() or "188_access_token"
        self.AUTH_TRUSTED_DEVICE_COOKIE_NAME: str = os.getenv(
            "AUTH_TRUSTED_DEVICE_COOKIE_NAME", "188_trusted_device"
        ).strip() or "188_trusted_device"
        self.STEP_UP_COOKIE_NAME: str = os.getenv("STEP_UP_COOKIE_NAME", "188_step_up").strip() or "188_step_up"
        self.ADMIN_TRUSTED_DEVICE_COOKIE_NAME: str = os.getenv(
            "ADMIN_TRUSTED_DEVICE_COOKIE_NAME", "188_admin_trusted"
        ).strip() or "188_admin_trusted"
        self.ADMIN_STEP_UP_COOKIE_NAME: str = os.getenv(
            "ADMIN_STEP_UP_COOKIE_NAME", "188_admin_step_up"
        ).strip() or "188_admin_step_up"
        self.ADMIN_MFA_ENABLED: bool = os.getenv("ADMIN_MFA_ENABLED", "true").strip().lower() in ("1", "true", "yes")
        _env = os.getenv("ENVIRONMENT", "development").lower()
        _cookie_secure_env = os.getenv("AUTH_COOKIE_SECURE", "").strip().lower()
        self.AUTH_COOKIE_SECURE: bool = (
            _cookie_secure_env in ("1", "true", "yes") or _env == "production"
        )
        _ss = os.getenv("AUTH_COOKIE_SAMESITE", "lax").strip().lower()
        self.AUTH_COOKIE_SAMESITE: str = _ss if _ss in ("lax", "strict", "none") else "lax"
        self.FRONTEND_BASE_URL: str = (os.getenv("FRONTEND_BASE_URL", "http://localhost:3001").strip().rstrip("/") or "http://localhost:3001")
        self.CRON_SECRET: str = os.getenv("CRON_SECRET", "").strip()
        self.VN_STOCK_HOLD_HOURS: int = max(
            1, int(os.getenv("VN_STOCK_HOLD_HOURS", "48") or "48")
        )
        self.AUTO_CANCEL_EXPIRED_DEPOSIT: bool = os.getenv(
            "AUTO_CANCEL_EXPIRED_DEPOSIT", "false"
        ).strip().lower() in ("1", "true", "yes", "on")
        self.BIRTHDAY_PROMO_CRON_SECRET: str = (
            os.getenv("BIRTHDAY_PROMO_CRON_SECRET", "").strip()
            or self.CRON_SECRET
        )
        self.BACKEND_PUBLIC_URL: str = (
            os.getenv("BACKEND_PUBLIC_URL", "").strip().rstrip("/")
            or f"http://{os.getenv('SERVER_HOST', '127.0.0.1')}:{os.getenv('SERVER_PORT', '8001')}".replace("0.0.0.0", "127.0.0.1")
        )
        # Meta Conversion API — bí mật gọi POST /embed-codes/facebook/capi/send-event (Authorization: Bearer …)
        self.FACEBOOK_GRAPH_API_VERSION: str = (os.getenv("FACEBOOK_GRAPH_API_VERSION", "v21.0").strip() or "v21.0").lstrip("/")
        self.FACEBOOK_CAPI_INGEST_SECRET: str = os.getenv("FACEBOOK_CAPI_INGEST_SECRET", "").strip()
        # Chi phí quảng cáo — admin /admin/ad-spend. Để trống thì nhập trên trang quản trị.
        self.GOOGLE_ADS_API_VERSION: str = (os.getenv("GOOGLE_ADS_API_VERSION", "v25").strip() or "v25")
        self.GOOGLE_ADS_DEVELOPER_TOKEN: str = os.getenv("GOOGLE_ADS_DEVELOPER_TOKEN", "").strip()
        self.GOOGLE_ADS_CLIENT_ID: str = os.getenv("GOOGLE_ADS_CLIENT_ID", "").strip()
        self.GOOGLE_ADS_CLIENT_SECRET: str = os.getenv("GOOGLE_ADS_CLIENT_SECRET", "").strip()
        self.GOOGLE_ADS_REFRESH_TOKEN: str = os.getenv("GOOGLE_ADS_REFRESH_TOKEN", "").strip()
        self.GOOGLE_ADS_CUSTOMER_ID: str = os.getenv("GOOGLE_ADS_CUSTOMER_ID", "").strip()
        self.GOOGLE_ADS_LOGIN_CUSTOMER_ID: str = os.getenv("GOOGLE_ADS_LOGIN_CUSTOMER_ID", "").strip()
        self.GOOGLE_ADS_SERVICE_ACCOUNT_FILE: str = os.getenv("GOOGLE_ADS_SERVICE_ACCOUNT_FILE", "").strip()
        self.META_ADS_GRAPH_API_VERSION: str = (os.getenv("META_ADS_GRAPH_API_VERSION", "v25.0").strip() or "v25.0")
        self.META_ADS_ACCESS_TOKEN: str = os.getenv("META_ADS_ACCESS_TOKEN", "").strip()
        self.META_ADS_ACCOUNT_ID: str = os.getenv("META_ADS_ACCOUNT_ID", "").strip()
        # PDP: gọi từ Next (server) với header — gỡ URL ảnh 404 khỏi DB. Rỗng = tắt endpoint.
        self.BROKEN_MEDIA_PURGE_SECRET: str = os.getenv("BROKEN_MEDIA_PURGE_SECRET", "").strip()
        # NanoAI hosted chat auto-login: chỉ dùng server-side để ký partner customer token.
        self.NANOAI_EMBED_KEY: str = os.getenv("NANOAI_EMBED_KEY", "").strip()

        # Bunny.net — Storage Zone API + Pull Zone (ảnh). Frontend: NEXT_PUBLIC_CDN_URL nên trùng BUNNY_CDN_PUBLIC_BASE.
        self.BUNNY_STORAGE_ZONE_NAME: str = os.getenv("BUNNY_STORAGE_ZONE_NAME", "").strip()
        self.BUNNY_STORAGE_ACCESS_KEY: str = os.getenv("BUNNY_STORAGE_ACCESS_KEY", "").strip()
        self.BUNNY_CDN_PUBLIC_BASE: str = (
            os.getenv("BUNNY_CDN_PUBLIC_BASE", "").strip().rstrip("/")
            or "https://188comvn.b-cdn.net"
        )
        self.BUNNY_UPLOAD_PATH_PREFIX: str = (
            os.getenv("BUNNY_UPLOAD_PATH_PREFIX", "site").strip().strip("/") or "site"
        )
        # Logo vuông mặc định (favicon / PWA / apple-touch). AI icon sale dùng ảnh này làm gốc.
        self.APP_WEB_ICON_URL: str = os.getenv("APP_WEB_ICON_URL", "").strip()
        self.APP_WEB_ICON_PATH: str = (
            os.getenv("APP_WEB_ICON_PATH", "/site/20260502/logo_1x1_0584d3f73e4a.png").strip()
            or "/site/20260502/logo_1x1_0584d3f73e4a.png"
        )
        self.BUNNY_WEB_PUBLIC_PREFIX: str = os.getenv("BUNNY_WEB_PUBLIC_PREFIX", "").strip().strip("/")
        self.BUNNY_DELETE_ON_PRODUCT_DELETE: bool = (
            os.getenv("BUNNY_DELETE_ON_PRODUCT_DELETE", "true").strip().lower()
            not in ("0", "false", "no", "off")
        )
        self.BUNNY_DELETE_CRON_BATCH_SIZE: int = max(
            1,
            min(500, int(os.getenv("BUNNY_DELETE_CRON_BATCH_SIZE", "80") or "80")),
        )
        self.BUNNY_DELETE_MAX_ATTEMPTS: int = max(
            1,
            min(50, int(os.getenv("BUNNY_DELETE_MAX_ATTEMPTS", "8") or "8")),
        )
        # Windows dev thiếu CA: BUNNY_SSL_VERIFY=false (production nên true)
        self.BUNNY_SSL_VERIFY: bool = os.getenv("BUNNY_SSL_VERIFY", "true").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )

        # Bản địa hóa ảnh sản phẩm — Google Vision + DeepSeek + Gemini/OpenAI API + Bunny upload.
        self.IMAGE_LOCALIZATION_ENABLED: bool = os.getenv(
            "IMAGE_LOCALIZATION_ENABLED", "True"
        ).strip().lower() in ("1", "true", "yes", "on")
        self.IMAGE_LOCALIZATION_RUNTIME_DIR: str = os.getenv(
            "IMAGE_LOCALIZATION_RUNTIME_DIR",
            os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "runtime", "image_localization")),
        ).strip()
        self.IMAGE_LOCALIZATION_TOOL_DIR: str = os.getenv(
            "IMAGE_LOCALIZATION_TOOL_DIR",
            os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "services", "image_localization_tool")),
        ).strip()
        self.IMAGE_LOCALIZATION_FULL_PIPELINE_ENABLED: bool = os.getenv(
            "IMAGE_LOCALIZATION_FULL_PIPELINE_ENABLED", "True"
        ).strip().lower() in ("1", "true", "yes", "on")
        # True = chỉ gọi Gemini/GPT sinh ảnh khi job có allow_ai_image_models hoặc SP có product_info.image_localization.allow_ai_models=true
        self.IMAGE_LOCALIZATION_AI_IMAGE_EXPLICIT_ONLY: bool = os.getenv(
            "IMAGE_LOCALIZATION_AI_IMAGE_EXPLICIT_ONLY", "false"
        ).strip().lower() in ("1", "true", "yes", "on")
        # false = chỉ nhận job với allow_ai_image_models=false (OCR + DeepSeek + vẽ local); từ chối Gemini/GPT ảnh qua POST /jobs.
        self.IMAGE_LOCALIZATION_AI_IMAGE_JOBS_ALLOWED: bool = os.getenv(
            "IMAGE_LOCALIZATION_AI_IMAGE_JOBS_ALLOWED", "false"
        ).strip().lower() in ("1", "true", "yes", "on")
        self.IMAGE_LOCALIZATION_GCP_KEY_FILE: str = os.getenv(
            "IMAGE_LOCALIZATION_GCP_KEY_FILE",
            os.getenv("GOOGLE_APPLICATION_CREDENTIALS", ""),
        ).strip()
        # OCR/DeepSeek: báo lỗi sau N vòng chờ chậm để job không chạy treo khi hết quota/tiền hoặc service lỗi.
        _ocr_slow_raw = os.getenv("IMAGE_LOCALIZATION_OCR_MAX_SLOW_WAITS", "1").strip()
        self.IMAGE_LOCALIZATION_OCR_MAX_SLOW_WAITS: int = int(_ocr_slow_raw) if _ocr_slow_raw.isdigit() else 1
        self.IMAGE_LOCALIZATION_BATCH_SIZE: int = int(os.getenv("IMAGE_LOCALIZATION_BATCH_SIZE", "10") or "10")
        # Ghép dọc nhiều ảnh/batch: tổng width×height tối đa (Vision OCR ≤75MP; mặc định 70MP an toàn).
        self.IMAGE_LOCALIZATION_MERGE_MAX_PIXELS: int = int(
            os.getenv("IMAGE_LOCALIZATION_MERGE_MAX_PIXELS", "70000000") or "70000000"
        )
        # 0 = một job chạy lần lượt hết SP pending (theo id); N>0 = mỗi job tối đa N SP.
        # Nhiều job song song vẫn không trùng product_id nhờ claim processing trong DB.
        self.IMAGE_LOCALIZATION_BATCH_LIMIT: int = int(os.getenv("IMAGE_LOCALIZATION_BATCH_LIMIT", "0") or "0")
        self.IMAGE_LOCALIZATION_JOB_RESUME_ON_STARTUP: bool = os.getenv(
            "IMAGE_LOCALIZATION_JOB_RESUME_ON_STARTUP", "true"
        ).strip().lower() in ("1", "true", "yes", "on")
        # false = OCR không chạy trong uvicorn. Process 188-imgloc-worker nhận job queued.
        self.IMAGE_LOCALIZATION_EMBEDDED_IN_API: bool = os.getenv(
            "IMAGE_LOCALIZATION_EMBEDDED_IN_API", "false"
        ).strip().lower() in ("1", "true", "yes", "on")
        # Chặn vòng OOM: không auto-resume khi RAM trống thấp / resume quá nhiều lần.
        self.IMAGE_LOCALIZATION_RESUME_MIN_AVAILABLE_MB: int = int(
            os.getenv("IMAGE_LOCALIZATION_RESUME_MIN_AVAILABLE_MB", "2000") or "2000"
        )
        self.IMAGE_LOCALIZATION_MAX_AUTO_RESUME_COUNT: int = int(
            os.getenv("IMAGE_LOCALIZATION_MAX_AUTO_RESUME_COUNT", "6") or "6"
        )
        self.IMAGE_LOCALIZATION_JOB_ORPHAN_CHECK_SECONDS: int = int(
            os.getenv("IMAGE_LOCALIZATION_JOB_ORPHAN_CHECK_SECONDS", "180") or "180"
        )
        # Không heartbeat/updated_at trong khoảng này → coi worker treo, kill rồi resume.
        self.IMAGE_LOCALIZATION_JOB_STALL_SECONDS: int = int(
            os.getenv("IMAGE_LOCALIZATION_JOB_STALL_SECONDS", "1200") or "1200"
        )
        # Giới hạn địa chỉ ảo worker subprocess (MB). 0 = tắt. Tránh 1 job ảnh phình >RAM VPS.
        # File backend/.env thắng biến PM2 cũ (2500 còn sót sau khi file đã là 4000).
        self.IMAGE_LOCALIZATION_WORKER_MAX_AS_MB: int = resolve_image_localization_worker_max_as_mb(
            _backend_root / ".env",
            _backend_root / ".env.local",
            process_value=os.getenv("IMAGE_LOCALIZATION_WORKER_MAX_AS_MB"),
        )
        self.IMAGE_LOCALIZATION_MAX_IMAGES_PER_PRODUCT: int = int(
            os.getenv("IMAGE_LOCALIZATION_MAX_IMAGES_PER_PRODUCT", "80") or "80"
        )
        self.IMAGE_LOCALIZATION_TEMP_CLEANUP_MAX_AGE_HOURS: float = float(
            os.getenv("IMAGE_LOCALIZATION_TEMP_CLEANUP_MAX_AGE_HOURS", "1") or "1"
        )
        self.IMAGE_LOCALIZATION_TEMP_CLEANUP_SCHEDULER_ENABLED: bool = os.getenv(
            "IMAGE_LOCALIZATION_TEMP_CLEANUP_SCHEDULER_ENABLED", "true"
        ).strip().lower() in ("1", "true", "yes", "on")
        self.IMAGE_LOCALIZATION_TEMP_CLEANUP_INTERVAL_MINUTES: float = float(
            os.getenv("IMAGE_LOCALIZATION_TEMP_CLEANUP_INTERVAL_MINUTES", "10") or "10"
        )
        # Van an toàn dung lượng đĩa runtime ảnh (MB).
        # warn: chỉ cảnh báo log; stop: dọn khẩn + dừng job nếu vẫn thiếu.
        self.IMAGE_LOCALIZATION_DISK_WARN_BELOW_MB: int = int(
            os.getenv("IMAGE_LOCALIZATION_DISK_WARN_BELOW_MB", "4096") or "4096"
        )
        self.IMAGE_LOCALIZATION_DISK_STOP_BELOW_MB: int = int(
            os.getenv("IMAGE_LOCALIZATION_DISK_STOP_BELOW_MB", "2048") or "2048"
        )
        # Logo dán lên ảnh đã bản địa hóa trước khi PUT lên Bunny (mặc định: logo188.png ở root repo).
        _repo_root_logo188 = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", "..", "..", "logo188.png")
        )
        self.IMAGE_LOCALIZATION_BRAND_LOGO_ENABLED: bool = os.getenv(
            "IMAGE_LOCALIZATION_BRAND_LOGO_ENABLED", "true"
        ).strip().lower() in ("1", "true", "yes", "on")
        self.IMAGE_LOCALIZATION_BRAND_LOGO_PATH: str = (
            os.getenv("IMAGE_LOCALIZATION_BRAND_LOGO_PATH", _repo_root_logo188).strip()
        )
        _lw_frac = os.getenv("IMAGE_LOCALIZATION_BRAND_LOGO_MAX_WIDTH_FRAC", "0.22").strip()
        try:
            self.IMAGE_LOCALIZATION_BRAND_LOGO_MAX_WIDTH_FRAC = float(_lw_frac)
        except ValueError:
            self.IMAGE_LOCALIZATION_BRAND_LOGO_MAX_WIDTH_FRAC = 0.22
        _lm = os.getenv("IMAGE_LOCALIZATION_BRAND_LOGO_MARGIN_FRAC", "0.012").strip()
        try:
            self.IMAGE_LOCALIZATION_BRAND_LOGO_MARGIN_FRAC = float(_lm)
        except ValueError:
            self.IMAGE_LOCALIZATION_BRAND_LOGO_MARGIN_FRAC = 0.012
        # Ảnh đăng Bunny sau bản địa hóa / import: luôn JPEG (tránh WebP mềm chi tiết); 70–100.
        _ojq = os.getenv("IMAGE_LOCALIZATION_OUTPUT_JPEG_QUALITY", "95").strip()
        try:
            _q = int(_ojq)
            self.IMAGE_LOCALIZATION_OUTPUT_JPEG_QUALITY = max(70, min(100, _q))
        except ValueError:
            self.IMAGE_LOCALIZATION_OUTPUT_JPEG_QUALITY = 95
        # Gemini cho bản địa hóa ảnh: api (GEMINI_API_KEY + model sinh/sửa ảnh) hoặc openai (GPT Image).
        _ilm = os.getenv("IMAGE_LOCALIZATION_GEMINI_MODE", "api").strip().lower()
        if _ilm == "web":
            _ilm = "api"
        self.IMAGE_LOCALIZATION_GEMINI_MODE: str = _ilm if _ilm in ("api", "openai") else "api"
        self.IMAGE_LOCALIZATION_GEMINI_IMAGE_MODEL: str = (
            os.getenv("IMAGE_LOCALIZATION_GEMINI_IMAGE_MODEL", "gemini-3-pro-image-preview").strip()
            or "gemini-3-pro-image-preview"
        )
        self.IMAGE_LOCALIZATION_GEMINI_API_TIMEOUT_SEC: int = int(
            os.getenv("IMAGE_LOCALIZATION_GEMINI_API_TIMEOUT_SEC", "300") or "300"
        )
        self.IMAGE_LOCALIZATION_GEMINI_FLEX_TIMEOUT_SEC: int = int(
            os.getenv("IMAGE_LOCALIZATION_GEMINI_FLEX_TIMEOUT_SEC", "900") or "900"
        )
        self.IMAGE_LOCALIZATION_OPENAI_IMAGE_MODEL: str = (
            os.getenv("IMAGE_LOCALIZATION_OPENAI_IMAGE_MODEL", "gpt-image-2").strip() or "gpt-image-2"
        )
        self.IMAGE_LOCALIZATION_OPENAI_IMAGE_TIMEOUT_SEC: int = int(
            os.getenv("IMAGE_LOCALIZATION_OPENAI_IMAGE_TIMEOUT_SEC", "300") or "300"
        )
        # Khi job không truyền gemini_image_size — ép 2K hoặc 4K (.env chỉ nhận 2K | 4K).
        _gdef = os.getenv("IMAGE_LOCALIZATION_GEMINI_API_DEFAULT_IMAGE_SIZE", "2K").strip().upper().replace(" ", "")
        self.IMAGE_LOCALIZATION_GEMINI_API_DEFAULT_IMAGE_SIZE: str = _gdef if _gdef in ("2K", "4K") else "2K"
        _odef = (
            os.getenv("IMAGE_LOCALIZATION_OPENAI_DEFAULT_IMAGE_QUALITY", "high").strip().lower()
            or "high"
        )
        self.IMAGE_LOCALIZATION_OPENAI_DEFAULT_IMAGE_QUALITY: str = (
            _odef if _odef in ("high", "auto") else "high"
        )
        # Vẽ local: sau khi dịch, ước lượng bbox chữ mới có đè nhau không.
        # Để trống / off = không bỏ bước vẽ (luôn dịch + inpaint + vẽ — mặc định mới).
        # Đặt số 0.01–0.99: chỉ giữ ảnh gốc nếu max(intersection/min_area) vượt ngưỡng (hành vi cũ ~0.01 rất nhạy).
        _lo_abort = os.getenv("IMAGE_LOCALIZATION_LOCAL_OVERLAP_ABORT_THRESHOLD", "").strip().lower()
        if _lo_abort in ("", "off", "false", "none", "disabled"):
            self.IMAGE_LOCALIZATION_LOCAL_OVERLAP_ABORT_THRESHOLD: Optional[float] = None
        else:
            try:
                self.IMAGE_LOCALIZATION_LOCAL_OVERLAP_ABORT_THRESHOLD = float(_lo_abort)
            except ValueError:
                self.IMAGE_LOCALIZATION_LOCAL_OVERLAP_ABORT_THRESHOLD = None

        # Chỉ gọi DeepSeek trong job bản địa hóa khi ngoài giờ cao điểm (giá ×2 theo lịch DeepSeek UTC).
        self.IMAGE_LOCALIZATION_DEEPSEEK_OFF_PEAK_ONLY: bool = os.getenv(
            "IMAGE_LOCALIZATION_DEEPSEEK_OFF_PEAK_ONLY", "false"
        ).strip().lower() in ("1", "true", "yes", "on")

        # Tự động tạo & chạy job bản địa hóa khi có sản phẩm pending; có lỗi gửi email báo admin.
        self.IMAGE_LOCALIZATION_AUTO_RUN_ENABLED: bool = os.getenv(
            "IMAGE_LOCALIZATION_AUTO_RUN_ENABLED", "true"
        ).strip().lower() in ("1", "true", "yes", "on")
        self.IMAGE_LOCALIZATION_AUTO_SCAN_INTERVAL_SECONDS: int = max(
            10,
            int(os.getenv("IMAGE_LOCALIZATION_AUTO_SCAN_INTERVAL_SECONDS", "30") or "30"),
        )
        self.IMAGE_LOCALIZATION_AUTO_LANGUAGE: str = (
            os.getenv("IMAGE_LOCALIZATION_AUTO_LANGUAGE", "vi").strip().lower() or "vi"
        )
        self.IMAGE_LOCALIZATION_AUTO_ERROR_COOLDOWN_SECONDS: int = max(
            0,
            int(os.getenv("IMAGE_LOCALIZATION_AUTO_ERROR_COOLDOWN_SECONDS", "1800") or "1800"),
        )
        self.IMAGE_LOCALIZATION_AUTO_CANCEL_COOLDOWN_SECONDS: int = max(
            0,
            int(os.getenv("IMAGE_LOCALIZATION_AUTO_CANCEL_COOLDOWN_SECONDS", "1800") or "1800"),
        )
        self.IMAGE_LOCALIZATION_AUTO_MAX_CONSECUTIVE_ERRORS: int = max(
            1,
            int(os.getenv("IMAGE_LOCALIZATION_AUTO_MAX_CONSECUTIVE_ERRORS", "2") or "2"),
        )
        self.IMAGE_LOCALIZATION_ERROR_ALERT_ENABLED: bool = os.getenv(
            "IMAGE_LOCALIZATION_ERROR_ALERT_ENABLED", "true"
        ).strip().lower() in ("1", "true", "yes", "on")
        self.IMAGE_LOCALIZATION_ERROR_ALERT_COOLDOWN_SECONDS: int = max(
            0,
            int(os.getenv("IMAGE_LOCALIZATION_ERROR_ALERT_COOLDOWN_SECONDS", "1800") or "1800"),
        )
        self.IMAGE_LOCALIZATION_ALERT_EMAILS: List[str] = [
            x.strip().lower()
            for x in os.getenv("IMAGE_LOCALIZATION_ALERT_EMAILS", "").split(",")
            if x.strip() and "@" in x
        ]

        # Scrape Playwright (Vipomall, PandaMall, 1688, kiểm tra tồn kho) — một bộ cookie JSON trên server.
        self.PANDAMALL_USERNAME: str = os.getenv("PANDAMALL_USERNAME", "").strip()
        self.PANDAMALL_PASSWORD: str = os.getenv("PANDAMALL_PASSWORD", "").strip()
        self.IMPORT_SCRAPER_COOKIE_JSON: str = (
            os.getenv("IMPORT_SCRAPER_COOKIE_JSON", "").strip()
            or os.getenv("IMPORT_1688_COOKIE_JSON", "").strip()
        )
        self.IMPORT_SCRAPER_COOKIE_FILE: str = (
            os.getenv("IMPORT_SCRAPER_COOKIE_FILE", "").strip()
            or os.getenv("IMPORT_1688_COOKIE_FILE", "").strip()
        )
        # 1688 import — Playwright dùng cookie đăng nhập để đọc trang detail ổn định hơn request thường.
        self.IMPORT_1688_ENABLED: bool = os.getenv("IMPORT_1688_ENABLED", "True").strip().lower() in ("1", "true", "yes")
        self.IMPORT_1688_COOKIE_JSON: str = self.IMPORT_SCRAPER_COOKIE_JSON
        self.IMPORT_1688_COOKIE_FILE: str = self.IMPORT_SCRAPER_COOKIE_FILE
        self.IMPORT_1688_TIMEOUT_MS: int = int(os.getenv("IMPORT_1688_TIMEOUT_MS", "45000"))
        self.IMPORT_1688_USER_AGENT: str = (
            os.getenv("IMPORT_1688_USER_AGENT", "").strip()
            or "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "KHTML, like Gecko Chrome/124.0.0.0 Safari/537.36"
        )
        self.IMPORT_1688_MAX_IMAGES: int = int(os.getenv("IMPORT_1688_MAX_IMAGES", "24"))
        self.IMPORT_1688_DOWNLOAD_IMAGES: bool = os.getenv("IMPORT_1688_DOWNLOAD_IMAGES", "True").strip().lower() in ("1", "true", "yes")
        # Kiểm tra tồn kho nguồn: hàng chờ vẫn ghi DB khi ENABLED.
        # Chromium không chạy trong 188-api trên VPS: SOURCE_STOCK_CHECK_RUN_DAEMON=false
        # và process PM2 188-stock-worker đặt RUN_DAEMON=true.
        self.SOURCE_STOCK_CHECK_ENABLED: bool = os.getenv(
            "SOURCE_STOCK_CHECK_ENABLED", "True"
        ).strip().lower() in ("1", "true", "yes", "on")
        self.SOURCE_STOCK_CHECK_RUN_DAEMON: bool = os.getenv(
            "SOURCE_STOCK_CHECK_RUN_DAEMON", "True"
        ).strip().lower() in ("1", "true", "yes", "on")
        self.SOURCE_STOCK_CHECK_INTERVAL_SECONDS: int = max(
            10,
            int(os.getenv("SOURCE_STOCK_CHECK_INTERVAL_SECONDS", "60") or "60"),
        )
        self.SOURCE_STOCK_CHECK_INTERVAL_JITTER_SECONDS: int = max(
            0,
            int(os.getenv("SOURCE_STOCK_CHECK_INTERVAL_JITTER_SECONDS", "5") or "5"),
        )
        self.SOURCE_STOCK_CHECK_STALE_MINUTES: int = max(
            1,
            int(os.getenv("SOURCE_STOCK_CHECK_STALE_MINUTES", "360") or "360"),
        )
        self.SOURCE_STOCK_CHECK_ERROR_RETRY_MINUTES: int = max(
            1,
            int(os.getenv("SOURCE_STOCK_CHECK_ERROR_RETRY_MINUTES", "30") or "30"),
        )
        self.SOURCE_STOCK_CHECK_PAGEVIEW_MIN_INTERVAL_SECONDS: int = max(
            5,
            int(os.getenv("SOURCE_STOCK_CHECK_PAGEVIEW_MIN_INTERVAL_SECONDS", "300") or "300"),
        )
        self.SOURCE_STOCK_CHECK_PLAYWRIGHT_TIMEOUT_MS: int = int(
            os.getenv("SOURCE_STOCK_CHECK_PLAYWRIGHT_TIMEOUT_MS", str(self.IMPORT_1688_TIMEOUT_MS)) or str(self.IMPORT_1688_TIMEOUT_MS)
        )
        self.SOURCE_STOCK_CHECK_HEADLESS: bool = os.getenv(
            "SOURCE_STOCK_CHECK_HEADLESS", "True"
        ).strip().lower() not in ("0", "false", "no", "off")
        # Tra EMS nền sau import file gui ems + cron hàng ngày.
        self.EMS_TRACKING_REFRESH_ENABLED: bool = os.getenv(
            "EMS_TRACKING_REFRESH_ENABLED", "True"
        ).strip().lower() not in ("0", "false", "no", "off")
        self.EMS_TRACKING_REFRESH_DELAY_SECONDS: float = max(
            0.2,
            float(os.getenv("EMS_TRACKING_REFRESH_DELAY_SECONDS", "0.6") or "0.6"),
        )
        self.EMS_TRACKING_DAILY_BATCH_LIMIT: int = max(
            1,
            int(os.getenv("EMS_TRACKING_DAILY_BATCH_LIMIT", "400") or "400"),
        )
        # Fallback scheduler nội bộ: tự enqueue tra EMS định kỳ ngay trong backend process
        # (để vẫn chạy mượt khi chưa cấu hình cron ngoài hoặc CRON_SECRET).
        self.EMS_TRACKING_INTERNAL_SCHEDULER_ENABLED: bool = os.getenv(
            "EMS_TRACKING_INTERNAL_SCHEDULER_ENABLED", "True"
        ).strip().lower() not in ("0", "false", "no", "off")
        self.EMS_TRACKING_INTERNAL_INTERVAL_MINUTES: int = max(
            5,
            int(os.getenv("EMS_TRACKING_INTERNAL_INTERVAL_MINUTES", "30") or "30"),
        )
        self.EMS_SHIPPING_NOTIFY_ENABLED: bool = os.getenv(
            "EMS_SHIPPING_NOTIFY_ENABLED", "True"
        ).strip().lower() not in ("0", "false", "no", "off")
        self.ORDER_SHIPPER_NOTIFY_ENABLED: bool = os.getenv(
            "ORDER_SHIPPER_NOTIFY_ENABLED", "True"
        ).strip().lower() not in ("0", "false", "no", "off")
        # Mail nhắc đánh giá: đơn đã giao 3–7 ngày, còn sản phẩm chưa review.
        self.REVIEW_REMINDER_ENABLED: bool = os.getenv(
            "REVIEW_REMINDER_ENABLED", "True"
        ).strip().lower() not in ("0", "false", "no", "off")
        self.REVIEW_REMINDER_MIN_DAYS: int = max(
            1,
            int(os.getenv("REVIEW_REMINDER_MIN_DAYS", "3") or "3"),
        )
        self.REVIEW_REMINDER_MAX_DAYS: int = max(
            self.REVIEW_REMINDER_MIN_DAYS,
            int(os.getenv("REVIEW_REMINDER_MAX_DAYS", "7") or "7"),
        )
        self.REVIEW_REMINDER_BATCH_SIZE: int = max(
            1,
            int(os.getenv("REVIEW_REMINDER_BATCH_SIZE", "40") or "40"),
        )
        self.REVIEW_REMINDER_INTERNAL_SCHEDULER_ENABLED: bool = os.getenv(
            "REVIEW_REMINDER_INTERNAL_SCHEDULER_ENABLED", "True"
        ).strip().lower() not in ("0", "false", "no", "off")
        self.REVIEW_REMINDER_INTERNAL_INTERVAL_HOURS: int = max(
            1,
            int(os.getenv("REVIEW_REMINDER_INTERNAL_INTERVAL_HOURS", "6") or "6"),
        )
        self.EMS_TRACKING_STALE_HOURS: int = max(
            1,
            int(os.getenv("EMS_TRACKING_STALE_HOURS", "24") or "24"),
        )
        # Admin Kiểm tra nguồn (DB): sau khi chạy một SP, không chọn lại cho đến khi qua N ngày (queue vòng tròn).
        self.ADMIN_SOURCE_BATCH_SCAN_COOLDOWN_DAYS: int = max(
            1,
            int(os.getenv("ADMIN_SOURCE_BATCH_SCAN_COOLDOWN_DAYS", "30") or "30"),
        )
        # Cửa sổ «có khách xem PDP» (user_product_views / guest_product_views) để nhận là SP traffic.
        self.ADMIN_SOURCE_BATCH_TRAFFIC_VIEW_WINDOW_DAYS: int = max(
            1,
            int(os.getenv("ADMIN_SOURCE_BATCH_TRAFFIC_VIEW_WINDOW_DAYS", "30") or "30"),
        )
        # Ladipage 1 SP theo traffic: chỉ sinh khi khách xem PDP (worker nền), không bootstrap cả catalog.
        self.LADIPAGE_ON_VIEW_ENABLED: bool = os.getenv(
            "LADIPAGE_ON_VIEW_ENABLED", "True"
        ).strip().lower() in ("1", "true", "yes", "on")
        self.LADIPAGE_ON_VIEW_PUBLISH: bool = os.getenv(
            "LADIPAGE_ON_VIEW_PUBLISH", "True"
        ).strip().lower() in ("1", "true", "yes", "on")
        self.LADIPAGE_ON_VIEW_WORKER_INTERVAL_SECONDS: int = max(
            5,
            int(os.getenv("LADIPAGE_ON_VIEW_WORKER_INTERVAL_SECONDS", "15") or "15"),
        )
        self.LADIPAGE_ON_VIEW_SLEEP_BETWEEN_JOBS: float = max(
            0.0,
            float(os.getenv("LADIPAGE_ON_VIEW_SLEEP_BETWEEN_JOBS", "0.35") or "0.35"),
        )
        self.LADIPAGE_ON_VIEW_SCAN_INTERVAL_SECONDS: int = max(
            60,
            int(os.getenv("LADIPAGE_ON_VIEW_SCAN_INTERVAL_SECONDS", "900") or "900"),
        )
        self.LADIPAGE_ON_VIEW_SCAN_BATCH_SIZE: int = max(
            1,
            int(os.getenv("LADIPAGE_ON_VIEW_SCAN_BATCH_SIZE", "15") or "15"),
        )
        self.LADIPAGE_ON_VIEW_TRAFFIC_WINDOW_DAYS: int = max(
            1,
            int(
                os.getenv(
                    "LADIPAGE_ON_VIEW_TRAFFIC_WINDOW_DAYS",
                    os.getenv("ADMIN_SOURCE_BATCH_TRAFFIC_VIEW_WINDOW_DAYS", "30"),
                )
                or "30"
            ),
        )
        # SP được coi traffic: nếu đã có admin_source_batch_scanned_at trong N ngày gần → không đưa vào hàng chờ.
        self.ADMIN_SOURCE_BATCH_TRAFFIC_CHECK_GAP_DAYS: int = max(
            1,
            int(os.getenv("ADMIN_SOURCE_BATCH_TRAFFIC_CHECK_GAP_DAYS", "30") or "30"),
        )
        # Sau restart API: tự quét file meta import_batches/*.json và nối chạy tiếp link chưa xong (default tắt).
        self.IMPORT_1688_BATCH_RESUME_ON_STARTUP: bool = os.getenv(
            "IMPORT_1688_BATCH_RESUME_ON_STARTUP", ""
        ).strip().lower() in ("1", "true", "yes")
        # Parse thẻ Taobao / listing queue: sau restart API tự «Tiếp tục» đợt đang chạy (không resume nếu admin đã Tạm dừng).
        self.LISTING_IMPORT_QUEUE_RESUME_ON_STARTUP: bool = os.getenv(
            "LISTING_IMPORT_QUEUE_RESUME_ON_STARTUP", "true"
        ).strip().lower() in ("1", "true", "yes")
        _import_batch_delay_raw = os.getenv(
            "IMPORT_1688_BATCH_INTER_JOB_DELAY_SECONDS", "0"
        ).strip()
        try:
            _import_batch_delay = float(_import_batch_delay_raw or "0")
        except ValueError:
            _import_batch_delay = 0.0
        # Delay giữa từng job trong batch import link: mặc định 0 để không chậm hàng đợi.
        # Có thể tăng (vd. 0.2 - 1.0s) khi cần giảm tải CPU/network trên VPS nhỏ.
        self.IMPORT_1688_BATCH_INTER_JOB_DELAY_SECONDS: float = max(0.0, _import_batch_delay)
        # CN¥ listing → Excel batch / quy đổi Giá Tệ: VNĐ/CN¥ (mặc định khớp frontend parse HTML listing `3580`).
        _listing_cny_rate = os.getenv("LISTING_IMPORT_VND_PER_CNY", "3580").strip().replace(",", ".")
        try:
            self.LISTING_IMPORT_VND_PER_CNY: float = float(_listing_cny_rate)
            if not (math.isfinite(self.LISTING_IMPORT_VND_PER_CNY) and self.LISTING_IMPORT_VND_PER_CNY > 0):
                raise ValueError
        except ValueError:
            self.LISTING_IMPORT_VND_PER_CNY = 3580.0

        # Feed TSV Google Merchant Center — GET /api/v1/import-export/export/merchant-center-feed.tsv (công khai)
        self.MERCHANT_FEED_CURRENCY: str = os.getenv("MERCHANT_FEED_CURRENCY", "VND").strip() or "VND"
        _merch_feed_img_base = os.getenv("MERCHANT_FEED_IMAGE_BASE_URL", "").strip().rstrip("/")
        self.MERCHANT_FEED_IMAGE_BASE_URL: str = _merch_feed_img_base or self.BUNNY_CDN_PUBLIC_BASE
        # Chiết khấu tự động Google Shopping — JWT pv2 + feed auto_pricing_min_price / COGS
        self.GOOGLE_MERCHANT_CENTER_ID: str = os.getenv("GOOGLE_MERCHANT_CENTER_ID", "").strip()
        _gad_en = (os.getenv("GOOGLE_AUTOMATED_DISCOUNT_ENABLED") or "true").strip().lower()
        self.GOOGLE_AUTOMATED_DISCOUNT_ENABLED: bool = _gad_en not in (
            "0",
            "false",
            "no",
            "off",
            "disabled",
        )
        _gad_feed = (os.getenv("GOOGLE_AUTOMATED_DISCOUNT_FEED_AUTO_OPT_IN") or "true").strip().lower()
        self.GOOGLE_AUTOMATED_DISCOUNT_FEED_AUTO_OPT_IN: bool = _gad_feed not in (
            "0",
            "false",
            "no",
            "off",
            "disabled",
        )
        try:
            self.GOOGLE_AUTOMATED_DISCOUNT_DEFAULT_COGS_PERCENT: float = float(
                os.getenv("GOOGLE_AUTOMATED_DISCOUNT_DEFAULT_COGS_PERCENT", "65") or "65"
            )
        except ValueError:
            self.GOOGLE_AUTOMATED_DISCOUNT_DEFAULT_COGS_PERCENT = 65.0
        try:
            self.GOOGLE_AUTOMATED_DISCOUNT_DEFAULT_MIN_PRICE_PERCENT: float = float(
                os.getenv("GOOGLE_AUTOMATED_DISCOUNT_DEFAULT_MIN_PRICE_PERCENT", "95") or "95"
            )
        except ValueError:
            self.GOOGLE_AUTOMATED_DISCOUNT_DEFAULT_MIN_PRICE_PERCENT = 95.0
        self.GOOGLE_AUTOMATED_DISCOUNT_DEFAULT_COGS_PERCENT = max(
            5.0, min(95.0, self.GOOGLE_AUTOMATED_DISCOUNT_DEFAULT_COGS_PERCENT)
        )
        self.GOOGLE_AUTOMATED_DISCOUNT_DEFAULT_MIN_PRICE_PERCENT = max(
            5.0, min(95.0, self.GOOGLE_AUTOMATED_DISCOUNT_DEFAULT_MIN_PRICE_PERCENT)
        )
        # Feed Meta catalogue (fb_product_category phải thuộc taxonomy Meta — đổi theo ngành hàng thật)
        self.META_FEED_FB_PRODUCT_CATEGORY: str = (
            os.getenv("META_FEED_FB_PRODUCT_CATEGORY", "").strip()
            or "Apparel & Accessories"
        )
        # Dùng chung làm fallback google_product_category nếu không map từng SKU (trống = dùng breadcrumb category trong DB)
        self.CATALOG_FEED_DEFAULT_GOOGLE_PRODUCT_CATEGORY: str = (
            os.getenv("CATALOG_FEED_DEFAULT_GOOGLE_PRODUCT_CATEGORY", "").strip()
        )

        # Chương trình sale cho feed catalogue: giá sale = giá gốc × (1 - %), không cần cột/import
        # Bật: CATALOG_SALE_ACTIVE=true + CATALOG_SALE_DISCOUNT_PERCENT>0. Tuỳ chọn khung ngày YYYY-MM-DD.
        self.CATALOG_SALE_ACTIVE: bool = os.getenv("CATALOG_SALE_ACTIVE", "").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
        _cs_pct = os.getenv("CATALOG_SALE_DISCOUNT_PERCENT", "0").strip()
        try:
            self.CATALOG_SALE_DISCOUNT_PERCENT: float = float(_cs_pct) if _cs_pct else 0.0
        except ValueError:
            self.CATALOG_SALE_DISCOUNT_PERCENT = 0.0
        self.CATALOG_SALE_START: str = os.getenv("CATALOG_SALE_START", "").strip()
        self.CATALOG_SALE_END: str = os.getenv("CATALOG_SALE_END", "").strip()

        # Affiliate / ví thưởng (% trên giá SP sau giảm giá, không tính phí ship)
        _aff_pct = os.getenv("AFFILIATE_COMMISSION_PERCENT", "10").strip()
        try:
            self.AFFILIATE_COMMISSION_PERCENT: float = float(_aff_pct) if _aff_pct else 10.0
        except ValueError:
            self.AFFILIATE_COMMISSION_PERCENT = 10.0
        self.AFFILIATE_MIN_WITHDRAWAL: int = int(os.getenv("AFFILIATE_MIN_WITHDRAWAL", "100000"))
        self.AFFILIATE_REF_COOKIE_DAYS: int = int(os.getenv("AFFILIATE_REF_COOKIE_DAYS", "30"))

        self.EMAIL_TRUSTED_DEVICE_DAYS: int = int(os.getenv("EMAIL_TRUSTED_DEVICE_DAYS", "30"))
        self.EMAIL_AUTH_RL_EMAIL_PER_MINUTE: int = int(os.getenv("EMAIL_AUTH_RL_EMAIL_PER_MINUTE", "5"))
        self.EMAIL_AUTH_RL_IP_PER_MINUTE: int = int(os.getenv("EMAIL_AUTH_RL_IP_PER_MINUTE", "40"))
        self.REFRESH_TOKEN_EXPIRE_DAYS: int = int(os.getenv("REFRESH_TOKEN_EXPIRE_DAYS", "30"))
        self.PASSWORD_RESET_TOKEN_EXPIRE_HOURS: int = int(os.getenv("PASSWORD_RESET_TOKEN_EXPIRE_HOURS", "24"))
        # Web Push (PWA) — tạo: npx web-push generate-vapid-keys
        self.VAPID_PUBLIC_KEY: str = os.getenv("VAPID_PUBLIC_KEY", "").strip()
        self.VAPID_PRIVATE_KEY: str = os.getenv("VAPID_PRIVATE_KEY", "").strip().replace("\\n", "\n")
        self.VAPID_CLAIM_EMAIL: str = os.getenv("VAPID_CLAIM_EMAIL", "mailto:noreply@188.com.vn").strip()

        # ========================
        # OTP CONFIGURATION
        # ========================
        self.OTP_EXPIRE_MINUTES: int = int(os.getenv("OTP_EXPIRE_MINUTES", "10"))
        self.OTP_LENGTH: int = int(os.getenv("OTP_LENGTH", "6"))
        self.OTP_MAX_RETRIES: int = int(os.getenv("OTP_MAX_RETRIES", "3"))
        self.OTP_RESEND_DELAY_SECONDS: int = int(os.getenv("OTP_RESEND_DELAY_SECONDS", "60"))
        self.OTP_DAILY_LIMIT: int = int(os.getenv("OTP_DAILY_LIMIT", "5"))
        
        # OTP Provider Priority (firebase, zalo, console)
        self.OTP_PRIMARY_PROVIDER: str = os.getenv("OTP_PRIMARY_PROVIDER", "firebase")
        self.OTP_FALLBACK_ENABLED: bool = os.getenv("OTP_FALLBACK_ENABLED", "True").lower() == "true"
        self.OTP_SIMULATION_MODE: bool = os.getenv("OTP_SIMULATION_MODE", "False").lower() == "true"
        
        # ========================
        # ZALO OTP CONFIGURATION
        # Secret chỉ từ môi trường. Không đặt access token / refresh token trong source.
        # ========================
        self.ZALO_OA_ID: str = os.getenv("ZALO_OA_ID", "1714121106420519241")
        self.ZALO_OA_SECRET: str = os.getenv("ZALO_OA_SECRET", "").strip()
        self.ZALO_OA_ACCESS_TOKEN: str = os.getenv("ZALO_OA_ACCESS_TOKEN", "").strip()
        self.ZALO_REFRESH_TOKEN: str = os.getenv("ZALO_REFRESH_TOKEN", "").strip()
        self.ZALO_API_BASE_URL: str = os.getenv("ZALO_API_BASE_URL", "https://openapi.zalo.me/v3.0/oa")
        
        # Zalo Template IDs for different purposes
        self.ZALO_TEMPLATE_REGISTER: str = os.getenv("ZALO_TEMPLATE_REGISTER", "304254")
        self.ZALO_TEMPLATE_RESET_PASSWORD: str = os.getenv("ZALO_TEMPLATE_RESET_PASSWORD", "304255")
        self.ZALO_TEMPLATE_VERIFY_PHONE: str = os.getenv("ZALO_TEMPLATE_VERIFY_PHONE", "304256")
        self.ZALO_TEMPLATE_LOGIN: str = os.getenv("ZALO_TEMPLATE_LOGIN", "304257")
        
        # ========================
        # FIREBASE CONFIGURATION - FIXED WITH TOKEN_URI
        # ========================
        self.FIREBASE_PROJECT_ID: str = os.getenv("FIREBASE_PROJECT_ID", "comvn-320603")
        self.FIREBASE_PRIVATE_KEY: str = os.getenv("FIREBASE_PRIVATE_KEY", "").replace("\\n", "\n").strip()
        self.FIREBASE_CLIENT_EMAIL: str = os.getenv("FIREBASE_CLIENT_EMAIL", "firebase-adminsdk-t34so@comvn-320603.iam.gserviceaccount.com")
        self.FIREBASE_TOKEN_URI: str = os.getenv("FIREBASE_TOKEN_URI", "https://oauth2.googleapis.com/token")
        self.FIREBASE_DATABASE_URL: str = os.getenv("FIREBASE_DATABASE_URL", "https://comvn-320603.firebaseio.com")
        
        # Firebase Web App Config (for frontend)
        self.FIREBASE_API_KEY: str = os.getenv("FIREBASE_API_KEY", "").strip()
        self.FIREBASE_AUTH_DOMAIN: str = os.getenv("FIREBASE_AUTH_DOMAIN", "comvn-320603.firebaseapp.com")
        self.FIREBASE_STORAGE_BUCKET: str = os.getenv("FIREBASE_STORAGE_BUCKET", "comvn-320603.firebasestorage.app")
        self.FIREBASE_MESSAGING_SENDER_ID: str = os.getenv("FIREBASE_MESSAGING_SENDER_ID", "746017912204")
        self.FIREBASE_APP_ID: str = os.getenv("FIREBASE_APP_ID", "1:746017912204:web:93f5196ffd202205b692a9")
        # Fallback OTP: URL webhook (Cloud Function) nhận POST { "phone", "otp" }. Để trống = log OTP ra console.
        self.FIREBASE_OTP_WEBHOOK_URL: str = os.getenv("FIREBASE_OTP_WEBHOOK_URL", "")
        
        # ========================
        # AI APIs CONFIGURATION
        # ========================
        self.DEEPSEEK_API_KEY: str = os.getenv("DEEPSEEK_API_KEY", "")
        self.DEEPSEEK_API_URL: str = os.getenv("DEEPSEEK_API_URL", "https://api.deepseek.com/v1/chat/completions")
        self.DEEPSEEK_MODEL: str = os.getenv("DEEPSEEK_MODEL", "deepseek-v4-flash")
        # URL legacy / SP đã xóa: DeepSeek tạo từ khóa → /?q= (một dòng, không JSON)
        self.LEGACY_OOS_DEEPSEEK_ENABLED: bool = os.getenv(
            "LEGACY_OOS_DEEPSEEK_ENABLED", "false"
        ).strip().lower() in ("1", "true", "yes", "on")
        # group-listing-path: bỏ quét ILIKE/COUNT slug trên ~30k SP (giữ connection DB khi tải cao).
        self.GROUP_LISTING_SKIP_SLOW_SLUG_POOL: bool = os.getenv(
            "GROUP_LISTING_SKIP_SLOW_SLUG_POOL", "true"
        ).strip().lower() in ("1", "true", "yes", "on")
        # Import từ link Vipomall/PandaMall/1688: gán danh mục 3 cấp bằng DeepSeek theo tên SP + taxonomy trong DB
        self.IMPORT_LINK_DEEPSEEK_TAXONOMY_ENABLED: bool = os.getenv(
            "IMPORT_LINK_DEEPSEEK_TAXONOMY_ENABLED", "true"
        ).strip().lower() in ("1", "true", "yes", "on")
        # Windows / proxy thiếu CA: DEEPSEEK_SSL_VERIFY=false (production VPS nên true)
        self.DEEPSEEK_SSL_VERIFY: bool = os.getenv("DEEPSEEK_SSL_VERIFY", "true").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
        self.IMPORT_LINK_DEEPSEEK_TAXONOMY_FORCE: bool = os.getenv(
            "IMPORT_LINK_DEEPSEEK_TAXONOMY_FORCE", ""
        ).strip().lower() in ("1", "true", "yes", "on")
        # Giá trị ban đầu khi chưa có hàng taxonomy_settings. Sau đó công tắc /admin/taxonomy quyết định.
        self.IMPORT_LINK_TAXONOMY_AUTO_CREATE_ENABLED: bool = os.getenv(
            "IMPORT_LINK_TAXONOMY_AUTO_CREATE_ENABLED", "true"
        ).strip().lower() in ("1", "true", "yes", "on")
        # Fallback AI khi luật từ-khóa không gán được group_rating (whitelist).
        self.IMPORT_LINK_DEEPSEEK_GROUPS_FALLBACK_ENABLED: bool = os.getenv(
            "IMPORT_LINK_DEEPSEEK_GROUPS_FALLBACK_ENABLED", "true"
        ).strip().lower() in ("1", "true", "yes", "on")
        self.IMPORT_LINK_GEMINI_GROUPS_FALLBACK_ENABLED: bool = os.getenv(
            "IMPORT_LINK_GEMINI_GROUPS_FALLBACK_ENABLED", "true"
        ).strip().lower() in ("1", "true", "yes", "on")
        self.IMPORT_LINK_GEMINI_TAXONOMY_FALLBACK_ENABLED: bool = os.getenv(
            "IMPORT_LINK_GEMINI_TAXONOMY_FALLBACK_ENABLED", "true"
        ).strip().lower() in ("1", "true", "yes", "on")
        self.IMPORT_LINK_GEMINI_IMAGE_GENDER_ENABLED: bool = os.getenv(
            "IMPORT_LINK_GEMINI_IMAGE_GENDER_ENABLED", "true"
        ).strip().lower() in ("1", "true", "yes", "on")
        self.EXCEL_VARIANT_COLORS_DEEPSEEK_TRANSLATE: bool = os.getenv(
            "EXCEL_VARIANT_COLORS_DEEPSEEK_TRANSLATE", ""
        ).strip().lower() in ("1", "true", "yes", "on")
        self.EXCEL_VARIANT_COLORS_DEEPSEEK_FORCE_ALL: bool = os.getenv(
            "EXCEL_VARIANT_COLORS_DEEPSEEK_FORCE_ALL", "false"
        ).strip().lower() in ("1", "true", "yes", "on")
        # Đổi tên từ DEEPSEEK_SEARCH_CORRECTION_ENABLED -> AI_SEARCH_CORRECTION_ENABLED cho đúng bản chất (dùng Gemini)
        # Vẫn giữ fallback đọc biến cũ để tương thích ngược
        self.AI_SEARCH_CORRECTION_ENABLED: bool = (
            os.getenv("AI_SEARCH_CORRECTION_ENABLED", "True").lower() == "true" or 
            os.getenv("DEEPSEEK_SEARCH_CORRECTION_ENABLED", "True").lower() == "true"
        )
        self.DEEPSEEK_SEARCH_CORRECTION_ENABLED = self.AI_SEARCH_CORRECTION_ENABLED  # Alias cho code cũ

        # Gemini - dùng cho SEO danh mục, sửa từ khóa, phân loại sản phẩm
        # Model mặc định: gemini-2.5-flash (2.0-flash trong .env được chuẩn hoá tự động).
        # Tham khảo khác: gemini-2.5-pro (chậm, đắt hơn), gemini-2.5-flash-lite (rẻ, ngữ cảnh ngắn).
        self.GEMINI_API_KEY: str = os.getenv("GEMINI_API_KEY", "")
        _gemini_raw = os.getenv("GEMINI_MODEL")
        _gemini_norm, _gemini_replaced = _normalize_gemini_model(_gemini_raw or "gemini-2.5-flash")
        self.GEMINI_MODEL: str = _gemini_norm
        if _gemini_replaced and (_gemini_raw or "").strip():
            _settings_logger.warning(
                "GEMINI_MODEL=%s đã được chuẩn hoá thành %s — cập nhật backend/.env để tránh cảnh báo.",
                (_gemini_raw or "").strip(),
                self.GEMINI_MODEL,
            )
        # Windows / proxy thiếu CA: GEMINI_SSL_VERIFY=false (production VPS nên true)
        self.GEMINI_SSL_VERIFY: bool = os.getenv("GEMINI_SSL_VERIFY", "true").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )

        # Category SEO: tự động duyệt mapping khi AI confidence đủ cao
        self.CATEGORY_SEO_AUTO_APPROVE: bool = os.getenv("CATEGORY_SEO_AUTO_APPROVE", "True").lower() == "true"
        self.CATEGORY_SEO_AUTO_APPROVE_MIN_CONFIDENCE: float = float(os.getenv("CATEGORY_SEO_AUTO_APPROVE_MIN_CONFIDENCE", "0.85"))
        
        # Không đặt default API key trong code - bắt buộc cấu hình qua .env khi dùng AI
        self.OPENAI_API_KEY: str = os.getenv("OPENAI_API_KEY", "")
        self.OPENAI_API_URL: str = os.getenv("OPENAI_API_URL", "https://api.openai.com/v1/chat/completions")
        self.OPENAI_MODEL: str = os.getenv("OPENAI_MODEL", "gpt-3.5-turbo")
        
        # ========================
        # SMTP / EMAIL (giống cấu hình Node/nodemailer: isSmtpConfigured = đủ 4 trường)
        # Bắt buộc gửi được: SMTP_HOST, SMTP_USER, SMTP_PASS, và 1 trong (SMTP_FROM | SENDER_EMAIL | EMAIL_FROM)
        # Tương thích tên cũ: SMTP_SERVER, SMTP_USERNAME, SMTP_PASSWORD
        # ========================
        _smtp_host = (os.getenv("SMTP_HOST", "").strip() or os.getenv("SMTP_SERVER", "").strip())
        self.SMTP_HOST: str = _smtp_host
        self.SMTP_SERVER: str = _smtp_host  # alias

        self.SMTP_PORT: int = int(os.getenv("SMTP_PORT", "587"))
        _sec_raw = os.getenv("SMTP_SECURE", "").strip().lower()
        # Giống Node: true/1 => TLS từ đầu, hoặc port 465 mặc định secure
        _env_secure = _sec_raw in ("1", "true", "yes")
        self.SMTP_SECURE: bool = _env_secure or (self.SMTP_PORT == 465)
        # Dùng SMTP_SSL thay vì STARTTLS
        self.SMTP_USE_IMPLICIT_SSL: bool = (self.SMTP_PORT == 465) or _env_secure

        _smtp_user = (os.getenv("SMTP_USER", "").strip() or os.getenv("SMTP_USERNAME", "").strip())
        self.SMTP_USER: str = _smtp_user
        self.SMTP_USERNAME: str = _smtp_user  # alias

        _smtp_pass = (os.getenv("SMTP_PASS", "").strip() or os.getenv("SMTP_PASSWORD", "").strip())
        self.SMTP_PASS: str = _smtp_pass.replace("\\n", "\n")
        self.SMTP_PASSWORD: str = self.SMTP_PASS  # alias

        # Từ gửi: SMTP_FROM dạng "Tên <email@domain.com>" (ưu tiên) hoặc SENDER_EMAIL / EMAIL_FROM
        self.SMTP_FROM: str = os.getenv("SMTP_FROM", "").strip()
        _sender = (os.getenv("SENDER_EMAIL", "").strip() or os.getenv("EMAIL_FROM", "").strip())
        self.SENDER_EMAIL: str = _sender
        self.EMAIL_FROM: str = _sender  # alias (địa chỉ gửi)

        self.SENDER_NAME: str = os.getenv("SENDER_NAME", "").strip()
        self.REPLY_TO: str = os.getenv("REPLY_TO", "").strip()
        self.EMAIL_USE_TLS: bool = os.getenv("EMAIL_USE_TLS", "True").lower() == "true"
        # Windows dev / mail host thiếu intermediate CA: SMTP_SSL_VERIFY=false (chỉ dev; production nên true)
        self.SMTP_SSL_VERIFY: bool = os.getenv("SMTP_SSL_VERIFY", "true").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )

        # Tuỳ chọn (template nội dung / test — code có thể đọc sau)
        self.COMPANY_NAME: str = os.getenv("COMPANY_NAME", "").strip()
        self.COMPANY_PHONE: str = os.getenv("COMPANY_PHONE", "").strip()
        self.COMPANY_ADDRESS: str = os.getenv("COMPANY_ADDRESS", "").strip()
        self.WEBSITE_URL: str = os.getenv("WEBSITE_URL", "").strip()
        self.EMAIL_SUBJECT_PREFIX: str = (
            os.getenv("EMAIL_SUBJECT_PREFIX", "").strip() or os.getenv("EMAIL_SUBJECT", "").strip()
        )
        self.TEST_EMAIL: str = os.getenv("TEST_EMAIL", "").strip()
        # Nhắc khách tự động (giỏ chưa đặt / đơn chưa cọc) — mặc định TẮT, bật khi đã xem thử danh sách.
        self.CUSTOMER_REMINDERS_ENABLED: bool = (
            os.getenv("CUSTOMER_REMINDERS_ENABLED", "false").strip().lower()
            in ("1", "true", "yes", "on")
        )
        self.CUSTOMER_REMINDER_HOLDOUT_PERCENT: int = min(
            50, max(0, int(os.getenv("CUSTOMER_REMINDER_HOLDOUT_PERCENT", "10") or 10))
        )
        self.CUSTOMER_REMINDER_BACKLOG_PER_DAY: int = max(
            0, int(os.getenv("CUSTOMER_REMINDER_BACKLOG_PER_DAY", "50") or 50)
        )
        self.CUSTOMER_REMINDER_MAX_PER_RUN: int = max(
            1, int(os.getenv("CUSTOMER_REMINDER_MAX_PER_RUN", "5") or 5)
        )
        # Nhắc cọc khách đặt trong đợt sale khi còn 3 tiếng / 1 tiếng là hết sale — mặc định BẬT.
        self.SALE_END_REMINDERS_ENABLED: bool = (
            os.getenv("SALE_END_REMINDERS_ENABLED", "true").strip().lower()
            in ("1", "true", "yes", "on")
        )
        # Hàng đợi email: mail đơn hàng gửi lại khi lỗi tạm thời, mail nhắc / khuyến mãi gửi giãn cách.
        self.EMAIL_OUTBOX_ENABLED: bool = (
            os.getenv("EMAIL_OUTBOX_ENABLED", "true").strip().lower() in ("1", "true", "yes", "on")
        )
        self.EMAIL_BULK_INTERVAL_SECONDS: int = max(
            10, int(os.getenv("EMAIL_BULK_INTERVAL_SECONDS", "90") or 90)
        )
        self.DEPOSIT_OVERDUE_HOURS: int = max(
            1, int(os.getenv("DEPOSIT_OVERDUE_HOURS", "72") or 72)
        )
        # Email «nhớ bạn quay lại» (COMEBACK10) — 1 lần / chu kỳ, không trùng giỏ bỏ dở
        self.COMEBACK_EMAIL_ENABLED: bool = (
            os.getenv("COMEBACK_EMAIL_ENABLED", "true").strip().lower()
            in ("1", "true", "yes", "on")
        )
        self.COMEBACK_GRANT_COOLDOWN_DAYS: int = max(
            7,
            int(os.getenv("COMEBACK_GRANT_COOLDOWN_DAYS", "30") or 30),
        )
        # Tối thiểu giữa 2 email marketing tự động (cart_abandon / comeback) cho cùng user
        self.PROMO_EMAIL_COOLDOWN_HOURS: int = max(
            1,
            int(os.getenv("PROMO_EMAIL_COOLDOWN_HOURS", "24") or 24),
        )
        self.NEWSLETTER_WELCOME_EMAIL_ENABLED: bool = (
            os.getenv("NEWSLETTER_WELCOME_EMAIL_ENABLED", "true").strip().lower()
            in ("1", "true", "yes", "on")
        )
        # Email shop (CSV) nhận thông báo khi khách đã đặt cọc thành công (SePay / admin)
        self.ORDER_DEPOSIT_ALERT_EMAILS: List[str] = [
            x.strip()
            for x in os.getenv("ORDER_DEPOSIT_ALERT_EMAILS", "").split(",")
            if x.strip()
        ]
        # Email cảnh báo khi khách không đăng nhập được → mọi admin_users.is_active (bật mặc định)
        self.AUTH_LOGIN_FAILURE_ALERT_ENABLED: bool = (
            os.getenv("AUTH_LOGIN_FAILURE_ALERT_ENABLED", "true").strip().lower()
            in ("1", "true", "yes", "on")
        )
        self.AUTH_LOGIN_FAILURE_ALERT_COOLDOWN_SECONDS: int = max(
            60,
            int(os.getenv("AUTH_LOGIN_FAILURE_ALERT_COOLDOWN_SECONDS", "180") or "180"),
        )
        # Email cảnh báo pool DB kẹt / storefront down / job nặng → admin_users + OPS_HEALTH_ALERT_EMAILS
        self.OPS_HEALTH_ALERT_ENABLED: bool = os.getenv(
            "OPS_HEALTH_ALERT_ENABLED", "true"
        ).strip().lower() in ("1", "true", "yes", "on")
        self.OPS_HEALTH_ALERT_COOLDOWN_SECONDS: int = max(
            300,
            int(os.getenv("OPS_HEALTH_ALERT_COOLDOWN_SECONDS", "900") or "900"),
        )
        self.OPS_HEALTH_ALERT_EMAILS: List[str] = [
            x.strip()
            for x in os.getenv("OPS_HEALTH_ALERT_EMAILS", "").split(",")
            if x.strip()
        ]
        # Email khi log server có lỗi — mỗi fingerprint tối đa 1 lần / ngày (giờ VN)
        self.SITE_ERROR_ALERT_ENABLED: bool = os.getenv(
            "SITE_ERROR_ALERT_ENABLED", "true"
        ).strip().lower() in ("1", "true", "yes", "on")
        self.SITE_ERROR_INGEST_SECRET: str = (
            os.getenv("SITE_ERROR_INGEST_SECRET", "").strip() or self.CRON_SECRET
        )

        # Email sau mỗi lần backup VPS (admin_users + VPS_BACKUP_NOTIFY_EMAILS)
        self.VPS_BACKUP_NOTIFY_ENABLED: bool = os.getenv(
            "VPS_BACKUP_NOTIFY_ENABLED", "true"
        ).strip().lower() in ("1", "true", "yes", "on")
        self.VPS_BACKUP_NOTIFY_EMAILS: List[str] = [
            x.strip()
            for x in os.getenv("VPS_BACKUP_NOTIFY_EMAILS", "").split(",")
            if x.strip()
        ]

        # Upload file backup lên Google Drive sau mỗi lần backup thành công
        _vps_drv = (os.getenv("VPS_BACKUP_DRIVE_ENABLED") or "false").strip().lower()
        self.VPS_BACKUP_DRIVE_ENABLED: bool = _vps_drv in ("1", "true", "yes", "on")
        self.VPS_BACKUP_DRIVE_FOLDER_ID: str = os.getenv("VPS_BACKUP_DRIVE_FOLDER_ID", "").strip()
        self.VPS_BACKUP_DRIVE_CREDENTIALS_PATH: str = os.getenv(
            "VPS_BACKUP_DRIVE_CREDENTIALS_PATH", ""
        ).strip()
        try:
            self.VPS_BACKUP_DRIVE_KEEP_COUNT: int = max(
                1, int(os.getenv("VPS_BACKUP_DRIVE_KEEP_COUNT", "5") or "5")
            )
        except ValueError:
            self.VPS_BACKUP_DRIVE_KEEP_COUNT = 5

        # ========================
        # GOOGLE OAUTH CONFIGURATION
        # ========================
        self.GOOGLE_CLIENT_ID: str = os.getenv("GOOGLE_CLIENT_ID", "")
        # Credentials Google (Sheets catalog / Hàng Đặt Mới / Drive backup) — không còn sync SKU list.
        self.GOOGLE_SHEETS_SKU_CREDENTIALS_PATH: str = os.getenv(
            "GOOGLE_SHEETS_SKU_CREDENTIALS_PATH", ""
        ).strip()

        # Autofill «Hàng Đặt Mới»: cột Q (Mã đặt) → U giá, W link TQ, AB tên shop TQ
        _hdm_en = (
            os.getenv("GOOGLE_SHEETS_HANG_DAT_MOI_AUTOFILL_ENABLED") or "false"
        ).strip().lower()
        self.GOOGLE_SHEETS_HANG_DAT_MOI_AUTOFILL_ENABLED: bool = _hdm_en not in (
            "0",
            "false",
            "no",
            "off",
            "disabled",
            "",
        )
        self.GOOGLE_SHEETS_HANG_DAT_MOI_SPREADSHEET_ID: str = os.getenv(
            "GOOGLE_SHEETS_HANG_DAT_MOI_SPREADSHEET_ID",
            "1oO9uvoKKrD1jzvfCg9ZxxnoJT843lJ0oZM75077nQOI",
        ).strip()
        _hdm_gid = os.getenv("GOOGLE_SHEETS_HANG_DAT_MOI_SHEET_GID", "303565523").strip()
        try:
            self.GOOGLE_SHEETS_HANG_DAT_MOI_SHEET_GID: int = (
                int(_hdm_gid) if _hdm_gid else 0
            )
        except ValueError:
            self.GOOGLE_SHEETS_HANG_DAT_MOI_SHEET_GID = 0
        try:
            self.GOOGLE_SHEETS_HANG_DAT_MOI_HEADER_ROWS: int = max(
                0, int(os.getenv("GOOGLE_SHEETS_HANG_DAT_MOI_HEADER_ROWS", "1") or "1")
            )
        except ValueError:
            self.GOOGLE_SHEETS_HANG_DAT_MOI_HEADER_ROWS = 1
        try:
            self.GOOGLE_SHEETS_HANG_DAT_MOI_POLL_SECONDS: float = max(
                1.0,
                float(os.getenv("GOOGLE_SHEETS_HANG_DAT_MOI_POLL_SECONDS", "2") or "2"),
            )
        except ValueError:
            self.GOOGLE_SHEETS_HANG_DAT_MOI_POLL_SECONDS = 2.0

        # Đồng bộ toàn bộ catalog sản phẩm (41 cột Excel) lên Google Sheet — cron 3:30 sáng VN
        _gpc_en = (os.getenv("GOOGLE_SHEETS_PRODUCT_CATALOG_SYNC_ENABLED") or "true").strip().lower()
        self.GOOGLE_SHEETS_PRODUCT_CATALOG_SYNC_ENABLED: bool = _gpc_en not in (
            "0", "false", "no", "off", "disabled"
        )
        self.GOOGLE_SHEETS_PRODUCT_CATALOG_SPREADSHEET_ID: str = os.getenv(
            "GOOGLE_SHEETS_PRODUCT_CATALOG_SPREADSHEET_ID", ""
        ).strip()
        _gpc_gid = os.getenv("GOOGLE_SHEETS_PRODUCT_CATALOG_SHEET_GID", "").strip()
        try:
            self.GOOGLE_SHEETS_PRODUCT_CATALOG_SHEET_GID: int = int(_gpc_gid) if _gpc_gid else 0
        except ValueError:
            self.GOOGLE_SHEETS_PRODUCT_CATALOG_SHEET_GID = 0

        # Đồng bộ thời gian thực bảng «Quản lý đơn đặt và gửi» sang Google Sheet (tab «Đồng bộ từ web»)
        _gpo_en = (os.getenv("GOOGLE_SHEETS_PURCHASE_ORDERS_SYNC_ENABLED") or "false").strip().lower()
        self.GOOGLE_SHEETS_PURCHASE_ORDERS_SYNC_ENABLED: bool = _gpo_en not in (
            "0", "false", "no", "off", "disabled"
        )
        self.GOOGLE_SHEETS_PURCHASE_ORDERS_SPREADSHEET_ID: str = os.getenv(
            "GOOGLE_SHEETS_PURCHASE_ORDERS_SPREADSHEET_ID",
            "1oO9uvoKKrD1jzvfCg9ZxxnoJT843lJ0oZM75077nQOI",
        ).strip()
        _gpo_gid = os.getenv("GOOGLE_SHEETS_PURCHASE_ORDERS_SHEET_GID", "1240407427").strip()
        try:
            self.GOOGLE_SHEETS_PURCHASE_ORDERS_SHEET_GID: int = int(_gpo_gid) if _gpo_gid else 0
        except ValueError:
            self.GOOGLE_SHEETS_PURCHASE_ORDERS_SHEET_GID = 0
        try:
            self.GOOGLE_SHEETS_PURCHASE_ORDERS_DEBOUNCE_SECONDS: float = max(
                0.5,
                float(os.getenv("GOOGLE_SHEETS_PURCHASE_ORDERS_DEBOUNCE_SECONDS", "3") or "3"),
            )
        except ValueError:
            self.GOOGLE_SHEETS_PURCHASE_ORDERS_DEBOUNCE_SECONDS = 3.0
        try:
            self.GOOGLE_SHEETS_PURCHASE_ORDERS_POLL_SECONDS: float = max(
                30.0,
                float(os.getenv("GOOGLE_SHEETS_PURCHASE_ORDERS_POLL_SECONDS", "180") or "180"),
            )
        except ValueError:
            self.GOOGLE_SHEETS_PURCHASE_ORDERS_POLL_SECONDS = 180.0
        
        # ========================
        # FILE UPLOAD CONFIGURATION
        # ========================
        self.UPLOAD_DIR: str = os.getenv("UPLOAD_DIR", "app/static/uploads")
        self.MAX_UPLOAD_SIZE_MB: int = int(os.getenv("MAX_UPLOAD_SIZE_MB", "10"))
        self.ALLOWED_EXTENSIONS: List[str] = os.getenv("ALLOWED_EXTENSIONS", "jpg,jpeg,png,gif,pdf,xlsx,xls").split(",")
        # Import Excel: tối đa số dòng/lần (mặc định 30k); commit DB theo lô để giảm overhead transaction
        self.MAX_EXCEL_IMPORT_ROWS: int = int(os.getenv("MAX_EXCEL_IMPORT_ROWS", "30000"))
        self.EXCEL_IMPORT_COMMIT_BATCH_SIZE: int = int(os.getenv("EXCEL_IMPORT_COMMIT_BATCH_SIZE", "250"))
        # Cập nhật tiến trình import (UI poll job): nhỏ hơn commit batch để thanh tiến trình nhảy mượt.
        self.EXCEL_IMPORT_PROGRESS_EVERY_ROWS: int = int(
            os.getenv("EXCEL_IMPORT_PROGRESS_EVERY_ROWS", "25")
        )
        self.EXCEL_IMPORT_PARSE_PROGRESS_EVERY_ROWS: int = int(
            os.getenv("EXCEL_IMPORT_PARSE_PROGRESS_EVERY_ROWS", "50")
        )
        # Tắt mặc định các fallback/query quét toàn bảng trong bulk import để ưu tiên tốc độ ghi DB.
        # Bật lại khi cần chẩn đoán xung đột cũ: true.
        self.EXCEL_IMPORT_ENABLE_SLOW_CONFLICT_FALLBACK: bool = os.getenv(
            "EXCEL_IMPORT_ENABLE_SLOW_CONFLICT_FALLBACK", "true"
        ).strip().lower() in ("1", "true", "yes", "on")
        # Cảnh báo trùng prefix (mã cột A) quét toàn bảng products — hữu ích debug, mặc định tắt để nhanh hơn.
        self.EXCEL_IMPORT_DUPLICATE_PREFIX_WARNING: bool = os.getenv(
            "EXCEL_IMPORT_DUPLICATE_PREFIX_WARNING", "false"
        ).strip().lower() in ("1", "true", "yes", "on")
        # bulk_import_products: sau khi ghi DB có thể chạy Gemini (meta description + seo_body) theo từng path danh mục.
        # Với batch rất lớn (vd. ~30k SP) luồng nền có thể lâu — nếu số dòng import ≥ ngưỡng dưới thì BỎ QUA tự động (chạy script / admin sau).
        # Đặt 0 để luôn cho phép chạy nền khi CATEGORY_GEMINI_SEO_AUTO_ENABLED bật.
        try:
            _seo_skip_thr = os.getenv("EXCEL_IMPORT_AUTO_SKIP_CATEGORY_SEO_MIN_ROWS", "2500").strip()
            self.EXCEL_IMPORT_AUTO_SKIP_CATEGORY_SEO_MIN_ROWS = int(_seo_skip_thr) if _seo_skip_thr != "" else 2500
        except ValueError:
            self.EXCEL_IMPORT_AUTO_SKIP_CATEGORY_SEO_MIN_ROWS = 2500
        # Gemini SEO danh mục tự động (Import Excel + API tạo/sửa SP):
        # CATEGORY_GEMINI_SEO_* trên VPS (staging/production) là điều kiện cần — điều kiện đủ là admin phải bật trong
        # bảng category_seo_settings (PUT /category-seo/app-settings hay trang /admin/danh-muc-seo).
        # Máy dev: luôn tắt (kể cả .env có true — tránh gọi Gemini nhầm).
        _env_for_gemini = (getattr(self, "ENVIRONMENT", "") or "development").strip().lower()
        _gemini_auto_allowed_env = _env_for_gemini in ("production", "staging")
        _cat_auto_raw = os.getenv("CATEGORY_GEMINI_SEO_AUTO_ENABLED", "").strip()
        _legacy_cat_seo_raw = os.getenv("EXCEL_IMPORT_CATEGORY_SEO_BODY_ENABLED", "").strip()
        _want_gemini = (
            _cat_auto_raw.lower() == "true"
            or (_legacy_cat_seo_raw or "false").strip().lower() == "true"
        )
        if _gemini_auto_allowed_env:
            _gemini_cat_auto = _want_gemini
        else:
            _gemini_cat_auto = False
            if _want_gemini:
                _settings_logger.info(
                    "CATEGORY_GEMINI_SEO_AUTO: bỏ qua .env=true — chỉ bật trên VPS (ENVIRONMENT=staging hoặc production). "
                    "Hiện ENVIRONMENT=%s.",
                    getattr(self, "ENVIRONMENT", ""),
                )
        self.CATEGORY_GEMINI_SEO_AUTO_ENABLED: bool = _gemini_cat_auto
        self.EXCEL_IMPORT_CATEGORY_SEO_BODY_ENABLED: bool = _gemini_cat_auto
        # Nếu true: import Excel + API tạo/sửa SP chỉ kích Gemini cho path có trong category_seo_gemini_targets (admin đã đánh dấu).
        self.CATEGORY_GEMINI_SEO_WHITELIST_ONLY: bool = (
            os.getenv("CATEGORY_GEMINI_SEO_WHITELIST_ONLY", "false").strip().lower() == "true"
        )

        # ========================
        # CORS CONFIGURATION
        # ========================
        cors_env = os.getenv(
            "BACKEND_CORS_ORIGINS",
            "http://localhost:3001,http://127.0.0.1:3001",
        )
        self.BACKEND_CORS_ORIGINS: List[str] = [origin.strip() for origin in cors_env.split(",") if origin.strip()]
        # Cho phép tunnel ngrok khi frontend gọi thẳng API (không qua Next proxy). Để trống = tắt.
        _cors_re = os.getenv("BACKEND_CORS_ORIGIN_REGEX", "").strip()
        self.BACKEND_CORS_ORIGIN_REGEX: Optional[str] = _cors_re or None
        
        # ========================
        # SEPAY (VietQR qr.sepay.vn + webhook tiền vào)
        # ========================
        self.SEPAY_MERCHANT_ID: str = os.getenv("SEPAY_MERCHANT_ID", "").strip()
        self.SEPAY_SECRET_KEY: str = os.getenv("SEPAY_SECRET_KEY", "").strip()
        self.SEPAY_API_URL: str = (os.getenv("SEPAY_API_URL", "https://api.sepay.vn").strip().rstrip("/") or "https://api.sepay.vn")
        self.SEPAY_REQUIRE_SIGNATURE: bool = os.getenv("SEPAY_REQUIRE_SIGNATURE", "false").lower() in ("1", "true", "yes")
        self.SEPAY_WEBHOOK_API_KEY: str = os.getenv("SEPAY_WEBHOOK_API_KEY", "").strip()
        # Khi webhook SePay để "Không chứng thực" và KHÔNG set SEPAY_WEBHOOK_API_KEY: chấp nhận nếu IP nguồn thuộc allowlist (SePay công bố).
        self.SEPAY_WEBHOOK_TRUST_NO_AUTH_IP: bool = os.getenv(
            "SEPAY_WEBHOOK_TRUST_NO_AUTH_IP", "false"
        ).lower() in ("1", "true", "yes")
        # true = đọc X-Forwarded-For + X-Real-IP dù peer không phải IP private (ví dụ hop bị báo sai).
        # Chỉ bật khi API không lộ ra internet trực tiếp — chỉ Nginx/proxy được gọi vào cổng app.
        self.SEPAY_WEBHOOK_TRUST_PROXY_HEADERS: bool = os.getenv(
            "SEPAY_WEBHOOK_TRUST_PROXY_HEADERS", "false"
        ).lower() in ("1", "true", "yes")
        _sepay_ip_env = os.getenv("SEPAY_WEBHOOK_IP_ALLOWLIST", "").strip()
        self.SEPAY_WEBHOOK_IP_ALLOWLIST: frozenset = frozenset(
            p.strip()
            for p in (_sepay_ip_env.split(",") if _sepay_ip_env else SEPAY_DEFAULT_WEBHOOK_IPS)
            if p.strip()
        )
        self.SEPAY_ALLOW_INSECURE_DEV: bool = os.getenv("SEPAY_ALLOW_INSECURE_DEV", "false").lower() in ("1", "true", "yes")
        # URL đầy đủ đăng ký trên SePay (vd. Next qua ngrok: https://xxx.ngrok-free.dev/api/sepay-webhook). Để trống = {BACKEND_PUBLIC_URL}/api/v1/sepay/webhook
        self.SEPAY_WEBHOOK_PUBLIC_URL: str = os.getenv("SEPAY_WEBHOOK_PUBLIC_URL", "").strip().rstrip("/")
        self.SEPAY_QR_BANK_CODE: str = os.getenv("SEPAY_QR_BANK_CODE", "").strip()
        self.SEPAY_QR_ACCOUNT_NUMBER: str = os.getenv("SEPAY_QR_ACCOUNT_NUMBER", "").strip()
        self.SEPAY_QR_TEMPLATE: str = os.getenv("SEPAY_QR_TEMPLATE", "compact").strip() or "compact"
        self.SEPAY_CONTENT_PREFIX: str = os.getenv("SEPAY_CONTENT_PREFIX", "").strip()
        # Tiền tố nội dung CK để SePay khớp (ví dụ cấu hình dashboard: "SEVQR DH...").
        self.SEPAY_TRANSFER_PREFIX: str = os.getenv("SEPAY_TRANSFER_PREFIX", "SEVQR").strip()
        # Phần sau tiền tố: order_code (DH001) | dh_order_id (DH{order.id}, ví dụ SEVQR DH6171174772).
        self.SEPAY_TRANSFER_BODY: str = (
            os.getenv("SEPAY_TRANSFER_BODY", "order_code").strip().lower() or "order_code"
        )
        # True = nối 10 số cuối SĐT vào body (hành vi cũ; chỉ áp dụng khi SEPAY_TRANSFER_BODY=order_code).
        self.SEPAY_TRANSFER_CONTENT_LEGACY: bool = os.getenv(
            "SEPAY_TRANSFER_CONTENT_LEGACY", "false"
        ).lower() in ("1", "true", "yes")
        
        # ========================
        # NANOAI — tìm sản phẩm theo ảnh / vector text (Messaging API)
        # Bearer chỉ server; không đưa vào frontend.
        # ========================
        self.NANOAI_API_BASE: str = (
            os.getenv("NANOAI_API_BASE", "https://nanoai.vn").strip().rstrip("/") or "https://nanoai.vn"
        )
        self.NANOAI_PARTNER_ID: str = os.getenv("NANOAI_PARTNER_ID", "").strip()
        self.NANOAI_BEARER_TOKEN: str = os.getenv("NANOAI_BEARER_TOKEN", "").strip()
        # PDP phối đồ: warm nền (fetch ảnh + NanoAI image-search). 0 = tắt warm;
        # khối /pdp-outfit vẫn đọc picks đã lưu. 1 = chỉ warm khi chưa có row visual.
        self.OUTFIT_VISUAL_WARM: bool = os.getenv(
            "OUTFIT_VISUAL_WARM", "0"
        ).strip().lower() in ("1", "true", "yes", "on")

        # ========================
        # EMS — theo dõi vận đơn (public: api.myems.vn; legacy merchant: ws.ems.com.vn)
        # ========================
        self.EMS_MERCHANT_TOKEN: str = os.getenv("EMS_MERCHANT_TOKEN", "").strip()
        self.EMS_PUBLIC_API_BASE_URL: str = (
            os.getenv("EMS_PUBLIC_API_BASE_URL", "https://api.myems.vn").strip().rstrip("/")
            or "https://api.myems.vn"
        )
        self.EMS_API_BASE_URL: str = (
            os.getenv("EMS_API_BASE_URL", self.EMS_PUBLIC_API_BASE_URL).strip().rstrip("/")
            or self.EMS_PUBLIC_API_BASE_URL
        )
        self.EMS_LEGACY_API_BASE_URL: str = (
            os.getenv("EMS_LEGACY_API_BASE_URL", "http://ws.ems.com.vn").strip().rstrip("/")
            or "http://ws.ems.com.vn"
        )
        self.EMS_TRACKING_LANGUAGE: int = int(os.getenv("EMS_TRACKING_LANGUAGE", "0") or "0")
        self.EMS_API_TIMEOUT_SECONDS: int = int(os.getenv("EMS_API_TIMEOUT_SECONDS", "15") or "15")
        # api.myems.vn thường thiếu intermediate CA — mặc định tắt verify để tra cứu không bị SSL lỗi.
        self.EMS_API_VERIFY_SSL: bool = os.getenv("EMS_API_VERIFY_SSL", "False").lower() == "true"
        # Cổng API tra cứu vận chuyển (partner). Nhiều key cách nhau bằng dấu phẩy.
        self.SHIPPING_LOOKUP_API_KEY: str = os.getenv("SHIPPING_LOOKUP_API_KEY", "").strip()

        # ========================
        # RATE LIMITING
        # ========================
        self.RATE_LIMIT_ENABLED: bool = os.getenv("RATE_LIMIT_ENABLED", "True").lower() == "true"
        self.RATE_LIMIT_REQUESTS_PER_MINUTE: int = int(os.getenv("RATE_LIMIT_REQUESTS_PER_MINUTE", "98"))
        self.RATE_LIMIT_OTP_PER_HOUR: int = int(os.getenv("RATE_LIMIT_OTP_PER_HOUR", "10"))
        
        # ========================
        # CACHE CONFIGURATION
        # ========================
        self.REDIS_URL: str = os.getenv("REDIS_URL", "redis://localhost:6379/0")
        self.CACHE_TTL_SECONDS: int = int(os.getenv("CACHE_TTL_SECONDS", "300"))
        # Bật cache Redis cho PDP/listing (giảm tải Postgres). Tắt an toàn nếu Redis chưa sẵn sàng trên VPS.
        self.REDIS_ENABLED: bool = os.getenv("REDIS_ENABLED", "False").lower() == "true"
        self.REDIS_PDP_CACHE_TTL_SECONDS: int = int(os.getenv("REDIS_PDP_CACHE_TTL_SECONDS", "120"))
        self.REDIS_LISTING_CACHE_TTL_SECONDS: int = int(os.getenv("REDIS_LISTING_CACHE_TTL_SECONDS", "180"))
        self.REDIS_MENU_CACHE_TTL_SECONDS: int = int(os.getenv("REDIS_MENU_CACHE_TTL_SECONDS", "1800"))
        self.REDIS_FACET_CACHE_TTL_SECONDS: int = int(os.getenv("REDIS_FACET_CACHE_TTL_SECONDS", "900"))
        # Timeout ngắn — nếu Redis chậm/treo, request phải rơi ngay về Postgres, không chờ Redis.
        self.REDIS_SOCKET_TIMEOUT_SECONDS: float = float(os.getenv("REDIS_SOCKET_TIMEOUT_SECONDS", "0.3"))

        # ========================
        # DEDICATED POOL CHO TÁC VỤ NẶNG (sync Google Sheet / export Excel / đồng bộ đơn đối tác)
        # Tách khỏi pool chính để không "cướp" connection của khách/admin khi chạy nền.
        # ========================
        self.DATABASE_EXPORT_POOL_SIZE: int = int(os.getenv("DATABASE_EXPORT_POOL_SIZE", "3"))
        self.DATABASE_EXPORT_MAX_OVERFLOW: int = int(os.getenv("DATABASE_EXPORT_MAX_OVERFLOW", "3"))

        # ========================
        # DEDICATED POOL CHO QUẢN TRỊ (ADMIN)
        # Tách riêng khỏi pool storefront để quản trị không bao giờ bị 503 khi web khách/bot đông.
        # ========================
        self.DATABASE_ADMIN_POOL_SIZE: int = int(os.getenv("DATABASE_ADMIN_POOL_SIZE", "3"))
        self.DATABASE_ADMIN_MAX_OVERFLOW: int = int(os.getenv("DATABASE_ADMIN_MAX_OVERFLOW", "5"))
        self.DATABASE_ADMIN_POOL_TIMEOUT: int = int(os.getenv("DATABASE_ADMIN_POOL_TIMEOUT", "15"))
        
        # ========================
        # LOGGING CONFIGURATION
        # ========================
        self.LOG_LEVEL: str = os.getenv("LOG_LEVEL", "INFO")
        self.LOG_FILE: str = os.getenv("LOG_FILE", "app/logs/app.log")
        self.ENABLE_OTP_LOGGING: bool = os.getenv("ENABLE_OTP_LOGGING", "True").lower() == "true"
        
        # ========================
        # PERFORMANCE CONFIGURATION
        # ========================
        self.WORKER_COUNT: int = int(os.getenv("WORKER_COUNT", "4"))
        self.KEEPALIVE_SECONDS: int = int(os.getenv("KEEPALIVE_SECONDS", "5"))
        
        # ========================
        # VALIDATION & DISPLAY
        # ========================
        self._validate_and_display_status()
        self._refuse_insecure_production_secrets()
    
    def _refuse_insecure_production_secrets(self) -> None:
        """Production không được chạy khi SECRET_KEY trống hoặc còn là placeholder."""
        if (self.ENVIRONMENT or "").strip().lower() != "production":
            return
        key = (self.SECRET_KEY or "").strip()
        if len(key) < 32 or "change-this" in key.lower():
            raise RuntimeError(
                "SECRET_KEY production không hợp lệ. Đặt chuỗi ngẫu nhiên ít nhất 32 ký tự "
                "trong backend/.env. Không để secret trong source."
            )

    def _validate_and_display_status(self):
        """Validate critical settings và hiển thị trạng thái"""
        print("=" * 60)
        print("🔧 CONFIGURATION STATUS CHECK")
        print("=" * 60)
        
        # Database Validation
        print("\n🗄️  DATABASE:")
        _db_shown = redact_database_url(self.DATABASE_URL)
        print(f"   Database URL: {_db_shown[:80]}..." if len(_db_shown) > 80 else f"   Database URL: {_db_shown}")
        
        try:
            if self.IS_POSTGRESQL:
                from sqlalchemy import create_engine, text
                engine = create_engine(self.DATABASE_URL)
                with engine.connect() as conn:
                    result = conn.execute(text("SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = 'public'"))
                    tables = result.scalar()
                    product_count = None
                    if self.SETTINGS_DB_PROBE_ON_LOAD:
                        result = conn.execute(text("SELECT COUNT(*) FROM products"))
                        product_count = result.scalar()
                print(f"   Mode: PostgreSQL (production)")
                print(f"   Tables: {tables} bảng")
                if product_count is not None:
                    print(f"   Products: {product_count} sản phẩm")
                else:
                    print("   Products: (bỏ qua COUNT — SETTINGS_DB_PROBE_ON_LOAD=false)")
            elif self.ACTUAL_DATABASE_PATH and self.ACTUAL_DATABASE_PATH.exists():
                import sqlite3
                size = self.ACTUAL_DATABASE_PATH.stat().st_size
                print(f"   File: {self.ACTUAL_DATABASE_PATH}")
                print(f"   Size: {size:,} bytes")
                conn = sqlite3.connect(str(self.ACTUAL_DATABASE_PATH))
                cursor = conn.cursor()
                cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
                tables = cursor.fetchall()
                cursor.execute("SELECT COUNT(*) FROM products")
                product_count = cursor.fetchone()[0]
                conn.close()
                print(f"   Mode: SQLite (development)")
                print(f"   Tables: {len(tables)} bảng")
                print(f"   Products: {product_count} sản phẩm")
            else:
                print("   ⚠️  Database chưa khởi tạo")
        except Exception as e:
            print(f"   ⚠️  Lỗi kết nối: {e}")
        
        # Security Validation
        print("\n🔐 SECURITY:")
        if not self.SECRET_KEY or "change-this" in self.SECRET_KEY:
            print("   ⚠️  SECRET_KEY: Đang dùng giá trị mặc định - KHÔNG AN TOÀN CHO PRODUCTION!")
        else:
            print("   ✅ SECRET_KEY: Đã cấu hình")
        
        # OTP System Validation
        print("\n📱 OTP SYSTEM:")
        print(f"   Primary Provider: {self.OTP_PRIMARY_PROVIDER}")
        print(f"   Fallback Enabled: {self.OTP_FALLBACK_ENABLED}")
        print(f"   Simulation Mode: {self.OTP_SIMULATION_MODE}")
        print(f"   OTP Length: {self.OTP_LENGTH}")
        print(f"   OTP Expire: {self.OTP_EXPIRE_MINUTES} minutes")
        
        # Zalo OTP Validation
        print("\n💬 ZALO OTP:")
        if self.ZALO_OA_ACCESS_TOKEN and len(self.ZALO_OA_ACCESS_TOKEN) > 30:
            print("   ✅ ZALO: Access Token configured")
            print(f"      OA ID: {self.ZALO_OA_ID}")
            print(f"      Register Template: {self.ZALO_TEMPLATE_REGISTER}")
            print(f"      Reset Password Template: {self.ZALO_TEMPLATE_RESET_PASSWORD}")
            print(f"      Verify Phone Template: {self.ZALO_TEMPLATE_VERIFY_PHONE}")
            print(f"      Login Template: {self.ZALO_TEMPLATE_LOGIN}")
        elif self.ZALO_OA_ACCESS_TOKEN:
            print("   ⚠️  ZALO OTP: Token quá ngắn, có thể không hợp lệ")
        else:
            print("   ⚠️  ZALO OTP: Simulation mode")
        
        # Firebase Validation
        print("\n🔥 FIREBASE:")
        firebase_configured = all([
            self.FIREBASE_PROJECT_ID,
            self.FIREBASE_CLIENT_EMAIL,
            self.FIREBASE_PRIVATE_KEY and "BEGIN PRIVATE KEY" in self.FIREBASE_PRIVATE_KEY,
            self.FIREBASE_TOKEN_URI
        ])
        
        if firebase_configured:
            print("   ✅ FIREBASE: Fully configured for production")
            print(f"      Project: {self.FIREBASE_PROJECT_ID}")
            print(f"      Client: {self.FIREBASE_CLIENT_EMAIL[:30]}...")
            print(f"      Token URI: {self.FIREBASE_TOKEN_URI}")
            print(f"      API Key: {bool(self.FIREBASE_API_KEY)}")
        else:
            print("   ⚠️  FIREBASE: Not fully configured")
            missing = []
            if not self.FIREBASE_PROJECT_ID:
                missing.append("Project ID")
            if not self.FIREBASE_CLIENT_EMAIL:
                missing.append("Client Email")
            if not self.FIREBASE_PRIVATE_KEY or "BEGIN PRIVATE KEY" not in self.FIREBASE_PRIVATE_KEY:
                missing.append("Private Key")
            if not self.FIREBASE_TOKEN_URI:
                missing.append("Token URI")
            
            if missing:
                print(f"      Missing: {', '.join(missing)}")
        
        # AI APIs
        print("\n🤖 AI APIs:")
        if self.DEEPSEEK_API_KEY:
            print("   ✅ DEEPSEEK: Configured")
        else:
            print("   ⚠️  DEEPSEEK: Not configured")
        
        if self.OPENAI_API_KEY:
            print("   ✅ OPENAI: Configured")
        else:
            print("   ⚠️  OPENAI: Not configured")
        
        # Email (for backup OTP)
        print("\n📧 EMAIL (OTP Backup):")
        if self.is_smtp_configured():
            print("   ✅ EMAIL: Configured for OTP backup")
        else:
            print("   ⚠️  EMAIL: Not configured - OTP backup unavailable")
        
        # Environment
        print("\n🌍 ENVIRONMENT:")
        print(f"   Environment: {self.ENVIRONMENT}")
        print(f"   Debug Mode: {self.DEBUG}")
        print(f"   Server: {self.SERVER_HOST}:{self.SERVER_PORT}")
        
        print("\n" + "=" * 60)
        print("📋 SUMMARY:")
        
        # Check if OTP is production ready
        otp_production_ready = (
            (self.ZALO_OA_ACCESS_TOKEN and len(self.ZALO_OA_ACCESS_TOKEN) > 30) or
            firebase_configured
        )
        
        if otp_production_ready:
            print("✅ OTP SYSTEM: READY FOR PRODUCTION")
            if firebase_configured:
                print("   Primary: Firebase Authentication")
            if self.ZALO_OA_ACCESS_TOKEN and len(self.ZALO_OA_ACCESS_TOKEN) > 30:
                print("   Fallback: Zalo OTP")
        else:
            print("❌ OTP SYSTEM: NOT PRODUCTION READY")
            print("   Run in simulation mode or configure providers")
        
        print("=" * 60)
    
    def get_otp_providers_status(self) -> Dict[str, Any]:
        """Get detailed OTP providers status for API endpoint"""
        return {
            "primary_provider": self.OTP_PRIMARY_PROVIDER,
            "fallback_enabled": self.OTP_FALLBACK_ENABLED,
            "simulation_mode": self.OTP_SIMULATION_MODE,
            "zalo_configured": bool(self.ZALO_OA_ACCESS_TOKEN and len(self.ZALO_OA_ACCESS_TOKEN) > 30),
            "firebase_configured": bool(
                self.FIREBASE_PROJECT_ID and 
                self.FIREBASE_CLIENT_EMAIL and
                self.FIREBASE_PRIVATE_KEY and 
                "BEGIN PRIVATE KEY" in self.FIREBASE_PRIVATE_KEY and
                self.FIREBASE_TOKEN_URI
            ),
            "email_backup_available": self.is_smtp_configured(),
            "rate_limits": {
                "otp_per_hour": self.RATE_LIMIT_OTP_PER_HOUR,
                "resend_delay_seconds": self.OTP_RESEND_DELAY_SECONDS,
                "daily_limit": self.OTP_DAILY_LIMIT
            }
        }
    
    def get_frontend_firebase_config(self) -> Dict[str, str]:
        """Get Firebase config for frontend"""
        return {
            "apiKey": self.FIREBASE_API_KEY,
            "authDomain": self.FIREBASE_AUTH_DOMAIN,
            "projectId": self.FIREBASE_PROJECT_ID,
            "storageBucket": self.FIREBASE_STORAGE_BUCKET,
            "messagingSenderId": self.FIREBASE_MESSAGING_SENDER_ID,
            "appId": self.FIREBASE_APP_ID
        }
    
    def is_smtp_configured(self) -> bool:
        """Giống isSmtpConfigured() bên dự án Node: host + user + pass + from."""
        from_ok = bool(
            (self.SMTP_FROM or "").strip() or (self.SENDER_EMAIL or self.EMAIL_FROM or "").strip()
        )
        return bool(
            (self.SMTP_HOST or "").strip()
            and (self.SMTP_USER or "").strip()
            and (self.SMTP_PASS or "").strip()
            and from_ok
        )

    def is_development(self) -> bool:
        """Check if running in development mode"""
        return self.ENVIRONMENT.lower() == "development"
    
    def is_production(self) -> bool:
        """Check if running in production mode"""
        return self.ENVIRONMENT.lower() == "production"
    
    def get_upload_path(self) -> Path:
        """Get absolute upload path"""
        return Path(self.UPLOAD_DIR).absolute()
    
    def check_database_connection(self) -> Dict[str, Any]:
        """Kiểm tra kết nối database và thông tin sản phẩm"""
        result = {
            "database_url": self.DATABASE_URL[:80] + "..." if len(self.DATABASE_URL) > 80 else self.DATABASE_URL,
            "is_postgresql": self.IS_POSTGRESQL,
            "exists": False,
            "tables": 0,
            "products_count": 0,
            "products_sample": []
        }
        
        try:
            from sqlalchemy import create_engine, text
            engine = create_engine(self.DATABASE_URL)
            with engine.connect() as conn:
                if self.IS_POSTGRESQL:
                    r = conn.execute(text("SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = 'public'"))
                    result["tables"] = r.scalar()
                else:
                    r = conn.execute(text("SELECT COUNT(*) FROM sqlite_master WHERE type='table'"))
                    result["tables"] = r.scalar()
                
                r = conn.execute(text("SELECT COUNT(*) FROM products"))
                result["products_count"] = r.scalar()
                result["exists"] = True
                
                r = conn.execute(text("SELECT product_id, name, price FROM products LIMIT 5"))
                for row in r:
                    name = row[1] or ""
                    result["products_sample"].append({
                        "product_id": row[0],
                        "name": name[:50] + "..." if len(name) > 50 else name,
                        "price": row[2]
                    })
        except Exception as e:
            result["error"] = str(e)
        
        return result

# Global settings instance
settings = Settings()