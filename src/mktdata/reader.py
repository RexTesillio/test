"""Read API: bars as stored, optionally normalized to the current split basis."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

import numpy as np
import pandas as pd

from mktdata.source import BAR_COLUMNS

_PRICE_COLUMNS = ["open", "high", "low", "close"]


def _split_epoch(date: str) -> int:
    return int(datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())


def read_bars(conn: sqlite3.Connection, symbol: str, interval: str,
              start: int | None = None, end: int | None = None,
              adjust_splits: bool = True) -> pd.DataFrame:
    """Bars for one symbol/interval, ``ts`` ascending (``start``/``end`` inclusive).

    With ``adjust_splits`` each bar is brought to the post-split basis of every split
    recorded after the bar was fetched (so refetched, already-adjusted rows are left
    alone). Stored values are never modified; ``adj_close`` is not touched.
    """
    sql = ("SELECT ts, open, high, low, close, volume, adj_close, fetched_at "
           "FROM bars WHERE symbol=? AND interval=?")
    params: list = [symbol, interval]
    if start is not None:
        sql += " AND ts>=?"
        params.append(start)
    if end is not None:
        sql += " AND ts<=?"
        params.append(end)
    sql += " ORDER BY ts"
    df = pd.read_sql_query(sql, conn, params=params)
    if df.empty:
        return pd.DataFrame(columns=BAR_COLUMNS)

    df["adj_close"] = df["adj_close"].astype("float64")  # all-NULL -> NaN, not None

    if adjust_splits:
        splits = conn.execute(
            "SELECT date, value, recorded_at FROM corporate_actions "
            "WHERE symbol=? AND kind='split'", (symbol,)).fetchall()
        factor = np.ones(len(df))
        ts = df["ts"].to_numpy()
        fetched = df["fetched_at"].to_numpy()
        for date, value, recorded_at in splits:
            if value is None or not value > 0:  # NULL/NaN/<=0: not a usable split
                continue
            factor = np.where((ts < _split_epoch(date)) & (fetched < recorded_at),
                              factor * value, factor)
        if (factor != 1.0).any():
            for col in _PRICE_COLUMNS:
                df[col] = df[col] / factor
            vol = df["volume"]
            df["volume"] = np.where(vol.isna(), np.nan, np.round(vol * factor))
            if not df["volume"].isna().any():
                df["volume"] = df["volume"].astype("int64")
    return df[BAR_COLUMNS]
