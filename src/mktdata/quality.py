"""Data quality checks over stored bars, recorded in ``quality_issues``."""
from __future__ import annotations

import math
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timezone

import numpy as np
import pandas as pd

from mktdata.db import transaction
from mktdata.reader import read_bars
from mktdata.universe import target_symbols

CALENDAR_MIN_START = pd.Timestamp("1990-01-02")  # clamp: no checks before this
PRICE_REL_TOL = 0.005
# Intraday feeds omit auction prints, so intraday_sum / daily_volume is normally < 1.
VOLUME_RATIO_MIN = 0.5
VOLUME_RATIO_MAX = 1.10
INTRADAY_MINUTES = {"5m": 5, "1h": 60}
DAY = 86400


@dataclass
class Issue:
    symbol: str
    interval: str
    kind: str
    detail: str
    ts: int | None


def _epoch(t: pd.Timestamp) -> int:
    t = t.tz_localize("UTC") if t.tzinfo is None else t
    return int(t.timestamp())


def _date_epoch(d: pd.Timestamp) -> int:
    return int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp())


def _expected_bars(interval: str, session_minutes: float) -> int:
    if interval == "5m":
        return int(session_minutes // 5)
    return math.ceil(session_minutes / 60)


def _fmt(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


def _build_calendar(conn: sqlite3.Connection):
    import exchange_calendars as xc

    row = conn.execute("SELECT MIN(ts) FROM bars").fetchone()
    start = CALENDAR_MIN_START
    if row[0] is not None:
        earliest = pd.Timestamp(row[0], unit="s").normalize()
        start = max(earliest, CALENDAR_MIN_START)
    return xc.get_calendar("XNYS", start=start)


def run_checks(conn: sqlite3.Connection, run_id: int, today: date, calendar=None,
               recent_sessions: int = 5,
               missing_day_sessions: int | None = None) -> list[Issue]:
    """``missing_day_sessions``: only check missing_day over this many latest sessions
    (None = full history)."""
    cal = calendar if calendar is not None else _build_calendar(conn)
    sched = cal.schedule
    today_ts = pd.Timestamp(today)
    sched = sched[sched.index < today_ts]
    issues: list[Issue] = []
    if sched.empty:
        return issues

    sessions = list(sched.index)
    session_ts = np.array([_date_epoch(s) for s in sessions], dtype="int64")
    opens = np.array([_epoch(t) for t in sched["open"]], dtype="int64")
    closes = np.array([_epoch(t) for t in sched["close"]], dtype="int64")
    minutes = (closes - opens) / 60.0
    last_ts = int(session_ts[-1])

    n_recent = min(recent_sessions, len(sessions))
    recent = slice(len(sessions) - n_recent, len(sessions))
    recent_start = int(session_ts[recent][0])
    recent_end = last_ts + DAY - 1  # inclusive

    for symbol in target_symbols(conn):
        # --- bad_ohlc (all intervals, recent range) ---
        for interval, ts, o, h, l, c, v in conn.execute(
                "SELECT interval, ts, open, high, low, close, volume FROM bars "
                "WHERE symbol=? AND ts BETWEEN ? AND ? AND ("
                " high < MAX(open, close) OR low > MIN(open, close)"
                " OR open<=0 OR high<=0 OR low<=0 OR close<=0 OR volume<0) "
                "ORDER BY interval, ts", (symbol, recent_start, recent_end)):
            issues.append(Issue(symbol, interval, "bad_ohlc",
                                f"o={o} h={h} l={l} c={c} v={v}", ts))

        # --- daily: missing_day and stale ---
        daily = {r[0] for r in conn.execute(
            "SELECT ts FROM bars WHERE symbol=? AND interval='1d'", (symbol,))}
        if last_ts not in daily:
            issues.append(Issue(symbol, "1d", "stale",
                                f"no 1d bar for last completed session {_fmt(last_ts)[:10]}",
                                last_ts))
        if daily:
            first = min(daily)
            lo = int(np.searchsorted(session_ts, first, side="left"))
            if missing_day_sessions is not None:
                lo = max(lo, len(sessions) - missing_day_sessions)
            # last completed session is reported as `stale`; don't double-report it
            expected_days = session_ts[lo:-1]
            have = np.fromiter(daily, dtype="int64", count=len(daily))
            for ts in np.setdiff1d(expected_days, have):
                issues.append(Issue(symbol, "1d", "missing_day",
                                    f"no 1d bar for session {_fmt(int(ts))[:10]}", int(ts)))

        # --- intraday: missing_bars ---
        for interval in INTRADAY_MINUTES:
            rows = [r[0] for r in conn.execute(
                "SELECT ts FROM bars WHERE symbol=? AND interval=? ORDER BY ts",
                (symbol, interval))]
            if not rows:
                continue
            first_session = int(np.searchsorted(closes, rows[0], side="right"))
            counts = np.bincount(
                np.searchsorted(closes, np.array([t for t in rows if t >= recent_start],
                                                 dtype="int64"), side="right"),
                minlength=len(sessions) + 1)
            for i in range(len(sessions) - n_recent, len(sessions)):
                if i < first_session:
                    continue
                expected = _expected_bars(interval, minutes[i])
                if counts[i] < expected:
                    issues.append(Issue(
                        symbol, interval, "missing_bars",
                        f"session {_fmt(int(session_ts[i]))[:10]}: "
                        f"{int(counts[i])} of {expected} bars", int(opens[i])))

        # --- interval_mismatch ---
        d1 = read_bars(conn, symbol, "1d", start=recent_start, end=recent_end)
        if d1.empty:
            continue
        d1 = d1.set_index("ts")
        for interval in INTRADAY_MINUTES:
            intr = read_bars(conn, symbol, interval, start=recent_start, end=recent_end)
            if intr.empty:
                continue
            sess_idx = np.searchsorted(closes, intr["ts"].to_numpy(), side="right")
            intr = intr.assign(sess=session_ts[np.minimum(sess_idx, len(sessions) - 1)])
            for sts, grp in intr.groupby("sess"):
                if sts not in d1.index:
                    continue
                drow = d1.loc[sts]
                problems = []
                for col, fn in (("high", "max"), ("low", "min")):
                    a, b = getattr(grp[col], fn)(), drow[col]
                    if pd.notna(a) and pd.notna(b) and abs(a - b) > PRICE_REL_TOL * abs(b):
                        problems.append(f"{col} {a:g} vs 1d {b:g}")
                va, vb = grp["volume"].sum(), drow["volume"]
                if pd.notna(vb) and vb > 0 and not (
                        VOLUME_RATIO_MIN <= va / vb <= VOLUME_RATIO_MAX):
                    problems.append(f"volume {va:g} vs 1d {vb:g} (ratio {va / vb:.2f})")
                if problems:
                    issues.append(Issue(symbol, interval, "interval_mismatch",
                                        f"session {_fmt(int(sts))[:10]}: " + "; ".join(problems),
                                        int(sts)))

    with transaction(conn):
        conn.executemany(
            "INSERT INTO quality_issues(run_id, symbol, interval, kind, detail, ts) "
            "VALUES (?,?,?,?,?,?)",
            [(run_id, i.symbol, i.interval, i.kind, i.detail, i.ts) for i in issues])
    return issues
