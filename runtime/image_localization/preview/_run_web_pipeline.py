"""Run one local file through the same path the web job uses: process_urls."""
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
from app.services import shop_size_laundry_poster as poster_mod
from app.services.shop_size_laundry_poster import explicit_ai_image_requested

SRC = Path(
    r"C:\Users\Mr Hau\.cursor\projects\e-python-code-188-com-vn\assets"
    r"\c__Users_Mr_Hau_AppData_Roaming_Cursor_User_workspaceStorage_37fbdb4f55da7b8528b073a5d2e154f5_images_image-6cfd8a10-61ac-414f-a16f-36f3f01285b8.png"
)
SERVE = Path(r"e:\python-code\188-com-vn\runtime\image_localization\preview\_serve")
OUT = Path(r"e:\python-code\188-com-vn\runtime\image_localization\preview\dress_local_web_pipeline.jpg")
PORT = 8767

_orig_branch = poster_mod.localization_image_branch


def _traced_branch(**kwargs):
    branch = _orig_branch(**kwargs)
    print("BRANCH", branch, kwargs, flush=True)
    return branch


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    poster_mod.localization_image_branch = _traced_branch
    import app.services.image_localization_service as svc

    svc.localization_image_branch = _traced_branch

    SERVE.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(SRC, SERVE / "shoe.png")
    serve_dir = str(SERVE)

    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=serve_dir, **kwargs)

        def log_message(self, fmt, *args):
            return

    httpd = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{PORT}/shoe.png"

    product = SimpleNamespace(
        product_id="preview-shoe",
        code="preview-shoe",
        id=0,
        product_info={},
        shop_name_chinese="",
        category_id=None,
        subcategory="",
    )
    job_override = None
    allow_ai = resolve_allows_ai_image_models(product, job_override=job_override)
    explicit = explicit_ai_image_requested(product, job_override)
    size_ai = job_override is True
    gemini_mode = settings.IMAGE_LOCALIZATION_GEMINI_MODE
    gemini = build_gemini_image_adapter(language="vi", mode=gemini_mode)
    pipeline = LegacyImageLocalizationPipeline(
        "vi",
        gemini,
        allows_ai_image_models=allow_ai,
        gemini_mode=gemini_mode,
        explicit_other_ai=explicit,
        size_laundry_ai_enabled=size_ai,
        dry_run=True,
    )

    def fake_upload(product, payload: bytes, filename: str) -> str:
        OUT.parent.mkdir(parents=True, exist_ok=True)
        OUT.write_bytes(payload)
        return str(OUT)

    pipeline._upload_bytes = fake_upload
    notes = []
    print("EXPLICIT_ONLY", settings.IMAGE_LOCALIZATION_AI_IMAGE_EXPLICIT_ONLY, flush=True)
    print("ALLOW_AI", allow_ai, "EXPLICIT_OTHER", explicit, "SIZE_AI", size_ai, "MODE", gemini_mode, flush=True)
    try:
        results = pipeline.process_urls(
            product,
            [url],
            progress_cb=lambda msg: notes.append(msg) or print("PROGRESS", msg, flush=True),
        )
    finally:
        httpd.shutdown()
        try:
            gemini.close()
        except Exception:
            pass

    res = results.get(url) or next(iter(results.values()), None)
    print("NOTES", " | ".join(notes), flush=True)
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
