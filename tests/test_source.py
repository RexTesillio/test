from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

from yfinance.exceptions import YFRateLimitError

from mktdata.source import BAR_COLUMNS, YFinanceSource, normalize


def raw_frame(index, adj=True, nan_rows=()):
    n = len(index)
    data = {
        "Open": [10.0 + i for i in range(n)],
        "High": [11.0 + i for i in range(n)],
        "Low": [9.0 + i for i in range(n)],
        "Close": [10.5 + i for i in range(n)],
    }
    if adj:
        data["Adj Close"] = [10.4 + i for i in range(n)]
    data["Volume"] = [1000 * (i + 1) for i in range(n)]
    df = pd.DataFrame(data, index=index)
    for r in nan_rows:
        df.iloc[r, df.columns.get_loc("Close")] = float("nan")
    return df


def test_normalize_daily_uses_session_date_midnight_utc():
    idx = pd.DatetimeIndex(["2026-03-02 00:00:00-05:00"], tz="America/New_York")
    out = normalize(raw_frame(idx), "1d")
    assert list(out.columns) == BAR_COLUMNS
    assert out["ts"].iloc[0] == 1772409600
    assert out["volume"].iloc[0] == 1000
    assert out["adj_close"].iloc[0] == pytest.approx(10.4)


def test_normalize_converts_new_york_dst_to_utc():
    idx = pd.DatetimeIndex(["2026-03-06 09:30:00-05:00", "2026-03-09 09:30:00-04:00"],
                           tz="America/New_York")
    out = normalize(raw_frame(idx, adj=False), "5m")
    got = [datetime.fromtimestamp(t, timezone.utc) for t in out["ts"]]
    assert got == [datetime(2026, 3, 6, 14, 30, tzinfo=timezone.utc),
                   datetime(2026, 3, 9, 13, 30, tzinfo=timezone.utc)]
    assert out["adj_close"].isna().all()


def test_normalize_drops_nan_rows():
    idx = pd.DatetimeIndex(["2026-03-02", "2026-03-03", "2026-03-04"],
                           tz="America/New_York")
    out = normalize(raw_frame(idx, nan_rows=(1,)), "1d")
    assert len(out) == 2
    assert out["ts"].is_monotonic_increasing


def test_normalize_empty():
    out = normalize(pd.DataFrame(), "1d")
    assert out.empty
    assert list(out.columns) == BAR_COLUMNS


class FakeTicker:
    def __init__(self):
        self.kwargs = None

    def history(self, **kwargs):
        self.kwargs = kwargs
        return pd.DataFrame()


def test_fetch_bars_clips_intraday_start_and_sleeps(monkeypatch):
    import mktdata.source as source
    ticker = FakeTicker()
    monkeypatch.setattr(source.yf, "Ticker", lambda s: ticker)
    now = datetime(2026, 6, 1, tzinfo=timezone.utc)
    sleeps = []
    src = YFinanceSource(now=lambda: now, sleep=sleeps.append, rng=lambda: 0.0)
    out = src.fetch_bars("SPY", "5m", start=now - timedelta(days=400))
    assert out.empty and list(out.columns) == BAR_COLUMNS
    assert ticker.kwargs["start"] == now - timedelta(days=59)
    assert ticker.kwargs["auto_adjust"] is False and ticker.kwargs["prepost"] is False
    assert sleeps == [3.0]  # delay 3.0 + jitter 0 (rng returns 0)


def test_request_delay_adds_jitter(monkeypatch):
    import mktdata.source as source
    monkeypatch.setattr(source.yf, "Ticker", lambda s: FakeTicker())
    sleeps = []
    src = YFinanceSource(sleep=sleeps.append, rng=lambda: 0.5)
    src.fetch_bars("SPY", "1d", start=None)
    assert sleeps == [3.0 + 2.0 * 0.5]


class RateLimitedTicker(FakeTicker):
    def __init__(self, fails):
        super().__init__()
        self.fails = fails

    def history(self, **kwargs):
        if self.fails > 0:
            self.fails -= 1
            raise YFRateLimitError()
        return super().history(**kwargs)


def test_rate_limit_backs_off_then_succeeds(monkeypatch):
    import mktdata.source as source
    ticker = RateLimitedTicker(fails=2)
    monkeypatch.setattr(source.yf, "Ticker", lambda s: ticker)
    sleeps = []
    src = YFinanceSource(sleep=sleeps.append, rng=lambda: 0.0)
    out = src.fetch_bars("SPY", "1d", start=None)
    assert out.empty
    assert sleeps == [3.0, 300, 3.0, 600, 3.0]


def test_rate_limit_gives_up_after_retries(monkeypatch):
    import mktdata.source as source
    monkeypatch.setattr(source.yf, "Ticker", lambda s: RateLimitedTicker(fails=99))
    sleeps = []
    src = YFinanceSource(sleep=sleeps.append, rng=lambda: 0.0)
    with pytest.raises(YFRateLimitError):
        src.fetch_bars("SPY", "1d", start=None)
    assert [s for s in sleeps if s >= 60] == [300, 600, 1200]


@pytest.mark.network
def test_yfinance_smoke():
    start = datetime.now(timezone.utc) - timedelta(days=10)
    assert len(YFinanceSource().fetch_bars("SPY", "1d", start=start)) > 0


def test_normalize_dedups_ts_keeping_last():
    idx = pd.DatetimeIndex(["2026-03-02", "2026-03-02", "2026-03-03"],
                           tz="America/New_York")
    out = normalize(raw_frame(idx), "1d")
    assert len(out) == 2
    assert out["open"].iloc[0] == 11.0  # second of the duplicate pair


def test_fetch_bars_accepts_naive_start(monkeypatch):
    import mktdata.source as source
    ticker = FakeTicker()
    monkeypatch.setattr(source.yf, "Ticker", lambda s: ticker)
    now = datetime(2026, 6, 1, tzinfo=timezone.utc)
    src = YFinanceSource(now=lambda: now, sleep=lambda s: None)
    src.fetch_bars("SPY", "1h", start=datetime(2026, 5, 30))  # naive: no TypeError
    assert ticker.kwargs["start"] == datetime(2026, 5, 30, tzinfo=timezone.utc)


def test_fetch_actions_maps_splits_and_dividends(monkeypatch):
    import mktdata.source as source
    from mktdata.source import Action

    class T:
        splits = pd.Series([2.0, 0.0], index=pd.DatetimeIndex(
            ["2026-01-05", "2026-02-05"], tz="America/New_York"))
        dividends = pd.Series([0.5], index=pd.DatetimeIndex(
            ["2026-01-20"], tz="America/New_York"))

    monkeypatch.setattr(source.yf, "Ticker", lambda s: T())
    out = YFinanceSource(sleep=lambda s: None).fetch_actions("SPY")
    assert out == [Action("2026-01-05", "split", 2.0), Action("2026-01-20", "dividend", 0.5)]


def _source_raising(monkeypatch, exc):
    import mktdata.source as source

    class T:
        def history(self, **kwargs):
            raise exc

    monkeypatch.setattr(source.yf, "Ticker", lambda s: T())
    return YFinanceSource(sleep=lambda s: None)


def test_fetch_bars_prices_missing_returns_empty(monkeypatch):
    from yfinance.exceptions import YFPricesMissingError
    src = _source_raising(monkeypatch, YFPricesMissingError("SPY", "no price data found"))
    out = src.fetch_bars("SPY", "1d", start=None)
    assert out.empty and list(out.columns) == BAR_COLUMNS


def test_fetch_bars_other_errors_propagate(monkeypatch):
    src = _source_raising(monkeypatch, RuntimeError("boom"))
    with pytest.raises(RuntimeError):
        src.fetch_bars("SPY", "1d", start=None)


def test_long_rest_every_100_requests(monkeypatch):
    import mktdata.source as source
    monkeypatch.setattr(source.yf, "Ticker", lambda s: FakeTicker())
    sleeps = []
    src = YFinanceSource(sleep=sleeps.append, rng=lambda: 0.0)
    for _ in range(201):
        src.fetch_bars("SPY", "1d", start=None)
    assert sleeps.count(120) == 2          # after request 100 and 200
    assert sleeps.count(3.0) == 201


def test_after_giving_up_later_requests_fail_fast(monkeypatch):
    import mktdata.source as source
    monkeypatch.setattr(source.yf, "Ticker", lambda s: RateLimitedTicker(fails=99))
    sleeps = []
    src = YFinanceSource(sleep=sleeps.append, rng=lambda: 0.0)
    with pytest.raises(YFRateLimitError):
        src.fetch_bars("SPY", "1d", start=None)
    n = len(sleeps)
    with pytest.raises(YFRateLimitError):
        src.fetch_bars("QQQ", "1d", start=None)
    assert len(sleeps) == n                # no more waiting or calls this run
