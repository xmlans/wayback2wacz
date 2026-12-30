"""Persistent job state, so an interrupted download can be resumed."""
from __future__ import annotations

import json
import re
import sqlite3
from fnmatch import fnmatch
from pathlib import Path
from typing import Iterable, Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS captures (
    id INTEGER PRIMARY KEY,
    dedupe TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,              -- main | asset
    depth INTEGER NOT NULL,          -- 0 for main captures
    url TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending',
                                     -- pending | done | duplicate | missing | skipped | failed
    error TEXT,
    -- Filled in once the record has been written:
    saved_url TEXT, saved_ts TEXT, urlkey TEXT, status INTEGER, mime TEXT, digest TEXT,
    warc TEXT, offset INTEGER, length INTEGER, title TEXT
);
CREATE INDEX IF NOT EXISTS by_state ON captures (state, depth, id);
CREATE UNIQUE INDEX IF NOT EXISTS by_saved ON captures (saved_url, saved_ts);
"""

COLLAPSE = {
    "none": lambda r: f"{r['timestamp']}|{r['original']}",
    "digest": lambda r: f"{r['urlkey']}|{r['digest']}",
    "daily": lambda r: f"{r['urlkey']}|{r['timestamp'][:8]}",
    "monthly": lambda r: f"{r['urlkey']}|{r['timestamp'][:6]}",
    "yearly": lambda r: f"{r['urlkey']}|{r['timestamp'][:4]}",
    "latest": lambda r: r["urlkey"],  # rows are first reduced by pick_latest
}
DEFAULT_PORT = re.compile(r"^(http://[^/?#]*?):80(?=[/?#]|$)|^(https://[^/?#]*?):443(?=[/?#]|$)", re.I)


def clean_url(url: str) -> str:
    """Drop the fragment and default port, and give bare hosts a path."""
    url = DEFAULT_PORT.sub(lambda m: m.group(1) or m.group(2), url.split("#", 1)[0])
    return re.sub(r"^(https?://[^/?]+)(?=\?|$)", r"\1/", url, flags=re.I)


class RevisitResolver:
    """CDX lists unchanged captures as warc/revisit, with no status and a tiny length.

    Copy all three from the earlier row with the same URL key and digest. A revisit whose
    first capture lies outside the requested dates stays unresolved.
    """

    def __init__(self):
        self._key, self._seen = None, {}

    def resolve(self, row: dict) -> dict:
        if row["urlkey"] != self._key:
            self._key, self._seen = row["urlkey"], {}
        if row["mimetype"] == "warc/revisit":
            mime, status, length = self._seen.get(row["digest"], ("warc/revisit", "-", "-"))
            return {**row, "mimetype": mime, "statuscode": status, "length": length}
        self._seen[row["digest"]] = (row["mimetype"], row["statuscode"], row["length"])
        return row


def wanted(row: dict, mimes: list[str], statuses: list[str]) -> bool:
    if row["mimetype"] == "warc/revisit":
        return True  # unresolved: keep it rather than silently lose a match
    return ((not mimes or any(fnmatch(row["mimetype"].lower(), m.lower()) for m in mimes))
            and (not statuses or any(fnmatch(row["statuscode"], s) for s in statuses)))


def _usable(row: dict) -> bool:
    return row["statuscode"] == "200" or row["mimetype"] == "warc/revisit"


def pick_latest(rows: Iterable[dict], carry: dict | None) -> tuple[list[dict], dict | None]:
    """Reduce rows sorted by URL key and time to the newest usable one per URL.

    Once a site is gone, its newest captures are often errors or redirects to a parking
    page, so those count only for URLs that never returned 200. The last URL may continue
    in the next batch, so its best row so far is returned as the new carry.
    """
    finished = []
    for row in rows:
        if carry and carry["urlkey"] != row["urlkey"]:
            finished.append(carry)
            carry = row
        elif not carry or _usable(row) or not _usable(carry):
            carry = row
    return finished, carry


class Store:
    def __init__(self, path: Path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        # Without this every commit waits for the disk, up to 0.2 s each on a hard drive.
        # A power cut may lose the last commits but cannot corrupt the database.
        self.db.execute("PRAGMA journal_mode = WAL")
        self.db.execute("PRAGMA synchronous = NORMAL")
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.close()

    def get(self, key: str, default=None):
        row = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, **values) -> None:
        with self.db:
            self._set(values)

    def _set(self, values: dict) -> None:
        self.db.executemany("INSERT OR REPLACE INTO meta VALUES (?, ?)",
                            [(k, json.dumps(v)) for k, v in values.items()])

    def add_main(self, rows: Iterable[dict], collapse: str, limit: int | None, **progress) -> None:
        """Queue CDX rows and record listing progress in one transaction."""
        key = COLLAPSE[collapse]
        # [bytes, captures of unknown size]; absent if an older version began the listing
        estimate = self.get("estimate", None if self.get("resume") else [0, 0])
        with self.db:
            room = None if limit is None else limit - self.count("main")
            for row in rows:
                if room is not None and room <= 0:
                    break
                added = self.db.execute(
                    "INSERT OR IGNORE INTO captures (dedupe, kind, depth, url, timestamp)"
                    " VALUES (?, 'main', 0, ?, ?)",
                    ("m|" + key(row), row["original"], row["timestamp"])).rowcount
                if room is not None:
                    room -= added
                if added and estimate:
                    if row["length"].isdigit():
                        estimate[0] += int(row["length"])
                    else:
                        estimate[1] += 1
            self._set(progress if estimate is None else {**progress, "estimate": estimate})

    def pending(self, exclude: set[int], limit: int) -> list[sqlite3.Row]:
        rows = self.db.execute(
            "SELECT * FROM captures WHERE state = 'pending' ORDER BY depth, id LIMIT ?",
            (limit + len(exclude),)).fetchall()
        return [r for r in rows if r["id"] not in exclude][:limit]

    def finish(self, id_: int, state: str, error: str | None = None) -> None:
        with self.db:
            self.db.execute("UPDATE captures SET state = ?, error = ? WHERE id = ?", (state, error, id_))

    def saved(self, id_: int, record: dict, assets: Iterable[str], depth: int) -> None:
        """Mark a capture as written and queue the assets it refers to."""
        columns = ", ".join(f"{name} = :{name}" for name in record)
        with self.db:
            self.db.execute(f"UPDATE captures SET state = 'done', error = NULL, {columns} WHERE id = :id",
                            {**record, "id": id_})
            ts = record["saved_ts"]
            self.db.executemany(
                "INSERT OR IGNORE INTO captures (dedupe, kind, depth, url, timestamp)"
                " VALUES (?, 'asset', ?, ?, ?)",
                [(f"a|{ts[:6]}|{url}", depth, url, ts) for url in assets])

    def has(self, url: str, ts: str) -> bool:
        return self.db.execute("SELECT 1 FROM captures WHERE saved_url = ? AND saved_ts = ?",
                               (url, ts)).fetchone() is not None

    def saved_keys(self) -> set[tuple[str, str]]:
        return {tuple(r) for r in self.db.execute(
            "SELECT saved_url, saved_ts FROM captures WHERE state = 'done'")}

    def retry_unfinished(self) -> None:
        with self.db:
            self.db.execute("UPDATE captures SET state = 'pending', error = NULL"
                            " WHERE state IN ('failed', 'skipped')")

    def requeue_beyond(self, warc: str, size: int) -> None:
        """Download again whatever was recorded past the actual end of a WARC."""
        with self.db:
            self.db.execute("UPDATE captures SET state = 'pending', saved_url = NULL, saved_ts = NULL"
                            " WHERE state = 'done' AND warc = ? AND offset + length > ?", (warc, size))

    def requeue_lost(self, archive: Path) -> None:
        """Queue again whatever a power cut removed from the WARC files."""
        for name in self.warc_sizes():
            path = archive / name
            self.requeue_beyond(name, path.stat().st_size if path.exists() else 0)

    def freeze(self) -> None:
        """Keep reading the current state even if a running job goes on changing it."""
        self.db.execute("BEGIN")
        self.count()

    def warc_sizes(self) -> dict[str, int]:
        return dict(self.db.execute(
            "SELECT warc, MAX(offset + length) FROM captures WHERE state = 'done' GROUP BY warc").fetchall())

    def count(self, kind: str | None = None, *states: str) -> int:
        query, args = "SELECT COUNT(*) FROM captures WHERE 1", []
        if kind:
            query, args = query + " AND kind = ?", [kind]
        if states:
            query += f" AND state IN ({', '.join('?' * len(states))})"
        return self.db.execute(query, [*args, *states]).fetchone()[0]

    def index_rows(self) -> Iterator[sqlite3.Row]:
        # SQLite's default collation compares UTF-8 bytes, as CDXJ lookups require.
        return self.db.execute("SELECT * FROM captures WHERE state = 'done' ORDER BY urlkey, saved_ts, saved_url")

    def page_rows(self) -> Iterator[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM captures WHERE state = 'done' AND kind = 'main' AND status = 200"
            " AND mime IN ('text/html', 'application/xhtml+xml') ORDER BY saved_ts, id")

    def problems(self) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM captures WHERE state IN ('failed', 'skipped', 'missing')"
            " ORDER BY kind DESC, state, id").fetchall()
