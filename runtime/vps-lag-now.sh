#!/bin/bash
echo "=== TIME ==="
date
echo "=== PM2 ==="
pm2 ls
echo "=== GIT ==="
git -C /var/www/188.com.vn log -1 --oneline
echo "=== LOAD MEM ==="
uptime
awk '/MemTotal|MemAvailable|MemFree|SwapFree/ {print}' /proc/meminfo
echo "=== TOP CPU ==="
ps -eo pid,ppid,pcpu,rss,etime,cmd --sort=-pcpu | head -n 12
echo "=== HEALTH ==="
curl -s -m 6 -o /dev/null -w "health %{http_code} %{time_total}s\n" http://127.0.0.1:8001/health || true
curl -s -m 8 -o /dev/null -w "storefront %{http_code} %{time_total}s\n" http://127.0.0.1:8001/health/storefront || true
curl -s -m 6 -o /dev/null -w "web %{http_code} %{time_total}s\n" http://127.0.0.1:3001/ || true
echo "=== PG ==="
sudo -u postgres psql -d 188comvn -c "SELECT datname, state, count(*) FROM pg_stat_activity GROUP BY datname, state ORDER BY count DESC;"
echo "=== API TAIL ==="
grep -a "HTTP/1.1" /root/.pm2/logs/188-api-out.log | tail -n 15
echo "=== 503 COUNT ==="
grep -a " 503 " /root/.pm2/logs/188-api-out.log | tail -n 5
