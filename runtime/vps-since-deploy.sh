#!/bin/bash
echo "=== TIME ==="
date
echo "=== GIT ==="
git -C /var/www/188.com.vn log -1 --format='%h %ci %s'
echo "=== PM2 ==="
pm2 ls
echo "=== DEPLOY MARKS ==="
grep -a "deploy" /var/log/188-watchdog.log | awk '$0 ~ /2026-11-20 1[2-5]:/'
echo "=== WATCHDOG AFTER 14:00 ==="
awk '$0 ~ /2026-11-20 1[4-9]:/' /var/log/188-watchdog.log | grep -aE 'soft restart|products vẫn|OK \(|deploy đang'
echo "=== HEALTH ==="
curl -s -m 8 -o /dev/null -w "health %{http_code} %{time_total}s\n" http://127.0.0.1:8001/health || true
curl -s -m 8 -o /dev/null -w "storefront %{http_code} %{time_total}s\n" http://127.0.0.1:8001/health/storefront || true
curl -s -m 8 -o /dev/null -w "web %{http_code} %{time_total}s\n" http://127.0.0.1:3001/ || true
echo "=== MEM ==="
awk '/MemAvailable/ {printf "MemAvailable %dMB\n", $2/1024}' /proc/meminfo
uptime
