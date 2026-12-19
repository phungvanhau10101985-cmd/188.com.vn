"""Kiểm thử hồi quy bảo mật: xác thực admin, path traversal, Excel formula injection."""
import asyncio

import httpx
from fastapi import FastAPI

from app.api.endpoints import categories, category_seo, debug, import_export
from app.services.purchase_ems_dispatch import _safe_excel_str
from app.services.purchase_flow import _safe_excel_cell


def _build_test_app() -> FastAPI:
    app = FastAPI()
    app.include_router(categories.router, prefix="/api/v1/categories")
    app.include_router(category_seo.router, prefix="/api/v1/category-seo")
    app.include_router(import_export.router, prefix="/api/v1/import-export")
    app.include_router(debug.router, prefix="/api/v1/debug")
    return app


def test_unauthenticated_requests_blocked_on_admin_endpoints():
    app = _build_test_app()
    protected_calls = [
        ("POST", "/api/v1/categories/", {"name": "Hack", "slug": "hack"}),
        ("PUT", "/api/v1/categories/1", {"name": "Hack"}),
        ("GET", "/api/v1/category-seo/scan", None),
        ("POST", "/api/v1/category-seo/gemini-targets/run", {}),
        ("POST", "/api/v1/category-seo/seo-bodies/generate", None),
        ("POST", "/api/v1/category-seo/rules/apply", None),
        ("DELETE", "/api/v1/category-seo/rules/1", None),
        ("PUT", "/api/v1/category-seo/app-settings", {"gemini_auto_enabled": True}),
        ("GET", "/api/v1/import-export/export/excel", None),
        ("GET", "/api/v1/import-export/download/latest-export", None),
        ("GET", "/api/v1/import-export/download/export/export_products.xlsx", None),
        ("GET", "/api/v1/import-export/import/status", None),
        ("GET", "/api/v1/import-export/import/excel/job/fake-job-id", None),
        ("POST", "/api/v1/import-export/fix/slugs", None),
        ("GET", "/api/v1/import-export/test-connection", None),
        ("GET", "/api/v1/debug/debug/products/count", None),
    ]

    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            for method, path, payload in protected_calls:
                resp = await client.request(method, path, json=payload)
                assert resp.status_code in (401, 403), f"{method} {path} returned {resp.status_code}"

    asyncio.run(_run())


def test_download_export_file_blocks_path_traversal_even_for_admin():
    app = _build_test_app()
    # Cho qua lớp phân quyền để kiểm tra riêng lớp chống path traversal
    for route in import_export.router.routes:
        if getattr(route, "path", "") == "/download/export/{filename}":
            for dep in route.dependant.dependencies:
                if dep.call is not None:
                    app.dependency_overrides[dep.call] = lambda: object()

    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            for bad_name in ("..%2F..%2F.env", "..%5C.env", ".env", "notes.txt", ".."):
                resp = await client.get(f"/api/v1/import-export/download/export/{bad_name}")
                assert resp.status_code in (400, 404), f"{bad_name} returned {resp.status_code}"

    asyncio.run(_run())


def test_excel_formula_injection_sanitized():
    for payload in ("=CMD|' /C calc'!A0", "+1+1", "-2+3", "@SUM(A1:A5)", "\t=1+1", "\r=1+1"):
        assert _safe_excel_cell(payload) == "'" + payload
        assert _safe_excel_str(payload) == "'" + payload

    # Chuỗi bình thường và số không bị thêm dấu nháy
    assert _safe_excel_cell("Nguyễn Văn A") == "Nguyễn Văn A"
    assert _safe_excel_cell(150000) == 150000
    assert _safe_excel_str("DH2463") == "DH2463"
