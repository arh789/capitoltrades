# Capitol Trades collector

Git tracks the collector, Python research interface, acceptance checks, and project notes in [arh789/capitoltrades](https://github.com/arh789/capitoltrades). The SQLite snapshot and verification manifest are local. To reproduce an existing historical run from a fresh clone, restore the matching `capitoltrades.sqlite` snapshot from a separate backup first. A new live collection is not a substitute for that snapshot.

Use the existing Python environment with Selenium and local Chrome. From this directory, a two-page pilot is:

    & 'C:\Users\arhal\anaconda3\envs\myenv\python.exe' -B collect_trades.py --db pilot.sqlite --pages 2 --page-size 12

Repeat with the same database to test deduplication. Use an explicit `--full --page-size 96` instead of `--pages 2 --page-size 12` only when ready for a backfill and permitted to collect at that scale. The site is a live listing, not a point-in-time snapshot: pagination, row counts, duplicate IDs, and a first-page recheck catch common changes but cannot establish snapshot isolation. Run one collector at a time per database.

`trades` stores one row per detail-link ID. The JSON payload preserves listing values, including source-formatted dates, owner and size. Relative publication labels may change without a disclosure correction; `trade_revisions` records observed payload changes, not verified corrections. Old trades are never removed just because they disappear from the public listing. `collection_runs` is the run manifest; a limited successful run does not mean the historical window is complete. Failed collection publishes no trade changes. For an initial backfill, use a separate database from the pilot.

## Generate results for ChatGPT locally

Run the export with Python 3.11 or newer and NumPy, SciPy, and pandas installed.

```sh
python -B export_analysis.py capitoltrades.sqlite --out outputs/capitoltrades_chatgpt.zip
```

The ZIP contains the SQLite results, the `START_HERE.txt` table guide, and `results_manifest.json` with the source snapshot, row counts, and SQLite hash. The results include precomputed issuer and profile history, pair changes for purchases and sales on both date bases, exact membership, and linked disclosure evidence. Upload the ZIP to the research chat for inspection and verification of the SQLite file.

The sibling `.run.json` records overall run status and the hash and size of the completed ZIP. Use a bundle whose sidecar status is `successful` and whose ZIP hash matches. Keep the sidecar for checking the archive as a whole.

## Local Python research interface

Use `disclosure_analysis.py` with the local collector database, `capitoltrades.sqlite`, for additional calculations. SQLite is part of Python. The other dependencies are NumPy, SciPy and pandas. The interface opens the source read-only, reconciles the latest full collection with its recorded row count and SHA-256, and constructs an in-memory evidence table.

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

**Selections.** Omit `side` for all reported types, or select an exact type such as BUY, SELL, EXCHANGE or RECEIVE. `Window.rows` is a pandas DataFrame. Filter it and wrap the result in `Window(...)` to apply the same operations to a selected cohort. Evidence retains owner, original payload and URL, both dates, displayed size and numeric lower/upper dollar bounds. Unparsed bounds are missing. The original string retains open interval boundaries. Grouping uses the first line of each profile and issuer label. Full labels remain available as `issuer_display` and `profile_display` for identity checks.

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

Place `verify_disclosure_analysis.py` alongside `disclosure_analysis.py`. Run this command against the preserved 8 December 2026 snapshot.

```sh
python -B verify_disclosure_analysis.py /path/to/capitoltrades.sqlite --manifest analysis_verification.json
```

This checks Honeywell/Visa against original disclosure IDs, independently reconstructs every eligible seller pair for the June–August versus September–November 2026 comparison from raw SQLite JSON, and runs an unnamed issuer search over every comparable month-end on both sides. It also verifies three-way membership, an exclusion, a cross-side projection, historical visibility and the source file hash. The JSON manifest records per-month coverage and matches. Adjacent month-ends overlap, so their counts describe repeated observations.
