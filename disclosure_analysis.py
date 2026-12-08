"""Portable, read-only analysis of a Capitol Trades collector snapshot."""
import argparse
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3

import numpy as np
import pandas as pd
from scipy import sparse

def parse_date(display):
    cleaned = " ".join(display.split()).replace("Sept ", "Sep ")
    try:
        return datetime.strptime(cleaned, "%d %b %Y").date()
    except ValueError:
        return None


def read_snapshot(path):
    """Read and verify the latest complete collection in one read transaction."""
    uri = path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        run = db.execute("SELECT * FROM collection_runs ORDER BY id DESC LIMIT 1").fetchone()
        if not run or run["status"] != "successful" or run["page_limit"] is not None:
            raise ValueError("A successful full collection is required")
        records = db.execute("SELECT trade_id, detail_url, payload FROM trades ORDER BY trade_id")
        rows = [(trade_id, (url, payload)) for trade_id, url, payload in records]

    digest = sha256(json.dumps(rows, ensure_ascii=False).encode()).hexdigest()
    if digest != run["sample_sha256"] or len(rows) != run["advertised"] or len(rows) != run["distinct_ids"]:
        raise ValueError("Source does not match full-run snapshot; use a matching preserved database")
    return rows, dict(run)


@lru_cache(maxsize=256)
def _bounds(display):
    """Numeric endpoints in dollars. The original string retains boundary semantics."""
    def amount(token):
        match = re.fullmatch(r"([\d,]+(?:\.\d+)?)\s*([KMB]?)", token.strip().upper())
        if not match:
            return np.nan
        scale = {"": 1, "K": 1000, "M": 10**6, "B": 10**9}
        return float(match[1].replace(",", "")) * scale[match[2]]

    s = display.strip().replace("$", "")
    if s.startswith("<"):
        upper = amount(s[1:])
        if np.isfinite(upper):
            return 0, upper
    if s.startswith(">"):
        lower = amount(s[1:])
        if np.isfinite(lower):
            return lower, np.inf
    parts = re.split(r"\s*[–—-]\s*", s)
    if len(parts) == 2:
        lower, upper = map(amount, parts)
        if lower <= upper:
            return lower, upper
    return np.nan, np.nan


class Snapshot:
    def __init__(self, database):
        raw, self.run = read_snapshot(Path(database))
        records = []
        dates = lru_cache(maxsize=None)(parse_date)
        for trade_id, (url, payload) in raw:
            item = json.loads(payload)
            lower, upper = _bounds(item["size"])
            records.append((trade_id, url, item["politician"].splitlines()[0],
                            item["issuer"].splitlines()[0], item["type"], item["owner"],
                            dates(item["published_display"]), dates(item["traded_display"]),
                            item["size"], lower, upper, item["politician"], item["issuer"], payload))
        columns = ("trade_id", "url", "profile", "issuer", "side", "owner", "published",
                   "traded", "size", "lower", "upper", "profile_display", "issuer_display", "payload")
        self.evidence = pd.DataFrame.from_records(records, columns=columns).set_index("trade_id")
        self.evidence.attrs["snapshot_hash"] = self.run["sample_sha256"]
        for column in ("published", "traded"):
            self.evidence[column] = pd.to_datetime(self.evidence[column])

    def window(self, start, end, *, basis="published", as_of=None, side=None):
        """Inclusive calendar days. Publication always gates historical visibility."""
        if basis not in ("published", "traded"):
            raise ValueError("basis must be published or traded")
        start, end = pd.Timestamp(start), pd.Timestamp(end)
        cutoff = end if as_of is None else pd.Timestamp(as_of)
        capture = pd.Timestamp(self.run["ended"]).tz_convert("UTC").tz_localize(None).normalize()
        for day in (start, end, cutoff):
            if pd.isna(day) or day.tz is not None or day != day.normalize():
                raise ValueError("Use calendar dates without a timezone")
        if start > end or cutoff > capture:
            raise ValueError("Invalid date range or as_of later than the snapshot")
        rows = self.evidence
        mask = rows[basis].between(start, end) & rows.published.le(cutoff)
        if side is not None:
            mask &= rows.side.eq(side)
        selected = rows.loc[mask].copy()
        selected.attrs.update(start=str(start.date()), end=str(end.date()), basis=basis,
                              as_of=str(cutoff.date()), side=side)
        return Window(selected)

    def month_ends(self, width=1, *, basis="published", side=None):
        """Yield complete rolling windows, with evidence visible at each month-end."""
        if not isinstance(width, int) or width < 1:
            raise ValueError("width must be a positive number of months")
        first = self.evidence.published.min().to_period("M")
        capture = pd.Timestamp(self.run["ended"]).tz_convert("UTC").tz_localize(None).to_period("M")
        for month in pd.period_range(first + width, capture - 1, freq="M"):
            start = (month - width + 1).start_time
            yield month, self.window(start, month.end_time.normalize(), basis=basis, side=side)


def _member_axis(axis):
    if axis not in ("issuer", "profile"):
        raise ValueError("axis must be issuer or profile")
    return "profile" if axis == "issuer" else "issuer"


@dataclass
class LabeledMatrix:
    """CSR matrix with labels corresponding to its row and column positions."""
    values: sparse.csr_matrix
    index: pd.Index
    columns: pd.Index


@dataclass
class Window:
    rows: pd.DataFrame

    def incidence(self, axis="issuer", weight="participation", *, labels=None):
        member_axis = _member_axis(axis)
        if labels is None:
            members = pd.Index(sorted(self.rows[member_axis].unique()), name=member_axis)
            objects = pd.Index(sorted(self.rows[axis].unique()), name=axis)
        else:
            members, objects = labels
        if weight in ("participation", "frequency"):
            data = np.ones(len(self.rows), dtype=np.int64)
        elif weight in ("lower", "upper"):
            data = self.rows[weight].to_numpy(dtype=float)
        else:
            raise ValueError("weight must be participation, frequency, lower or upper")
        coordinates = (members.get_indexer(self.rows[member_axis]), objects.get_indexer(self.rows[axis]))
        values = sparse.csr_matrix((data, coordinates), shape=(len(members), len(objects)))
        if weight == "participation":
            values.data.fill(1)
        return LabeledMatrix(values, members, objects)

    def memberships(self, axis="issuer"):
        return self.rows.groupby(axis)[_member_axis(axis)].agg(frozenset).to_dict()

    def metrics(self, axis="issuer"):
        """Object measures over this selection. Missing size bounds propagate."""
        member = _member_axis(axis)
        groups = self.rows.groupby(axis)
        result = groups.size().rename("transactions").to_frame()
        result["participants"] = groups[member].nunique()
        result["share"] = result.participants / self.rows[member].nunique()
        result["largest_member_fraction"] = (
            self.rows.groupby([axis, member]).size().groupby(level=0).max() / result.transactions
        )
        for bound in ("lower", "upper"):
            result[bound] = groups[bound].sum().where(groups[bound].count() == result.transactions)
        return result

    def members(self, objects, *, axis="issuer", mode="all"):
        """Exact intersection or union across any nonempty selection."""
        if isinstance(objects, str):
            objects = [objects]
        objects = tuple(dict.fromkeys(objects))
        if not objects or mode not in ("all", "any"):
            raise ValueError("Supply at least one object and mode all or any")
        subsets = self.rows[self.rows[axis].isin(objects)]
        counts = subsets.groupby(_member_axis(axis))[axis].nunique()
        return frozenset(counts.index[counts.eq(len(objects))] if mode == "all" else counts.index)

    def supporting(self, objects, *, axis="issuer", mode="all"):
        if isinstance(objects, str):
            objects = [objects]
        objects = tuple(objects)
        members = self.members(objects, axis=axis, mode=mode)
        return self.rows[self.rows[axis].isin(objects) & self.rows[_member_axis(axis)].isin(members)]

    def groups(self, size, min_shared, *, axis="issuer"):
        """Yield each qualifying group of exactly size objects, plus its shared members."""
        if size < 1 or min_shared < 1:
            raise ValueError("size and min_shared must be positive")
        items = [(name, ids) for name, ids in self.memberships(axis).items() if len(ids) >= min_shared]

        def extend(prefix, shared, start):
            for i in range(start, len(items) - (size - len(prefix)) + 1):
                name, ids = items[i]
                overlap = shared & ids if prefix else ids
                if len(overlap) < min_shared:
                    continue
                group = (*prefix, name)
                if len(group) == size:
                    yield group, overlap
                else:
                    yield from extend(group, overlap, i + 1)
        yield from extend((), frozenset(), 0)

    def events(self, date_basis="traded", *, axis="issuer"):
        """Observed same-object, same-side, same-day activity and its evidence."""
        if date_basis not in ("published", "traded"):
            raise ValueError("date_basis must be published or traded")
        member = _member_axis(axis)
        return self.rows.reset_index().groupby([axis, "side", date_basis]).agg(
            participants=(member, "nunique"), members=(member, frozenset), ids=("trade_id", tuple))


def _aligned(left, right, axis):
    source = left.rows.attrs.get("snapshot_hash")
    other = right.rows.attrs.get("snapshot_hash")
    if source and other and source != other:
        raise ValueError("Selections have different source snapshots")
    member = _member_axis(axis)
    labels = tuple(pd.Index(sorted(set(left.rows[col]) | set(right.rows[col])), name=col)
                   for col in (member, axis))
    return left.incidence(axis, labels=labels), right.incidence(axis, labels=labels)


def overlap(left, right, *, axis="issuer"):
    """Directed cross-selection overlap, e.g. buyers at A and sellers at B."""
    a, b = _aligned(left, right, axis)
    return LabeledMatrix((a.values.T @ b.values).tocsr(), a.columns, b.columns)


def compare_pairs(prior, current, *, axis="issuer"):
    """Compare every unordered pair with shared membership in either selection."""
    a, b = _aligned(prior, current, axis)
    common = a.values.multiply(b.values)
    matrices = [(m.T @ m).tocsr() for m in (a.values, b.values, common)]
    pairs = sparse.triu(matrices[0] + matrices[1], k=1, format="coo")
    i, j = pairs.row, pairs.col
    result = pd.DataFrame({"left": a.columns.take(i), "right": a.columns.take(j)})
    for name, matrix in zip(("prior", "current", "retained"), matrices):
        result[name] = np.asarray(matrix[i, j]).ravel() if len(i) else np.array([], dtype=np.int64)
    result["entered"] = result.current - result.retained
    result["exited"] = result.prior - result.retained
    result.attrs.update(prior=dict(prior.rows.attrs), current=dict(current.rows.attrs), axis=axis)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database")
    snapshot = Snapshot(parser.parse_args().database)
    print(json.dumps({"snapshot_hash": snapshot.run["sample_sha256"],
                      "source_rows": len(snapshot.evidence),
                      "missing_publication_dates": int(snapshot.evidence.published.isna().sum()),
                      "transaction_types": snapshot.evidence.side.value_counts().to_dict()}, indent=2))
