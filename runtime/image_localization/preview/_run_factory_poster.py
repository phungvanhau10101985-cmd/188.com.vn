"""One-off: localize the factory poster through the web job path."""
import logging
import shutil
import sys
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

BACKEND = Path(r"e:\python-code\188-com-vn\backend")
sys.path.insert(0, str(BACKEND))

from app.core.config import settings
from app.services.image_localization_service import (
    LegacyImageLocalizationPipeline,
    build_gemini_image_adapter,
    resolve_allows_ai_image_models,
)
from app.services.shop_size_laundry_poster import explicit_ai_image_requested

SRC = Path(
    r"C:\Users\Mr Hau\.cursor\projects\e-python-code-188-com-vn\assets"
    r"\c__Users_Mr_Hau_AppData_Roaming_Cursor_User_workspaceStorage_37fbdb4f55da7b8528b073a5d2e154f5_images_image-2d738bd6-e0f7-4a37-9477-cd596aae821e.jpg"
)
SERVE = Path(r"e:\python-code\188-com-vn\runtime\image_localization\preview\_serve")
OUT = Path(r"e:\python-code\188-com-vn\runtime\image_localization\preview\factory_poster_web.jpg")
PORT = 8773


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    if not SRC.is_file():
        raise SystemExit(f"missing source: {SRC}")
    SERVE.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(SRC, SERVE / "factory.jpg")

    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(SERVE), **kwargs)

        def log_message(self, fmt, *args):
            return

    httpd = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{PORT}/factory.jpg"

    product = SimpleNamespace(
        product_id="preview-factory",
        code="preview-factory",
        id=0,
        product_info={},
        shop_name_chinese="",
        category_id=None,
        subcategory="",
    )
    job_override = None
    allow_ai = resolve_allows_ai_image_models(product, job_override=job_override)
    explicit = explicit_ai_image_requested(product, job_override)
    gemini_mode = settings.IMAGE_LOCALIZATION_GEMINI_MODE
    gemini = build_gemini_image_adapter(language="vi", mode=gemini_mode)
    pipeline = LegacyImageLocalizationPipeline(
        "vi",
        gemini,
        allows_ai_image_models=allow_ai,
        gemini_mode=gemini_mode,
        explicit_other_ai=explicit,
        size_laundry_ai_enabled=False,
        dry_run=True,
    )

    def fake_upload(product, payload: bytes, filename: str) -> str:
        OUT.parent.mkdir(parents=True, exist_ok=True)
        OUT.write_bytes(payload)
        return str(OUT)

    pipeline._upload_bytes = fake_upload
    print("ALLOW_AI", allow_ai, "MODE", gemini_mode, "SRC_BYTES", SRC.stat().st_size, flush=True)
    try:
        results = pipeline.process_urls(
            product,
            [url],
            progress_cb=lambda msg: print("PROGRESS", msg, flush=True),
        )
    finally:
        httpd.shutdown()
        try:
            gemini.close()
        except Exception:
            pass

    res = results.get(url) or next(iter(results.values()), None)
    if res is None:
        print("STATUS missing", flush=True)
        print("KEYS", list(results), flush=True)
        return
    print("STATUS", res.status, flush=True)
    print("MESSAGE", res.message, flush=True)
    print("DETAIL", res.detail, flush=True)
    print("OUT", OUT if OUT.exists() else "(no file)", flush=True)
    print("OUT_BYTES", OUT.stat().st_size if OUT.exists() else 0, flush=True)


if __name__ == "__main__":
    main()
