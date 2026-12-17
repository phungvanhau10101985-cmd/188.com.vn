#!/bin/bash
set -eu
echo "=== API ERROR TAIL ==="
tail -n 80 /root/.pm2/logs/188-api-error.log
echo "=== API OUT TAIL ==="
tail -n 40 /root/.pm2/logs/188-api-out.log
echo "=== PG CONN ==="
sudo -u postgres psql -d 188comvn -c "SELECT count(*) AS total, state FROM pg_stat_activity GROUP BY state ORDER BY total DESC;"
echo "=== PG BY APP ==="
sudo -u postgres psql -d postgres -c "SELECT datname, count(*) FROM pg_stat_activity GROUP BY datname ORDER BY count DESC;"
echo "=== HEALTH ==="
curl -s -m 8 -w "\nhealth %{http_code} %{time_total}s\n" http://127.0.0.1:8001/health
curl -s -m 8 -w "\ndb %{http_code} %{time_total}s\n" http://127.0.0.1:8001/health/db
echo "=== GIT ==="
git -C /var/www/188.com.vn rev-parse --short HEAD
echo "=== API CHILDREN ==="
ps -eo pid,ppid,rss,etime,cmd | awk 'NR==1 || /spawn_main/ || /uvicorn main:app/'
