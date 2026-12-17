#!/bin/bash
echo "=== STACK ==="
if command -v py-spy >/dev/null 2>&1; then
  timeout 8 py-spy dump --pid 1777886 || true
else
  echo "no py-spy"
fi
echo "=== WCHAN ==="
for p in 1777886 1777885; do
  echo -n "pid $p wchan "
  cat /proc/$p/wchan 2>/dev/null || true
  echo
done
echo "=== RECENT API ==="
grep -a "HTTP/1.1" /root/.pm2/logs/188-api-out.log | tail -n 25
echo "=== TX BY KIND ==="
sudo -u postgres psql -d 188comvn -c "SELECT count(*) AS n, left(query, 70) AS q FROM pg_stat_activity WHERE datname='188comvn' AND state='idle in transaction' GROUP BY left(query, 70) ORDER BY n DESC;"
echo "=== STOCK ==="
ps -eo pid,ppid,etime,cmd | awk '/playwright|chrome-headless|source_stock|stock_worker/ && !/awk/'
