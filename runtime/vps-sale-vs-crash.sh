#!/bin/bash
echo "=== TIME ==="
date
echo "=== pm2 api uptime means start ==="
pm2 show 188-api | grep -E 'uptime|restarts|created|unstable|script args' | head -n 10
echo
echo "=== watchdog 19 21:00 -> 20 02:00 ==="
awk '$0 ~ /2026-11-19 2[1-3]:/ || $0 ~ /2026-11-20 0[0-2]:/' /var/log/188-watchdog.log | grep -v 'watchdog OK' | tail -n 80
echo
echo "=== api error around midnight (grep) ==="
grep -E '2026-11-19 2[2-3]:|2026-11-20 00:' /root/.pm2/logs/188-api-error.log 2>/dev/null | grep -Ei 'error|kill|oom|pool|Traceback|Worker|Shutting' | tail -n 40
echo
echo "=== dmesg oom recent ==="
dmesg -T 2>/dev/null | grep -Ei 'oom|killed process' | tail -n 15 || true
echo
python3 - <<'PY'
from datetime import datetime, timedelta, timezone
from collections import Counter
import glob, re
tz = timezone(timedelta(hours=7))
pat = re.compile(r'\[(\d{2})/(\w{3})/(\d{4}):(\d{2}):(\d{2}):(\d{2}) [^\]]+\] "(\S+) ([^"]*) HTTP/[^"]*" (\d{3})')
months = {'Nov':11}
# windows: teaser afternoon 19 15-18, pre-midnight 19 22-23, sale start 20 00-01, morning 20 06-07
windows = {
 '19_15-18_teaser': (datetime(2026,11,19,15,tzinfo=tz), datetime(2026,11,19,19,tzinfo=tz)),
 '19_22-24_before': (datetime(2026,11,19,22,tzinfo=tz), datetime(2026,11,20,0,tzinfo=tz)),
 '20_00-02_sale': (datetime(2026,11,20,0,tzinfo=tz), datetime(2026,11,20,2,tzinfo=tz)),
 '20_06-08_now': (datetime(2026,11,20,6,tzinfo=tz), datetime(2026,11,20,8,tzinfo=tz)),
}
stats = {k: Counter() for k in windows}
paths = {k: Counter() for k in windows}
sale_paths = ('/api/v1/sale-calendar', '/api/v1/holiday-theme', '/api/v1/user-behavior/products/flash-sale', '/api/v1/products')
files = ['/var/log/nginx/access.log'] + sorted(glob.glob('/var/log/nginx/access.log.1'))
for path in files:
    try:
        f=open(path,'r',errors='ignore')
    except OSError:
        continue
    with f:
        for line in f:
            if '188.com.vn' not in line:
                continue
            m=pat.search(line)
            if not m: continue
            d,mon,y,hh,mm,ss,method,url,code=m.groups()
            ts=datetime(int(y), months.get(mon,0), int(d), int(hh), int(mm), int(ss), tzinfo=tz)
            p=url.split('?')[0]
            for name,(a,b) in windows.items():
                if a<=ts<b:
                    stats[name]['n']+=1
                    stats[name][code]+=1
                    if '/sale-calendar' in p or '/holiday-theme' in p or 'flash-sale' in p:
                        paths[name][method+' '+p[:70]]+=1
                    break
for name in windows:
    c=stats[name]
    print(f"\n== {name} n={c['n']} 200={c['200']} 499={c['499']} 503={c['503']} 502={c['502']}")
    print(' saleish', paths[name].most_common(6))
PY
