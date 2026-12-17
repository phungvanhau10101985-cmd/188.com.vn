#!/bin/bash
# Read-only: how RAM/CPU is split between 188 and other sites.
set -e
echo "=== TIME ==="
date
echo
echo "=== LOAD/MEM ==="
uptime
nproc
free -h
echo
echo "=== PM2 ==="
pm2 list
echo
echo "=== TOP CPU ==="
ps -eo pcpu,pmem,rss,pid,comm,args --sort=-pcpu | head -n 22
echo
python3 <<'PY'
import subprocess
out = subprocess.check_output(["ps", "-eo", "rss,pcpu,args"], text=True, errors="ignore")
groups = {}
for line in out.splitlines()[1:]:
    parts = line.strip().split(None, 2)
    if len(parts) < 3:
        continue
    rss = int(float(parts[0]))
    cpu = float(parts[1])
    cmd = parts[2]
    if "188.com.vn" in cmd:
        k = "188.com.vn"
    elif "Thu-do" in cmd or "thu-do" in cmd:
        k = "Thu-do-online"
    elif "postgres" in cmd:
        k = "postgres"
    elif "nginx" in cmd:
        k = "nginx"
    elif "worksheet" in cmd:
        k = "worksheet-worker"
    elif "pm2" in cmd or cmd.startswith("node "):
        k = "other-node"
    else:
        k = "other"
    g = groups.setdefault(k, {"rss": 0, "cpu": 0.0, "n": 0})
    g["rss"] += rss
    g["cpu"] += cpu
    g["n"] += 1
print("group                rss_mb    cpu_sum  procs")
for k, g in sorted(groups.items(), key=lambda x: -x[1]["rss"]):
    print(f"{k:20} {g['rss']/1024:7.0f}  {g['cpu']:8.1f}  {g['n']:5d}")
print("total_rss_mb", round(sum(g["rss"] for g in groups.values()) / 1024))
PY
echo
echo "=== postgres db stats ==="
sudo -u postgres psql -c "select datname, numbackends from pg_stat_database where datname in ('188comvn','thudo_restored') order by 1;"
echo
echo "=== postgres activity now ==="
sudo -u postgres psql -c "select datname, state, count(*) from pg_stat_activity where datname is not null group by 1,2 order by 1,2;"
echo
echo "=== disk ==="
df -h / /var /var/lib/postgresql 2>/dev/null | uniq
