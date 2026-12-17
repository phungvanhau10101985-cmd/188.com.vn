"""One-off: OCR this sheet and record which engine the server pipeline picks."""
import sys
from pathlib import Path
from types import SimpleNamespace

BACKEND = Path(r"e:\python-code\188-com-vn\backend")
sys.path.insert(0, str(BACKEND))

from app.core.config import settings
from app.services.image_localization_service import LegacyImageLocalizationPipeline, PartProcessOutcome
from app.services.image_localization_tool.nano_rules import apparel_sheet_kinds, image_loc_sheet_kinds

SRC = Path(
    r"C:\Users\Mr Hau\.cursor\projects\e-python-code-188-com-vn\assets"
    r"\c__Users_Mr_Hau_AppData_Roaming_Cursor_User_workspaceStorage_37fbdb4f55da7b8528b073a5d2e154f5_images_image-c608edc5-e19f-4e4d-a869-df2c1f2fabea.png"
)


def main() -> None:
    raw = SRC.read_bytes()
    probe = LegacyImageLocalizationPipeline(
        "vi", None, allows_ai_image_models=False, gemini_mode="api", dry_run=True
    )
    norm = probe._normalize_ocr(probe.OCRProcessor().process_image(raw))
    image = probe._decode_image_bytes(raw)
    texts = [str(item.get("text") or "") for item in norm]
    print("SETTINGS_AI_JOBS", bool(getattr(settings, "IMAGE_LOCALIZATION_AI_IMAGE_JOBS_ALLOWED", False)))
    print("SETTINGS_GEMINI_MODE", getattr(settings, "IMAGE_LOCALIZATION_GEMINI_MODE", "api"))
    print("OCR_COUNT", len(texts))
    print("SHEET_KINDS", image_loc_sheet_kinds(norm))
    print("APPAREL_KINDS", apparel_sheet_kinds(norm))
    print("OCR")
    for line in texts[:24]:
        print(" -", line)
    data = {
        "image_data": image,
        "ocr_results": norm,
        "original_url": "trial://size-laundry/source.png",
        "filename": "size-laundry.png",
        "is_split_part": False,
    }
    product = SimpleNamespace(product_id="route-test", code="route-test", id=0, product_info={})
    cases = [
        ("default_local", False, "api", False),
        ("job_gemini", True, "api", True),
        ("job_gpt", True, "openai", True),
    ]
    for label, allow_ai, mode, apparel in cases:
        pipe = LegacyImageLocalizationPipeline(
            "vi",
            None,
            allows_ai_image_models=allow_ai,
            gemini_mode=mode,
            apparel_sheets=apparel,
            dry_run=True,
        )
        seen = []

        def gpt(_data, _translator, _img_proc, _image, _filename, _blocks, strip_photos=False, _seen=seen, _mode=mode):
            engine = "gpt" if _mode == "openai" else "gemini"
            _seen.append(f"{engine}:strip={strip_photos}")
            return PartProcessOutcome("processed", image, "stub", detail={"image_engine": engine})

        def local(*_args, **_kwargs):
            seen.append("local")
            return ("kept", image, "stub local")

        pipe._run_gpt_image = gpt
        pipe._process_local = local
        outcome = pipe._process_image_part(data, pipe.TextTranslator(), pipe.ImageProcessor(), product=product)
        print(
            "CASE",
            label,
            "CALLED",
            seen or ["none"],
            "ACTION",
            outcome.action,
            "MESSAGE",
            outcome.message,
        )


if __name__ == "__main__":
    main()
