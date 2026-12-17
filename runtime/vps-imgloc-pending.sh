#!/bin/bash
sudo -u postgres psql -d 188comvn <<'SQL'
SELECT coalesce(nullif(image_localization_status,''), '(trống)') AS st, count(*)
FROM products
WHERE is_active IS TRUE
GROUP BY 1
ORDER BY 2 DESC;
SELECT count(*) AS pending_active
FROM products
WHERE is_active IS TRUE
  AND (
    image_localization_status IS NULL
    OR btrim(image_localization_status) = ''
    OR image_localization_status IN ('pending','failed')
  );
SQL
