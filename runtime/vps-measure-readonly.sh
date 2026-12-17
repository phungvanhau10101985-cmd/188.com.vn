#!/bin/bash
# Read-only diagnosis. Do not restart, terminate, or change anything.
echo "=== TIME ==="
date
echo
echo "=== LOAD/MEM (snapshot) ==="
uptime
free -h
echo
echo "=== PM2 snapshot ==="
pm2 jlist | python3 -c '
import json,sys,datetime
data=json.load(sys.stdin)
tz=datetime.timezone(datetime.timedelta(hours=7))
for p in data:
    env=p.get("pm2_env") or {}
    name=p.get("name")
    up=env.get("pm_uptime")
    ts=datetime.datetime.fromtimestamp(up/1000, tz).strftime("%H:%M:%S") if up else "-"
    mon=p.get("monit") or {}
    print(f"{name:22} {env.get(\"status\"):8} cpu={mon.get(\"cpu\")}% mem_mb={round((mon.get(\"memory\") or 0)/1024/1024,1)} restarts={env.get(\"restart_time\")} start={ts}")
'
echo
echo "=== health times ==="
curl -sS -o /dev/null -w "health=%{http_code} ttfb=%{time_starttransfer} total=%{time_total}\n" --max-time 15 http://127.0.0.1:8001/health
curl -sS -o /dev/null -w "storefront=%{http_code} ttfb=%{time_starttransfer} total=%{time_total}\n" --max-time 15 http://127.0.0.1:8001/health/storefront
curl -sS -o /dev/null -w "products=%{http_code} ttfb=%{time_starttransfer} total=%{time_total}\n" --max-time 20 "http://127.0.0.1:8001/api/v1/products/?limit=8&skip=0&is_active=true&skip_total=true"
curl -sS -o /dev/null -w "web3001=%{http_code} ttfb=%{time_starttransfer} total=%{time_total}\n" --max-time 15 http://127.0.0.1:3001/
curl -sS -o /dev/null -w "site_home=%{http_code} ttfb=%{time_starttransfer} total=%{time_total} namelookup=%{time_namelookup} connect=%{time_connect}\n" --max-time 20 https://188.com.vn/
echo
echo "=== pg states ==="
sudo -u postgres psql -d 188comvn -c "select state, count(*) from pg_stat_activity where datname='188comvn' group by 1;"
echo "=== 8001 established ==="
ss -tnp state established '( dport = :8001 or sport = :8001 )' | wc -l
echo
python3 - <<'PY'
from datetime import datetime, timedelta, timezone
from collections import Counter, defaultdict
import re
tz=timezone(timedelta(hours=7))
now=datetime.now(tz)
cut5=now-timedelta(minutes=5)
cut15=now-timedelta(minutes=15)
pat=re.compile(r'^(\S+) .* \[(\d{2})/Nov/2026:(\d{2}):(\d{2}):(\d{2}) [^\]]+\] "(\S+) ([^"]*) HTTP/[^"]*" (\d{3})')
ua_pat=re.compile(r'"([^"]*)"\s*$')
host_pat=re.compile(r'188\.com\.vn')

def parse_line(line):
    if '188.com.vn' not in line:
        return None
    m=pat.search(line)
    if not m:
        return None
    ip, d, hh, mm, ss, method, url, code = m.groups()
    ts=datetime(2026,11,int(d), int(hh), int(mm), int(ss), tzinfo=tz)
    ua=''
    um=ua_pat.search(line)
    if um: ua=um.group(1)
    return ts, ip, method, url.split('?')[0], code, ua

def bot_kind(ua):
    u=(ua or '').lower()
    if 'facebookexternalhit' in u or 'meta-external' in u or 'meta-webindexer' in u: return 'meta_crawler'
    if 'adsbot-google' in u or 'googlebot' in u or 'mediapartners-google' in u: return 'google_bot'
    if 'bytespider' in u or 'tiktok' in u or 'bytedance' in u: return 'tiktok_bot'
    if 'bingbot' in u or 'yandex' in u: return 'other_bot'
    if 'curl/' in u or 'python-requests' in u or 'go-http-client' in u: return 'script'
    if 'bot' in u or 'spider' in u or 'crawler' in u: return 'other_bot'
    return 'browser'

stats={
    5: {'n':0,'codes':Counter(),'bots':Counter(),'paths':Counter(),'ips':Counter(),'cart':Counter(),'api':Counter()},
    15: {'n':0,'codes':Counter(),'bots':Counter(),'paths':Counter(),'ips':Counter(),'cart':Counter(),'api':Counter()},
}
# per-minute rate last 15
per_min=Counter()
per_min_bot=Counter()
per_min_browser=Counter()

with open('/var/log/nginx/access.log','r',errors='ignore') as f:
    for line in f:
        row=parse_line(line)
        if not row: continue
        ts, ip, method, path, code, ua = row
        if ts<cut15: continue
        kind=bot_kind(ua)
        minute=ts.strftime('%H:%M')
        per_min[minute]+=1
        if kind=='browser': per_min_browser[minute]+=1
        else: per_min_bot[minute]+=1
        for window, cut in ((15, cut15),(5, cut5)):
            if ts<cut: continue
            s=stats[window]
            s['n']+=1
            s['codes'][code]+=1
            s['bots'][kind]+=1
            s['ips'][ip]+=1
            key=method+' '+path[:80]
            s['paths'][key]+=1
            if '/api/v1/' in path:
                s['api'][method+' '+path[:70]]+=1
            if '/cart' in path:
                s['cart'][code]+=1

for window in (5,15):
    s=stats[window]
    print(f"\n=== last {window} min 188.com.vn ===")
    print('requests', s['n'])
    print('status', dict(s['codes'].most_common(12)))
    print('client_kind', dict(s['bots'].most_common()))
    browsers=s['bots']['browser']
    bots=s['n']-browsers
    print(f"browser={browsers} bot_or_script={bots} bot_pct={round(100*bots/max(s['n'],1),1)}")
    print('top_ips', s['ips'].most_common(8))
    print('unique_ips', len(s['ips']))
    print('top_paths', s['paths'].most_common(12))
    print('top_api', s['api'].most_common(10))
    print('cart_status', dict(s['cart']))

print('\n=== per-minute last 15 (total / browser / bot) ===')
for m in sorted(per_min):
    print(f"{m} total={per_min[m]:5d} browser={per_min_browser[m]:5d} bot={per_min_bot[m]:5d}")
PY
echo
echo "=== slowest looking 499/5xx last 10 min (sample) ==="
python3 - <<'PY'
from datetime import datetime, timedelta, timezone
import re
tz=timezone(timedelta(hours=7))
cut=datetime.now(tz)-timedelta(minutes=10)
pat=re.compile(r'^(\S+) .* \[(\d{2})/Nov/2026:(\d{2}):(\d{2}):(\d{2}) [^\]]+\] "(\S+) ([^"]*) HTTP/[^"]*" (\d{3})')
n=0
with open('/var/log/nginx/access.log','r',errors='ignore') as f:
    for line in f:
        if '188.com.vn' not in line: continue
        m=pat.search(line)
        if not m: continue
        ip,d,hh,mm,ss,method,url,code=m.groups()
        ts=datetime(2026,11,int(d),int(hh),int(mm),int(ss),tzinfo=tz)
        if ts<cut: continue
        if code in ('499','500','502','503','504'):
            print(f"{ts.strftime('%H:%M:%S')} {code} {method} {url[:120]}")
            n+=1
            if n>=40: break
print('printed', n)
PY
