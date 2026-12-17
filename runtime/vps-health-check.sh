#!/bin/bash
set -u
echo "=== TIME ==="
date
echo
echo "=== API OUT: startup / traceback / pool (last matches) ==="
grep -E 'Application startup|Started server process|Uvicorn running|Shutting down|QueuePool|TimeoutError|Traceback|MemoryError|CRITICAL' /root/.pm2/logs/188-api-out.log | tail -n 80
echo
echo "=== API ERR without urllib3 ==="
grep -v 'InsecureRequestWarning' /root/.pm2/logs/188-api-error.log | grep -v 'warnings.warn' | tail -n 80
echo
echo "=== WEB ERR ==="
cat /root/.pm2/logs/188-web-error.log
echo
echo "=== NGINX ACCESS FILES ==="
ls -lh /var/log/nginx 2>/dev/null | head -n 40
echo
echo "=== HEALTH LOCAL ==="
curl -sS -o /dev/null -w "api_health=%{http_code} time=%{time_total}\n" --max-time 8 http://127.0.0.1:8001/api/v1/health 2>/dev/null || echo "api_health_failed"
curl -sS -o /dev/null -w "web_local=%{http_code} time=%{time_total}\n" --max-time 8 http://127.0.0.1:3000/ 2>/dev/null || echo "web_local_failed"
curl -sS -o /dev/null -w "site_https=%{http_code} time=%{time_total}\n" --max-time 10 https://188.com.vn/ 2>/dev/null || echo "site_https_failed"
echo
echo "=== POSTGRES / REDIS if present ==="
ss -lntp | grep -E ':8001|:3000|:5432|:6379|:80|:443' || true
echo
echo "=== OOM / journal since Nov 18 ==="
journalctl --since "2026-11-18 00:00:00" --until "2026-11-19 23:59:59" -k 2>/dev/null | grep -Ei 'oom|killed process|out of memory' | tail -n 30
dmesg -T 2>/dev/null | grep -Ei 'oom|killed process' | tail -n 20
echo
echo "=== PM2 dump restart timestamps ==="
python3 - <<'PY'
import json, time, datetime
from pathlib import Path
p = Path("/root/.pm2/dump.pm2")
# live from pm2
import subprocess
raw = subprocess.check_output(["pm2","jlist"], text=True)
data = json.loads(raw)
for proc in data:
    env = proc.get("pm2_env") or {}
    name = proc.get("name")
    if name not in ("188-api","188-web","188-imgloc-worker","188-stock-worker"):
        continue
    up = env.get("pm_uptime")
    created = env.get("created_at")
    def ts(ms):
        if not ms: return "-"
        return datetime.datetime.fromtimestamp(ms/1000, datetime.timezone(datetime.timedelta(hours=7))).strftime("%Y-%m-%d %H:%M:%S +07")
    print(f"{name:22} status={env.get('status'):8} restarts={env.get('restart_time')} unstable={env.get('unstable_restarts')} created={ts(created)} last_start={ts(up)}")
PY
