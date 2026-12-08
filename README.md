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

## Portable Python research interface

Put `disclosure_analysis.py` and `trajectory.py` together on the Python import path in the analysis session. Supply the path to the uploaded **collector** database (`capitoltrades.sqlite`). These two source files and that database are sufficient. SQLite is part of Python. The other dependencies are NumPy, SciPy and pandas. The interface opens the source read-only, reconciles the latest full collection with its recorded row count and SHA-256, and constructs an in-memory evidence table. Load it once per session.

```sh
python -m pip install numpy scipy pandas
python -B disclosure_analysis.py /path/to/capitoltrades.sqlite
```

The command prints the verified source identity, coverage and transaction types as JSON. In Python:

```python
from disclosure_analysis import Snapshot, Window, compare_pairs, overlap

snapshot = Snapshot("/path/to/capitoltrades.sqlite")
summer = snapshot.window("2026-06-01", "2026-08-31", side="SELL")
autumn = snapshot.window("2026-09-01", "2026-11-30", side="SELL")

# All issuer pairs with at least one shared seller in either window.
pairs = compare_pairs(summer, autumn)
# This filter is the researcher's choice. The interface returns the full comparison.
matches = pairs.query("prior >= 2 and prior == current and retained == 0")
if not matches.empty:
    pair = tuple(matches.iloc[0][["left", "right"]])
    print(summer.members(pair), autumn.members(pair))
    print(autumn.supporting(pair)[["profile", "issuer", "published", "traded", "url"]])
```

**Time and evidence.** Window endpoints are inclusive calendar dates. By default both the observation and the visibility cutoff use publication dates, with the cutoff at the window end. To compare trade dates as seen on a specific day, pass `basis="traded", as_of="2026-11-30"` to each window. Later filings cannot enter that view. Use `snapshot.evidence` for all input rows, indexed by original trade ID, including unresolved dates. Windows exclude unresolved publication dates and require a usable observation date. The historical cutoff uses the displayed publication date in this snapshot. It reconstructs visibility, including the limitations of revisions and ambiguous dates.

**Selections.** Omit `side` for all reported types, or select an exact type such as BUY, SELL, EXCHANGE or RECEIVE. `Window.rows` is a pandas DataFrame. Filter it and wrap the result in `Window(...)` to apply the same operations to a selected cohort. Evidence retains owner, original payload and URL, both dates, displayed size and numeric lower/upper dollar bounds. Unparsed bounds are missing. The original string retains open interval boundaries. The names used for grouping match the existing replay's first display line. Full issuer and profile labels remain available as `issuer_display` and `profile_display` for identity checks.

| Operation | Returned data |
|---|---|
| `w.metrics()` | One row per observed issuer with frequency, distinct profiles, share of active profiles, largest contributor's fraction of transactions and summed value bounds. Missing bounds propagate. |
| `w.incidence(weight="participation")` | Labeled SciPy CSR matrix with profiles in rows and issuers in columns. Choose participation, frequency, lower or upper. Building a longer window deduplicates participants across months. |
| `overlap(left, right)` | Labeled matrix; cell A,B counts profiles present at A in the left selection and B in the right. Selections may use different sides. |
| `compare_pairs(prior, current)` | DataFrame with issuer names and prior, current, retained, entered and exited counts. Retained counts the same members at both issuers in both windows. |
| `w.members(group, mode="all")` | Exact shared members across any number of objects. Use `mode="any"` for their union. `w.supporting(...)` returns all corresponding disclosure rows. |
| `w.groups(size=3, min_shared=3)` | Iterator of object tuples and exact shared member sets. Size and minimum support are selected by the caller. Groups with common members are found directly from the full selection. Broad, low-support searches can yield many groups; consume the iterator incrementally. |
| `w.events("traded")` | Counts, member sets and evidence IDs grouped by issuer, side and trade day. Use `"published"` to inspect filing synchronisation. |
| `snapshot.month_ends(width=3, side="BUY")` | Iterator of month and window pairs, each with its own publication cutoff. Skips the first partial source month and the collection month. |

Set `axis="profile"` on relationship or object operations to transpose the question: reporting profiles become objects, and issuers become their shared members. For `overlap` and `compare_pairs`, use windows from the same snapshot and a consistent identity scheme.

Window parameters and the collector hash are available in `w.rows.attrs`. Pair comparisons record both input windows in `pairs.attrs`. Record any additional researcher filters alongside exported results; CSV exports omit DataFrame attributes.

### Compose a follow-up

```python
# Discover triples from the selected evidence without naming issuers.
candidate = next(autumn.groups(size=3, min_shared=3), None)
if candidate:
    group, shared_sellers = candidate
    evidence = autumn.supporting(group)
    busiest = evidence.profile.value_counts().idxmax()
    reduced = Window(autumn.rows.loc[autumn.rows.profile.ne(busiest)])
    print(shared_sellers, reduced.members(group))
    print(len(autumn.members(group, mode="any")))  # distinct sellers anywhere in group

# Build an object trajectory. Keep dates and missing periods explicit.
import pandas as pd
history = pd.concat({month: w.metrics()["participants"]
                     for month, w in snapshot.month_ends(width=3, side="BUY")},
                    axis=1).T
change = history.diff()
acceleration = change.diff()
```

Historical comparisons, grouping criteria, exclusions, similarity measures and baselines belong to the research query. For example, combining `members(group, mode="any")` and `members(group)` across two windows distinguishes stable total participation from increasing shared membership. Pairwise counts alone cannot establish an intersection across three or more issuers.

### Verify the handoff

Place `verify_disclosure_analysis.py` alongside the two interface files. For the preserved 8 December 2026 snapshot run:

```sh
python -B verify_disclosure_analysis.py /path/to/capitoltrades.sqlite --manifest analysis_verification.json
```

This checks Honeywell/Visa against original disclosure IDs, independently reconstructs every eligible seller pair for the June–August versus September–November 2026 comparison from raw SQLite JSON, and runs an unnamed issuer search over every comparable month-end on both sides. It also verifies three-way membership, an exclusion, a cross-side projection, historical visibility and the source file hash. The JSON manifest records per-month coverage and matches. Adjacent month-ends overlap, so their counts describe repeated observations.
