#!/bin/bash
echo "=== TIME ==="
date
echo "=== MEM ==="
free -h
awk '/MemAvailable/ {print "available_mb", int($2/1024)}' /proc/meminfo
echo
echo "=== PM2 imgloc ==="
pm2 show 188-imgloc-worker | grep -E 'status|uptime|restarts|unstable|script path|script args|created' | head -n 15
echo
echo "=== processes ==="
ps -eo pid,ppid,etime,pcpu,rss,args | grep -E 'image_localization|imgloc' | grep -v grep || echo "(no imgloc process)"
echo
echo "=== jobs ==="
sudo -u postgres psql -d 188comvn -c "select status, count(*) from image_localization_jobs group by 1 order by 2 desc;"
sudo -u postgres psql -d 188comvn -c "select job_id, status, phase, left(coalesce(message,''),140) as message, current, total, done, failed, resume_count, updated_at from image_localization_jobs where status in ('queued','running','error') order by updated_at desc nulls last limit 12;"
echo
echo "=== worker log tail ==="
tail -n 40 /root/.pm2/logs/188-imgloc-worker-out.log
echo "--- err ---"
tail -n 30 /root/.pm2/logs/188-imgloc-worker-error.log
