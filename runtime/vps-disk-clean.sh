#!/bin/bash
set -eu

echo "=== BEFORE ==="
df -h /

echo "=== SIZES ==="
du -xh -d 0 /var/lib/apport/coredump /root/.npm /root/.cache/ms-playwright /root/.cache/ffmpeg-static-nodejs 2>/dev/null || true

hits=$(grep -lE 'ms-playwright|ffmpeg-static-nodejs|apport/coredump|/root/\.npm/' /proc/[0-9]*/maps 2>/dev/null || true)
open_fds=$(find /proc/[0-9]*/fd -printf '%l\n' 2>/dev/null | grep -E 'ms-playwright|ffmpeg-static-nodejs|apport/coredump|/root/\.npm/' || true)
if [ -n "$hits" ] || [ -n "$open_fds" ]; then
  echo "SKIP: a process still uses one of these paths"
  echo "$hits"
  echo "$open_fds"
  exit 1
fi

echo "=== DELETE ==="
find /var/lib/apport/coredump -mindepth 1 -delete
rm -rf /root/.npm/_cacache /root/.npm/_prebuilds /root/.npm/_npx /root/.npm/_logs
rm -rf /root/.cache/ms-playwright /root/.cache/ffmpeg-static-nodejs

echo "=== AFTER ==="
df -h /
du -xh -d 0 /var/lib/apport/coredump /root/.npm /root/.cache 2>/dev/null || true
echo "=== PM2 ==="
pm2 ls
