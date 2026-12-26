-- How long do versions live that are taken away again? The one in the middle, and nine out of ten.
WITH placed AS (
  SELECT package_id, removed_at - published_at AS seconds,
         row_number() OVER (ORDER BY removed_at - published_at) AS place,
         count(*) OVER () AS n
  FROM versions
  WHERE removed_at IS NOT NULL
)
SELECT count(DISTINCT package_id) AS packages, count(*) AS versions,
       min(seconds) AS fastest_seconds,
       round(min(CASE WHEN place >= 0.5 * n THEN seconds END) / 3600.0, 1) AS half_within_hours,
       round(min(CASE WHEN place >= 0.9 * n THEN seconds END) / 3600.0, 1) AS ninety_percent_within,
       max(seconds) / 86400 AS slowest_days
FROM placed;
