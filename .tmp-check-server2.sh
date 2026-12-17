#!/bin/bash
python3 - <<'PY'
from collections import Counter
from pathlib import Path

hour_code=Counter()
code=Counter()
path_503=Counter()
path_502=Counter()
path_500=Counter()
samples_500=[]
n499=Counter()

def parse(line):
    # common combined log: ... "METHOD PATH HTTP/x" STATUS SIZE
    try:
        q=line.split('"')
        req=q[1]
        status=int(q[2].strip().split()[0])
        path=req.split()[1] if len(req.split())>=2 else '?'
        ts=line.split('[',1)[1].split(']',1)[0]
        hour=ts.split(':')[1]
        minute=ts.split(':')[2]
        return hour, minute, status, path, ts
    except Exception:
        return None

with Path('/var/log/nginx/access.log').open(errors='replace') as f:
    for line in f:
        p=parse(line)
        if not p:
            continue
        hour, minute, status, path, ts = p
        if status in (500,502,503,504,499):
            hour_code[(hour,status)] += 1
            code[status]+=1
            if hour>='20':
                short=path.split('?')[0][:80]
                if status==503: path_503[short]+=1
                elif status==502: path_502[short]+=1
                elif status==500:
                    path_500[short]+=1
                    samples_500.append((ts, path[:140], line.split('"')[2].strip()[:40]))
                elif status==499: n499[hour]+=1

print('STATUS TOTALS today', dict(code))
print('BY HOUR/STATUS')
hours=sorted({h for h,_ in hour_code})
for h in hours:
    parts=[]
    for s in (499,500,502,503,504):
        v=hour_code[(h,s)]
        if v: parts.append(f'{s}={v}')
    print(f'  {h}h', ' '.join(parts))

print('\n503 paths after 20h')
for k,v in path_503.most_common(15):
    print(f'  {v:4} {k}')
print('\n502 paths after 20h')
for k,v in path_502.most_common(10):
    print(f'  {v:4} {k}')
print('\n500 paths after 20h')
for k,v in path_500.most_common(10):
    print(f'  {v:4} {k}')
print('\n500 samples')
for s in samples_500[-12:]:
    print(' ', s)

print('\n499 after 20h', dict(n499))
PY

echo "===== nginx 503/502 since 21:10 ====="
python3 - <<'PY'
from pathlib import Path
n=0
last=[]
with Path('/var/log/nginx/access.log').open(errors='replace') as f:
    for line in f:
        try:
            q=line.split('"')
            status=int(q[2].strip().split()[0])
            ts=line.split('[',1)[1].split(']',1)[0]
        except Exception:
            continue
        if status in (500,502,503,504) and 'Nov/2026:21:' in line:
            hhmm=ts.split(':')[1]+':'+ts.split(':')[2]
            if hhmm>='21:10':
                n+=1
                last.append(line[:220])
print('5xx after 21:10', n)
for s in last[-10:]:
    print(s)
PY

echo "===== API non-warning errors last 80 ====="
python3 - <<'PY'
from pathlib import Path
lines=Path('/root/.pm2/logs/188-api-error.log').read_text(errors='replace').splitlines()
keep=[]
skip=('InsecureRequestWarning','warnings.warn','certificate verification','urllib3')
for l in lines:
    if any(s in l for s in skip):
        continue
    if l.strip():
        keep.append(l)
print('kept', len(keep), 'of', len(lines))
for l in keep[-80:]:
    print(l)
PY

echo "===== postgres 188 conns ====="
sudo -u postgres psql -d 188comvn -c "SELECT count(*) AS conns, state FROM pg_stat_activity WHERE datname='188comvn' GROUP BY state;" 2>/dev/null || true
echo "===== nginx upstream for api ====="
grep -R "proxy_pass" /etc/nginx/sites-enabled/ 2>/dev/null | grep -E '188|8001|3001' | head -20
