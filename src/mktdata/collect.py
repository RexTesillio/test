"""Backfill / incremental update orchestration. Fetch first, then write briefly."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import pandas as pd
import requests

from .source import BAR_COLUMNS, INTERVALS, Action, PriceSource
from .store import UpsertResult, last_ts, upsert_actions, upsert_bars
from .universe import record_fetch_result

OVERLAP_DAYS = {"1d": 10, "1h": 5, "5m": 3}


@dataclass
class CollectResult:
    symbols_processed: int = 0
    rows_inserted: int = 0
    rows_revised: int = 0
    errors: dict[str, str] = field(default_factory=dict)
    new_actions: dict[str, list[Action]] = field(default_factory=dict)
    inactivated: list[str] = field(default_factory=list)


def _is_404(e: Exception) -> bool:
    return (isinstance(e, requests.exceptions.HTTPError)
            and e.response is not None and e.response.status_code == 404)


def _start(conn: sqlite3.Connection, symbol: str, interval: str, mode: str,
           full: bool) -> datetime | None:
    if mode == "backfill" or full:
        return None
    last = last_ts(conn, symbol, interval)
    if last is None:
        return None
    return datetime.fromtimestamp(last, tz=timezone.utc) - timedelta(days=OVERLAP_DAYS[interval])


def _collect_symbol(conn: sqlite3.Connection, source: PriceSource, symbol: str, mode: str,
                    run_id: int, now: int, inactive_after: int, result: CollectResult) -> None:
    # Diff against stored actions without writing: actions are recorded only after the
    # full 1d refetch is saved, so a failure leaves them "new" for the next run.
    known = {(d, k) for d, k in conn.execute(
        "SELECT date, kind FROM corporate_actions WHERE symbol=?", (symbol,))}
    fetched = source.fetch_actions(symbol)
    new = [a for a in fetched if (a.date, a.kind) not in known]
    inactive = False
    for interval in INTERVALS:
        if inactive:
            break  # inactivated by the 1d result: skip intraday for this run
        start = _start(conn, symbol, interval, mode, full=bool(new) and interval == "1d")
        try:
            df = source.fetch_bars(symbol, interval, start)
        except Exception as e:  # noqa: BLE001
            if interval == "1d" and _is_404(e):
                df = pd.DataFrame(columns=BAR_COLUMNS)  # unknown / delisted ticker
            else:
                raise
        full_1d = bool(new) and interval == "1d"
        up: UpsertResult = upsert_bars(conn, symbol, interval, df, run_id, now,
                                       touch_unchanged=full_1d)
        result.rows_inserted += up.inserted
        result.rows_revised += up.revised
        if interval == "1d" and new:
            recorded = upsert_actions(conn, symbol, fetched, now)
            if recorded:
                result.new_actions[symbol] = recorded
        if interval == "1d" and record_fetch_result(conn, symbol, df.empty, inactive_after):
            result.inactivated.append(symbol)
            inactive = True


def collect(conn: sqlite3.Connection, source: PriceSource, symbols: list[str], mode: str,
            run_id: int, now: int, inactive_after: int) -> CollectResult:
    if mode not in ("backfill", "update"):
        raise ValueError(f"unknown mode {mode!r}")
    result = CollectResult()
    for symbol in symbols:
        try:
            _collect_symbol(conn, source, symbol, mode, run_id, now, inactive_after, result)
        except Exception as e:  # noqa: BLE001 - one symbol must not stop the run
            result.errors[symbol] = f"{type(e).__name__}: {e}"
        else:
            result.symbols_processed += 1
    return result
