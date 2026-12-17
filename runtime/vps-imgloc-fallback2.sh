#!/bin/bash
echo "=== CHILDREN ==="
ps -eo pid,ppid,rss,vsz,etime,cmd | awk 'NR==1 || $2==1795034 || /imgloc|spawn_main/'
echo "=== MEM ==="
awk '/MemAvailable|MemFree/ {print}' /proc/meminfo
echo "=== LIMITS ==="
child=$(ps -eo pid,ppid,cmd | awk '$2==1795034 && /spawn_main/ {print $1; exit}')
echo "child=$child"
if [ -n "$child" ]; then
  awk '/Max address space|Max processes|virtual memory/' /proc/$child/limits
  awk '/VmSize|VmRSS|VmPeak|Threads/ {print}' /proc/$child/status
fi
echo "=== LOG AFTER FALLBACK ==="
awk '$0 ~ /2026-11-20 15:3[89]|2026-11-20 15:4/' /root/.pm2/logs/188-imgloc-worker-error.log | grep -aE 'fallback|ERROR|Memory|pthread|Array|Ảnh|ảnh' | tail -n 30
echo "=== OUT TAIL ==="
tail -n 15 /root/.pm2/logs/188-imgloc-worker-out.log
