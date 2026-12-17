#!/bin/bash
cd /var/www/188.com.vn
git rev-parse --short HEAD
git status --short -- deploy/ecosystem.config.cjs
grep -n "IMAGE_LOCALIZATION_WORKER_MAX_AS_MB" deploy/ecosystem.config.cjs
grep -E '^IMAGE_LOCALIZATION_WORKER_MAX_AS_MB=|^IMAGE_LOCALIZATION_RESUME_MIN_AVAILABLE_MB=' backend/.env
pid=$(ps -eo pid,cmd | awk '/image_localization_worker.py/ && !/awk/ {print $1; exit}')
echo "supervisor=$pid"
if [ -n "$pid" ]; then
  tr '\0' '\n' < /proc/$pid/environ | grep -E '^IMAGE_LOCALIZATION_WORKER_MAX_AS_MB=|^IMAGE_LOCALIZATION_RESUME_MIN_AVAILABLE_MB=' || echo "(unset)"
fi
