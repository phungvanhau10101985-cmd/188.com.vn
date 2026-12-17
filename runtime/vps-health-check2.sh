#!/bin/bash
echo "=== 188-web children / ports ==="
ps -ef | grep -E '188-web|next-start|next-server|uvicorn' | grep -v grep
echo
echo "=== nginx 188 sites ==="
grep -R "server_name" /etc/nginx/sites-enabled 2>/dev/null | head -n 40
echo
echo "=== nginx error today ==="
tail -n 40 /var/log/nginx/error.log
echo
echo "=== nginx error yesterday sample ==="
grep -E '188.com.vn|upstream|timeout|connect() failed' /var/log/nginx/error.log.1 | tail -n 40
echo
echo "=== 5xx today access.log for 188 ==="
awk '$0 ~ /188\.com\.vn/ && $9 ~ /^5/ {c[$9]++} END {for (k in c) print k, c[k]}' /var/log/nginx/access.log
echo "5xx today total lines:"
awk '$0 ~ /188\.com\.vn/ && $9 ~ /^5/' /var/log/nginx/access.log | wc -l
echo "requests today 188:"
awk '$0 ~ /188\.com\.vn/' /var/log/nginx/access.log | wc -l
echo
echo "=== 5xx Nov 18 access.log.1 for 188 (may take a bit) ==="
awk '$0 ~ /188\.com\.vn/ && $9 ~ /^5/ {c[$9]++} END {for (k in c) print k, c[k]}' /var/log/nginx/access.log.1
echo "5xx Nov18 total lines:"
awk '$0 ~ /188\.com\.vn/ && $9 ~ /^5/' /var/log/nginx/access.log.1 | wc -l
echo "requests Nov18 188:"
awk '$0 ~ /188\.com\.vn/' /var/log/nginx/access.log.1 | wc -l
echo
echo "=== postgres activity ==="
sudo -u postgres psql -c "select count(*) as total, count(*) filter (where state='active') as active, count(*) filter (where state='idle') as idle, count(*) filter (where state='idle in transaction') as idle_in_tx from pg_stat_activity;" 2>/dev/null || psql -U postgres -c "select count(*) as total from pg_stat_activity;"
echo
echo "=== redis ==="
redis-cli ping 2>/dev/null || true
echo
echo "=== API routes health ==="
curl -sS -o /tmp/h.txt -w "code=%{http_code} time=%{time_total}\n" --max-time 8 http://127.0.0.1:8001/docs
head -c 80 /tmp/h.txt; echo
curl -sS -o /dev/null -w "openapi=%{http_code} time=%{time_total}\n" --max-time 8 http://127.0.0.1:8001/openapi.json
curl -sS -o /dev/null -w "products=%{http_code} time=%{time_total}\n" --max-time 12 "http://127.0.0.1:8001/api/v1/products?limit=1"
echo
echo "=== 188 web port from nginx ==="
grep -R "proxy_pass" /etc/nginx/sites-enabled -n | grep -i 188 | head -n 20
