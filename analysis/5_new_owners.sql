-- Where did the list of owners change? Each copy is compared with the one before it, within one run,
-- because the two runs have different numbers for the same person. A package that is gone has no list.
WITH seen AS (
  SELECT package_id, changed_at, owners,
         lag(owners) OVER (PARTITION BY run, package_id ORDER BY rev) AS owners_before
  FROM snapshots
  WHERE gone = 0
)
SELECT package_id, changed_at, owners_before, owners
FROM seen
WHERE owners <> owners_before
ORDER BY changed_at, package_id;
