"""One-off: run one image through the local localization branch (no Gemini/GPT)."""
import sys
from pathlib import Path
from types import SimpleNamespace

BACKEND = Path(r"e:\python-code\188-com-vn\backend")
sys.path.insert(0, str(BACKEND))

from app.services.image_localization_service import LegacyImageLocalizationPipeline

SRC = Path(
    r"C:\Users\Mr Hau\.cursor\projects\e-python-code-188-com-vn\assets"
    r"\c__Users_Mr_Hau_AppData_Roaming_Cursor_User_workspaceStorage_37fbdb4f55da7b8528b073a5d2e154f5_images_image-50268e12-3ef6-4afa-9a32-a41287321e8b.png"
)
OUT = Path(r"e:\python-code\188-com-vn\runtime\image_localization\preview\sizechart_local_branch.jpg")


def main() -> None:
    image_bytes = SRC.read_bytes()
    pipeline = LegacyImageLocalizationPipeline(
        "vi",
        gemini=None,
        allows_ai_image_models=False,
        gemini_mode="api",
    )
    assert pipeline.allows_ai_image_models is False
    assert pipeline.use_gemini_api_for_rich_images is False

    def fake_upload(product, payload: bytes, filename: str) -> str:
        OUT.parent.mkdir(parents=True, exist_ok=True)
        OUT.write_bytes(payload)
        return str(OUT)

    pipeline._upload_bytes = fake_upload
    product = SimpleNamespace(product_id="preview-bag", code="preview-bag", id=0)
    result = pipeline.process_single_image(
        product,
        "https://preview.local/sizechart.jpg",
        image_bytes,
        "sizechart.jpg",
    )
    print("STATUS", result.status)
    print("MESSAGE", result.message)
    print("AI_ALLOWED", pipeline.allows_ai_image_models)
    print("OUT", OUT if OUT.exists() else "(no file — kept/deleted)")
    print("OUT_BYTES", OUT.stat().st_size if OUT.exists() else 0)


if __name__ == "__main__":
    main()
