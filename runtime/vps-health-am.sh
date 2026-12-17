#!/bin/bash
echo "=== TIME ==="
date
echo
echo "=== PM2 ==="
pm2 list
echo
echo "=== HEALTH ==="
curl -sS -w " health_http=%{http_code} time=%{time_total}\n" --max-time 8 http://127.0.0.1:8001/health
curl -sS -w " storefront_http=%{http_code} time=%{time_total}\n" --max-time 8 http://127.0.0.1:8001/health/storefront
curl -sS -o /dev/null -w "web3001=%{http_code} time=%{time_total}\n" --max-time 10 http://127.0.0.1:3001/
curl -sS -o /dev/null -w "site=%{http_code} time=%{time_total}\n" --max-time 10 https://188.com.vn/
echo
echo "=== MEM/LOAD/DISK ==="
uptime
free -h
df -h / | tail -n 1
echo
echo "=== PG ==="
sudo -u postgres psql -t -c "select count(*) as total, count(*) filter (where state='active') as active, count(*) filter (where state='idle') as idle, count(*) filter (where state='idle in transaction') as idle_in_tx from pg_stat_activity;"
echo
echo "=== watchdog not-OK since 06:00 ==="
grep -v 'watchdog OK' /var/log/188-watchdog.log | grep -E '2026-11-19 (0[6-9]|1[0-3])' || echo "(none in current log)"
echo "--- all non-OK today ---"
grep -v 'watchdog OK' /var/log/188-watchdog.log || true
echo
echo "=== watchdog-web not-OK today ==="
grep -Ev 'OK|healthy' /var/log/188-watchdog-web.log | tail -n 40
echo
echo "=== 5xx 188 today by hour ==="
awk '$0 ~ /188\.com\.vn/ && $9 ~ /^5/ {split($4,a,":"); t[a[2]" "$9]++} END {for (k in t) print k, t[k]}' /var/log/nginx/access.log | sort
echo "5xx total:"
awk '$0 ~ /188\.com\.vn/ && $9 ~ /^5/' /var/log/nginx/access.log | wc -l
echo "requests today 188:"
awk '$0 ~ /188\.com\.vn/' /var/log/nginx/access.log | wc -l
echo "requests since 06h:"
awk '$0 ~ /188\.com\.vn/ {
  split($4,a,":"); h=a[2]+0
  if (h>=6 && h<=13) {n++; if ($9 ~ /^5/) e++}
} END {print "req=" n, "5xx=" e+0}' /var/log/nginx/access.log
echo
echo "=== nginx error 188.com.vn since 06:00 ==="
awk '/188\.com\.vn/ && $0 ~ /^2026\/11\/19 (0[6-9]|1[0-3]):/' /var/log/nginx/error.log | grep -E 'error|crit' | wc -l
echo "sample:"
awk '/server: 188.com.vn/ && $0 ~ /^2026\/11\/19 (0[6-9]|1[0-3]):/' /var/log/nginx/error.log | tail -n 15
echo
echo "=== PM2 timestamps ==="
python3 - <<'PY'
import json, datetime, subprocess
data = json.loads(subprocess.check_output(["pm2","jlist"], text=True))
tz = datetime.timezone(datetime.timedelta(hours=7))
def ts(ms):
    if not ms: return "-"
    return datetime.datetime.fromtimestamp(ms/1000, tz).strftime("%Y-%m-%d %H:%M:%S +07")
for proc in data:
    env = proc.get("pm2_env") or {}
    name = proc.get("name")
    if not str(name).startswith("188"): continue
    print(f"{name:22} {env.get('status'):8} restarts={env.get('restart_time')} last_start={ts(env.get('pm_uptime'))}")
PY
