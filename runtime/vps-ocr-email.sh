#!/bin/bash
python3 - << 'PY'
import json, os
from pathlib import Path

def proc_env(pid):
    raw = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
    out = {}
    for item in raw:
        if b"=" in item:
            k, v = item.split(b"=", 1)
            out[k.decode()] = v.decode("utf-8", "replace")
    return out

pid = None
for line in os.popen("ps -eo pid,cmd").read().splitlines():
    if "image_localization_worker.py" in line and "awk" not in line:
        pid = line.split()[0]
        break
env = proc_env(pid) if pid else {}
keys = ("IMAGE_LOCALIZATION_GCP_KEY_FILE", "GOOGLE_APPLICATION_CREDENTIALS")
print("worker_pid", pid or "(none)")
candidates = []
for k in keys:
    val = (env.get(k) or "").strip()
    if val:
        print(f"worker_env {k}={val}")
        candidates.append(val)

env_file = Path("/var/www/188.com.vn/backend/.env")
if env_file.is_file():
    for line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k in keys and v and "PRIVATE KEY" not in v and not v.startswith("{"):
            print(f"dotenv {k}={v}")
            candidates.append(v)

default = Path("/var/www/188.com.vn/backend/runtime/image_localization/gcp-vision-service-account.json")
if default.is_file():
    print(f"default_file {default}")
    candidates.append(str(default))

seen = set()
for path in candidates:
    if path in seen:
        continue
    seen.add(path)
    p = Path(path)
    print("---")
    print("file", path)
    print("exists", p.is_file())
    if not p.is_file():
        continue
    data = json.loads(p.read_text(encoding="utf-8"))
    print("type", data.get("type"))
    print("project_id", data.get("project_id"))
    print("client_email", data.get("client_email"))
PY
