"""Build precomputed Capitol Trades results for supervised analysis."""
import argparse
from collections import deque
from contextlib import closing
from datetime import datetime, timezone
from hashlib import file_digest
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

from disclosure_analysis import Snapshot, compare_pairs


SCHEMA = """
CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE issuers (issuer_id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL);
CREATE TABLE profiles (profile_id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL);
CREATE TABLE disclosures (
    trade_id TEXT PRIMARY KEY, url TEXT NOT NULL, profile_id INTEGER NOT NULL,
    issuer_id INTEGER NOT NULL, side TEXT NOT NULL, owner TEXT, published TEXT,
    traded TEXT, size TEXT, lower_usd REAL, upper_usd REAL,
    profile_display TEXT, issuer_display TEXT
);
CREATE INDEX disclosures_lookup ON disclosures(issuer_id, side, profile_id, published);
CREATE TABLE windows (
    window_id INTEGER PRIMARY KEY, side TEXT NOT NULL, date_basis TEXT NOT NULL,
    width_months INTEGER NOT NULL, start_date TEXT NOT NULL, end_date TEXT NOT NULL,
    as_of TEXT NOT NULL, disclosures INTEGER NOT NULL, active_profiles INTEGER NOT NULL,
    active_issuers INTEGER NOT NULL
);
CREATE TABLE membership (
    window_id INTEGER, issuer_id INTEGER, profile_id INTEGER, transactions INTEGER NOT NULL,
    PRIMARY KEY (window_id, issuer_id, profile_id)
) WITHOUT ROWID;
CREATE TABLE comparisons (
    comparison_id INTEGER PRIMARY KEY, prior_window_id INTEGER NOT NULL, current_window_id INTEGER NOT NULL
);
CREATE VIEW window_membership AS
    SELECT w.*, i.name AS issuer, p.name AS profile, m.transactions
    FROM membership m JOIN windows w USING (window_id)
    JOIN issuers i USING (issuer_id) JOIN profiles p USING (profile_id);
CREATE VIEW disclosure_evidence AS
    SELECT d.*, i.name AS issuer, p.name AS profile
    FROM disclosures d JOIN issuers i USING (issuer_id) JOIN profiles p USING (profile_id);
"""

GUIDE = """Capitol Trades | Precomputed analytical outputs

Open capitoltrades_results.sqlite using SQLite in read-only mode. The tables
contain the actual results of the local run. SQL can inspect and filter them
directly. The original collector database and project Python files are
optional for further local analysis.

results_manifest.json records the source snapshot, coverage and SHA-256 of
the SQLite file in this ZIP.

Start with metadata and windows. issuer_history and profile_history contain
participation, frequency, concentration and reported value bounds, at one-
and three-month resolution. The share column uses the active members on that
side in that window as denominator. A missing history row means the object
had no observed activity in that window. An unknown value bound is NULL.

issuer_pair_changes and profile_pair_changes compare adjacent three-month
periods. Every pair with any shared participation in either period is
included. prior_count, current_count and retained_count count shared members.
entered_count and exited_count are changes in exact membership. A profile
pair's members are issuers. An issuer pair's members are reporting profiles.

window_membership names each observed issuer-profile relationship and its
transaction count. It preserves the members behind the pair counts and
allows intersections across any number of objects. To check an observation,
use disclosure_evidence and join on issuer, profile and side. Filter the
selected date field to the window's inclusive start_date and end_date, and
require published <= as_of. Trade IDs and public URLs identify the records.

The published basis groups by disclosure date. The traded basis groups by
transaction date, using only disclosures visible by the specified as_of
date. Trade-date pair comparisons use a common information cutoff (the
current window end). In the history views use as_of = end_date for the view available
at each period's own end. The source's first partial and collection months
are skipped for the precomputed windows. Disclosures without usable dates
remain in disclosure_evidence. This is historical public visibility
reconstructed from the preserved snapshot.

Examples of inspecting the existing outputs:
  SELECT * FROM metadata;
  SELECT side, date_basis, month_end, COUNT(*) AS pair_rows
  FROM issuer_pair_changes GROUP BY side, date_basis, month_end;
  SELECT * FROM issuer_pair_changes
  WHERE month_end = (SELECT MAX(month_end) FROM issuer_pair_changes)
    AND date_basis = 'published' AND side = 'SELL' LIMIT 10;
"""


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def now():
    return datetime.now(timezone.utc).isoformat()


def define_axis(db, axis, dimension):
    db.executescript(f"""
        CREATE TABLE {axis}_metrics (
            window_id INTEGER, {axis}_id INTEGER, transactions INTEGER NOT NULL,
            participants INTEGER NOT NULL, share REAL, largest_member_fraction REAL,
            lower_usd REAL, upper_usd REAL,
            PRIMARY KEY (window_id, {axis}_id)
        ) WITHOUT ROWID;
        CREATE VIEW {axis}_history AS
            SELECT w.*, n.name AS {axis}, m.transactions, m.participants, m.share,
                   m.largest_member_fraction, m.lower_usd, m.upper_usd
            FROM {axis}_metrics m JOIN windows w USING (window_id)
            JOIN {dimension} n USING ({axis}_id);
        CREATE TABLE {axis}_pairs (
            comparison_id INTEGER, left_id INTEGER, right_id INTEGER, prior_count INTEGER NOT NULL,
            current_count INTEGER NOT NULL, retained_count INTEGER NOT NULL,
            PRIMARY KEY (comparison_id, left_id, right_id)
        ) WITHOUT ROWID;
        CREATE VIEW {axis}_pair_changes AS
            SELECT p.comparison_id, w.end_date AS month_end, w.side, w.date_basis, w.as_of,
                   c.prior_window_id, c.current_window_id, a.name AS left_{axis},
                   b.name AS right_{axis}, p.prior_count, p.current_count, p.retained_count,
                   p.current_count-p.retained_count AS entered_count,
                   p.prior_count-p.retained_count AS exited_count
            FROM {axis}_pairs p JOIN comparisons c USING (comparison_id)
            JOIN windows w ON w.window_id = c.current_window_id
            JOIN {dimension} a ON a.{axis}_id = p.left_id
            JOIN {dimension} b ON b.{axis}_id = p.right_id;
    """)


def create_results(target, snapshot, source_hash):
    with closing(sqlite3.connect(target)) as db, db:
        db.executescript(SCHEMA)
        define_axis(db, "issuer", "issuers")
        define_axis(db, "profile", "profiles")
        db.executemany("INSERT INTO metadata VALUES (?, ?)", {
            "source_sha256": source_hash, "snapshot_hash": snapshot.run["sample_sha256"],
            "source_rows": str(len(snapshot.evidence)), "built_at": now(),
            "pipeline_sha256": digest(Path(__file__).with_name("disclosure_analysis.py")),
        }.items())

        ids = {}
        for axis, table in (("issuer", "issuers"), ("profile", "profiles")):
            ids[axis] = {name: key for key, name in enumerate(sorted(snapshot.evidence[axis].unique()), 1)}
            db.executemany(f"INSERT INTO {table} VALUES (?, ?)",
                           ((key, name) for name, key in ids[axis].items()))

        evidence = snapshot.evidence.drop(columns="payload").copy()
        for axis, keys in ids.items():
            evidence[axis] = evidence[axis].map(keys)
        for date in ("published", "traded"):
            evidence[date] = evidence[date].dt.strftime("%Y-%m-%d")
        evidence = evidence.astype(object).where(evidence.notna(), None)
        db.executemany("INSERT INTO disclosures VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       evidence.itertuples(name=None))

        def write_window(window, width):
            rows, meta = window.rows, window.rows.attrs
            window_id = db.execute(
                "INSERT INTO windows VALUES (NULL,?,?,?,?,?,?,?,?,?)",
                (meta["side"], meta["basis"], width, meta["start"], meta["end"], meta["as_of"],
                 len(rows), rows.profile.nunique(), rows.issuer.nunique()),
            ).lastrowid
            activity = rows.groupby(["issuer", "profile"]).size()
            db.executemany("INSERT INTO membership VALUES (?,?,?,?)", (
                (window_id, ids["issuer"][issuer], ids["profile"][profile], int(n))
                for (issuer, profile), n in activity.items()
            ))
            for axis, keys in ids.items():
                metrics = window.metrics(axis)
                metrics = metrics.astype(object).where(metrics.notna(), None)
                db.executemany(f"INSERT INTO {axis}_metrics VALUES (?,?,?,?,?,?,?,?)", (
                    (window_id, keys[name], *values)
                    for name, *values in metrics.itertuples(name=None)
                ))
            return window_id

        counts = {"comparisons": 0, "issuer_pairs": 0, "profile_pairs": 0}
        for basis in ("published", "traded"):
            for side in ("BUY", "SELL"):
                for _, month in snapshot.month_ends(1, basis=basis, side=side):
                    write_window(month, 1)
                recent = deque(maxlen=4)
                for _, current in snapshot.month_ends(3, basis=basis, side=side):
                    current_id = write_window(current, 3)
                    recent.append((current, current_id))
                    if len(recent) < 4:
                        continue
                    prior, prior_id = recent[0]
                    if basis == "traded":
                        interval = prior.rows.attrs
                        prior = snapshot.window(interval["start"], interval["end"], basis=basis,
                                                side=side, as_of=current.rows.attrs["as_of"])
                        prior_id = write_window(prior, 3)
                    comparison = db.execute("INSERT INTO comparisons VALUES (NULL,?,?)",
                                            (prior_id, current_id)).lastrowid
                    counts["comparisons"] += 1
                    for axis, keys in ids.items():
                        pairs = compare_pairs(prior, current, axis=axis)
                        table = f"{axis}_pairs"
                        db.executemany(f"INSERT INTO {table} VALUES (?,?,?,?,?,?)", (
                            (comparison, keys[left], keys[right], old, new, kept)
                            for left, right, old, new, kept in
                            pairs[["left", "right", "prior", "current", "retained"]].itertuples(index=False, name=None)
                        ))
                        counts[table] += len(pairs)

        db.commit()
        for table, count in counts.items():
            if db.execute(f"SELECT COUNT(*) FROM {table}").fetchone() != (count,):
                raise ValueError(f"Stored row count differs for {table}")
        if db.execute("SELECT COUNT(*) FROM disclosures").fetchone() != (len(snapshot.evidence),):
            raise ValueError("Disclosure count differs")
        if db.execute("PRAGMA integrity_check").fetchone() != ("ok",):
            raise ValueError("Exported SQLite integrity check failed")
        counts["windows"] = db.execute("SELECT COUNT(*) FROM windows").fetchone()[0]
        return counts


def write_results_archive(bundle, results, run):
    """Package the verified results and the metadata needed to check them."""
    if run["steps"]["compute_and_verify"] != "successful":
        raise ValueError("SQLite results have not been verified")
    keys = ("started", "source", "source_sha256", "snapshot_hash", "source_rows", "rows", "sqlite_sha256")
    manifest = {key: run[key] for key in keys}
    manifest.update(status="successful", results_file=results.name)
    with ZipFile(bundle, "w", compression=ZIP_DEFLATED) as archive:
        archive.write(results, results.name)
        archive.writestr("START_HERE.txt", GUIDE)
        archive.writestr("results_manifest.json", json.dumps(manifest, indent=2) + "\n")
    with ZipFile(bundle) as archive:
        bad_file = archive.testzip()
        if bad_file:
            raise ValueError(f"Archive integrity check failed for {bad_file}")


def export(database, output):
    database, output = database.resolve(), output.resolve()
    if database == output or output.suffix.lower() != ".zip":
        raise ValueError("Supply a ZIP output path distinct from the source database")
    output.parent.mkdir(parents=True, exist_ok=True)
    manifest = output.with_suffix(".run.json")
    if manifest == database:
        raise ValueError("Manifest and database paths must differ")
    run = {"job": "export_analysis", "status": "running", "started": now(), "source": database.name,
           "steps": dict.fromkeys(("source", "compute_and_verify", "package"), "pending")}
    with TemporaryDirectory(dir=output.parent) as directory:
        temp = Path(directory)

        def record():
            staged = temp / "manifest.json"
            staged.write_text(json.dumps(run, indent=2) + "\n", encoding="utf-8")
            staged.replace(manifest)

        record()
        try:
            source_hash = digest(database)
            snapshot = Snapshot(database)
            run.update(source_sha256=source_hash, snapshot_hash=snapshot.run["sample_sha256"],
                       source_rows=len(snapshot.evidence))
            run["steps"]["source"] = "successful"
            record()
            results = temp / "capitoltrades_results.sqlite"
            run["rows"] = create_results(results, snapshot, source_hash)
            if digest(database) != source_hash:
                raise ValueError("Source database changed while exporting")
            run["sqlite_sha256"] = digest(results)
            run["steps"]["compute_and_verify"] = "successful"
            record()
            bundle = temp / "results.zip"
            write_results_archive(bundle, results, run)
            run["zip_sha256"] = digest(bundle)
            run["zip_bytes"] = bundle.stat().st_size
            bundle.replace(output)
            run["steps"]["package"] = "successful"
            run["status"] = "successful"
        except BaseException as exc:
            for step, status in run["steps"].items():
                if status == "pending":
                    run["steps"][step] = "failed"
                    break
            run.update(status="failed", error=str(exc))
            raise
        finally:
            run["ended"] = now()
            record()
    return run


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    print(json.dumps(export(args.database, args.out), indent=2))
