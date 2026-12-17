#!/bin/bash
set -euo pipefail
echo "===== nginx 188 errors 20:00-now ====="
grep '188.com.vn' /var/log/nginx/error.log | grep '2026/11/26 2' | tail -50

echo "===== nginx error types tonight ====="
grep '188.com.vn' /var/log/nginx/error.log | grep '2026/11/26 2' | grep -oE 'upstream timed out|upstream prematurely closed|connect\(\) failed|recv\(\) failed' | sort | uniq -c | sort -rn

echo "===== 5xx counts from access.log ====="
python3 - <<'PY'
from collections import Counter
from pathlib import Path
c_hour=Counter()
c_code=Counter()
samples=[]
for p in [Path('/var/log/nginx/access.log')]:
    with p.open(errors='replace') as f:
        for line in f:
            # status is typically after quoted request
            if ' 500 ' in line or ' 502 ' in line or ' 503 ' in line or ' 504 ' in line:
                # [26/Nov/2026:21:02:34 +0700]
                try:
                    ts=line.split('[',1)[1].split(']',1)[0]
                    hour=ts.split(':')[1]
                    code=None
                    parts=line.split('"')
                    if len(parts)>=3:
                        code=parts[2].strip().split()[0]
                    c_hour[hour]+=1
                    c_code[code]+=1
                    if hour>='20':
                        samples.append(line.rstrip()[:240])
                except Exception:
                    pass
print('by code', dict(c_code))
print('by hour', dict(sorted(c_hour.items())))
print('--- samples after 20h ---')
for s in samples[-25:]:
    print(s)
PY

echo "===== 499 counts after 20h ====="
python3 - <<'PY'
from collections import Counter
from pathlib import Path
c=Counter()
n=0
with Path('/var/log/nginx/access.log').open(errors='replace') as f:
    for line in f:
        if ' 499 ' not in line:
            continue
        try:
            ts=line.split('[',1)[1].split(']',1)[0]
            hour=ts.split(':')[1]
            if hour>='20':
                c[hour]+=1
                n+=1
        except Exception:
            pass
print('499 after 20h total', n, dict(sorted(c.items())))
PY
