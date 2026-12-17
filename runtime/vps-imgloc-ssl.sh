#!/bin/bash
echo "=== JOB ROW ==="
sudo -u postgres psql -d 188comvn -At -c "SELECT job_id, status, phase, current, total, done, failed, left(coalesce(message,''),400), started_at, updated_at FROM image_localization_jobs WHERE job_id='ceeff771720a4de49768e26582c59eb6';"
echo "=== LOG HITS ==="
grep -n "ceeff771720a4de49768e26582c59eb6\|SSL connection has been closed\|OperationalError" /root/.pm2/logs/188-imgloc-worker-error.log | tail -n 40
echo "=== OUT HITS ==="
grep -n "ceeff771720a4de49768e26582c59eb6\|SSL connection has been closed\|OperationalError" /root/.pm2/logs/188-imgloc-worker-out.log | tail -n 20
echo "=== PG RECENT ==="
sudo -u postgres psql -d 188comvn -At -c "SELECT now();"
ls -lt /var/log/postgresql 2>/dev/null | head -n 5
