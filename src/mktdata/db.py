"""SQLite connections and schema. Single writer, any number of read-only readers (WAL)."""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

BUSY_TIMEOUT_MS = 30000

SCHEMA = """
CREATE TABLE IF NOT EXISTS symbols(
    symbol TEXT PRIMARY KEY, kind TEXT NOT NULL,
    first_seen TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'active',
    empty_streak INTEGER NOT NULL DEFAULT 0, alias_of TEXT);
CREATE TABLE IF NOT EXISTS bars(
    symbol TEXT, interval TEXT, ts INTEGER, open REAL, high REAL, low REAL, close REAL,
    volume INTEGER, adj_close REAL, fetched_at INTEGER NOT NULL,
    PRIMARY KEY(symbol, interval, ts)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS bar_revisions(
    symbol TEXT, interval TEXT, ts INTEGER, open REAL, high REAL, low REAL, close REAL,
    volume INTEGER, adj_close REAL, fetched_at INTEGER, replaced_at INTEGER, run_id INTEGER);
CREATE TABLE IF NOT EXISTS corporate_actions(
    symbol TEXT, date TEXT, kind TEXT, value REAL, recorded_at INTEGER NOT NULL,
    PRIMARY KEY(symbol, date, kind));
CREATE TABLE IF NOT EXISTS universe_snapshots(
    snapshot_date TEXT, source TEXT, symbol TEXT, weight REAL,
    PRIMARY KEY(snapshot_date, source, symbol));
CREATE TABLE IF NOT EXISTS runs(
    run_id INTEGER PRIMARY KEY, command TEXT, started_at INTEGER, finished_at INTEGER,
    status TEXT,
    symbols_processed INTEGER DEFAULT 0, rows_inserted INTEGER DEFAULT 0,
    rows_revised INTEGER DEFAULT 0, issues INTEGER DEFAULT 0, error TEXT);
CREATE TABLE IF NOT EXISTS quality_issues(
    run_id INTEGER, symbol TEXT, interval TEXT, kind TEXT, detail TEXT, ts INTEGER);
"""


def init_schema(conn: sqlite3.Connection) -> None:
    for stmt in SCHEMA.split(";"):
        if stmt.strip():
            conn.execute(stmt)


def connect_writer(path: Path) -> sqlite3.Connection:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
    mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
    if str(mode).lower() != "wal":
        conn.close()
        raise RuntimeError(f"could not enable WAL journal mode on {path} (got {mode!r})")
    conn.execute("PRAGMA foreign_keys=ON")
    init_schema(conn)
    return conn


def connect_readonly(path: Path) -> sqlite3.Connection:
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(path)
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, isolation_level=None)
    conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")
