# One night in SQL

The night of December 26, 2026 as three small tables, and six questions to them.

```bash
sqlite3 -readonly -box analysis/night.sqlite < analysis/6_one_after_the_other.sql
```

| Table | Rows | One row is |
|---|---|---|
| `updates` | 20,418 | one time npm said that a package had changed: when that was heard, and when it was recorded |
| `snapshots` | 19,546 | what a package looked like when it was fetched: how many versions, whose it was |
| `versions` | 30,285 | a version that came out that night or was removed, or the last one from before |

Times are seconds since 1970. Packages, versions and people are only numbers here. The point is what
can be asked, not whose package it was.

The first line of each query says what it asks. All six run on SQLite and, without changing a word, on
PostgreSQL 17. That is why the hour of the day is worked out with a division, and the middle one of
many by counting rows: each database has its own functions for both.

The night was counted before, in Python and from the raw records. `test_analysis.py` holds the SQL
against those numbers.

To get the same tables from a run of your own:

```bash
python -m analysis.extract $(date +%s) ~/.feedlag mine.sqlite
```
