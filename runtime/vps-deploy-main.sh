#!/bin/bash
set -e
cd /var/www/188.com.vn
# Bỏ bản copy SCP trước đó để git pull không kẹt.
git checkout -- backend/main.py deploy/ecosystem.config.cjs || true
export DEPLOY_STOP_PM2_BEFORE_BUILD=1
export DEPLOY_SKIP_LINT=1
export NODE_BUILD_HEAP_MB=3072
bash ./deploy/update-vps.sh main
echo
echo "=== PM2 after deploy ==="
pm2 list
echo
echo "=== uvicorn workers ==="
ps -eo pid,ppid,pcpu,pmem,args | grep -E 'uvicorn main:app|multiprocessing.spawn' | grep -v grep || true
echo
curl -sS -o /dev/null -w "health=%{http_code} t=%{time_total}\n" --max-time 10 http://127.0.0.1:8001/health || true
curl -sS -o /dev/null -w "web3001=%{http_code} t=%{time_total}\n" --max-time 15 http://127.0.0.1:3001/robots.txt || true
