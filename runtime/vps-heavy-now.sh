#!/bin/bash
echo "=== TIME ==="
date
echo "=== PM2 ==="
pm2 ls
echo "=== LOAD MEM ==="
uptime
awk '/MemTotal|MemAvailable|MemFree|SwapFree/ {print}' /proc/meminfo
echo "=== TOP CPU ==="
ps -eo pid,ppid,pcpu,pmem,rss,etime,cmd --sort=-pcpu | head -n 16
echo "=== TOP RSS ==="
ps -eo pid,ppid,pcpu,rss,etime,cmd --sort=-rss | head -n 12
echo "=== HEALTH ==="
curl -s -m 8 -w "\nhealth %{http_code} %{time_total}s\n" http://127.0.0.1:8001/health || true
curl -s -m 8 -w "\nstorefront %{http_code} %{time_total}s\n" http://127.0.0.1:8001/health/storefront || true
echo "=== PG STATES ==="
sudo -u postgres psql -d 188comvn -c "SELECT datname, state, count(*) FROM pg_stat_activity GROUP BY datname, state ORDER BY count DESC;"
echo "=== LONGEST ==="
sudo -u postgres psql -d 188comvn -c "SELECT pid, state, round(extract(epoch from now()-query_start)) AS sec, wait_event_type, left(query, 110) FROM pg_stat_activity WHERE datname='188comvn' AND pid <> pg_backend_pid() AND state IS DISTINCT FROM 'idle' ORDER BY query_start NULLS LAST LIMIT 15;"
echo "=== IMGLOC ==="
ps -eo pid,ppid,rss,etime,cmd | awk 'NR==1 || /image_localization/'
