-- How much comes in each hour? The first hour has only 40 minutes and the last one 37.
SELECT (heard_at - 5 * 3600) / 3600 % 24 AS hour_in_new_york,
       count(*) AS updates,
       count(DISTINCT package_id) AS packages
FROM updates
GROUP BY hour_in_new_york
ORDER BY hour_in_new_york;
