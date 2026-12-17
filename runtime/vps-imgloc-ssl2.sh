#!/bin/bash
echo "=== ERR AFTER START ==="
awk 'NR>=101880 && NR<=101980' /root/.pm2/logs/188-imgloc-worker-error.log
echo "=== PG TAIL MATCH ==="
grep -nE "SSL|unexpected|terminat|FATAL|could not|1930308" /var/log/postgresql/postgresql-14-main.log | tail -n 40
echo "=== CHILD ==="
ps -eo pid,ppid,etime,stat,cmd | awk '/1930308|spawn_main/ && !/awk/ {print}'
