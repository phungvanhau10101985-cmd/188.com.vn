#!/bin/bash
sudo -u postgres psql -d 188comvn -At -c "SHOW idle_in_transaction_session_timeout;"
echo "=== PID QUERY ==="
sudo -u postgres psql -d 188comvn -At -c "SELECT query FROM pg_stat_activity WHERE pid IN (1930333,1930308) LIMIT 1;"
grep -n "1930333" /var/log/postgresql/postgresql-14-main.log | tail -n 5
