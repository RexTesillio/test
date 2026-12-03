"""Bar upsert with revision history, and corporate action storage."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass

import pandas as pd

from mktdata.db import transaction
from mktdata.source import Action

REL_TOL = 1e-6


@dataclass
class UpsertResult:
    inserted: int = 0
    revised: int = 0

    def __add__(self, other: "UpsertResult") -> "UpsertResult":
        return UpsertResult(self.inserted + other.inserted, self.revised + other.revised)


def _num(v):
    """NaN/None -> None (SQL NULL); numpy scalars -> python."""
    if v is None or pd.isna(v):
        return None
    return v.item() if hasattr(v, "item") else v


def _differs(a: float, b: float) -> bool:
    return abs(a - b) > REL_TOL * max(abs(a), abs(b), 1e-12)


def _ohlcv_changed(old, new) -> bool:
    # rows: (open, high, low, close, volume, ...)
    for a, b in zip(old[:4], new[:4]):
        if a is None or b is None:
            if a is not b:
                return True
        elif _differs(a, b):
            return True
    return old[4] != new[4]


def upsert_bars(conn: sqlite3.Connection, symbol: str, interval: str,
                df: pd.DataFrame, run_id: int, now: int,
                touch_unchanged: bool = False) -> UpsertResult:
    """Insert/revise bars. ``touch_unchanged`` stamps fetched_at=now on rows whose values
    are unchanged (no revision), used by the full 1d refetch after a new corporate action
    so the reader sees every refetched row as post-action basis."""
    result = UpsertResult()
    if df is None or df.empty:
        return result
    rows = [
        (int(ts), _num(o), _num(h), _num(l), _num(c),
         None if _num(v) is None else int(_num(v)), _num(a))
        for ts, o, h, l, c, v, a in zip(
            df["ts"], df["open"], df["high"], df["low"], df["close"],
            df["volume"], df["adj_close"])
    ]
    lo, hi = min(r[0] for r in rows), max(r[0] for r in rows)
    with transaction(conn):
        existing = {
            r[0]: r[1:] for r in conn.execute(
                "SELECT ts, open, high, low, close, volume, adj_close, fetched_at "
                "FROM bars WHERE symbol=? AND interval=? AND ts BETWEEN ? AND ?",
                (symbol, interval, lo, hi))
        }
        for ts, o, h, l, c, v, a in rows:
            new = (o, h, l, c, v, a)
            old = existing.get(ts)
            if old is None:
                conn.execute("INSERT INTO bars VALUES (?,?,?,?,?,?,?,?,?,?)",
                             (symbol, interval, ts, *new, now))
                result.inserted += 1
                continue
            if _ohlcv_changed(old, new):
                conn.execute(
                    "INSERT INTO bar_revisions VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (symbol, interval, ts, *old[:6], old[6], now, run_id))
                result.revised += 1
            elif old[5] == a:
                if touch_unchanged:
                    conn.execute(
                        "UPDATE bars SET fetched_at=? WHERE symbol=? AND interval=? AND ts=?",
                        (now, symbol, interval, ts))
                continue  # OHLCV and adj_close equal: no revision
            conn.execute(
                "UPDATE bars SET open=?, high=?, low=?, close=?, volume=?, adj_close=?, "
                "fetched_at=? WHERE symbol=? AND interval=? AND ts=?",
                (*new, now, symbol, interval, ts))
    return result


def last_ts(conn: sqlite3.Connection, symbol: str, interval: str) -> int | None:
    return conn.execute("SELECT MAX(ts) FROM bars WHERE symbol=? AND interval=?",
                        (symbol, interval)).fetchone()[0]


def upsert_actions(conn: sqlite3.Connection, symbol: str, actions: list[Action],
                   now: int) -> list[Action]:
    added: list[Action] = []
    with transaction(conn):
        for a in actions:
            cur = conn.execute(
                "INSERT OR IGNORE INTO corporate_actions VALUES (?,?,?,?,?)",
                (symbol, a.date, a.kind, a.value, now))
            if cur.rowcount:
                added.append(a)
    return added
