-- Do build systems publish the new versions, or accounts? And how many can prove where they come from?
SELECT CASE WHEN build_system = 1 THEN 'build system' ELSE 'account' END AS published_by,
       count(*) AS versions,
       round(100.0 * count(*) / sum(count(*)) OVER (), 1) AS percent,
       round(100.0 * sum(proof) / count(*), 1) AS percent_with_proof
FROM versions
WHERE published_at > (SELECT began FROM night)
GROUP BY build_system
ORDER BY versions DESC;
