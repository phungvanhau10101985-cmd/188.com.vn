"""
Xác định request quản trị (admin) ở lớp middleware mà KHÔNG mở kết nối DB.

Dùng chung cho:
- `RateLimitMiddleware`: miễn giới hạn tần suất (429) hoàn toàn cho phiên quản trị hợp lệ,
  và tách bucket đăng nhập admin khỏi lưu lượng storefront cùng IP văn phòng.
- `get_db()` (`app/db/session.py`): bỏ qua chặn 503 khi pool storefront đầy và chuyển
  sang pool PostgreSQL dành riêng cho quản trị (`AdminSessionLocal`).

Bảo mật: chỉ tin JWT admin có chữ ký hợp lệ bằng `SECRET_KEY` (không tin `Host` hay path trần).
"""
from __future__ import annotations

import contextvars
from typing import Iterable, Mapping, Optional, Tuple

from jose import JWTError, jwt

from app.core.config import settings

# Các endpoint khởi tạo phiên quản trị (chưa có Bearer admin JWT).
# Tách khỏi bucket/pool storefront để admin luôn đăng nhập được kể cả khi storefront quá tải.
_ADMIN_AUTH_BOOTSTRAP_PATHS = frozenset(
    {
        "/api/v1/admin/login",
        "/api/v1/admin/login/verify-otp",
        "/api/v1/admin/check-setup",
    }
)
_ADMIN_CHECK_SETUP_PATH = "/api/v1/admin/check-setup"

_admin_authenticated_ctx: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "request_admin_authenticated",
    default=False,
)
_admin_bootstrap_ctx: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "request_admin_bootstrap",
    default=False,
)


def _header_map_from_scope(headers: Iterable[tuple[bytes, bytes]]) -> dict[str, str]:
    out: dict[str, str] = {}
    for key, value in headers:
        lk = key.decode("latin-1").lower()
        if lk not in out:
            out[lk] = value.decode("utf-8", errors="ignore")
    return out


def _extract_candidate_admin_tokens(headers: Mapping[str, str]) -> list[str]:
    """Lấy tối đa 2 token ứng viên: X-Admin-Token (nếu có) và Authorization Bearer."""
    tokens: list[str] = []
    x_admin = (headers.get("x-admin-token") or "").strip()
    if x_admin:
        if x_admin.lower().startswith("bearer "):
            x_admin = x_admin[7:].strip()
        if x_admin:
            tokens.append(x_admin)

    auth = (headers.get("authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        bearer = auth[7:].strip()
        if bearer and bearer not in tokens:
            tokens.append(bearer)
    return tokens


_DISALLOWED_SECRET_KEYS = frozenset(
    {
        "H8$kL3!pQ7@mR2#sV5%wZ9^yB1*nJ4(cF6_gH0)dA+eQ~lO{iU[Y}8P]3rT|5W",
        "your-secret-key-change-in-production",
    }
)


def is_valid_admin_jwt(token: Optional[str]) -> bool:
    """Xác thực chữ ký + hạn dùng + `type == 'admin'` trong RAM (không truy vấn DB)."""
    raw = (token or "").strip()
    if not raw or raw.count(".") != 2:
        return False
    secret = (getattr(settings, "SECRET_KEY", "") or "").strip()
    if not secret or secret in _DISALLOWED_SECRET_KEYS or "change-this" in secret:
        return False
    algorithm = getattr(settings, "ALGORITHM", "HS256") or "HS256"
    try:
        payload = jwt.decode(raw, secret, algorithms=[algorithm])
    except JWTError:
        return False
    except Exception:
        return False
    if payload.get("type") != "admin":
        return False
    sub = payload.get("sub")
    if sub is None:
        return False
    try:
        int(sub)
    except (TypeError, ValueError):
        return False
    return True


def is_admin_auth_bootstrap_path(path: str) -> bool:
    norm = (path or "").rstrip("/")
    return norm in _ADMIN_AUTH_BOOTSTRAP_PATHS


def is_admin_check_setup_path(path: str) -> bool:
    return (path or "").rstrip("/") == _ADMIN_CHECK_SETUP_PATH


def detect_admin_scope(scope: Mapping[str, object]) -> Tuple[bool, bool]:
    """Trả `(is_authenticated_admin, is_admin_auth_bootstrap)` từ ASGI scope."""
    raw_headers = scope.get("headers") or []
    headers = _header_map_from_scope(raw_headers)  # type: ignore[arg-type]
    authenticated = any(is_valid_admin_jwt(tok) for tok in _extract_candidate_admin_tokens(headers))
    path = str(scope.get("path") or "")
    bootstrap = is_admin_auth_bootstrap_path(path)
    return authenticated, bootstrap


def set_request_admin_context(
    *,
    authenticated: bool,
    bootstrap: bool = False,
) -> Tuple[contextvars.Token[bool], contextvars.Token[bool]]:
    t1 = _admin_authenticated_ctx.set(bool(authenticated))
    t2 = _admin_bootstrap_ctx.set(bool(bootstrap))
    return t1, t2


def reset_request_admin_context(
    tokens: Tuple[contextvars.Token[bool], contextvars.Token[bool]],
) -> None:
    t1, t2 = tokens
    _admin_authenticated_ctx.reset(t1)
    _admin_bootstrap_ctx.reset(t2)


def is_admin_authenticated_request() -> bool:
    return bool(_admin_authenticated_ctx.get())


def is_admin_auth_bootstrap_request() -> bool:
    return bool(_admin_bootstrap_ctx.get())


def is_admin_db_priority_request() -> bool:
    """True khi request được ưu tiên dùng pool DB riêng cho quản trị và không bị 503 do pool storefront đầy."""
    return bool(_admin_authenticated_ctx.get() or _admin_bootstrap_ctx.get())
