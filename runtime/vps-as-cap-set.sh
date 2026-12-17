#!/bin/bash
envf=/var/www/188.com.vn/backend/.env
if grep -qE '^IMAGE_LOCALIZATION_WORKER_MAX_AS_MB=' "$envf"; then
  sed -i -E 's|^IMAGE_LOCALIZATION_WORKER_MAX_AS_MB=.*|IMAGE_LOCALIZATION_WORKER_MAX_AS_MB=2500|' "$envf"
else
  printf '\nIMAGE_LOCALIZATION_WORKER_MAX_AS_MB=2500\n' >> "$envf"
fi
echo "=== ENV ==="
grep -E '^IMAGE_LOCALIZATION_WORKER_MAX_AS_MB=|^IMAGE_LOCALIZATION_RESUME_MIN_AVAILABLE_MB=' "$envf"
echo "=== RUNNING LIMIT ==="
pid=$(ps -eo pid,cmd | awk '/image_localization_worker.py/ && !/awk/ {print $1; exit}')
echo "supervisor=$pid"
if [ -n "$pid" ]; then
  tr '\0' '\n' < /proc/$pid/environ | grep -E '^IMAGE_LOCALIZATION_WORKER_MAX_AS_MB=|^IMAGE_LOCALIZATION_RESUME_MIN_AVAILABLE_MB=' || echo "(supervisor environ unset)"
fi
child=$(ps -eo pid,ppid,cmd | awk -v p="$pid" '$2==p && /spawn_main/ {print $1; exit}')
echo "child=$child"
if [ -n "$child" ]; then
  awk '/Max address space/ {print}' /proc/$child/limits
fi
