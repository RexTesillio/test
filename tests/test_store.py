
import pandas as pd
import pytest

from mktdata.db import connect_writer
from mktdata.source import BAR_COLUMNS, Action
from mktdata.store import REL_TOL, UpsertResult, last_ts, upsert_actions, upsert_bars


@pytest.fixture
def conn(tmp_path):
    return connect_writer(tmp_path / "m.db")


def _df(n=3, close=100.0, adj=100.0, start=0):
    return pd.DataFrame({
        "ts": [86400 * (start + i) for i in range(n)],
        "open": [99.0] * n, "high": [101.0] * n, "low": [98.0] * n,
        "close": [close] * n, "volume": [1000] * n, "adj_close": [adj] * n,
    })[BAR_COLUMNS]


def _count(conn, table):
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def test_insert_new_rows(conn):
    r = upsert_bars(conn, "AAA", "1d", _df(3), run_id=1, now=10)
    assert (r.inserted, r.revised) == (3, 0)
    assert _count(conn, "bars") == 3


def test_identical_refetch_is_noop(conn):
    upsert_bars(conn, "AAA", "1d", _df(3), 1, 10)
    r = upsert_bars(conn, "AAA", "1d", _df(3), 2, 20)
    assert (r.inserted, r.revised) == (0, 0)
    assert {x[0] for x in conn.execute("SELECT fetched_at FROM bars")} == {10}
    assert _count(conn, "bar_revisions") == 0


def test_float_noise_not_revision(conn):
    upsert_bars(conn, "AAA", "1d", _df(3), 1, 10)
    r = upsert_bars(conn, "AAA", "1d", _df(3, close=100.0 + 1e-9), 2, 20)
    assert r.revised == 0
    assert _count(conn, "bar_revisions") == 0
    assert REL_TOL == 1e-6


def test_real_change_keeps_old_row(conn):
    upsert_bars(conn, "AAA", "1d", _df(1), 1, 10)
    r = upsert_bars(conn, "AAA", "1d", _df(1, close=50.0), 2, 20)
    assert r.revised == 1
    rows = conn.execute(
        "SELECT close, fetched_at, replaced_at, run_id FROM bar_revisions").fetchall()
    assert rows == [(100.0, 10, 20, 2)]
    assert conn.execute("SELECT close, fetched_at FROM bars").fetchone() == (50.0, 20)


def test_volume_change_is_revision(conn):
    upsert_bars(conn, "AAA", "1d", _df(1), 1, 10)
    d = _df(1)
    d["volume"] = 1001
    assert upsert_bars(conn, "AAA", "1d", d, 2, 20).revised == 1


def test_adj_close_only_change_overwrites_without_revision(conn):
    upsert_bars(conn, "AAA", "1d", _df(2), 1, 10)
    r = upsert_bars(conn, "AAA", "1d", _df(2, adj=80.0), 2, 20)
    assert (r.inserted, r.revised) == (0, 0)
    assert _count(conn, "bar_revisions") == 0
    assert {x[0] for x in conn.execute("SELECT adj_close FROM bars")} == {80.0}


def test_nan_adj_close_stored_as_null(conn):
    nan = float("nan")
    upsert_bars(conn, "AAA", "5m", _df(2, adj=nan), 1, 10)
    assert conn.execute("SELECT COUNT(*) FROM bars WHERE adj_close IS NULL").fetchone()[0] == 2
    r = upsert_bars(conn, "AAA", "5m", _df(2, adj=nan), 2, 20)
    assert (r.inserted, r.revised) == (0, 0)
    assert {x[0] for x in conn.execute("SELECT fetched_at FROM bars")} == {10}
    # NULL -> value is an adj_close-only change: no revision, overwritten
    r = upsert_bars(conn, "AAA", "5m", _df(2, adj=5.0), 3, 30)
    assert r.revised == 0
    assert {x[0] for x in conn.execute("SELECT adj_close FROM bars")} == {5.0}
    assert _count(conn, "bar_revisions") == 0


def test_missing_rows_are_not_deleted(conn):
    upsert_bars(conn, "AAA", "1d", _df(5), 1, 10)
    upsert_bars(conn, "AAA", "1d", _df(2, start=3), 2, 20)
    assert _count(conn, "bars") == 5


def test_symbols_and_intervals_are_isolated(conn):
    upsert_bars(conn, "AAA", "1d", _df(2), 1, 10)
    r = upsert_bars(conn, "BBB", "1d", _df(2), 1, 10)
    assert r.inserted == 2
    r = upsert_bars(conn, "AAA", "1h", _df(2), 1, 10)
    assert r.inserted == 2


def test_empty_df_and_last_ts(conn):
    assert last_ts(conn, "AAA", "1d") is None
    r = upsert_bars(conn, "AAA", "1d", pd.DataFrame(columns=BAR_COLUMNS), 1, 10)
    assert (r.inserted, r.revised) == (0, 0)
    upsert_bars(conn, "AAA", "1d", _df(3), 1, 10)
    assert last_ts(conn, "AAA", "1d") == 86400 * 2
    assert last_ts(conn, "AAA", "1h") is None


def test_result_add():
    s = UpsertResult(1, 2) + UpsertResult(3, 4)
    assert (s.inserted, s.revised) == (4, 6)


def test_upsert_actions_returns_only_new(conn):
    a1 = Action("2024-01-02", "split", 2.0)
    a2 = Action("2024-02-01", "dividend", 0.5)
    assert upsert_actions(conn, "AAA", [a1], 10) == [a1]
    assert upsert_actions(conn, "AAA", [a1, a2], 20) == [a2]
    assert upsert_actions(conn, "AAA", [a1, a2], 30) == []
    rows = conn.execute(
        "SELECT date, kind, value, recorded_at FROM corporate_actions ORDER BY date").fetchall()
    assert rows == [("2024-01-02", "split", 2.0, 10), ("2024-02-01", "dividend", 0.5, 20)]


def test_touch_unchanged_updates_fetched_at_without_revision(conn):
    upsert_bars(conn, "AAA", "1d", _df(3), 1, 10)
    r = upsert_bars(conn, "AAA", "1d", _df(3), 2, 20, touch_unchanged=True)
    assert (r.inserted, r.revised) == (0, 0)
    assert {x[0] for x in conn.execute("SELECT fetched_at FROM bars")} == {20}
    assert _count(conn, "bar_revisions") == 0
