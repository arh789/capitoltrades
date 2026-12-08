# Capitol Trades collector

Git tracks the collector, analysis scripts, tests, notebook, dashboard template and project notes in [arh789/capitoltrades](https://github.com/arh789/capitoltrades). SQLite databases, generated reports, the rendered dashboard and run manifests are local. To reproduce an existing historical run from a fresh clone, restore the matching `capitoltrades.sqlite` snapshot from a separate backup first. A new live collection is not a substitute for that snapshot.

Use the existing Python environment with Selenium and local Chrome. From this directory, a two-page pilot is:

    & 'C:\Users\arhal\anaconda3\envs\myenv\python.exe' -B collect_trades.py --db pilot.sqlite --pages 2 --page-size 12

Repeat with the same database to test deduplication. Use an explicit `--full --page-size 96` instead of `--pages 2 --page-size 12` only when ready for a backfill and permitted to collect at that scale. The site is a live listing, not a point-in-time snapshot: pagination, row counts, duplicate IDs, and a first-page recheck catch common changes but cannot establish snapshot isolation. Run one collector at a time per database.

`trades` stores one row per detail-link ID. The JSON payload preserves listing values, including source-formatted dates, owner and size. Relative publication labels may change without a disclosure correction; `trade_revisions` records observed payload changes, not verified corrections. Old trades are never removed just because they disappear from the public listing. `collection_runs` is the run manifest; a limited successful run does not mean the historical window is complete. Failed collection publishes no trade changes. For an initial backfill, use a separate database from the pilot.

## Offline disclosure watchlist

Open `dashboard.html` directly in Chrome or Firefox. Dates, charts, filters and supporting disclosures work locally; clicking a public source ID is optional and requires internet. Refreshing the HTML does not collect data. Public policy or news outcomes are not included.

From this directory:

    & 'C:\Users\arhal\anaconda3\envs\myenv\python.exe' -B -m unittest -v test_trajectory
    & 'C:\Users\arhal\anaconda3\envs\myenv\python.exe' -B trajectory.py run --db capitoltrades.sqlite --out trajectory.sqlite

This command reads a reconciled full snapshot, checks its recorded content hash, and builds the SQLite analysis plus self-contained HTML and trajectory_run.json beside the output database. The JSON records input identity, exclusions and output file hashes; check status before using outputs. Previous successful outputs can remain if a later run fails. Rebuilding replaces generated results, not the trade source.

Inspect monthly_metrics, episodes, objects and evidence in trajectory.sqlite. Evidence is joined by the object's issuer membership, side and displayed publication months; the public trade ID identifies the original row. Monthly metrics include the as-of union of participating buyer/seller profiles, entry and exit counts, buyer/seller shares, median prior share, date counts, vintage-aware trade-date counts, disclosure lags and the percentage-point change with the most frequent current filer removed from both windows. Missing denominators remain NULL. Share acceleration compares the current change to the change three months earlier.

Rules (breadth-v1): compare two adjacent three-month windows at each complete month-end. Require six complete months of source history, three months since object debut, at least three profiles in one comparison window, a change of at least two percentage points, and a count change in the same direction (two profiles, or one with a four-point change). Require the new share to lie on the corresponding side of the median of available earlier non-overlapping complete windows. Rising from a zero prior count is labelled emerging. Lower support is sparse; missing baseline or insufficient history is not zero. One-off alerts remain distinct in the episode register by their single active cutoff. Confirmation means continued qualification three months after opening, not independent evidence of policy attention. Window boundaries can be checked by moving the selected month.

The replay excludes unparseable publication dates and non-buy/sell rows. The first partial source month is for history only, and the capture month is not scored. The as-of date is a reconstruction from the current display snapshot, not a historical archive of what was actually known then. Display names are issuer/profile identifiers for grouping, not an instruments master. Classification is a screen for inspection, not a trained forecast or independently established corporate-action adjustment.

The four explicit issue baskets in trajectory.py are illustrative v1 mappings, not complete industries. Public energy financing is retrospective and also serves as an arithmetic regression fixture. All other issuers still enter individually. Evaluate lead time against independent public evidence separately; this replay does not claim that any alert anticipated government policy.
