#!/bin/bash
set -eu
echo "=== MemoryError / killed in imgloc error ==="
grep -n -E 'MemoryError|subprocess OOM|Worker bị|Killed' /root/.pm2/logs/188-imgloc-worker-error.log | tail -30 || true
echo "=== sar ==="
command -v sar || true
ls /var/log/sysstat 2>/dev/null | tail -5 || true
echo "=== job process lines ==="
grep -E 'JOB_PROCESS|MemoryError|done job|finished' /root/.pm2/logs/188-imgloc-worker-error.log | tail -40 || true
