#!/bin/bash
echo "=== TIME ==="
date
echo "=== PROC ==="
ps -eo pid,ppid,rss,etime,cmd | awk 'NR==1 || /image_localization/'
echo "=== JOB ==="
cd /var/www/188.com.vn/backend
PYTHONPATH=/var/www/188.com.vn/backend .venv/bin/python - <<'PY'
from app.db.session import SessionLocal
from app.models.image_localization_job import ImageLocalizationJob
db = SessionLocal()
row = (
    db.query(ImageLocalizationJob)
    .filter(ImageLocalizationJob.status.in_(("queued", "running", "error")))
    .order_by(ImageLocalizationJob.updated_at.desc())
    .first()
)
if row is None:
    print("no job")
else:
    msg = " ".join(str(row.message or "").split())[:300]
    print(row.status, row.phase, f"{row.current}/{row.total}", f"done={row.done}", f"failed={row.failed}", f"skipped={row.skipped}")
    print(msg)
    print(row.updated_at)
db.close()
PY
echo "=== FALLBACK ==="
grep -a -i "fallback" /root/.pm2/logs/188-imgloc-worker-out.log | tail -n 40
echo "=== ERR ==="
tail -n 30 /root/.pm2/logs/188-imgloc-worker-error.log
