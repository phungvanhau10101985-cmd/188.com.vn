#!/bin/bash
# Read-only: 188.com.vn from 19 Nov 00:00 through now.
echo "=== TIME ==="
date
echo
echo "=== NOW ==="
uptime
free -h | head -2
pm2 list
echo
echo "=== workers ==="
ps -eo pid,ppid,pcpu,rss,args | grep -E 'uvicorn main:app|spawn_main' | grep -v grep || echo none
echo
curl -sS -o /dev/null -w "health=%{http_code} t=%{time_total}\n" --max-time 12 http://127.0.0.1:8001/health || echo health_fail
curl -sS -o /dev/null -w "products=%{http_code} t=%{time_total}\n" --max-time 20 "http://127.0.0.1:8001/api/v1/products/?limit=8&skip=0&is_active=true&skip_total=true" || echo products_fail
curl -sS -o /dev/null -w "web=%{http_code} t=%{time_total}\n" --max-time 15 http://127.0.0.1:3001/robots.txt || echo web_fail
curl -sS -o /dev/null -w "home=%{http_code} ttfb=%{time_starttransfer}\n" --max-time 25 https://188.com.vn/ || echo home_fail
echo
sudo -u postgres psql -d 188comvn -c "select state, count(*) from pg_stat_activity where datname='188comvn' group by 1;"
echo
echo "=== pm2 api ==="
pm2 show 188-api | grep -E 'status|uptime|restarts|unstable|script args' | head -n 8
echo
python3 - <<'PY'
from datetime import datetime, timedelta, timezone
from collections import Counter, defaultdict
import glob, re
tz = timezone(timedelta(hours=7))
start = datetime(2026, 11, 19, 0, 0, tzinfo=tz)
now = datetime.now(tz)
pat = re.compile(r'\[(\d{2})/(\w{3})/(\d{4}):(\d{2}):(\d{2}):(\d{2}) [^\]]+\] "(\S+) ([^"]*) HTTP/[^"]*" (\d{3})')
months = {'Jan':1,'Feb':2,'Mar':3,'Apr':4,'May':5,'Jun':6,'Jul':7,'Aug':8,'Sep':9,'Oct':10,'Nov':11,'Dec':12}
files = ['/var/log/nginx/access.log'] + sorted(glob.glob('/var/log/nginx/access.log.*'), reverse=True)
hour = defaultdict(lambda: Counter())
codes = Counter()
n = 0
bad_sample = []
for path in files:
    try:
        f = open(path, 'r', errors='ignore')
    except OSError:
        continue
    with f:
        for line in f:
            if '188.com.vn' not in line:
                continue
            m = pat.search(line)
            if not m:
                continue
            d, mon, y, hh, mm, ss, method, url, code = m.groups()
            ts = datetime(int(y), months.get(mon, 0), int(d), int(hh), int(mm), int(ss), tzinfo=tz)
            if ts < start or ts > now:
                continue
            n += 1
            key = ts.strftime('%d %H')
            hour[key]['n'] += 1
            if code.startswith('5') or code == '499':
                hour[key][code] += 1
                codes[code] += 1
                if len(bad_sample) < 25 and (code.startswith('5')):
                    bad_sample.append(f"{ts.strftime('%d %H:%M:%S')} {code} {method} {url.split('?')[0][:80]}")
print(f"window {start.strftime('%d/%m %H:%M')} -> {now.strftime('%d/%m %H:%M')} requests={n}")
print('bad_codes', dict(codes))
print('hour  n  499  500  502  503  504')
for k in sorted(hour):
    c = hour[k]
    bad = c['499']+c['500']+c['502']+c['503']+c['504']
    if bad == 0 and c['n'] < 50:
        continue
    mark = ' *' if bad > 30 else ''
    print(f"{k}  {c['n']:5d}  {c['499']:4d}  {c['500']:3d}  {c['502']:3d}  {c['503']:4d}  {c['504']:3d}{mark}")
print('--- 5xx samples ---')
for s in bad_sample:
    print(s)
PY
echo
echo "=== watchdog tail ==="
tail -n 30 /var/log/188-watchdog.log 2>/dev/null || echo no_watchdog
