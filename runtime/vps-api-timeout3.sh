#!/bin/bash
echo "=== HEAL ==="
grep -a "Pool self-heal" /root/.pm2/logs/188-api-error.log | tail -n 20
echo "=== HEALTH ==="
curl -s -m 8 -w "\nhealth %{http_code} %{time_total}s\n" http://127.0.0.1:8001/health || true
curl -s -m 8 -w "\ndb %{http_code} %{time_total}s\n" http://127.0.0.1:8001/health/db || true
echo "=== PM2 ==="
pm2 ls | awk 'NR==1 || /188-api/'
echo "=== IDLE TX ==="
sudo -u postgres psql -d 188comvn -c "SELECT pid, now()-xact_start AS xact_age, left(regexp_replace(query, E'\\s+', ' ', 'g'), 160) FROM pg_stat_activity WHERE state = 'idle in transaction' AND datname = '188comvn' ORDER BY xact_start;"
