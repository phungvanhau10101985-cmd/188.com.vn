#!/bin/bash
/var/www/188.com.vn/backend/.venv/bin/python - << 'PY'
from pathlib import Path
from google.cloud import vision

path = Path("/var/www/188.com.vn/backend/runtime/image_localization/gcp-vision-service-account.json")
png = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010802000000907753de"
    "0000000c4944415408d763f8cf000005fe02fea7a3a0c40000000049454e44ae426082"
)
client = vision.ImageAnnotatorClient.from_service_account_file(str(path))
try:
    resp = client.text_detection(image=vision.Image(content=png))
    err = resp.error
    print("call=ok")
    print("error_code", getattr(err, "code", None))
    print("error_message", (getattr(err, "message", "") or "")[:300])
except Exception as exc:
    print("call=denied")
    print(type(exc).__name__)
    text = str(exc).replace("\n", " ")
    print(text[:500])
PY
