#!/bin/bash
set -eu
cd /var/www/188.com.vn
echo "=== git ==="
git log -1 --oneline
echo "=== ecosystem ==="
grep -n "IMAGE_LOCALIZATION_WORKER_MAX_AS_MB\|IMAGE_LOCALIZATION_RESUME_MIN" deploy/ecosystem.config.cjs
echo "=== dotenv keys only ==="
grep -E '^IMAGE_LOCALIZATION_WORKER_MAX_AS_MB=|^IMAGE_LOCALIZATION_RESUME_MIN_AVAILABLE_MB=' backend/.env || echo "(khong co trong .env)"
echo "=== worker pid environ ==="
pid=$(pm2 pid 188-imgloc-worker)
echo "supervisor_pid=$pid"
tr '\0' '\n' < /proc/$pid/environ | grep -E '^IMAGE_LOCALIZATION_WORKER_MAX_AS_MB=|^IMAGE_LOCALIZATION_RESUME_MIN_AVAILABLE_MB=' || echo "(pm2 khong dat 2 bien nay)"
echo "=== child limits ==="
for p in $(ps -eo pid,ppid,cmd | awk -v ppid="$pid" '$2==ppid && /spawn_main/ {print $1}'); do
  echo "child=$p"
  awk '/Max address space/ {print}' /proc/$p/limits
  awk '/VmRSS|VmSize/ {printf "%s %.0fMB\n", $1, $2/1024}' /proc/$p/status
done
