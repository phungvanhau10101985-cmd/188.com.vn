"""
Giới hạn số request HTTP xử lý cùng lúc trong một process API.

Vì sao cần: FastAPI chạy handler đồng bộ trong một nhóm luồng có hạn, và chỉ trả kết nối DB
SAU khi gửi xong phản hồi. Bước dựng phản hồi lại phải xin luồng. Khi request dồn về, mọi luồng
đều đứng chờ kết nối DB, còn các request đang giữ kết nối thì xếp hàng chờ luồng: hai bên khoá
nhau cho tới khi Postgres cắt kết nối (idle in transaction) → loạt 503/502.

Giữ số request đang xử lý nhỏ hơn số luồng thì request đang giữ kết nối luôn có luồng để kết thúc.
Request chờ ngoài cổng không giữ luồng, cũng không giữ kết nối.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from typing import Deque

from starlette.types import ASGIApp, Receive, Scope, Send

from app.core.admin_request_context import is_admin_db_priority_request

logger = logging.getLogger(__name__)

# Tiền đã chuyển và kiểm tra sức khoẻ: không xếp hàng, không từ chối.
_BYPASS_PATHS = frozenset({"/api/v1/sepay/webhook", "/api/sepay-webhook"})
_LOG_EVERY_SECONDS = 30.0


class RequestGateMiddleware:
    """``max_in_flight <= 0`` là tắt cổng."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        max_in_flight: int,
        max_wait_seconds: float,
        max_queue: int,
    ) -> None:
        self.app = app
        self.max_in_flight = int(max_in_flight)
        self.max_wait_seconds = float(max_wait_seconds)
        self.max_queue = int(max_queue)
        self._in_flight = 0
        self._waiters: Deque[asyncio.Future] = deque()
        self._rejected = 0
        self._last_log = 0.0

    def _bypass(self, scope: Scope) -> bool:
        if scope.get("type") != "http" or self.max_in_flight <= 0:
            return True
        path = str(scope.get("path") or "").rstrip("/")
        if path in _BYPASS_PATHS or path == "/health" or path.startswith("/health/"):
            return True
        return is_admin_db_priority_request()

    async def _acquire(self) -> bool:
        if self._in_flight < self.max_in_flight:
            self._in_flight += 1
            return True
        if len(self._waiters) >= self.max_queue:
            return False
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._waiters.append(fut)
        try:
            await asyncio.wait({fut}, timeout=self.max_wait_seconds)
        except asyncio.CancelledError:
            if fut.done():
                self._release()  # đã được nhường chỗ đúng lúc bị huỷ
            else:
                self._waiters.remove(fut)
            raise
        if fut.done():
            return True
        self._waiters.remove(fut)
        return False

    def _release(self) -> None:
        if self._waiters:
            self._waiters.popleft().set_result(None)  # nhường thẳng chỗ, _in_flight giữ nguyên
            return
        self._in_flight -= 1

    def _note_rejected(self) -> None:
        self._rejected += 1
        now = time.monotonic()
        if now - self._last_log < _LOG_EVERY_SECONDS:
            return
        self._last_log = now
        logger.warning(
            "API quá tải: từ chối %s request (đang xử lý %s, đang chờ %s)",
            self._rejected,
            self._in_flight,
            len(self._waiters),
        )
        self._rejected = 0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if self._bypass(scope):
            await self.app(scope, receive, send)
            return
        if not await self._acquire():
            self._note_rejected()
            from starlette.responses import JSONResponse

            response = JSONResponse(
                status_code=503,
                content={"detail": "Hệ thống đang đông khách, vui lòng thử lại sau vài giây"},
                headers={"Retry-After": "3"},
            )
            await response(scope, receive, send)
            return
        try:
            await self.app(scope, receive, send)
        finally:
            self._release()


def raise_threadpool_limit(total: int) -> None:
    """Nâng số luồng cho handler đồng bộ. Gọi trong event loop. Không bao giờ hạ thấp."""
    import anyio.to_thread

    limiter = anyio.to_thread.current_default_thread_limiter()
    if total > limiter.total_tokens:
        limiter.total_tokens = int(total)
