#!/bin/bash
echo "=== TIME ==="
date
echo "=== PROC ==="
ps -eo pid,ppid,rss,vsz,etime,stat,cmd | awk 'NR==1 || /image_localization_worker/ || ($2==1795034)'
echo "=== JOB ==="
cd /var/www/188.com.vn/backend
PYTHONPATH=/var/www/188.com.vn/backend .venv/bin/python - <<'PY'
import logging
logging.disable(logging.CRITICAL)
from app.db.session import SessionLocal
from app.models.image_localization_job import ImageLocalizationJob
db = SessionLocal()
row = db.query(ImageLocalizationJob).order_by(ImageLocalizationJob.updated_at.desc()).first()
if row is None:
    print("no job")
else:
    msg = " ".join(str(row.message or "").split())[:240]
    print(row.job_id, row.status, row.phase, f"{row.current}/{row.total}", f"done={row.done}", f"failed={row.failed}", f"skipped={row.skipped}")
    print(msg)
    print("updated", row.updated_at)
db.close()
PY
echo "=== ERR TAIL ==="
tail -n 20 /root/.pm2/logs/188-imgloc-worker-error.log
echo "=== OUT TAIL ==="
tail -n 8 /root/.pm2/logs/188-imgloc-worker-out.log
