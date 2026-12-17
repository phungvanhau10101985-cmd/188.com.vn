#!/bin/bash
echo "=== NOW ==="
date
pm2 describe 188-api | awk '/status|uptime|restarts|unstable|created at|error log/'
echo "=== HEALTH DB ==="
curl -s -m 12 -w "\ndb %{http_code} %{time_total}s\n" http://127.0.0.1:8001/health/db || true
echo "=== STATUS ROUTE ==="
curl -s -m 12 -o /dev/null -w "server-status %{http_code} %{time_total}s\n" http://127.0.0.1:8001/api/v1/admin/server-status || true
echo "=== PG ACTIVITY ==="
sudo -u postgres psql -d 188comvn -c "SELECT pid, datname, state, wait_event_type, wait_event, now()-xact_start AS xact_age, now()-query_start AS query_age, left(regexp_replace(query, '\s+', ' ', 'g'), 140) AS query FROM pg_stat_activity WHERE datname IN ('188comvn','thudo_restored') ORDER BY xact_start NULLS LAST;"
echo "=== PG LOCKS ==="
sudo -u postgres psql -d 188comvn -c "SELECT count(*) AS waiting FROM pg_stat_activity WHERE wait_event_type = 'Lock';"
echo "=== GIT ==="
git -C /var/www/188.com.vn log -1 --oneline
echo "=== ERROR CONTEXT ==="
grep -n "Shutting down\|Max retries\|MemoryError\|Killed\|out of memory\|Error\|Traceback\|pool" /root/.pm2/logs/188-api-error.log | tail -n 40
