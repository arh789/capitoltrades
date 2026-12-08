"""Collect public Capitol Trades listing rows into SQLite."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
import time
from urllib.parse import urlsplit

SOURCE = "https://www.capitoltrades.com/trades"
FIELDS = ("politician", "issuer", "published_display", "traded_display",
          "filed_after", "owner", "type", "size", "price")
HEADERS = ("politician", "traded issuer", "published", "traded",
           "filed after", "owner", "type", "size", "price")


def now():
    return datetime.now(timezone.utc).isoformat()


def collect(db, limit, size, run):
    from selenium import webdriver
    from selenium.webdriver.support.ui import WebDriverWait

    def page(browser, number):
        url = f"{SOURCE}?pageSize={size}&page={number}"
        browser.get(url)
        snapshot = WebDriverWait(browser, 15).until(lambda b: b.execute_script("""
            const table = document.querySelector('table');
            if (!table || !table.querySelector('tbody tr')) return null;
            return {
                text: document.body.innerText,
                headers: [...table.querySelectorAll('thead th')].map(c => c.innerText.trim()),
                rows: [...table.querySelectorAll('tbody tr')].map(r => [
                    [...r.cells].map(c => c.innerText.trim()),
                    [...r.querySelectorAll('a[href]')].map(a => a.href)
                ])
            };
        """))
        pagination = re.search(r"\bPage ([\d,]+) of ([\d,]+)\b", snapshot["text"])
        total = re.search(r"(?m)^([\d,]+)\s*\nTRADES\s*$", snapshot["text"])
        if not pagination or not total:
            raise ValueError(f"No listing count or pagination at {url}")
        integer = lambda s: int(s.replace(",", ""))
        index, pages = map(integer, pagination.groups())
        count = integer(total[1])
        if index != number or pages != (count + size - 1) // size:
            raise ValueError(f"Unexpected pagination at {url}")
        headers = tuple(" ".join(h.casefold().split()) for h in snapshot["headers"])
        if headers[:len(HEADERS)] != HEADERS or len(headers) not in (9, 10):
            raise ValueError(f"Unexpected columns at {url}: {headers}")
        rows = snapshot["rows"]
        if len(rows) != min(size, count - (number - 1) * size):
            raise ValueError(f"Unexpected row count at {url}: {len(rows)}")
        records = []
        for cells, links in rows:
            urls = [link for link in links if urlsplit(link).netloc == "www.capitoltrades.com"
                    and re.fullmatch(r"/trades/\d+/?", urlsplit(link).path)]
            if len(urls) != 1 or len(cells) not in (9, 10) or not all(cells[i] for i in (0, 1, 3, 6)):
                raise ValueError(f"Missing or ambiguous row identity/fields at {url}")
            key = urlsplit(urls[0]).path.strip("/").split("/")[-1]
            payload = json.dumps(dict(zip(FIELDS, cells[:9])), ensure_ascii=False, sort_keys=True)
            records.append((key, f"{SOURCE}/{key}", payload))
        return count, pages, records

    seen = {}
    with webdriver.Chrome() as browser:
        browser.set_page_load_timeout(45)
        count, pages, rows = page(browser, 1)
        target = min(limit, pages) if limit is not None else pages
        for n in range(1, target + 1):
            if n != 1:
                time.sleep(1)
                count2, pages2, rows = page(browser, n)
                if (count, pages) != (count2, pages2):
                    raise ValueError(f"Listing size changed on page {n}; no trades written")
            for key, url, payload in rows:
                if key in seen:
                    reason = "conflicting payload" if seen[key] != (url, payload) else "repeated row"
                    raise ValueError(f"Trade {key} on page {n}: {reason}; no trades written")
                seen[key] = (url, payload)
            with db:
                db.execute("UPDATE collection_runs SET advertised=?, pages_fetched=?, distinct_ids=? "
                           "WHERE id=?",
                           (count, n, len(seen), run))
            print(f"Page {n}/{target}: {len(seen)} distinct trades", flush=True)
        if target > 1:
            count2, pages2, rows2 = page(browser, 1)
            if (count, pages) != (count2, pages2) or set(k for k, _, _ in rows2) != set(list(seen)[:size]):
                raise ValueError("First page shifted during collection; no trades written")
    if len(seen) != min(count, target * size):
        raise ValueError("Trade count did not reconcile")
    return seen


SCHEMA = """
CREATE TABLE IF NOT EXISTS collection_runs (
 id INTEGER PRIMARY KEY, started TEXT NOT NULL, ended TEXT, source TEXT NOT NULL,
 page_limit INTEGER, page_size INTEGER NOT NULL, status TEXT NOT NULL,
 advertised INTEGER, pages_fetched INTEGER DEFAULT 0, distinct_ids INTEGER DEFAULT 0,
 inserted INTEGER, changed INTEGER, unchanged INTEGER, sample_sha256 TEXT, error TEXT
);
CREATE TABLE IF NOT EXISTS trades (
 trade_id TEXT PRIMARY KEY NOT NULL, detail_url TEXT NOT NULL, payload TEXT NOT NULL,
 first_run INTEGER NOT NULL REFERENCES collection_runs(id),
 last_run INTEGER NOT NULL REFERENCES collection_runs(id)
);
CREATE TABLE IF NOT EXISTS trade_revisions (
 trade_id TEXT NOT NULL REFERENCES trades(trade_id),
 superseded_run INTEGER NOT NULL REFERENCES collection_runs(id),
 prior_last_run INTEGER NOT NULL REFERENCES collection_runs(id),
 prior_payload TEXT NOT NULL, PRIMARY KEY(trade_id, superseded_run)
);
"""


def publish(db, run, records):
    digest = sha256(json.dumps(sorted(records.items()), ensure_ascii=False).encode()).hexdigest()
    inserted = changed = unchanged = 0
    with db:
        # Acquire the write lock before reading the current versions.
        db.execute("BEGIN IMMEDIATE")
        for key, (url, payload) in records.items():
            previous = db.execute("SELECT payload,last_run FROM trades WHERE trade_id=?", (key,)).fetchone()
            if previous is None:
                db.execute("INSERT INTO trades VALUES (?,?,?,?,?)", (key, url, payload, run, run))
                inserted += 1
            else:
                if previous[0] != payload:
                    db.execute("INSERT INTO trade_revisions VALUES (?,?,?,?)",
                               (key, run, previous[1], previous[0]))
                    changed += 1
                else:
                    unchanged += 1
                db.execute("UPDATE trades SET detail_url=?,payload=?,last_run=? WHERE trade_id=?",
                           (url, payload, run, key))
        db.execute("""UPDATE collection_runs SET status='successful',ended=?,inserted=?,
                   changed=?,unchanged=?,sample_sha256=? WHERE id=?""",
                   (now(), inserted, changed, unchanged, digest, run))
    return inserted, changed, unchanged


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--pages", type=int)
    scope.add_argument("--full", action="store_true")
    parser.add_argument("--page-size", type=int, choices=(12, 24, 48, 96), default=96)
    args = parser.parse_args()
    if args.pages is not None and args.pages < 1:
        parser.error("--pages must be positive")
    with closing(sqlite3.connect(args.db)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript(SCHEMA)
        with db:
            run = db.execute("""INSERT INTO collection_runs (started,source,page_limit,page_size,status)
                VALUES (?,?,?,?,'running')""", (now(), SOURCE, args.pages, args.page_size)).lastrowid
        try:
            records = collect(db, args.pages, args.page_size, run)
            print("Inserted, changed, unchanged:", *publish(db, run, records))
        except BaseException as error:
            with db:
                db.execute("UPDATE collection_runs SET status='failed',ended=?,error=? WHERE id=?",
                           (now(), str(error)[:2000], run))
            raise


if __name__ == "__main__":
    main()
