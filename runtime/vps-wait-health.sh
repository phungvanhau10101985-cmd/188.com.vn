#!/bin/bash
for i in $(seq 1 18); do
  code=$(curl -s -o /dev/null -w '%{http_code} %{time_total}' --max-time 8 http://127.0.0.1:8001/health 2>/dev/null || echo '000 0')
  echo "try $i $code $(date +%H:%M:%S)"
  case "$code" in
    200*) break ;;
  esac
  sleep 5
done
echo "=== listen ==="
ss -lntp | grep 8001 || echo "8001 not listening"
echo "=== storefront ==="
curl -sS -w "\nstorefront=%{http_code} time=%{time_total}\n" --max-time 12 http://127.0.0.1:8001/health/storefront || true
echo "=== products ==="
curl -sS -o /dev/null -w "products=%{http_code} time=%{time_total}\n" --max-time 20 "http://127.0.0.1:8001/api/v1/products/?limit=8&skip=0&is_active=true&skip_total=true" || true
echo "=== site ==="
curl -sS -o /dev/null -w "site=%{http_code} time=%{time_total}\n" --max-time 15 https://188.com.vn/ || true
pm2 list | head -n 14
sudo -u postgres psql -d 188comvn -c "select state, count(*) from pg_stat_activity where datname='188comvn' group by 1;"
