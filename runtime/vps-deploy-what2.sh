#!/bin/bash
echo "=== OUTPUT 503 / STATUS ==="
grep -aE "server-status| 503 |QueuePool|products" /var/log/188-api-incidents/20261120-130729/pm2-output.log | tail -n 40
echo "=== PG AT 13:07 ==="
awk 'NR<=25' /var/log/188-api-incidents/20261120-130729/postgres-activity.txt
echo "=== DEPLOY LOCK HISTORY FROM WATCHDOG ==="
grep -a "deploy" /var/log/188-watchdog.log
