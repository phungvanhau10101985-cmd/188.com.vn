#!/bin/bash
echo "=== TIME ==="
date
echo
echo "=== LOAD/MEM ==="
uptime
free -h
echo
echo "=== PM2 ==="
pm2 list
echo
echo "=== 188 API workers ==="
ps -eo pid,ppid,pcpu,pmem,rss,args | grep -E 'uvicorn main:app|multiprocessing.spawn' | grep -v grep || echo "(no uvicorn)"
echo
echo "=== health ==="
curl -sS -o /dev/null -w "health=%{http_code} ttfb=%{time_starttransfer} total=%{time_total}\n" --max-time 12 http://127.0.0.1:8001/health
curl -sS --max-time 12 http://127.0.0.1:8001/health/storefront; echo
curl -sS -o /dev/null -w "products=%{http_code} ttfb=%{time_starttransfer} total=%{time_total}\n" --max-time 20 "http://127.0.0.1:8001/api/v1/products/?limit=8&skip=0&is_active=true&skip_total=true"
curl -sS -o /dev/null -w "web3001=%{http_code} ttfb=%{time_starttransfer} total=%{time_total}\n" --max-time 15 http://127.0.0.1:3001/robots.txt
curl -sS -o /dev/null -w "site_home=%{http_code} ttfb=%{time_starttransfer} total=%{time_total}\n" --max-time 25 https://188.com.vn/
echo
echo "=== postgres 188 ==="
sudo -u postgres psql -d 188comvn -c "select state, count(*) from pg_stat_activity where datname='188comvn' group by 1;"
echo
python3 - <<'PY'
from datetime import datetime, timedelta, timezone
from collections import Counter
import re
tz = timezone(timedelta(hours=7))
now = datetime.now(tz)
cut5 = now - timedelta(minutes=5)
cut15 = now - timedelta(minutes=15)
pat = re.compile(r'^(\S+) .* \[(\d{2})/Nov/2026:(\d{2}):(\d{2}):(\d{2}) [^\]]+\] "(\S+) ([^"]*) HTTP/[^"]*" (\d{3})')

def parse(line):
    if '188.com.vn' not in line:
        return None
    m = pat.search(line)
    if not m:
        return None
    ip, d, hh, mm, ss, method, url, code = m.groups()
    ts = datetime(2026, 11, int(d), int(hh), int(mm), int(ss), tzinfo=tz)
    return ts, method, url.split('?')[0], code

s5 = Counter(); s15 = Counter(); n5 = n15 = 0
err15 = []
with open('/var/log/nginx/access.log', 'r', errors='ignore') as f:
    for line in f:
        row = parse(line)
        if not row:
            continue
        ts, method, path, code = row
        if ts < cut15:
            continue
        n15 += 1
        s15[code] += 1
        if code in ('499', '500', '502', '503', '504') and len(err15) < 12:
            err15.append(f"{ts.strftime('%H:%M:%S')} {code} {method} {path[:90]}")
        if ts >= cut5:
            n5 += 1
            s5[code] += 1
print('=== nginx 188 last 5 min ===')
print('requests', n5, 'status', dict(s5.most_common(10)))
print('=== nginx 188 last 15 min ===')
print('requests', n15, 'status', dict(s15.most_common(12)))
print('=== 5xx/499 sample last 15 ===')
for e in err15:
    print(e)
if not err15:
    print('(none in first 12)')
PY
echo
echo "=== 8001 established ==="
ss -tnp state established '( dport = :8001 or sport = :8001 )' | wc -l
echo
echo "=== pm2 188-api restarts/uptime ==="
pm2 show 188-api | grep -E 'status|uptime|restarts|script args' | head -n 12
