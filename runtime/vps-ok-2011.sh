#!/bin/bash
echo "=== TIME ==="
date '+%F %T %Z'
echo "=== LOAD / MEM ==="
uptime
awk '/MemAvailable|MemTotal|SwapFree/ {print}' /proc/meminfo
echo "=== PM2 ==="
pm2 list
echo "=== HTTP ==="
for u in \
  "http://127.0.0.1:8001/health" \
  "http://127.0.0.1:8001/health/storefront" \
  "http://127.0.0.1:8001/api/v1/products/?limit=1&skip_total=true" \
  "http://127.0.0.1:3001/robots.txt"
do
  curl -s -o /dev/null -w "%{http_code} %{time_total}s $u\n" --max-time 15 "$u" || echo "fail $u"
done
echo "=== WATCHDOG ==="
tail -n 15 /var/log/188-watchdog.log 2>/dev/null || echo "(no log)"
echo "=== JOB ==="
sudo -u postgres psql -d 188comvn -At -F '|' -c "SELECT job_id, status, phase, current, total, done, failed, skipped, left(coalesce(message,''),180), updated_at FROM image_localization_jobs ORDER BY updated_at DESC NULLS LAST LIMIT 1;"
echo "=== CHILD ==="
pid=$(ps -eo pid,cmd | awk '/image_localization_worker.py/ && !/awk/ {print $1; exit}')
echo "supervisor=$pid"
child=$(ps -eo pid,ppid,cmd | awk -v p="$pid" '$2==p && /spawn_main/ {print $1; exit}')
echo "child=$child"
if [ -n "$child" ]; then
  awk '/VmSize|VmRSS|State|Threads/ {print}' /proc/$child/status
  awk '/Max address space/ {print}' /proc/$child/limits
  ps -o pid,stat,etime,pcpu,pmem -p "$child"
fi
echo "=== DB ==="
sudo -u postgres psql -d 188comvn -At -c "SELECT count(*) FROM pg_stat_activity WHERE datname='188comvn';"
sudo -u postgres psql -d 188comvn -At -c "SELECT count(*) FROM pg_stat_activity WHERE datname='188comvn' AND state='idle in transaction';"
sudo -u postgres psql -d 188comvn -At -c "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type='Lock';"
