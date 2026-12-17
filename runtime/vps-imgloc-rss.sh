#!/bin/bash
set -eu
echo "=== dmesg OOM python ==="
dmesg -T 2>/dev/null | grep -E 'Out of memory|Killed process' | tail -40 || true
echo "=== journal OOM python ==="
journalctl -k --since '2026-09-01' --no-pager 2>/dev/null | grep -E 'Out of memory|Killed process' | tail -40 || true
echo "=== imgloc log memory hints ==="
ls -lh /root/.pm2/logs/*imgloc* 2>/dev/null || true
grep -E 'MemoryError|RLIMIT_AS|VmRSS|RSS|OOM' /root/.pm2/logs/*imgloc* 2>/dev/null | tail -30 || true
echo "=== current imgloc rss ==="
ps -eo pid,rss,vsz,cmd | grep -E 'image_localization|imgloc' | grep -v grep || true
