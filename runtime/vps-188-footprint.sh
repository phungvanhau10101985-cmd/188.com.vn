#!/bin/bash
# Read-only: 188 disk/RAM footprint for sizing a new VPS.
echo "=== TIME ==="
date
echo
echo "=== 188 dir sizes ==="
du -sh /var/www/188.com.vn 2>/dev/null
du -sh /var/www/188.com.vn/backend /var/www/188.com.vn/frontend /var/www/188.com.vn/uploads /var/www/188.com.vn/frontend/.next 2>/dev/null
echo
echo "=== postgres 188 size ==="
sudo -u postgres psql -d 188comvn -tAc "select pg_size_pretty(pg_database_size('188comvn'));"
echo
echo "=== image/static common paths ==="
du -sh /var/www/188.com.vn/frontend/public /var/lib/postgresql 2>/dev/null | head
echo
echo "=== nproc/mem reminder ==="
nproc
free -h | head -2
