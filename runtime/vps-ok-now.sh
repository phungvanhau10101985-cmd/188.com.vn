#!/bin/bash
echo "=== TIME ==="
date '+%F %T %Z'
echo "=== LOAD / MEM ==="
uptime
awk '/MemAvailable|MemTotal|SwapFree/ {print}' /proc/meminfo
echo "=== PM2 ==="
pm2 jlist 2>/dev/null | python3 -c '
import json,sys,time
apps=json.load(sys.stdin)
now=time.time()*1000
for a in apps:
    e=a.get("pm2_env") or {}
    name=a.get("name")
    st=e.get("status")
    up=e.get("pm_uptime") or 0
    mins=int((now-up)/60000) if up else 0
    print(f"{name}\t{st}\trestarts={e.get(\"restart_time\")}\tup={mins}m\tcpu={a.get(\"monit\",{}).get(\"cpu\")}\tmem={a.get(\"monit\",{}).get(\"memory\")}")
'
echo "=== HTTP ==="
for u in \
  "http://127.0.0.1:8001/health" \
  "http://127.0.0.1:8001/health/storefront" \
  "http://127.0.0.1:8001/api/v1/products/?limit=1&skip_total=true" \
  "http://127.0.0.1:3001/robots.txt"
do
  curl -s -o /dev/null -w "%{http_code} %{time_total}s $u\n" --max-time 15 "$u" || echo "fail $u"
done
echo "=== WATCHDOG TAIL ==="
tail -n 12 /var/log/188-watchdog-api.log 2>/dev/null || echo "(no api watchdog log)"
echo "=== IMGLOC ==="
cd /var/www/188.com.vn
sudo -u postgres psql -d 188comvn -At -c "SELECT id, status, phase, left(coalesce(message,''),160), updated_at FROM image_localization_jobs ORDER BY updated_at DESC NULLS LAST LIMIT 1;" 2>/dev/null || echo "(no job query)"
pid=$(ps -eo pid,cmd | awk '/image_localization_worker.py/ && !/awk/ {print $1; exit}')
echo "supervisor=$pid"
if [ -n "$pid" ]; then
  tr '\0' '\n' < /proc/$pid/environ | grep -E '^IMAGE_LOCALIZATION_WORKER_MAX_AS_MB=|^IMAGE_LOCALIZATION_RESUME_MIN_AVAILABLE_MB=' || true
  child=$(ps -eo pid,ppid,stat,rss,vsz,cmd | awk -v p="$pid" '$2==p {print}')
  echo "$child"
fi
