"""One product image through the same size/laundry path the server job uses."""
import logging
import shutil
import sys
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

BACKEND = Path(r"e:\python-code\188-com-vn\backend")
sys.path.insert(0, str(BACKEND))

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

from app.services.image_localization_service import LegacyImageLocalizationPipeline
runtime\image_localization\preview\_run_sizechart_server.py

SRC = Path(
    r"C:\Users\Mr Hau\.cursor\projects\e-python-code-188-com-vn\assets"
    r"\c__Users_Mr_Hau_AppData_Roaming_Cursor_User_workspaceStorage_37fbdb4f55da7b8528b073a5d2e154f5_images_image-698d9107-80df-472d-b175-21ca94ed306e.png"
)
SERVE = Path(r"e:\python-code\188-com-vn\runtime\image_localization\preview\_serve")
OUT = Path(r"e:\python-code\188-com-vn\runtime\image_localization\preview\sizechart_server_like.jpg")
PORT = 8767


def main() -> None:
    if not SRC.exists():
        raise SystemExit(f"missing source {SRC}")
    SERVE.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(SRC, SERVE / "sizechart.png")
    serve_dir = str(SERVE)

    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=serve_dir, **kwargs)

        def log_message(self, fmt, *args):
            return

    httpd = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{PORT}/sizechart.png"

    pipeline = LegacyImageLocalizationPipeline(
        "vi",
        gemini=None,
        allows_ai_image_models=True,
        gemini_mode="api",
        explicit_other_ai=False,
        size_laundry_ai_enabled=True,
        dry_run=True,
    )
    print("GPT_MODEL", pipeline.size_laundry_gpt._model)
    print("GPT_AUTH", pipeline.size_laundry_gpt.check_auth())
    print("SIZE_LAUNDRY_AI", pipeline.size_laundry_ai_enabled)
    print("EXPLICIT_OTHER_AI", pipeline.explicit_other_ai)
    print("DRY_RUN", pipeline.dry_run)

    def fake_upload(product, payload: bytes, filename: str) -> str:
        OUT.parent.mkdir(parents=True, exist_ok=True)
        OUT.write_bytes(payload)
        return str(OUT)

    pipeline._upload_bytes = fake_upload
    product = SimpleNamespace(product_id="preview-sizechart", code="preview-sizechart", id=0)
    try:
        results = pipeline.process_urls(
            product,
            [url],
            progress_cb=lambda msg: print("PROGRESS", msg, flush=True),
        )
    finally:
        httpd.shutdown()

    res = results.get(url)
    print("STATUS", getattr(res, "status", None))
    print("MESSAGE", getattr(res, "message", None))
    print("DETAIL", getattr(res, "detail", None))
    print("FINAL", getattr(res, "final_url", None))
    print("OUT_BYTES", OUT.stat().st_size if OUT.exists() else 0)


if __name__ == "__main__":
    main()
