#!/bin/bash
set -euo pipefail
cd /var/www/188.com.vn
echo "=== dirty ==="
git status --short
echo "=== diff stat ==="
git diff --stat
DEPLOY_STOP_PM2_BEFORE_BUILD=1 DEPLOY_SKIP_LINT=1 NODE_BUILD_HEAP_MB=3072 DEPLOY_GIT_SYNC=reset-hard bash ./deploy/update-vps.sh main
echo "=== pm2 after ==="
pm2 list
