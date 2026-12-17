#!/bin/bash
echo "=== WATCHDOG SINCE 13:30 ==="
awk '$0 ~ /2026-11-20 1[34]:/' /var/log/188-watchdog.log | grep -aE 'soft restart|products vẫn|OK \(' | tail -n 40
echo "=== API DESCRIBE ==="
pm2 describe 188-api | awk '/status|uptime|restarts|created at/'
echo "=== HEALTH AGAIN ==="
curl -s -m 8 -o /dev/null -w "health %{http_code} %{time_total}s\n" http://127.0.0.1:8001/health || true
curl -s -m 8 -o /dev/null -w "storefront %{http_code} %{time_total}s\n" http://127.0.0.1:8001/health/storefront || true
echo "=== LAST ERR ==="
grep -aE "QueuePool|exiting process|Error|Traceback" /root/.pm2/logs/188-api-error.log | tail -n 12
