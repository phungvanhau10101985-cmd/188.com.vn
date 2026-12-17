#!/bin/bash
set -eu
echo "---PG---"
sudo -u postgres psql -d postgres -c "SELECT datname, pg_size_pretty(pg_database_size(datname)) AS size FROM pg_database ORDER BY pg_database_size(datname) DESC;"
echo "---APPORT---"
du -xh -d 1 /var/lib/apport 2>/dev/null | sort -h
echo "---APPORT-FILES---"
find /var/lib/apport -type f -printf '%s %TY-%Tm-%Td %p\n' 2>/dev/null | sort -n | tail -n 15
echo "---BACKUP---"
find /var/backups/188.com.vn -maxdepth 2 -printf '%s %TY-%Tm-%Td %p\n' 2>/dev/null | sort -n | tail -n 30
echo "---WWW188---"
du -xh -d 2 /var/www/188.com.vn 2>/dev/null | sort -h | tail -n 25
echo "---LOG-NGINX---"
du -xh -d 1 /var/log/nginx 2>/dev/null | sort -h
find /var/log/nginx -type f -printf '%s %TY-%Tm-%Td %p\n' 2>/dev/null | sort -n | tail -n 12
echo "---CACHE---"
du -xh -d 1 /root/.cache 2>/dev/null | sort -h
du -xh -d 1 /root/.npm 2>/dev/null | sort -h
