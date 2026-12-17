#!/bin/bash
date
pm2 list
echo
echo "=== 8001 ==="
ss -lntp | grep 8001 || echo "8001 not listening"
echo
echo "=== last api out ==="
tail -n 40 /root/.pm2/logs/188-api-out.log
echo
echo "=== last api err (no urllib3) ==="
grep -v InsecureRequestWarning /root/.pm2/logs/188-api-error.log | grep -v 'warnings.warn' | tail -n 40
echo
echo "=== health ==="
curl -sS -w "\nhealth=%{http_code} time=%{time_total}\n" --max-time 15 http://127.0.0.1:8001/health || echo health_fail
echo
echo "=== watchdog tail ==="
tail -n 15 /var/log/188-watchdog.log
echo
python3 - <<'PY'
import json, datetime, subprocess
data=json.loads(subprocess.check_output(["pm2","jlist"], text=True))
tz=datetime.timezone(datetime.timedelta(hours=7))
for p in data:
    if p.get("name")!="188-api": continue
    env=p.get("pm2_env") or {}
    up=env.get("pm_uptime")
    ts=datetime.datetime.fromtimestamp(up/1000, tz).strftime("%H:%M:%S") if up else "-"
    print("188-api status", env.get("status"), "restarts", env.get("restart_time"), "last_start", ts, "pid", p.get("pid"))
PY
