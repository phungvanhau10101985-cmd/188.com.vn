#!/bin/bash
set -u
cd /var/www/188.com.vn
# shellcheck source=deploy/health-lib.sh
source deploy/health-lib.sh
echo "=== BEFORE ==="
sudo -u postgres psql -d 188comvn -c "select state, count(*) from pg_stat_activity where datname='188comvn' group by 1;"
curl -sS -o /dev/null -w "health_before=%{http_code} time=%{time_total}\n" --max-time 12 http://127.0.0.1:8001/health
echo "conn8001_before=$(ss -tnp state established '( dport = :8001 or sport = :8001 )' | wc -l)"
echo
echo "=== RELIEVE idle-in-tx >=5s ==="
DB_RELIEF_MIN_IDLE_SECONDS=5 health_terminate_idle_db_transactions
echo
sleep 1
echo "=== AFTER ==="
sudo -u postgres psql -d 188comvn -c "select state, count(*) from pg_stat_activity where datname='188comvn' group by 1;"
curl -sS -w "\nhealth=%{http_code} time=%{time_total}\n" --max-time 12 http://127.0.0.1:8001/health
curl -sS -w "\nstorefront=%{http_code} time=%{time_total}\n" --max-time 12 http://127.0.0.1:8001/health/storefront
curl -sS -o /dev/null -w "products=%{http_code} time=%{time_total}\n" --max-time 20 "http://127.0.0.1:8001/api/v1/products/?limit=8&skip=0&is_active=true&skip_total=true"
echo "conn8001_after=$(ss -tnp state established '( dport = :8001 or sport = :8001 )' | wc -l)"
echo
echo "=== recent cart POST / items ==="
grep '188.com.vn' /var/log/nginx/access.log | grep -E 'POST /api/v1/cart' | tail -n 15
echo
uptime
