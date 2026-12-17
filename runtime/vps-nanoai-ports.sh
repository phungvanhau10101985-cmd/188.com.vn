#!/bin/bash
echo "=== TIME ==="
date
echo
echo "=== PM2 ==="
pm2 list
echo
echo "=== listen 3000 3001 8000 8001 ==="
ss -tlnp | grep -E ':3000|:3001|:8000|:8001' || true
echo
echo "=== next / cron / uvicorn ==="
ps -eo pid,ppid,args | grep -E 'next-server|nanoai-shop-cron|uvicorn main:app|spawn_main' | grep -v grep
echo
echo "=== ecosystem instances ==="
python3 - <<'PY'
import re
p="/var/www/Thu-do-online/ecosystem.config.cjs"
text=open(p,encoding="utf-8",errors="ignore").read()
# crude split by name
for m in re.finditer(r"name:\s*'([^']+)'[\s\S]{0,400}?instances:\s*(\d+)", text):
    print(m.group(1), "instances=", m.group(2))
PY
echo
echo "=== curl ==="
curl -sS -o /dev/null -w "3000=%{http_code} t=%{time_total}\n" --max-time 12 http://127.0.0.1:3000/ || echo 3000_fail
curl -sS -o /dev/null -w "8001=%{http_code}\n" --max-time 8 http://127.0.0.1:8001/health || echo 8001_fail
