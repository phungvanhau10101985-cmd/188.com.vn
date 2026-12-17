#!/bin/bash
set -eu
echo "=== error log around kills ==="
grep -n -E 'MemoryError|Killed|OOM|RLIMIT_AS|Worker' /root/.pm2/logs/188-imgloc-worker-error.log | tail -40 || true
echo "=== error log dates ==="
grep -E '2026-11-10|2026-11-01|2026-10-09' /root/.pm2/logs/188-imgloc-worker-error.log | tail -20 || true
echo "=== out log last start/finish ==="
grep -E 'RLIMIT_AS|SELECT|resume|JOB|bắt đầu|BẮT ĐẦU|xong|done' /root/.pm2/logs/188-imgloc-worker-out.log | tail -25 || true
echo "=== file mtime of last heavy run via log head/tail ==="
tail -5 /root/.pm2/logs/188-imgloc-worker-error.log
echo "---"
# kernel log if rotated
ls /var/log/kern.log* 2>/dev/null || true
grep -h 'Killed process' /var/log/kern.log /var/log/syslog 2>/dev/null | tail -15 || true
