#!/bin/bash
echo "=== TIME ==="
date
echo
echo "=== CPU/MEM ==="
nproc
uptime
free -h
echo
echo "=== PM2 ==="
pm2 list
echo
echo "=== 188 API tree ==="
ps -eo pid,ppid,pcpu,pmem,rss,args | grep -E 'uvicorn main:app|multiprocessing.spawn|188.com.vn/backend' | grep -v grep
echo
echo "=== top CPU ==="
ps -eo pcpu,pmem,rss,pid,comm,args --sort=-pcpu | head -n 12
echo
python3 - <<'PY'
import subprocess
out = subprocess.check_output(["ps", "-eo", "rss,pcpu,args"], text=True, errors="ignore")
api = thu = nxt = pg = 0.0
api_rss = thu_rss = nxt_rss = pg_rss = 0
for line in out.splitlines()[1:]:
    parts = line.strip().split(None, 2)
    if len(parts) < 3:
        continue
    rss = int(float(parts[0]))
    cpu = float(parts[1])
    cmd = parts[2]
    if "188.com.vn" in cmd and ("uvicorn" in cmd or "spawn_main" in cmd):
        api += cpu
        api_rss += rss
    elif "Thu-do" in cmd or "thu-do-online" in cmd:
        thu += cpu
        thu_rss += rss
    elif "next-server" in cmd:
        nxt += cpu
        nxt_rss += rss
    elif "postgres:" in cmd or cmd.startswith("postgres"):
        pg += cpu
        pg_rss += rss
print(f"188-api tree:  cpu={api:.0f}%  rss_mb={api_rss/1024:.0f}")
print(f"thu-do node:   cpu={thu:.0f}%  rss_mb={thu_rss/1024:.0f}")
print(f"next-server:   cpu={nxt:.0f}%  rss_mb={nxt_rss/1024:.0f}")
print(f"postgres all:  cpu={pg:.0f}%  rss_mb={pg_rss/1024:.0f} (RSS overlap, không cộng thẳng)")
PY
