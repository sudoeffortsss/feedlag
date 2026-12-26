-- Which packages had been quiet for a year, and came out with a new version that night?
WITH gaps AS (
  SELECT package_id, published_at,
         published_at - lag(published_at) OVER (
           PARTITION BY package_id ORDER BY published_at, version_id
         ) AS quiet
  FROM versions
)
SELECT package_id, quiet / 86400 AS quiet_days
FROM gaps
WHERE published_at > (SELECT began FROM night) AND quiet >= 365 * 86400
ORDER BY quiet DESC, package_id;
