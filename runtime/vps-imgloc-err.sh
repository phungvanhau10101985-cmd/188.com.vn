#!/bin/bash
echo "=== TIME ==="
date '+%F %T %Z'
echo "=== JOBS ==="
sudo -u postgres psql -d 188comvn -At -F '|' -c "SELECT job_id, status, phase, current, total, done, failed, skipped, updated_at FROM image_localization_jobs ORDER BY updated_at DESC NULLS LAST LIMIT 3;"
echo "=== MESSAGE ==="
sudo -u postgres psql -d 188comvn -At -c "SELECT message FROM image_localization_jobs ORDER BY updated_at DESC NULLS LAST LIMIT 1;"
echo "=== WORKER ==="
ps -eo pid,etime,stat,cmd | awk '/image_localization_worker.py/ && !/awk/ {print}'
echo "=== LOG ==="
log=/root/.pm2/logs/188-imgloc-worker-error.log
if [ -f "$log" ]; then
  grep -nE "FATAL|ERROR|Traceback|403|Permission denied|retry_exhausted|Exception" "$log" | tail -n 30
else
  echo "(no error log)"
fi
echo "=== OUT TAIL ==="
out=/root/.pm2/logs/188-imgloc-worker-out.log
if [ -f "$out" ]; then
  tail -n 40 "$out"
fi
