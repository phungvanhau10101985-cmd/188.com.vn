#!/bin/bash
echo "=== PM2 ==="
pm2 list
echo "=== WATCHDOG ==="
tail -n 20 /var/log/188-watchdog.log 2>/dev/null || echo "(no log)"
echo "=== JOB ==="
sudo -u postgres psql -d 188comvn -At -F '|' -c "SELECT job_id, status, phase, current, total, done, failed, skipped, left(coalesce(message,''),180), updated_at FROM image_localization_jobs ORDER BY updated_at DESC NULLS LAST LIMIT 1;"
echo "=== CHILD ==="
pid=$(ps -eo pid,cmd | awk '/image_localization_worker.py/ && !/awk/ {print $1; exit}')
child=$(ps -eo pid,ppid | awk -v p="$pid" '$2==p {print $1}' | while read c; do
  if tr '\0' '\n' < /proc/$c/cmdline | grep -q spawn_main; then echo $c; fi
done | head -1)
echo "child=$child"
if [ -n "$child" ]; then
  awk '/Max address space|VmSize|VmRSS|State|Threads/ {print}' /proc/$child/status
  ps -o pid,stat,etime,pcpu,pmem -p "$child"
fi
echo "=== DB ==="
sudo -u postgres psql -d 188comvn -At -c "SELECT count(*) FROM pg_stat_activity WHERE datname='188comvn';"
sudo -u postgres psql -d 188comvn -At -c "SELECT count(*) FROM pg_stat_activity WHERE datname='188comvn' AND state='idle in transaction';"
sudo -u postgres psql -d 188comvn -At -c "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type='Lock';"
