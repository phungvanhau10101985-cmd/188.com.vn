"""One-off: localize the customization poster through the local branch."""
import sys
from pathlib import Path
from types import SimpleNamespace

BACKEND = Path(r"e:\python-code\188-com-vn\backend")
sys.path.insert(0, str(BACKEND))

from app.services.image_localization_service import LegacyImageLocalizationPipeline

SRC = Path(
    r"C:\Users\Mr Hau\.cursor\projects\e-python-code-188-com-vn\assets"
    r"\c__Users_Mr_Hau_AppData_Roaming_Cursor_User_workspaceStorage_37fbdb4f55da7b8528b073a5d2e154f5_images_image-f19acd25-d0f2-4e5a-a1b5-3851f7507d24.png"
)
OUT = Path(r"e:\python-code\188-com-vn\runtime\image_localization\preview\sizechart_dress_local.jpg")


def main() -> None:
    image_bytes = SRC.read_bytes()
    pipeline = LegacyImageLocalizationPipeline(
        "vi",
        gemini=None,
        allows_ai_image_models=False,
        gemini_mode="openai",
        dry_run=True,
    )

    def fake_upload(product, payload: bytes, filename: str) -> str:
        OUT.parent.mkdir(parents=True, exist_ok=True)
        OUT.write_bytes(payload)
        return str(OUT)

    pipeline._upload_bytes = fake_upload
    product = SimpleNamespace(product_id="preview-custom", code="preview-custom", id=0)
    result = pipeline.process_single_image(
        product,
        "https://preview.local/sizechart-dress.png",
        image_bytes,
        "sizechart-dress.png",
    )
    print("STATUS", result.status)
    print("MESSAGE", result.message)
    print("OUT", OUT if OUT.exists() else "(no file)")
    print("OUT_BYTES", OUT.stat().st_size if OUT.exists() else 0)


if __name__ == "__main__":
    main()
