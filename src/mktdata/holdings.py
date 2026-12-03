"""Holdings sources: Nasdaq-100 constituents and sector ETF holdings."""
from __future__ import annotations

import io
from typing import Protocol

import pandas as pd
import requests

NASDAQ100_URL = "https://en.wikipedia.org/wiki/List_of_NASDAQ-100_companies"
SSGA_URL = ("https://www.ssga.com/us/en/intermediary/library-content/products/"
            "fund-data/etfs/us/holdings-daily-us-en-{etf}.xlsx")


HEADERS = {"User-Agent": "mktdata/0.1 (personal research)"}


class HoldingsSource(Protocol):
    def nasdaq100(self) -> list[str]: ...

    def etf_holdings(self, etf: str) -> list[tuple[str, float]]: ...


def normalize_ticker(value) -> str | None:
    """Yahoo notation (BRK.B -> BRK-B); None for blank / placeholder cells."""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    t = str(value).strip().upper()
    if not t or t in {"-", "NAN", "NONE"}:
        return None
    return t.replace(".", "-")


def parse_nasdaq100_tables(tables: list[pd.DataFrame]) -> list[str]:
    """Pick the table that has a Ticker column and return its tickers (deduped, in order)."""
    for df in tables:
        cols = {str(c).strip().lower(): c for c in df.columns}
        if "ticker" in cols:
            out: list[str] = []
            for v in df[cols["ticker"]]:
                t = normalize_ticker(v)
                if t and t not in out:
                    out.append(t)
            if not out:
                raise ValueError("Ticker column contained no tickers")
            return out
    raise ValueError("no table with a Ticker column found")


def parse_ssga_holdings(raw: pd.DataFrame) -> list[tuple[str, float]]:
    """Parse a header-less SSGA sheet: locate the 'Ticker' header row, drop rows without
    a ticker (cash, futures), return (ticker, weight) sorted by weight descending."""
    header_idx = None
    for i in range(len(raw)):
        if any(str(v).strip().lower() == "ticker" for v in raw.iloc[i].tolist()):
            header_idx = i
            break
    if header_idx is None:
        raise ValueError("Ticker header row not found")
    names = [str(v).strip().lower() for v in raw.iloc[header_idx].tolist()]
    t_col = names.index("ticker")
    w_col = next((j for j, n in enumerate(names) if n.startswith("weight")), None)
    if w_col is None:
        raise ValueError("Weight column not found")
    out: list[tuple[str, float]] = []
    seen: set[str] = set()
    for i in range(header_idx + 1, len(raw)):
        t = normalize_ticker(raw.iat[i, t_col])
        w = pd.to_numeric(raw.iat[i, w_col], errors="coerce")
        if t is None or pd.isna(w) or w <= 0 or t in seen:  # w<=0: futures offsets
            continue
        seen.add(t)
        out.append((t, float(w)))
    if not out:
        raise ValueError("no holdings with a ticker and positive weight")
    out.sort(key=lambda x: x[1], reverse=True)
    return out


def _get(url: str) -> requests.Response:
    r = requests.get(url, headers=HEADERS, allow_redirects=True, timeout=60)
    r.raise_for_status()
    return r


class WebHoldingsSource:
    def nasdaq100(self) -> list[str]:
        return parse_nasdaq100_tables(pd.read_html(io.StringIO(_get(NASDAQ100_URL).text)))

    def etf_holdings(self, etf: str) -> list[tuple[str, float]]:
        content = _get(SSGA_URL.format(etf=etf.lower())).content
        raw = pd.read_excel(io.BytesIO(content), header=None, engine="openpyxl")
        return parse_ssga_holdings(raw)
