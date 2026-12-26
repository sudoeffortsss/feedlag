-- Which of those changes belong together? The same people, and no more than ten minutes in between.
-- The first line is 25 packages that lost the same account from their lists, one after the other.
WITH seen AS (
  SELECT package_id, changed_at, owners,
         lag(owners) OVER (PARTITION BY run, package_id ORDER BY rev) AS owners_before
  FROM snapshots
  WHERE gone = 0
), marked AS (
  SELECT *, CASE WHEN changed_at - lag(changed_at) OVER same_people <= 600 THEN 0 ELSE 1 END AS starts
  FROM seen
  WHERE owners <> owners_before
  WINDOW same_people AS (PARTITION BY owners_before, owners ORDER BY changed_at, package_id)
), numbered AS (
  SELECT *, sum(starts) OVER (
    PARTITION BY owners_before, owners ORDER BY changed_at, package_id
  ) AS event
  FROM marked
)
SELECT count(*) AS packages, max(changed_at) - min(changed_at) AS seconds,
       min(changed_at) AS began, owners_before, owners
FROM numbered
GROUP BY owners_before, owners, event
ORDER BY packages DESC, began;
