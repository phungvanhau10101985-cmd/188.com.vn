#!/bin/bash
f=/var/www/188.com.vn/deploy/ecosystem.config.cjs
sed -i "s/IMAGE_LOCALIZATION_WORKER_MAX_AS_MB: '1500'/IMAGE_LOCALIZATION_WORKER_MAX_AS_MB: '2500'/g" "$f"
sed -i 's/worker ảnh ≤1.5GB AS/worker ảnh ≤2.5GB AS/' "$f"
grep -n "IMAGE_LOCALIZATION_WORKER_MAX_AS_MB\|worker ảnh" "$f"
