"""Test doubles for price sources."""
from __future__ import annotations

import pandas as pd

from mktdata.source import BAR_COLUMNS, Action


class FakePriceSource:
    def __init__(self, bars: dict[tuple[str, str], pd.DataFrame] | None = None,
                 actions: dict[str, list[Action]] | None = None,
                 fail: set[str] | frozenset[str] | tuple = (),
                 on_fetch=None):
        self.bars = bars or {}
        self.actions = actions or {}
        self.fail = set(fail)
        self.on_fetch = on_fetch  # called as on_fetch(symbol, interval); may raise
        self.calls: list[tuple] = []

    def fetch_bars(self, symbol, interval, start):
        self.calls.append(("fetch_bars", symbol, interval, start))
        if self.on_fetch is not None:
            self.on_fetch(symbol, interval)
        if symbol in self.fail:
            raise RuntimeError(f"fake failure for {symbol}")
        df = self.bars.get((symbol, interval))
        if df is None:
            return pd.DataFrame(columns=BAR_COLUMNS)
        return df.copy()

    def fetch_actions(self, symbol):
        self.calls.append(("fetch_actions", symbol))
        if symbol in self.fail:
            raise RuntimeError(f"fake failure for {symbol}")
        return list(self.actions.get(symbol, []))


class FakeHoldingsSource:
    def __init__(self, ndx: list[str] | None = None,
                 etfs: dict[str, list[tuple[str, float]]] | None = None,
                 fail: set[str] | frozenset[str] | tuple = ()):
        self.ndx = ndx or []
        self.etfs = etfs or {}
        self.fail = set(fail)

    def nasdaq100(self):
        if "NDX" in self.fail:
            raise RuntimeError("fake failure for NDX")
        return list(self.ndx)

    def etf_holdings(self, etf):
        if etf in self.fail:
            raise RuntimeError(f"fake failure for {etf}")
        return list(self.etfs.get(etf, []))
