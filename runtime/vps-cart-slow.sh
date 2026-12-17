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
echo "=== HEALTH ==="
curl -sS -w "\nhealth=%{http_code} time=%{time_total}\n" --max-time 12 http://127.0.0.1:8001/health
curl -sS -w "\nstorefront=%{http_code} time=%{time_total}\n" --max-time 12 http://127.0.0.1:8001/health/storefront
curl -sS -o /dev/null -w "web3001=%{http_code} time=%{time_total}\n" --max-time 12 http://127.0.0.1:3001/
echo
echo "=== PG activity ==="
sudo -u postgres psql -c "select state, wait_event_type, wait_event, count(*) from pg_stat_activity where datname='188comvn' group by 1,2,3 order by 4 desc;"
echo
echo "=== idle in tx oldest ==="
sudo -u postgres psql -c "select pid, usename, state, now()-xact_start as xact_age, now()-state_change as state_age, left(query,180) as q from pg_stat_activity where datname='188comvn' and state='idle in transaction' order by xact_start nulls last limit 20;"
echo
echo "=== active queries ==="
sudo -u postgres psql -c "select pid, now()-query_start as age, wait_event_type, wait_event, left(query,200) as q from pg_stat_activity where datname='188comvn' and state='active' and pid <> pg_backend_pid() order by query_start limit 20;"
echo
echo "=== blocking ==="
sudo -u postgres psql -c "select blocked.pid as blocked_pid, left(blocked.query,80) as blocked_q, blocking.pid as blocking_pid, blocking.state as blocking_state, now()-blocking.xact_start as blocking_xact, left(blocking.query,80) as blocking_q from pg_stat_activity blocked join pg_locks bl on bl.pid=blocked.pid and not bl.granted join pg_locks ul on ul.locktype=bl.locktype and ul.database is not distinct from bl.database and ul.relation is not distinct from bl.relation and ul.page is not distinct from bl.page and ul.tuple is not distinct from bl.tuple and ul.virtualxid is not distinct from bl.virtualxid and ul.transactionid is not distinct from bl.transactionid and ul.classid is not distinct from bl.classid and ul.objid is not distinct from bl.objid and ul.objsubid is not distinct from bl.objsubid and ul.pid <> bl.pid join pg_stat_activity blocking on blocking.pid=ul.pid;"
echo
echo "=== connections ==="
sudo -u postgres psql -c "select count(*) as total, count(*) filter (where state='active') active, count(*) filter (where state='idle') idle, count(*) filter (where state='idle in transaction') idle_in_tx from pg_stat_activity;"
echo
echo "=== nginx 5xx last 20 min 188 ==="
awk -v now="$(date +%s)" '
$0 ~ /188\.com\.vn/ {
  # [19/Nov/2026:13:18:00
  split($4, d, /[/:[/]/)
}
' /var/log/nginx/access.log >/dev/null
python3 - <<'PY'
from datetime import datetime, timedelta, timezone
import re
tz=timezone(timedelta(hours=7))
cut=datetime.now(tz)-timedelta(minutes=20)
pat=re.compile(r'\[(\d{2}/Nov/2026):(\d{2}):(\d{2}):(\d{2})')
c5=0; n=0; codes={}
cart_n=0; cart_5=0; cart_times=[]
with open('/var/log/nginx/access.log','r',errors='ignore') as f:
    for line in f:
        if '188.com.vn' not in line and '188.com.vn' not in line:
            continue
        if '188.com.vn' not in line:
            continue
        m=pat.search(line)
        if not m: continue
        ts=datetime.strptime('2026-11-19 '+m.group(2)+':'+m.group(3)+':'+m.group(4), '%Y-%m-%d %H:%M:%S').replace(tzinfo=tz)
        if ts<cut: continue
        parts=line.split()
        code=None
        # typical combined: ... "GET ... HTTP/2.0" 200
        try:
            qend=line.rfind('" ')
            rest=line[qend+2:].split()
            code=rest[0]
            rt=None
            # request_time often last or near last if log_format has it
        except Exception:
            continue
        n+=1
        codes[code]=codes.get(code,0)+1
        if code.startswith('5'):
            c5+=1
        if '/cart' in line or 'add-to-cart' in line or '/api/v1/cart' in line:
            cart_n+=1
            if code.startswith('5') or code=='499' or code=='504':
                cart_5+=1
print('last20min req', n, '5xx', c5, 'codes', sorted(codes.items()))
print('cart-ish req', cart_n, 'bad', cart_5)
PY
echo
echo "=== recent cart API lines ==="
grep -E '188.com.vn' /var/log/nginx/access.log | grep -E '/api/v1/cart|/cart' | tail -n 25
echo
echo "=== API top cpu threads / open conns ==="
ss -tnp | grep 8001 | awk '{print $1}' | sort | uniq -c
echo "established 8001:" $(ss -tnp state established '( dport = :8001 or sport = :8001 )' | wc -l)
echo
echo "=== python cpu ==="
ps -eo pid,pcpu,pmem,rss,cmd --sort=-pcpu | grep -E 'uvicorn|next-server|postgres|nginx' | grep -v grep | head -n 20
