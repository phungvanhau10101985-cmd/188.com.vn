#!/bin/bash
echo "=== PM2 API ==="
pm2 describe 188-api | awk '/status|uptime|restarts|unstable|created at|script path/'
echo "=== WATCHDOG ==="
if [ -f /var/log/188-watchdog.log ]; then
  awk '/restart|RESTART|exit|skip|ALERT|recover|pm2/' /var/log/188-watchdog.log | tail -n 60
  echo "--- first/last ---"
  head -n 2 /var/log/188-watchdog.log
  tail -n 5 /var/log/188-watchdog.log
else
  echo "no watchdog log"
fi
echo "=== INCIDENTS ==="
ls -lt /var/log/188-api-incidents 2>/dev/null | head -n 20
echo "=== ERROR RESTART LINES ==="
grep -aE "Started parent process|Pool self-heal: .*exiting|Uvicorn running|Application startup complete|Shutting down" /root/.pm2/logs/188-api-error.log | tail -n 40
echo "=== OUT RESTART LINES ==="
grep -aE "Started parent process|Uvicorn running|Application startup complete|Shutting down" /root/.pm2/logs/188-api-out.log | tail -n 30
