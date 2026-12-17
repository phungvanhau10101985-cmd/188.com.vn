#!/bin/bash
sudo -u postgres psql -d 188comvn -c "SELECT job_id, status, left(message,160), total, jsonb_typeof(queue_product_ids::jsonb), CASE WHEN payload IS NULL THEN 'null' ELSE left(payload::text, 400) END FROM image_localization_jobs;"
