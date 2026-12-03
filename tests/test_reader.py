import pandas as pd
import pytest

from mktdata.db import connect_readonly, connect_writer
from mktdata.reader import read_bars
from mktdata.source import BAR_COLUMNS, Action
from mktdata.store import upsert_actions, upsert_bars

DAY = 86400
T1, T2, T3 = 1_000_000, 2_000_000, 3_000_000
SPLIT_DATE = "2024-06-10"
SPLIT_TS = 1718000000 - 1718000000 % DAY  # 2024-06-10 00:00 UTC
assert pd.Timestamp(SPLIT_TS, unit="s").strftime("%Y-%m-%d") == SPLIT_DATE


@pytest.fixture
def conn(tmp_path):
    return connect_writer(tmp_path / "m.db")


def _bars(ts_list, close=400.0, volume=1000, adj=float("nan")):
    n = len(ts_list)
    return pd.DataFrame({
        "ts": ts_list, "open": [close] * n, "high": [close + 1] * n, "low": [close - 1] * n,
        "close": [close] * n, "volume": [volume] * n, "adj_close": [adj] * n,
    })[BAR_COLUMNS]


def _split(conn, recorded_at=T2, value=4.0):
    upsert_actions(conn, "AAA", [Action(SPLIT_DATE, "split", value)], recorded_at)


def test_old_intraday_adjusted_for_later_split(conn):
    upsert_bars(conn, "AAA", "5m", _bars([SPLIT_TS - 300]), 1, T1)
    _split(conn)
    out = read_bars(conn, "AAA", "5m")
    assert out.loc[0, "close"] == 100.0
    assert out.loc[0, "open"] == 100.0 and out.loc[0, "high"] == 100.25
    assert out.loc[0, "volume"] == 4000
    assert out["volume"].dtype.kind == "i"
    assert read_bars(conn, "AAA", "5m", adjust_splits=False).loc[0, "close"] == 400.0


def test_refetched_rows_not_double_adjusted(conn):
    _split(conn, recorded_at=T2)
    upsert_bars(conn, "AAA", "5m", _bars([SPLIT_TS - 300], close=100.0, volume=4000), 2, T3)
    out = read_bars(conn, "AAA", "5m")
    assert out.loc[0, "close"] == 100.0 and out.loc[0, "volume"] == 4000


def test_bars_after_split_date_untouched(conn):
    upsert_bars(conn, "AAA", "5m", _bars([SPLIT_TS, SPLIT_TS + 300], close=100.0), 1, T1)
    _split(conn)
    out = read_bars(conn, "AAA", "5m")
    assert list(out["close"]) == [100.0, 100.0]
    assert list(out["volume"]) == [1000, 1000]


def test_read_works_on_readonly_connection(tmp_path):
    path = tmp_path / "m.db"
    w = connect_writer(path)
    upsert_bars(w, "AAA", "5m", _bars([SPLIT_TS - 300]), 1, T1)
    upsert_actions(w, "AAA", [Action(SPLIT_DATE, "split", 4.0)], T2)
    ro = connect_readonly(path)
    assert read_bars(ro, "AAA", "5m").loc[0, "close"] == 100.0


def test_multiple_splits_compound(conn):
    upsert_bars(conn, "AAA", "1d", _bars([SPLIT_TS - 2 * DAY], close=800.0), 1, T1)
    upsert_actions(conn, "AAA", [Action("2024-06-10", "split", 4.0),
                                 Action("2025-01-01", "split", 2.0)], T2)
    assert read_bars(conn, "AAA", "1d").loc[0, "close"] == 100.0


def test_adj_close_untouched_and_null_is_nan(conn):
    upsert_bars(conn, "AAA", "1d", _bars([SPLIT_TS - DAY, SPLIT_TS - 2 * DAY]), 1, T1)
    upsert_bars(conn, "AAA", "1d", _bars([SPLIT_TS - 3 * DAY], adj=390.0), 1, T1)
    _split(conn)
    out = read_bars(conn, "AAA", "1d")
    assert out["adj_close"].iloc[0] == 390.0
    assert out["adj_close"].iloc[1:].isna().all()


def test_range_order_and_empty(conn):
    upsert_bars(conn, "AAA", "1d", _bars([3 * DAY, DAY, 2 * DAY]), 1, T1)
    out = read_bars(conn, "AAA", "1d", start=DAY, end=2 * DAY)
    assert list(out["ts"]) == [DAY, 2 * DAY]
    assert list(read_bars(conn, "AAA", "1d")["ts"]) == [DAY, 2 * DAY, 3 * DAY]
    empty = read_bars(conn, "ZZZ", "1d")
    assert empty.empty and list(empty.columns) == BAR_COLUMNS


def test_dividends_ignored(conn):
    upsert_bars(conn, "AAA", "1d", _bars([SPLIT_TS - DAY]), 1, T1)
    upsert_actions(conn, "AAA", [Action(SPLIT_DATE, "dividend", 0.5)], T2)
    assert read_bars(conn, "AAA", "1d").loc[0, "close"] == 400.0


def test_all_null_adj_close_is_float_nan(conn):
    upsert_bars(conn, "AAA", "5m", _bars([SPLIT_TS - 300, SPLIT_TS - 600]), 1, T1)
    for adjust in (True, False):
        out = read_bars(conn, "AAA", "5m", adjust_splits=adjust)
        assert out["adj_close"].dtype.kind == "f"
        assert out["adj_close"].isna().all()


def test_bar_fetched_at_equal_to_recorded_at_not_adjusted(conn):
    upsert_bars(conn, "AAA", "5m", _bars([SPLIT_TS - 300], close=100.0, volume=4000), 1, T2)
    _split(conn, recorded_at=T2)
    out = read_bars(conn, "AAA", "5m")
    assert out.loc[0, "close"] == 100.0 and out.loc[0, "volume"] == 4000


@pytest.mark.parametrize("value", [None, float("nan"), 0.0, -2.0])
def test_unusable_split_values_ignored(conn, value):
    upsert_bars(conn, "AAA", "5m", _bars([SPLIT_TS - 300]), 1, T1)
    conn.execute("INSERT INTO corporate_actions VALUES (?,?,?,?,?)",
                 ("AAA", SPLIT_DATE, "split", value, T2))
    out = read_bars(conn, "AAA", "5m")
    assert out.loc[0, "close"] == 400.0 and out.loc[0, "volume"] == 1000
