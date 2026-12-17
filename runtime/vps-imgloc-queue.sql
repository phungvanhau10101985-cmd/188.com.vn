#!/bin/bash
sudo -u postgres psql -d 188comvn <<'SQL'
\pset pager off
SELECT job_id, status, phase, total, current, done, failed, skipped,
       coalesce(jsonb_array_length(queue_product_ids::jsonb), -1) AS queue_len,
       coalesce(jsonb_array_length(processed_product_ids::jsonb), -1) AS processed_len,
       left(coalesce(message,''), 180) AS message,
       created_at, updated_at, finished_at
FROM image_localization_jobs
ORDER BY created_at DESC NULLS LAST
LIMIT 8;

SELECT image_localization_status, count(*)
FROM products
GROUP BY 1
ORDER BY 2 DESC;
SQL
