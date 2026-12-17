#!/bin/bash
echo "=== GIT TODAY ==="
git -C /var/www/188.com.vn log --since="2026-11-20 00:00" --pretty=format:"%h %ci %s" 
echo
echo "=== DEPLOY LOG ==="
ls -lt /var/log /root/logs /var/www/188.com.vn/deploy 2>/dev/null | head -n 5
for f in /var/log/188-deploy.log /root/logs/deploy.log /var/www/188.com.vn/deploy/deploy.log; do
  if [ -f "$f" ]; then echo "FILE $f"; fi
done
echo "=== FIND DEPLOY LOGS ==="
find /var/log /root -maxdepth 2 -type f -name "*deploy*" -o -name "*update-vps*" 2>/dev/null | head -n 30
echo "=== INCIDENT 130729 ERR ==="
ls -l /var/log/188-api-incidents/20261120-130729
echo "--- summary already known ---"
tail -n 80 /var/log/188-api-incidents/20261120-130729/pm2-error.log
