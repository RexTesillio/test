"""Price source Protocol, yfinance normalization, and the yfinance adapter."""
from __future__ import annotations

import random
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Protocol

import pandas as pd
import yfinance as yf
from yfinance.exceptions import YFPricesMissingError, YFRateLimitError

INTERVALS = ("1d", "1h", "5m")
MAX_LOOKBACK_DAYS = {"1h": 729, "5m": 59}
BAR_COLUMNS = ["ts", "open", "high", "low", "close", "volume", "adj_close"]

_OHLC = ["Open", "High", "Low", "Close"]


@dataclass(frozen=True)
class Action:
    date: str  # YYYY-MM-DD
    kind: str
    value: float


class PriceSource(Protocol):
    def fetch_bars(self, symbol: str, interval: str, start: datetime | None) -> pd.DataFrame: ...

    def fetch_actions(self, symbol: str) -> list[Action]: ...


def _empty() -> pd.DataFrame:
    return pd.DataFrame(columns=BAR_COLUMNS)


def normalize(raw: pd.DataFrame, interval: str) -> pd.DataFrame:
    if raw is None or raw.empty:
        return _empty()
    df = raw.dropna(subset=_OHLC)
    if df.empty:
        return _empty()
    idx = df.index
    if interval == "1d":
        # Exchange-local session date at 00:00 UTC.
        ts = pd.DatetimeIndex(idx.tz_localize(None) if idx.tz is not None else idx).normalize()
        secs = ts.tz_localize("UTC")
    else:
        secs = idx.tz_convert("UTC") if idx.tz is not None else idx.tz_localize("UTC")
    adj = df["Adj Close"].astype(float) if (
        interval == "1d" and "Adj Close" in df.columns) else float("nan")
    out = pd.DataFrame({
        "ts": (secs.astype("datetime64[s, UTC]").astype("int64")),
        "open": df["Open"].astype(float).to_numpy(),
        "high": df["High"].astype(float).to_numpy(),
        "low": df["Low"].astype(float).to_numpy(),
        "close": df["Close"].astype(float).to_numpy(),
        "volume": df["Volume"].fillna(0).astype("int64").to_numpy(),
        "adj_close": adj.to_numpy() if hasattr(adj, "to_numpy") else adj,
    })
    out = out.sort_values("ts", kind="stable").drop_duplicates("ts", keep="last")
    return out.reset_index(drop=True)[BAR_COLUMNS]


# Throttling is deliberately conservative: slower runs are fine, getting blocked is not.
REQUEST_DELAY_S = 3.0       # pause before every Yahoo request
REQUEST_JITTER_S = 2.0      # plus up to this much random extra, so calls aren't evenly spaced
REST_EVERY_N = 100          # after this many requests...
REST_S = 120                # ...take a longer break
RATE_LIMIT_BACKOFF_S = (300, 600, 1200)  # waits after "Too Many Requests" before giving up


class YFinanceSource:
    def __init__(self, now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 sleep: Callable[[float], None] = time.sleep,
                 rng: Callable[[], float] = random.random):
        self._now = now
        self._sleep = sleep
        self._rng = rng
        self._requests = 0
        self._blocked = False  # set once backoff is exhausted; stop hitting Yahoo this run
        # yfinance otherwise swallows download errors and returns an empty frame,
        # which would be indistinguishable from "no data". (raise_errors= is deprecated.)
        # NOTE: this setting is process-global.
        yf.config.debug.hide_exceptions = False

    def fetch_bars(self, symbol: str, interval: str, start: datetime | None) -> pd.DataFrame:
        if interval not in INTERVALS:
            raise ValueError(f"unsupported interval {interval!r}")
        kwargs = {"interval": interval, "auto_adjust": False, "actions": False,
                  "prepost": False}
        if interval == "1d":
            if start is None:
                kwargs["period"] = "max"
            else:
                kwargs["start"] = start
        else:
            if start is not None and start.tzinfo is None:
                start = start.replace(tzinfo=timezone.utc)
            earliest = self._now() - timedelta(days=MAX_LOOKBACK_DAYS[interval])
            kwargs["start"] = earliest if start is None or start < earliest else start
        try:
            raw = self._request(lambda: yf.Ticker(symbol).history(**kwargs))
        except YFPricesMissingError:
            # Genuine "no data" (no new bars, delisted, start after end): empty frame.
            return _empty()
        return normalize(raw, interval)

    def fetch_actions(self, symbol: str) -> list[Action]:
        ticker = yf.Ticker(symbol)
        # splits/dividends share one cached download; fetch it under the throttle.
        splits = self._request(lambda: ticker.splits)
        dividends = ticker.dividends
        actions: list[Action] = []
        for kind, series in (("split", splits), ("dividend", dividends)):
            for ts, value in series.items():
                if value == 0 or pd.isna(value):
                    continue
                actions.append(Action(pd.Timestamp(ts).strftime("%Y-%m-%d"), kind, float(value)))
        return sorted(actions, key=lambda a: (a.date, a.kind))

    def _request(self, call):
        """Throttle every Yahoo call; on rate limiting, back off and retry.

        If Yahoo still refuses after the full backoff, every later request in this
        run fails immediately instead of waiting the backoff again per symbol.
        """
        if self._blocked:
            raise YFRateLimitError()
        for backoff in (*RATE_LIMIT_BACKOFF_S, None):
            if self._requests and self._requests % REST_EVERY_N == 0:
                self._sleep(REST_S)
            self._sleep(REQUEST_DELAY_S + REQUEST_JITTER_S * self._rng())
            self._requests += 1
            try:
                return call()
            except YFRateLimitError:
                if backoff is None:
                    self._blocked = True
                    raise
                self._sleep(backoff)
