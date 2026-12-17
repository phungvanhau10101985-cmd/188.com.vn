#!/bin/bash
set -eu
echo "=== git ==="
cd /var/www/188.com.vn
git log -1 --oneline
echo "=== pm2 ==="
pm2 describe 188-imgloc-worker | sed -n '1,40p'
echo "=== mem ==="
awk '/MemAvailable|MemTotal/ {print}' /proc/meminfo
echo "=== env gate ==="
pm2 env 188-imgloc-worker 2>/dev/null | grep -E 'IMAGE_LOCALIZATION_WORKER_MAX_AS_MB|IMAGE_LOCALIZATION_RESUME_MIN' || true
grep -E 'IMAGE_LOCALIZATION_WORKER_MAX_AS_MB|IMAGE_LOCALIZATION_RESUME_MIN' /var/www/188.com.vn/backend/.env || true
echo "=== last error lines ==="
tail -n 80 /root/.pm2/logs/188-imgloc-worker-error.log
echo "=== job row ==="
sudo -u postgres psql -d 188comvn -c "SELECT job_id, status, phase, left(message,180) AS message, total, done, failed, skipped, resume_count, updated_at FROM image_localization_jobs ORDER BY updated_at DESC LIMIT 3;"
