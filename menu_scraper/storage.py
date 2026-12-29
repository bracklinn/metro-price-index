"""Append-only observation store (SQLite) with a hash-addressed raw archive.

Traceability: every observation carries ``raw_sha256`` pointing at the exact
bytes it was parsed from, stored once under ``raw/<aa>/<sha256>.<ext>``; the
``raw_fetches`` table says which URL/time/status produced those bytes.
``verify`` re-hashes the archive.  SQLite triggers make ``observations``,
``raw_responses`` and ``raw_fetches`` append-only (UPDATE/DELETE abort).

Idempotency: ``obs_key`` (see :meth:`PriceObservation.obs_key`) is UNIQUE and
inserts use ``INSERT OR IGNORE``, so re-running a command over the same cached
or saved response adds nothing; a genuinely new fetch is a new observation.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import __version__
from .models import Flag, PriceObservation, iso_utc, utcnow

SCHEMA_VERSION = 1

_EXT = {"json": ".json", "html": ".html", "xml": ".xml", "text/plain": ".txt", "csv": ".csv"}

EXPORT_COLUMNS = [
    "obs_id", "observed_at_utc", "observed_date", "retailer", "item_id", "item_name_listed", "price_scope",
    "price", "currency", "channel", "tax_inclusive", "includes_delivery_markup",
    "store_id", "store_name", "store_address", "store_lat", "store_lon", "distance_km",
    "query_id", "query_city", "query_lat", "query_lon",
    "status", "status_detail", "flags", "usable",
    "price_source", "source_url", "raw_sha256", "evidence_sha256", "from_cache", "cache_age_s",
    "adapter", "adapter_version", "parser_version", "run_id", "obs_key",
]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    started_at_utc TEXT NOT NULL,
    framework_version TEXT NOT NULL,
    user_agent TEXT,
    mode TEXT,
    params_json TEXT
);
CREATE TABLE IF NOT EXISTS raw_responses (
    sha256 TEXT PRIMARY KEY,
    size INTEGER NOT NULL,
    content_type TEXT,
    rel_path TEXT NOT NULL,
    first_seen_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS raw_fetches (
    fetch_id INTEGER PRIMARY KEY AUTOINCREMENT,
    sha256 TEXT NOT NULL REFERENCES raw_responses(sha256),
    url TEXT NOT NULL,
    final_url TEXT,
    status INTEGER,
    fetched_at_utc TEXT NOT NULL,
    from_cache INTEGER NOT NULL,
    blocked INTEGER NOT NULL,
    run_id TEXT,
    UNIQUE (sha256, url, fetched_at_utc)
);
CREATE TABLE IF NOT EXISTS observations (
    obs_id INTEGER PRIMARY KEY AUTOINCREMENT,
    obs_key TEXT NOT NULL UNIQUE,
    run_id TEXT,
    retailer TEXT NOT NULL,
    store_id TEXT NOT NULL,
    store_name TEXT,
    store_address TEXT,
    store_lat REAL,
    store_lon REAL,
    distance_km REAL,
    query_id TEXT,
    query_city TEXT,
    query_lat REAL NOT NULL,
    query_lon REAL NOT NULL,
    item_id TEXT NOT NULL,
    item_name_listed TEXT,
    price_scope TEXT,
    price REAL,
    currency TEXT,
    channel TEXT NOT NULL,
    tax_inclusive INTEGER,
    includes_delivery_markup INTEGER,
    observed_at_utc TEXT NOT NULL,
    source_url TEXT,
    raw_sha256 TEXT,
    evidence_sha256 TEXT,
    adapter TEXT,
    adapter_version TEXT,
    parser_version TEXT,
    price_source TEXT,
    status TEXT NOT NULL,
    status_detail TEXT,
    from_cache INTEGER,
    cache_age_s REAL,
    flags TEXT
);
CREATE INDEX IF NOT EXISTS ix_obs_store_item ON observations(retailer, store_id, item_id, observed_at_utc);
CREATE INDEX IF NOT EXISTS ix_obs_query ON observations(query_id);
"""

_TRIGGERS = """
CREATE TRIGGER IF NOT EXISTS observations_no_update BEFORE UPDATE ON observations
BEGIN SELECT RAISE(ABORT, 'observations is append-only'); END;
CREATE TRIGGER IF NOT EXISTS observations_no_delete BEFORE DELETE ON observations
BEGIN SELECT RAISE(ABORT, 'observations is append-only'); END;
CREATE TRIGGER IF NOT EXISTS raw_responses_no_update BEFORE UPDATE ON raw_responses
BEGIN SELECT RAISE(ABORT, 'raw_responses is append-only'); END;
CREATE TRIGGER IF NOT EXISTS raw_responses_no_delete BEFORE DELETE ON raw_responses
BEGIN SELECT RAISE(ABORT, 'raw_responses is append-only'); END;
CREATE TRIGGER IF NOT EXISTS raw_fetches_no_update BEFORE UPDATE ON raw_fetches
BEGIN SELECT RAISE(ABORT, 'raw_fetches is append-only'); END;
CREATE TRIGGER IF NOT EXISTS raw_fetches_no_delete BEFORE DELETE ON raw_fetches
BEGIN SELECT RAISE(ABORT, 'raw_fetches is append-only'); END;
"""


def _view_sql() -> str:
    bad = " AND ".join(f"(',' || COALESCE(flags,'') || ',') NOT LIKE '%,{f},%'" for f in sorted(Flag.EXCLUDING))
    return (
        "CREATE VIEW IF NOT EXISTS v_usable_prices AS "
        f"SELECT * FROM observations WHERE status = 'ok' AND price IS NOT NULL AND {bad};"
    )


def _ext_for(content_type: str, body: bytes) -> str:
    ct = (content_type or "").lower()
    if "json" in ct:
        return ".json"
    if "html" in ct:
        return ".html"
    if "xml" in ct:
        return ".xml"
    if "csv" in ct:
        return ".csv"
    if "text" in ct:
        return ".txt"
    head = body[:64].lstrip()
    if head.startswith((b"{", b"[")):
        return ".json"
    if head.lower().startswith((b"<!doctype html", b"<html")):
        return ".html"
    return ".bin"


class Storage:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)
        self.raw_dir = self.data_dir / "raw"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "observations.sqlite"
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        with self.conn:
            self.conn.executescript(_SCHEMA + _TRIGGERS)
            self.conn.execute(_view_sql())
            self.conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "Storage":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # -- runs ---------------------------------------------------------------
    def start_run(self, run_id: str, *, user_agent: str = "", mode: str = "", params: Optional[Dict[str, Any]] = None) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT OR IGNORE INTO runs VALUES (?,?,?,?,?,?)",
                (run_id, iso_utc(utcnow()), __version__, user_agent, mode, json.dumps(params or {}, sort_keys=True, default=str)),
            )

    # -- raw archive ----------------------------------------------------------
    def archive_raw(
        self,
        body: bytes,
        *,
        url: str,
        final_url: str = "",
        status: int = 0,
        fetched_at: Optional[datetime] = None,
        content_type: str = "",
        from_cache: bool = False,
        blocked: bool = False,
        run_id: str = "",
    ) -> str:
        """Store ``body`` (once) and log the fetch; returns its sha256."""
        sha = hashlib.sha256(body).hexdigest()
        rel = f"{sha[:2]}/{sha}{_ext_for(content_type, body)}"
        path = self.raw_dir / rel
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-")
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(body)
                os.replace(tmp, path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        when = iso_utc(fetched_at or utcnow())
        with self.conn:
            self.conn.execute(
                "INSERT OR IGNORE INTO raw_responses VALUES (?,?,?,?,?)",
                (sha, len(body), content_type, rel, when),
            )
            self.conn.execute(
                "INSERT OR IGNORE INTO raw_fetches (sha256,url,final_url,status,fetched_at_utc,from_cache,blocked,run_id)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (sha, url, final_url or url, status, when, int(from_cache), int(blocked), run_id),
            )
        return sha

    def raw_path(self, sha256: str) -> Optional[Path]:
        row = self.conn.execute("SELECT rel_path FROM raw_responses WHERE sha256=?", (sha256,)).fetchone()
        return self.raw_dir / row["rel_path"] if row else None

    def verify(self) -> Tuple[int, List[str]]:
        """Re-hash every archived raw response; returns (checked, problems)."""
        problems: List[str] = []
        n = 0
        for row in self.conn.execute("SELECT sha256, rel_path, size FROM raw_responses"):
            n += 1
            p = self.raw_dir / row["rel_path"]
            try:
                data = p.read_bytes()
            except OSError as e:
                problems.append(f"{row['sha256']}: unreadable ({e})")
                continue
            if hashlib.sha256(data).hexdigest() != row["sha256"]:
                problems.append(f"{row['sha256']}: content hash mismatch ({p})")
            elif len(data) != row["size"]:
                problems.append(f"{row['sha256']}: size mismatch")
        for col in ("raw_sha256", "evidence_sha256"):
            for row in self.conn.execute(
                f"SELECT obs_id, {col} AS ref FROM observations WHERE {col} IS NOT NULL AND {col} <> '' "
                "AND " + col + " NOT IN (SELECT sha256 FROM raw_responses)"
            ):
                problems.append(f"observation {row['obs_id']} references missing raw {row['ref']}")
        return n, problems

    # -- observations -----------------------------------------------------------
    def add(self, obs: PriceObservation) -> bool:
        """Insert; returns False if an identical observation already exists."""
        row = obs.to_row()
        cols = list(row)
        sql = f"INSERT OR IGNORE INTO observations ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})"
        with self.conn:
            cur = self.conn.execute(sql, [row[c] for c in cols])
        return cur.rowcount == 1

    def latest_price(
        self, retailer: str, store_id: str, item_id: str, channel: str, price_scope: str,
        before: Optional[datetime] = None,
    ) -> Optional[Tuple[float, str]]:
        """Most recent *ok* price for the same store/item/channel/scope."""
        q = (
            "SELECT price, observed_at_utc FROM observations WHERE retailer=? AND store_id=? AND item_id=? "
            "AND channel=? AND price_scope=? AND status='ok' AND price IS NOT NULL"
        )
        args: List[Any] = [retailer, store_id, item_id, channel, price_scope]
        if before is not None:
            q += " AND observed_at_utc < ?"
            args.append(iso_utc(before))
        q += " ORDER BY observed_at_utc DESC, obs_id DESC LIMIT 1"
        row = self.conn.execute(q, args).fetchone()
        return (row["price"], row["observed_at_utc"]) if row else None

    def count(self, table: str = "observations") -> int:
        assert table in ("observations", "raw_responses", "raw_fetches", "runs")
        return self.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    def rows(self, *, include_delivery: bool = False, usable_only: bool = False,
             retailer: Optional[str] = None, item_id: Optional[str] = None) -> List[Dict[str, Any]]:
        q = "SELECT * FROM observations WHERE 1=1"
        args: List[Any] = []
        if retailer:
            q += " AND retailer=?"; args.append(retailer)
        if item_id:
            q += " AND item_id=?"; args.append(item_id)
        q += " ORDER BY observed_at_utc, obs_id"
        out: List[Dict[str, Any]] = []
        bad = set(Flag.EXCLUDING)
        if include_delivery:
            bad -= {Flag.THIRD_PARTY_CHANNEL, Flag.DELIVERY_MARKUP}
        for r in self.conn.execute(q, args):
            d = dict(r)
            flags = set(filter(None, (d.get("flags") or "").split(",")))
            d["usable"] = int(d["status"] == "ok" and d["price"] is not None and not (flags & bad))
            d["observed_date"] = (d["observed_at_utc"] or "")[:10]
            if usable_only and not d["usable"]:
                continue
            out.append(d)
        return out

    def export_csv(self, path: Path, **kw: Any) -> int:
        """Tidy long-format CSV: one row per (query point, store, item, observation)."""
        rows = self.rows(**kw)
        with open(path, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=EXPORT_COLUMNS, extrasaction="ignore")
            w.writeheader()
            for r in rows:
                w.writerow(r)
        return len(rows)
