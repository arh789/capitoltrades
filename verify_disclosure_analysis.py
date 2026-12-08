"""Acceptance checks for the preserved 8 December 2026 disclosure snapshot."""
import argparse
from collections import defaultdict, deque
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
from itertools import combinations
import json
from pathlib import Path
import sqlite3
from tempfile import NamedTemporaryFile
from time import perf_counter

import pandas as pd

from disclosure_analysis import Snapshot, Window, compare_pairs, overlap


FIXTURE = "0a6c5897427620ee50ea1ff85e8178cde681b5d05d995f731e3cc5bbd03b5d38"


def check(condition, message):
    if not condition:
        raise ValueError(message)


def reference_sales(database):
    """Build a separate set-based oracle directly from SQLite disclosure JSON."""
    def iso_day(display):
        try:
            return datetime.strptime(" ".join(display.split()).replace("Sept ", "Sep "),
                                     "%d %b %Y").date().isoformat()
        except ValueError:
            return None

    windows = [defaultdict(set), defaultdict(set)]
    ids = [defaultdict(set), defaultdict(set)]
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.create_function("iso_day", 1, iso_day)
        query = """SELECT trade_id, json_extract(payload,'$.issuer'),
                   json_extract(payload,'$.politician'), iso_day(json_extract(payload,'$.published_display')) AS day
                   FROM trades WHERE json_extract(payload,'$.type')='SELL'
                   AND day BETWEEN '2026-06-01' AND '2026-11-30'"""
        for trade_id, issuer, profile, day in db.execute(query):
            period = int(day >= "2026-09-01")
            issuer, profile = issuer.splitlines()[0], profile.splitlines()[0]
            windows[period][issuer].add(profile)
            ids[period][issuer, profile].add(trade_id)
    return windows, ids


def historical_search(snapshot):
    # Example research criteria belong to this demonstration, outside the interface.
    summaries = {}
    for side in ("BUY", "SELL"):
        recent = deque(maxlen=4)
        summaries[side] = []
        for month, window in snapshot.month_ends(3, side=side):
            recent.append(window)
            if len(recent) < 4:
                continue
            pairs = compare_pairs(recent[0], recent[-1])
            qualifying = pairs.query("prior >= 2 and prior == current and retained == 0")
            summaries[side].append({"month": str(month), "eligible_pairs": len(pairs),
                                    "matches": len(qualifying)})
    return summaries


def verify(database):
    snapshot = Snapshot(database)
    check(snapshot.run["sample_sha256"] == FIXTURE, "This regression fixture requires the documented snapshot")
    prior = snapshot.window("2026-06-01", "2026-08-31", side="SELL")
    current = snapshot.window("2026-09-01", "2026-11-30", side="SELL")
    windows, ids = reference_sales(database)
    fixture = ("Honeywell International Inc", "Visa Inc")
    expected = [{"Ro Khanna", "Tommy Tuberville"}, {"Harriet Hageman", "Pete Sessions"}]
    for window, people, records in zip((prior, current), expected, ids):
        check(window.members(fixture) == people, "Fixture shared sellers differ")
        trade_ids = set().union(*(records[issuer, who] for issuer in fixture for who in people))
        check(set(window.supporting(fixture).index) == trade_ids, "Fixture disclosure IDs differ")

    # No fixture names or baskets enter the search. Validate every pair, including disappearances.
    pairs = compare_pairs(prior, current)
    actual = {(r.left, r.right): (r.prior, r.current, r.retained) for r in pairs.itertuples()}
    objects = sorted(windows[0].keys() | windows[1].keys())
    empty = frozenset()
    for a, b in combinations(objects, 2):
        old, new = (w.get(a, empty) & w.get(b, empty) for w in windows)
        if old or new:
            check(actual.pop((a, b), None) == (len(old), len(new), len(old & new)),
                  f"Pair membership mismatch for {a}, {b}")
    check(not actual, "Unexpected pairs in projection")
    matches = pairs.query("prior >= 2 and prior == current and retained == 0")
    check(len(matches) > 1 and fixture in set(zip(matches.left, matches.right)), "Unrestricted discovery failed")

    group, people = next(current.groups(size=3, min_shared=3))
    check(people == set.intersection(*(windows[1][i] for i in group)), "Higher-order membership differs")
    check(current.members(group, mode="any") == set.union(*(windows[1][i] for i in group)), "Group union differs")
    evidence = current.supporting(group)
    expected_ids = set().union(*(ids[1][i, p] for i in group for p in people))
    check(set(evidence.index) == expected_ids, "Higher-order evidence differs")
    excluded = evidence.profile.value_counts().idxmax()
    reduced = Window(current.rows[current.rows.profile.ne(excluded)])
    check(reduced.members(group) == people - {excluded}, "Exclusion failed")

    # Late disclosures move trade-date counts only after they are public.
    early = snapshot.window("2026-06-01", "2026-08-31", side="SELL", basis="traded")
    later = snapshot.window("2026-06-01", "2026-08-31", side="SELL", basis="traded", as_of="2026-11-30")
    extra = later.rows.loc[later.rows.index.difference(early.rows.index)]
    check(len(extra) and extra.published.gt("2026-08-31").all(), "Historical cutoff failed")
    check(early.rows.index.isin(later.rows.index).all(), "Earlier visible trades disappeared")
    buys = snapshot.window("2026-09-01", "2026-11-30", side="BUY")
    cross = overlap(buys, current)
    ai, bi = cross.index.get_loc(fixture[0]), cross.columns.get_loc(fixture[1])
    check(cross.values[ai, bi] == len(buys.members(fixture[:1]) & current.members(fixture[1:])),
          "Cross-side projection differs")
    # Pairwise intersections can all be positive while the collective intersection is empty.
    triangle = Window(pd.DataFrame({"profile": ["x","x","y","y","z","z"], "issuer": list("ABBCAC")}))
    check(len(compare_pairs(triangle, triangle)) == 3 and not list(triangle.groups(3, 1)),
          "Pairwise overlap mistaken for collective membership")
    frequency = current.incidence(weight="frequency").values
    check(frequency.sum() == len(current.rows), "Frequency lost disclosures")
    profile = next(iter(sorted(people)))
    profile_issuers = {i for i, sellers in windows[1].items() if profile in sellers}
    check(current.members([profile], axis="profile") == profile_issuers, "Profile axis differs")
    check(set(current.events().ids.explode()) == set(current.rows.dropna(subset=["traded"]).index),
          "Trade-day events lost evidence")
    sample = Window(pd.DataFrame({"profile": ["a", "a", "b"], "issuer": ["i"]*3,
                                  "lower": [2, 4, 1], "upper": [3, 5, float("nan")]}))
    metric = sample.metrics().loc["i"]
    check(metric.participants == 2 and metric.transactions == 3 and metric.lower == 7 and
          pd.isna(metric.upper), "Distinct counts or missing value bounds differ")
    check(pd.isna(sample.incidence(weight="upper").values.sum()), "Unknown upper bound became zero")
    history = historical_search(snapshot)
    check(len(history["SELL"]) == len(history["BUY"]) == 30, "Historical comparison coverage differs")
    check(history["SELL"][-1]["matches"] == len(matches), "Historical and explicit windows differ")
    return {"snapshot_hash": FIXTURE, "source_rows": len(snapshot.evidence), "verified_pairs": len(pairs),
            "equal_count_complete_turnover_min_two": len(matches), "example_group": group,
            "shared_sellers": sorted(people), "group_evidence_ids": sorted(expected_ids),
            "excluded_profile": excluded, "later_visible_trade_date_rows": len(extra), "history": history}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("database", type=Path)
    cli.add_argument("--manifest", type=Path, help="Write or refresh the verification manifest")
    args = cli.parse_args()
    if not args.database.is_file():
        cli.error("Collector database does not exist")
    if args.manifest and args.manifest.exists():
        if args.manifest.resolve() == args.database.resolve():
            cli.error("Manifest and database paths must differ")
        with args.manifest.open(encoding="utf-8") as previous:
            if json.load(previous).get("job") != "verify_disclosure_analysis":
                cli.error("Existing file is not an analysis verification manifest")
    started = perf_counter()
    run = {"job": "verify_disclosure_analysis", "started": datetime.now(timezone.utc).isoformat(),
           "database": str(args.database), "status": "running"}

    def record():
        if args.manifest:
            with NamedTemporaryFile("w", dir=args.manifest.parent, encoding="utf-8", delete=False) as f:
                json.dump(run, f, indent=2)
                temp = Path(f.name)
            temp.replace(args.manifest)

    record()
    try:
        before = sha256(args.database.read_bytes()).hexdigest()
        run.update(verify(args.database))
        check(sha256(args.database.read_bytes()).hexdigest() == before, "Source database changed")
        run.update(status="successful", database_sha256=before)
    except Exception as exc:
        run.update(status="failed", error=str(exc))
        raise
    finally:
        run.update(ended=datetime.now(timezone.utc).isoformat(), elapsed_seconds=round(perf_counter()-started, 3))
        record()
        print(json.dumps(run, indent=2))


if __name__ == "__main__":
    main()
