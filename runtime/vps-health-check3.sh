#!/bin/bash
echo "=== /health now ==="
curl -sS -w "\nhttp=%{http_code} time=%{time_total}\n" --max-time 8 http://127.0.0.1:8001/health
echo
curl -sS -w "\nhttp=%{http_code} time=%{time_total}\n" --max-time 8 http://127.0.0.1:8001/health/storefront
echo
echo "=== 188-web :3001 ==="
curl -sS -o /dev/null -w "web3001=%{http_code} time=%{time_total}\n" --max-time 8 http://127.0.0.1:3001/
echo
echo "=== watchdog logs Nov 18-19 ==="
ls -lh /var/log/188* /var/log/*watchdog* /var/www/188.com.vn/deploy/*.log 2>/dev/null | head
journalctl --since "2026-11-18 00:00:00" --until "2026-11-19 08:40:00" | grep -Ei '188-api|watchdog|pm2' | grep -v 'thu-do' | tail -n 40
echo
echo "=== files matching watchdog ==="
ls -lh /var/log/188-watchdog* /root/188*watchdog* /var/www/188.com.vn/logs 2>/dev/null
find /var/www/188.com.vn /var/log -name '*watchdog*' -mtime -3 2>/dev/null | head
echo
echo "=== 5xx by hour Nov 18 (188.com.vn) ==="
awk '$0 ~ /188\.com\.vn/ && $9 ~ /^5/ {
  split($4, a, ":"); t[a[2]]++
}
END { for (k in t) printf "hour %s total5xx=%d\n", k, t[k] }' /var/log/nginx/access.log.1 | sort
echo
echo "=== 5xx by hour today ==="
awk '$0 ~ /188\.com\.vn/ && $9 ~ /^5/ {
  split($4, a, ":"); t[a[2]]++
}
END { for (k in t) printf "hour %s total5xx=%d\n", k, t[k] }' /var/log/nginx/access.log | sort
echo
echo "=== 503 per minute top Nov 18 ==="
awk '$0 ~ /188\.com\.vn/ && $9==503 {split($4,a,":"); print a[2]":"a[3]}' /var/log/nginx/access.log.1 | uniq -c | sort -nr | head -n 20
echo
echo "=== connect failed count yesterday error.log.1 for 188 ==="
grep -c 'server: 188.com.vn' /var/log/nginx/error.log.1
grep 'server: 188.com.vn' /var/log/nginx/error.log.1 | grep -oE '^[0-9/]+ [0-9]+:[0-9]+' | uniq -c | sort -nr | head -n 20
