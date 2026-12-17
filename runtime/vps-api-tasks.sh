#!/bin/bash
echo "=== TIME ==="
date
echo "=== WORKERS ==="
ps -eo pid,ppid,pcpu,rss,etime,cmd | awk 'NR==1 || /uvicorn main:app/ || /spawn_main/'
echo "=== LAST 40 API ==="
grep -a "HTTP/1.1" /root/.pm2/logs/188-api-out.log | tail -n 40
echo "=== ACTIVE OR IDLE TX ==="
sudo -u postgres psql -d 188comvn -c "SELECT pid, state, round(extract(epoch from now()-query_start)) AS sec, left(query, 140) FROM pg_stat_activity WHERE datname='188comvn' AND state IN ('active','idle in transaction') AND pid <> pg_backend_pid() ORDER BY query_start LIMIT 20;"
echo "=== STOREFRONT ==="
curl -s -m 6 -w "\nstorefront %{http_code} %{time_total}s\n" http://127.0.0.1:8001/health/storefront || true
