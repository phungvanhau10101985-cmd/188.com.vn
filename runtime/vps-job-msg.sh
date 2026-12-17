#!/bin/bash
sudo -u postgres psql -d 188comvn -At -c "SELECT message FROM image_localization_jobs WHERE job_id='24a84f4f333746babf1ffaf2dca9c768';"
echo "=== ERRLOG ==="
grep -n "IMAGE_LOCALIZATION_FATAL_DEPENDENCY\|retry_exhausted\|DeepSeek" /root/.pm2/logs/188-imgloc-worker-error.log 2>/dev/null | tail -n 8 || true
grep -n "IMAGE_LOCALIZATION_FATAL_DEPENDENCY\|retry_exhausted" /root/.pm2/logs/188-imgloc-worker-out.log 2>/dev/null | tail -n 8 || true
