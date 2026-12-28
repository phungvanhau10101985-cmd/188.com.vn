"""Cổng giới hạn request: không khoá chết, không rò chỗ, admin và webhook tiền không phải chờ."""
import asyncio

import pytest

from app.core import admin_request_context as ctx
from app.middleware.request_gate import RequestGateMiddleware


def _scope(path="/api/v1/products", kind="http"):
    return {"type": kind, "path": path, "headers": [], "method": "GET"}


async def _call(gate, scope):
    sent = []

    async def send(message):
        sent.append(message)

    await gate(scope, None, send)
    return sent[0]["status"] if sent else None


def _gate(app, **kw):
    return RequestGateMiddleware(app, **{"max_in_flight": 2, "max_wait_seconds": 5, "max_queue": 100, **kw})


def _app(state, hold=0.01):
    async def app(scope, receive, send):
        state["now"] = state.get("now", 0) + 1
        state["max"] = max(state.get("max", 0), state["now"])
        try:
            await asyncio.sleep(hold)
            if scope["path"] == "/boom":
                raise RuntimeError("boom")
            await send({"type": "http.response.start", "status": 200, "headers": []})
        finally:
            state["now"] -= 1

    return app


def test_burst_is_queued_and_all_served():
    state = {}

    async def main():
        gate = _gate(_app(state))
        codes = await asyncio.gather(*[_call(gate, _scope()) for _ in range(40)])
        return gate, codes

    gate, codes = asyncio.run(main())
    assert set(codes) == {200} and state["max"] == 2
    assert gate._in_flight == 0 and not gate._waiters


def test_full_queue_and_long_wait_get_503():
    async def main():
        full = _gate(_app({}, hold=0.2), max_queue=1)
        codes = await asyncio.gather(*[_call(full, _scope()) for _ in range(5)])
        slow = _gate(_app({}, hold=0.3), max_wait_seconds=0.05)
        waited = await asyncio.gather(*[_call(slow, _scope()) for _ in range(3)])
        return sorted(codes), sorted(waited), full, slow

    codes, waited, full, slow = asyncio.run(main())
    assert codes == [200, 200, 200, 503, 503]
    assert waited == [200, 200, 503]
    assert full._in_flight == slow._in_flight == 0


def test_errors_and_cancelled_waiters_give_their_slot_back():
    async def main():
        gate = _gate(_app({}, hold=0.05), max_in_flight=1)
        first = asyncio.create_task(_call(gate, _scope("/boom")))
        await asyncio.sleep(0.01)
        waiting = asyncio.create_task(_call(gate, _scope()))
        await asyncio.sleep(0.01)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        with pytest.raises(RuntimeError):
            await first
        return gate, await _call(gate, _scope())

    gate, code = asyncio.run(main())
    assert code == 200 and gate._in_flight == 0


@pytest.mark.parametrize("path", ["/health/storefront", "/api/v1/sepay/webhook", "/api/sepay-webhook"])
def test_health_and_payment_webhook_never_wait(path):
    async def main():
        gate = _gate(_app({}, hold=0.2), max_in_flight=1, max_queue=0)
        busy = asyncio.create_task(_call(gate, _scope()))
        await asyncio.sleep(0.01)
        out = await asyncio.gather(_call(gate, _scope(path)), _call(gate, _scope()))
        await busy
        return out

    assert asyncio.run(main()) == [200, 503]


def test_admin_never_waits():
    async def main():
        gate = _gate(_app({}, hold=0.2), max_in_flight=1, max_queue=0)
        busy = asyncio.create_task(_call(gate, _scope()))
        await asyncio.sleep(0.01)
        ctx.set_request_admin_context(authenticated=True)
        code = await _call(gate, _scope())
        await busy
        return code

    assert asyncio.run(main()) == 200
