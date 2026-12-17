"""One-off: same path as POST /image-localization/trials mode=local_only."""
import json
import sys
from pathlib import Path

BACKEND = Path(r"e:\python-code\188-com-vn\backend")
sys.path.insert(0, str(BACKEND))

from app.services.image_localization_trial import run_trial, trial_file_path

SRC = Path(
    r"C:\Users\Mr Hau\.cursor\projects\e-python-code-188-com-vn\assets"
    r"\c__Users_Mr_Hau_AppData_Roaming_Cursor_User_workspaceStorage_37fbdb4f55da7b8528b073a5d2e154f5_images_image-dfb7d9ba-7443-48c3-8d2e-fb093cdc4649.jpg"
)
OUT = Path(r"e:\python-code\188-com-vn\runtime\image_localization\preview\swan_local_trial.jpg")


def main() -> None:
    meta = run_trial(SRC.read_bytes(), "swan-poster.jpg", language="vi", mode="local_only")
    print("ENGINE", meta.get("engine"))
    print("MODEL", meta.get("model"))
    print("MODE", meta.get("mode"))
    print("STATUS", meta.get("status"))
    print("MESSAGE", meta.get("message"))
    print("ELAPSED_MS", meta.get("elapsed_ms"))
    print("DETAIL", json.dumps(meta.get("detail") or {}, ensure_ascii=False)[:2000])
    print("OCR")
    for line in meta.get("ocr_lines") or []:
        print(" -", line)
    print("LOGS")
    for line in meta.get("logs") or []:
        print(" |", line)
    path = trial_file_path(str(meta.get("id") or ""), "result")
    print("RESULT", path)
    if path is not None and path.is_file():
        OUT.parent.mkdir(parents=True, exist_ok=True)
        OUT.write_bytes(path.read_bytes())
        print("OUT", OUT, OUT.stat().st_size)


if __name__ == "__main__":
    main()
