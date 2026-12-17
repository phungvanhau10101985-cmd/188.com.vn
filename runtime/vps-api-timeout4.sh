#!/bin/bash
echo "=== TIME ==="
date
echo "=== STOREFRONT ==="
curl -s -m 8 -w "\n%{http_code} %{time_total}s\n" http://127.0.0.1:8001/health/storefront || true
curl -s -m 8 -w "\n%{http_code} %{time_total}s\n" http://127.0.0.1:8001/health/storefront || true
echo "=== COUNTS ==="
sudo -u postgres psql -d 188comvn -c "SELECT state, count(*) FROM pg_stat_activity WHERE datname='188comvn' GROUP BY state ORDER BY count DESC;"
echo "=== LONGEST IDLE TX ==="
sudo -u postgres psql -d 188comvn -c "SELECT pid, round(extract(epoch from now()-xact_start)) AS sec, left(query, 90) FROM pg_stat_activity WHERE datname='188comvn' AND state='idle in transaction' ORDER BY xact_start LIMIT 8;"
