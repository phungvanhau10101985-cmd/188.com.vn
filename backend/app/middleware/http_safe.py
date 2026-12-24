"""
Middleware ASGI thuần — tránh lỗi h11 LocalProtocolError khi client ngắt kết nối sớm
và đọc body POST /auth/* cho cảnh báo đăng nhập (không dùng BaseHTTPMiddleware).
"""
from __future__ import annotations

import json
import logging
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.services.auth_failure_alert import is_customer_login_auth_path

logger = logging.getLogger(__name__)


def _is_client_disconnect_exc(exc: BaseException) -> bool:
    name = type(exc).__name__
    if name in ("LocalProtocolError", "ClientDisconnect", "EndOfStream"):
        return True
    msg = str(exc)
    return (
        "Can't send data when our state is ERROR" in msg
        or "after response already completed" in msg
    )


class ClientDisconnectSafeMiddleware:
    """Bọc send — client đóng tab/proxy cắt socket thì không log ERROR h11."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        async def send_wrapper(message: Message) -> None:
            try:
                await send(message)
            except Exception as exc:
                if _is_client_disconnect_exc(exc):
                    logger.debug(
                        "client disconnect during response %s %s",
                        scope.get("method"),
                        scope.get("path"),
                    )
                    return
                raise

        await self.app(scope, receive, send_wrapper)


class AuthLoginBodyMiddleware:
    """Lưu email khách từ body POST đăng nhập vào scope (cho auth_failure_alert)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path") or ""
        method = (scope.get("method") or "GET").upper()
        if method != "POST" or not is_customer_login_auth_path(path, method):
            await self.app(scope, receive, send)
            return

        body = b""
        while True:
            message = await receive()
            if message["type"] != "http.request":
                if message["type"] == "http.disconnect":
                    return
                continue
            body += message.get("body", b"") or b""
            if not message.get("more_body", False):
                break

        if body:
            try:
                data = json.loads(body)
                if isinstance(data, dict):
                    raw = data.get("email")
                    if raw:
                        from app.core.email_identity import identity_email

                        v = identity_email(str(raw))
                        scope["auth_alert_email"] = v or str(raw).strip().lower()
            except Exception:
                pass

        async def receive_replay() -> Message:
            return {"type": "http.request", "body": body, "more_body": False}

        await self.app(scope, receive_replay, send)


class LastResortJsonMiddleware:
    """Bắt exception trước khi stream response — tránh BaseHTTPMiddleware."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        response_started = False

        async def send_wrapper(message: Message) -> None:
            nonlocal response_started
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception as exc:
            if _is_client_disconnect_exc(exc):
                return
            log = logging.getLogger("last_resort_json")
            method = scope.get("method")
            path = scope.get("path")
            if response_started:
                # Response đã bắt đầu stream/flush; không thể gửi JSON lỗi lần 2.
                log.exception("late exception after response started %s %s", method, path)
                return
            from starlette.responses import JSONResponse
            from app.db.retry import TransientDbError, is_transient_db_error

            if isinstance(exc, TransientDbError) or is_transient_db_error(exc):
                # Giữ đúng 503 + Retry-After thay vì biến lỗi DB tạm thời (QueuePool / SSL drop / too many clients) thành 500.
                log.warning("Transient DB error %s %s: %s", method, path, exc)
                response = JSONResponse(
                    status_code=503,
                    content={
                        "detail": "Cơ sở dữ liệu tạm thời không phản hồi — vui lòng thử lại sau vài giây"
                    },
                    headers={"Retry-After": "3"},
                )
                await response(scope, receive, send_wrapper)
                return

            log.exception("%s %s", method, path)
            response = JSONResponse(
                status_code=500,
                content={"detail": str(exc).strip() or exc.__class__.__name__},
            )
            await response(scope, receive, send_wrapper)
