#!/bin/bash
echo "=== TIME ==="
date
echo
echo "=== PM2 nanoai/thu-do/188 ==="
pm2 list
echo
echo "=== thu-do / nanoai processes ==="
ps -eo pid,ppid,pcpu,pmem,rss,nlwp,args | grep -E 'Thu-do|thu-do|nanoai|next-server' | grep -v grep
echo
echo "=== ports 3000 3001 8000 8001 ==="
ss -tlnp | grep -E ':3000|:3001|:8000|:8001' || true
echo
echo "=== thu-do ecosystem if any ==="
for p in /var/www/Thu-do-online/ecosystem.config.cjs /var/www/Thu-do-online/ecosystem.config.js /var/www/nanoai/ecosystem.config.cjs; do
  if [ -f "$p" ]; then
    echo "-- $p --"
    grep -E 'name|instances|exec_mode|PORT|workers|script|args' "$p" | head -n 40
  fi
done
echo
echo "=== pm2 show thu-do-online ==="
pm2 show thu-do-online 2>/dev/null | grep -E 'script |script args|exec cwd|exec mode|instances|status|uptime|restarts|unstable|node.js|interpreter' | head -n 25
echo
echo "=== pm2 show nanoai-shop-cron ==="
pm2 show nanoai-shop-cron 2>/dev/null | grep -E 'script |script args|exec cwd|exec mode|status|uptime|restarts' | head -n 20
echo
echo "=== curl nanoai/thu-do :3000 ==="
curl -sS -o /dev/null -w "thu-do3000=%{http_code} ttfb=%{time_starttransfer} total=%{time_total}\n" --max-time 15 http://127.0.0.1:3000/ || echo "3000 fail"
curl -sS -o /dev/null -w "188-web3001=%{http_code} ttfb=%{time_starttransfer}\n" --max-time 10 http://127.0.0.1:3001/robots.txt || true
echo
echo "=== 188 nanoai API sample ==="
curl -sS -o /dev/null -w "nanoai-health-via-api health=%{http_code}\n" --max-time 8 http://127.0.0.1:8001/health
# customer-token often 401 unauth - still latency
curl -sS -o /dev/null -w "nanoai-customer-token=%{http_code} t=%{time_total}\n" --max-time 10 http://127.0.0.1:8001/api/v1/nanoai/customer-token
echo
echo "=== nginx last 10 min nanoai/thu-do vs 188 try-on ==="
python3 - <<'PY'
from datetime import datetime, timedelta, timezone
from collections import Counter
import re
tz = timezone(timedelta(hours=7))
now = datetime.now(tz)
cut = now - timedelta(minutes=10)
pat = re.compile(r'^(\S+) .* \[(\d{2})/Nov/2026:(\d{2}):(\d{2}):(\d{2}) [^\]]+\] "(\S+) ([^"]*) HTTP/[^"]*" (\d{3})')
host_counts = Counter()
nano_188 = Counter()
nano_codes = Counter()
thu = Counter()
with open('/var/log/nginx/access.log','r',errors='ignore') as f:
    for line in f:
        m = pat.search(line)
        if not m:
            continue
        ip,d,hh,mm,ss,method,url,code = m.groups()
        ts = datetime(2026,11,int(d),int(hh),int(mm),int(ss),tzinfo=tz)
        if ts < cut:
            continue
        path = url.split('?')[0]
        host = '188' if '188.com.vn' in line else ('thudo' if 'thu-do' in line or 'nanoai' in line.lower() else 'other')
        if '188.com.vn' in line:
            host_counts['188'] += 1
            if '/nanoai' in path or 'try-on' in path or 'NanoAI' in line:
                nano_188[method+' '+path[:80]] += 1
                nano_codes[code] += 1
        if 'thu-do' in line.lower() or 'nanoai.vn' in line.lower():
            thu[code] += 1
            host_counts['thudo/nanoai'] += 1
print('hosts', dict(host_counts))
print('188 nanoai paths', nano_188.most_common(12))
print('188 nanoai status', dict(nano_codes))
print('thudo/nanoai status', dict(thu))
PY
echo
echo "=== RAM reminder ==="
free -h | head -2
