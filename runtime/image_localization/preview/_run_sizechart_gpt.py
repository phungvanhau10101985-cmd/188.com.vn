"""Same size-chart image, GPT Image instead of Nano Banana. No local redraw."""
import sys
from pathlib import Path

import cv2
import numpy as np

BACKEND = Path(r"e:\python-code\188-com-vn\backend")
sys.path.insert(0, str(BACKEND))

from app.core.config import settings
from app.services.image_localization_service import (
    OpenAiGptImageAdapter,
    _encode_image_bytes,
    apply_brand_logo_top_right_bgr,
)
from app.services import image_localization_service as svc
from app.services.shop_size_laundry_poster import size_laundry_nano_prompt
from app.services.size_chart_model_remover import remove_fashion_model

SRC = Path(
    r"C:\Users\Mr Hau\.cursor\projects\e-python-code-188-com-vn\assets"
    r"\c__Users_Mr_Hau_AppData_Roaming_Cursor_User_workspaceStorage_37fbdb4f55da7b8528b073a5d2e154f5_images_image-698d9107-80df-472d-b175-21ca94ed306e.png"
)
OUT = Path(r"e:\python-code\188-com-vn\runtime\image_localization\preview\sizechart_gpt.jpg")


def main() -> None:
    key = (getattr(settings, "OPENAI_API_KEY", "") or "").strip()
    print("GPT_KEY_CONFIGURED", len(key) >= 10)
    if len(key) < 10:
        raise SystemExit("Thiếu OPENAI_API_KEY")
    adapter = OpenAiGptImageAdapter("vi")
    print("GPT_MODEL", adapter._model)
    print("GPT_QUALITY", adapter._quality)
    print("GPT_SIZE", adapter._size)
    svc._language_prompt = lambda language: size_laundry_nano_prompt("vi")

    raw = cv2.imdecode(np.frombuffer(SRC.read_bytes(), np.uint8), cv2.IMREAD_COLOR)
    if raw is None:
        raise SystemExit(f"Không đọc được {SRC}")
    image, removed = remove_fashion_model(raw)
    print("MODEL_REMOVED_BEFORE", removed)
    status, output, msg = adapter.process(_encode_image_bytes(image, "sizechart.jpg"), "sizechart.jpg", "preview")
    print("STATUS", status)
    print("MESSAGE", msg)
    if not output:
        raise SystemExit("GPT không trả ảnh")
    processed = cv2.imdecode(np.frombuffer(output, np.uint8), cv2.IMREAD_COLOR)
    if processed is None:
        raise SystemExit("Không decode được ảnh GPT")
    processed, removed_again = remove_fashion_model(processed)
    print("MODEL_REMOVED_AFTER", removed_again)
    final = apply_brand_logo_top_right_bgr(processed)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    ok, encoded = cv2.imencode(".jpg", final, [cv2.IMWRITE_JPEG_QUALITY, 92])
    if not ok:
        raise SystemExit("Không ghi được jpg")
    OUT.write_bytes(encoded.tobytes())
    print("OUT", OUT)
    print("OUT_BYTES", OUT.stat().st_size)
    print("OUT_SHAPE", final.shape)


if __name__ == "__main__":
    main()
