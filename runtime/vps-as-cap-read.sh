#!/bin/bash
echo "=== ENV FILE ==="
grep -E '^IMAGE_LOCALIZATION_WORKER_MAX_AS_MB=|^IMAGE_LOCALIZATION_RESUME_MIN_AVAILABLE_MB=' /var/www/188.com.vn/backend/.env || echo "(missing)"
echo "=== ECOSYSTEM ==="
grep -n "IMAGE_LOCALIZATION_WORKER_MAX_AS_MB\|IMAGE_LOCALIZATION_RESUME_MIN" /var/www/188.com.vn/deploy/ecosystem.config.cjs
echo "=== PM2 API ==="
pm2 env 188-api | grep -E '^IMAGE_LOCALIZATION_WORKER_MAX_AS_MB=|^IMAGE_LOCALIZATION_RESUME_MIN_AVAILABLE_MB=' || echo "(api unset)"
echo "=== PM2 IMGLOC ==="
pm2 env 188-imgloc-worker | grep -E '^IMAGE_LOCALIZATION_WORKER_MAX_AS_MB=|^IMAGE_LOCALIZATION_RESUME_MIN_AVAILABLE_MB=' || echo "(imgloc unset)"
echo "=== LOCAL ENV ==="
if [ -f /var/www/188.com.vn/backend/.env ]; then
  grep -n "IMAGE_LOCALIZATION_" /var/www/188.com.vn/backend/.env | sed 's/=.*/=.../' 
fi
