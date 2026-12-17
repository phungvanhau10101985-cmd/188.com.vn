#!/bin/bash
set -eu
for f in 17 18; do
  echo "=== sa$f min/max MemAvailable during day ==="
  sar -r -f /var/log/sysstat/sa$f | awk '
    $1 ~ /^[0-9]/ && $3 ~ /^[0-9]/ {
      # columns vary; print raw later if needed
    }
  '
  sar -r -f /var/log/sysstat/sa$f | head -5
  echo "--- samples ---"
  sar -r -f /var/log/sysstat/sa$f | awk 'NR==3 || /^Average/ || ($1 ~ /^(10|11|12|13|14|15|16|17):/ && $2 ~ /:(00|30):/) {print}'
done
