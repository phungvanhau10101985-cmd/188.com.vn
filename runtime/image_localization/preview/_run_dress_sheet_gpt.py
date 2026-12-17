"""Preview: bảng size/giặt váy đi GPT, không ghi kho."""
import sys
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np

BACKEND = Path(r"e:\python-code\188-com-vn\backend")
sys.path.insert(0, str(BACKEND))

from app.services.image_localization_service import LegacyImageLocalizationPipeline

SRC = Path(
    r"C:\Users\Mr Hau\.cursor\projects\e-python-code-188-com-vn\assets"
    r"\c__Users_Mr_Hau_AppData_Roaming_Cursor_User_workspaceStorage_37fbdb4f55da7b8528b073a5d2e154f5_images_image-e84c633d-d7b8-4ece-8651-fb54cec4e40b.png"
)
OUT = Path(r"e:\python-code\188-com-vn\runtime\image_localization\preview\sizechart_dress_gpt.jpg")


def main() -> None:
    image_bytes = SRC.read_bytes()
    arr = np.frombuffer(image_bytes, np.uint8)
    decoded = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    height, width = decoded.shape[:2]
    pipeline = LegacyImageLocalizationPipeline(
        "vi",
        gemini=None,
        allows_ai_image_models=False,
        gemini_mode="openai",
        apparel_sheets=True,
        dry_run=True,
    )
    min_width = pipeline.ImageMerger().min_image_width
    print("WIDTH", width)
    print("HEIGHT", height)
    print("MIN", min_width)
    if width < min_width:
        print("GATE DELETE")
        return
    print("GATE PROCESS")

    def fake_upload(product, payload: bytes, filename: str) -> str:
        OUT.parent.mkdir(parents=True, exist_ok=True)
        OUT.write_bytes(payload)
        return str(OUT)

    pipeline._upload_bytes = fake_upload
    raw_out = OUT.with_name("sizechart_dress_gpt_raw.jpg")
    orig_edit = pipeline._gpt_edit

    def save_gpt(image_bytes: bytes, filename: str, url: str, prompt: str):
        output, msg = orig_edit(image_bytes, filename, url, prompt)
        raw_out.parent.mkdir(parents=True, exist_ok=True)
        raw_out.write_bytes(output)
        print("SAVED_RAW", raw_out.stat().st_size)
        return output, msg

    pipeline._gpt_edit = save_gpt
    product = SimpleNamespace(product_id="preview-dress", code="preview-dress", id=0)
    result = pipeline.process_single_image(
        product,
        "https://preview.local/sizechart-dress.png",
        image_bytes,
        "sizechart-dress.png",
    )
    print("STATUS", result.status)
    print("MESSAGE", result.message)
    detail = result.detail or {}
    print("KINDS", detail.get("sheet_kinds"))
    print("APPAREL", detail.get("apparel_sheet"))
    print("OUT", OUT if OUT.exists() else "(no file)")
    print("OUT_BYTES", OUT.stat().st_size if OUT.exists() else 0)


if __name__ == "__main__":
    main()
