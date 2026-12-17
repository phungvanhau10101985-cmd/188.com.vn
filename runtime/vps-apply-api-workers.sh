#!/bin/bash
set -e
ROOT=/var/www/188.com.vn
sed -i 's/\r$//' "${ROOT}/backend/main.py" "${ROOT}/deploy/ecosystem.config.cjs"
"${ROOT}/backend/.venv/bin/python" -m py_compile "${ROOT}/backend/main.py"
echo COMPILE_OK
pm2 delete 188-api || true
pm2 start "${ROOT}/deploy/ecosystem.config.cjs" --only 188-api
pm2 save
echo WAIT_HEALTH
ok=0
for i in 1 2 3 4 5 6 7 8 9 10 11 12; do
  code=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 8 http://127.0.0.1:8001/health || echo 000)
  echo "try${i}=${code}"
  if [ "${code}" = "200" ]; then
    ok=1
    break
  fi
  sleep 2
done
echo "=== PM2 ==="
pm2 list
echo "=== uvicorn ==="
ps -eo pid,ppid,pcpu,pmem,rss,args | grep -E '[u]vicorn main:app' || true
echo "=== args ==="
pm2 show 188-api | grep -E 'script args|status|uptime|unstable|restarts' | head -n 20
echo "=== pg backends 188 ==="
sudo -u postgres psql -d 188comvn -c "select state, count(*) from pg_stat_activity where datname='188comvn' group by 1;"
if [ "${ok}" != "1" ]; then
  echo HEALTH_FAIL
  pm2 logs 188-api --lines 40 --nostream || true
  exit 1
fi
echo HEALTH_OK
