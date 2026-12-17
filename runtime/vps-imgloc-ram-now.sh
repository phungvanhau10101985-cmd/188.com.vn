#!/bin/bash
set -eu
echo "=== mem ==="
awk '/MemTotal|MemAvailable|MemFree/ {printf "%s %.0fMB\n", $1, $2/1024}' /proc/meminfo
echo "=== pm2 ==="
pm2 jlist | python3 -c '
import json,sys
apps=json.load(sys.stdin)
for a in apps:
    name=a.get("name","")
    if "imgloc" in name or name in ("188-api","188-web"):
        e=a.get("pm2_env") or {}
        m=a.get("monit") or {}
        print("%s status=%s pid=%s rss=%.0fMB restarts=%s uptime_status=%s" % (
            name, e.get("status"), a.get("pid"), (m.get("memory") or 0)/1048576, e.get("restart_time"), e.get("status")))
'
echo "=== imgloc processes ==="
ps -eo pid,ppid,rss,vsz,cmd --sort=-rss | awk 'BEGIN{print "pid ppid rss_mb vsz_mb cmd"} /image_localization|imgloc-|spawn_main/ && !/awk/ {printf "%s %s %.0f %.0f ", $1,$2,$3/1024,$4/1024; for(i=5;i<=NF&&i<14;i++) printf "%s ", $i; print ""}'
echo "=== job ==="
sudo -u postgres psql -d 188comvn -c "SELECT job_id, status, phase, left(coalesce(message,''),160) AS message, current, total, done, failed, skipped, updated_at FROM image_localization_jobs ORDER BY updated_at DESC LIMIT 2;"
echo "=== recent log ==="
grep -E 'JOB_SELECT|JOB_PROCESS|RLIMIT_AS|memory pressure|waiting_ram|ERROR|Traceback|Hoàn tất' /root/.pm2/logs/188-imgloc-worker-error.log | tail -20
