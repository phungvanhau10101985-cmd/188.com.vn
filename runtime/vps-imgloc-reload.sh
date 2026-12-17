#!/bin/bash
set -euo pipefail
cd /var/www/188.com.vn
pm2 delete 188-imgloc-worker
pm2 start deploy/ecosystem.config.cjs --only 188-imgloc-worker
pm2 save
sleep 2
pid=$(ps -eo pid,cmd | awk '/image_localization_worker.py/ && !/awk/ {print $1; exit}')
echo "supervisor=$pid"
if [ -n "$pid" ]; then
  tr '\0' '\n' < /proc/$pid/environ | grep -E '^IMAGE_LOCALIZATION_WORKER_MAX_AS_MB=|^IMAGE_LOCALIZATION_RESUME_MIN_AVAILABLE_MB=' || echo "(unset)"
fi
pm2 list
