from datetime import date

import pandas as pd
import pytest

from mktdata.db import connect_writer
from mktdata.quality import run_checks
from mktdata.source import BAR_COLUMNS, Action
from mktdata.store import upsert_actions, upsert_bars

NOW = 1_800_000_000


def _ts(s: str) -> int:
    return int(pd.Timestamp(s, tz="UTC").timestamp())


@pytest.fixture
def conn(tmp_path):
    c = connect_writer(tmp_path / "q.db")
    c.execute("INSERT INTO symbols(symbol, kind, first_seen) VALUES('AAA','stock','2026-01-01')")
    return c


def _df(rows):
    # rows: (ts, o, h, l, c, v)
    return pd.DataFrame([(*r, float("nan")) for r in rows], columns=BAR_COLUMNS)


def _daily(conn, days, **kw):
    price = kw.get("price", 100.0)
    vol = kw.get("volume", 1000)
    upsert_bars(conn, "AAA", "1d",
                _df([(_ts(d), price, price * 1.01, price * 0.99, price, vol) for d in days]),
                1, kw.get("now", NOW))


def _intraday(conn, interval, open_s, step_min, n, **kw):
    start = _ts(open_s)
    price = kw.get("price", 100.0)
    vol = kw.get("volume", 10)
    upsert_bars(conn, "AAA", interval,
                _df([(start + i * step_min * 60, price, price * 1.01, price * 0.99, price, vol)
                     for i in range(n)]), 1, kw.get("now", NOW))


def kinds(issues):
    return sorted((i.kind, i.interval) for i in issues)


def test_bad_ohlc_flagged(conn):
    _daily(conn, ["2026-11-24"])
    upsert_bars(conn, "AAA", "1d", _df([(_ts("2026-11-25"), 100, 100.5, 99, 101, 1000)]), 1, NOW)
    issues = run_checks(conn, 1, date(2026, 11, 26))
    assert [(i.kind, i.ts) for i in issues] == [("bad_ohlc", _ts("2026-11-25"))]


@pytest.mark.parametrize("row", [
    (100, 101, 100.5, 100, 1000),   # low > min(open, close)
    (0, 1, 0, 1, 1000),             # price <= 0
    (100, 101, 99, 100, -5),        # volume < 0
])
def test_bad_ohlc_other_branches(conn, row):
    _daily(conn, ["2026-11-24"])
    upsert_bars(conn, "AAA", "1d", _df([(_ts("2026-11-25"), *row)]), 1, NOW)
    issues = run_checks(conn, 1, date(2026, 11, 26))
    assert [(i.kind, i.ts) for i in issues] == [("bad_ohlc", _ts("2026-11-25"))]


def test_missing_day_uses_exchange_calendar(conn):
    # Wed 11-25 present, Thu 11-26 Thanksgiving (closed), Fri 11-27 present,
    # Mon 11-30 missing, Tue 12-01 present.
    _daily(conn, ["2026-11-24", "2026-11-25", "2026-11-27", "2026-12-01"])
    issues = run_checks(conn, 1, date(2026, 12, 2))
    assert [(i.kind, i.ts) for i in issues] == [("missing_day", _ts("2026-11-30"))]


def test_missing_last_session_reported_once_as_stale(conn):
    _daily(conn, ["2026-11-24", "2026-11-25"])
    issues = run_checks(conn, 1, date(2026, 11, 27))  # last completed session: 11-25 (11-26 closed)
    assert issues == []
    issues = run_checks(conn, 2, date(2026, 11, 30))  # last completed: 11-27, absent
    assert [(i.kind, i.ts) for i in issues] == [("stale", _ts("2026-11-27"))]


def test_today_session_excluded(conn):
    _daily(conn, ["2026-11-24", "2026-11-25"])
    # today=11-27 is a session day with no bar yet; must not be stale/missing
    assert run_checks(conn, 1, date(2026, 11, 27)) == []
    upsert_bars(conn, "AAA", "1d", _df([(_ts("2026-11-27"), 100, 90, 99, 100, 1)]), 1, NOW)
    assert run_checks(conn, 2, date(2026, 11, 27)) == []  # bad row on today ignored


def test_early_close_expects_42_five_minute_bars(conn):
    _daily(conn, ["2026-11-27"], volume=420)
    _intraday(conn, "5m", "2026-11-27 14:30", 5, 42)
    assert run_checks(conn, 1, date(2026, 11, 28), recent_sessions=1) == []
    # fresh symbol with only 41 bars (last one absent)
    conn.execute("INSERT INTO symbols(symbol, kind, first_seen) VALUES('BBB','stock','2026-01-01')")
    start = _ts("2026-11-27 14:30")
    upsert_bars(conn, "BBB", "1d", _df([(_ts("2026-11-27"), 100, 101, 99, 100, 410)]), 1, NOW)
    upsert_bars(conn, "BBB", "5m", _df([(start + i * 300, 100, 101, 99, 100, 10)
                                        for i in range(41)]), 1, NOW)
    issues = run_checks(conn, 2, date(2026, 11, 28), recent_sessions=1)
    assert [(i.kind, i.interval) for i in issues] == [("missing_bars", "5m")]
    assert "41 of 42" in issues[0].detail


def test_hourly_expected_counts(conn):
    _daily(conn, ["2026-11-27"], volume=40)
    _daily(conn, ["2026-11-30"], volume=60)
    _intraday(conn, "1h", "2026-11-27 14:30", 60, 4, volume=10)  # early close: ceil(210/60)=4
    _intraday(conn, "1h", "2026-11-30 14:30", 60, 6, volume=10)  # full day needs 7
    issues = run_checks(conn, 1, date(2026, 12, 1), recent_sessions=2)
    assert [(i.kind, i.interval, i.ts) for i in issues] == [
        ("missing_bars", "1h", _ts("2026-11-30 14:30"))]


def test_intraday_before_first_intraday_session_not_missing(conn):
    _daily(conn, ["2026-11-25"])
    _daily(conn, ["2026-11-27"], volume=420)
    _intraday(conn, "5m", "2026-11-27 14:30", 5, 42)  # nothing for 11-25
    assert run_checks(conn, 1, date(2026, 11, 28), recent_sessions=3) == []


def test_stale_symbol(conn):
    _daily(conn, ["2026-11-24"])
    issues = run_checks(conn, 1, date(2026, 11, 26))
    assert ("stale", "1d") in kinds(issues)
    stale = [i for i in issues if i.kind == "stale"][0]
    assert stale.symbol == "AAA" and stale.ts == _ts("2026-11-25")


def test_inactive_symbol_not_checked(conn):
    conn.execute("UPDATE symbols SET status='inactive'")
    assert run_checks(conn, 1, date(2026, 11, 26)) == []


def test_interval_mismatch_after_split_adjustment(conn):
    # 5m fetched pre-split (4:1 split recorded later); 1d fetched post-split.
    _daily(conn, ["2026-11-24"], price=100.0, volume=78 * 40, now=NOW + 20)
    _daily(conn, ["2026-11-25"], price=100.0, volume=78 * 40, now=NOW + 20)
    _intraday(conn, "5m", "2026-11-25 14:30", 5, 78, price=400.0, volume=10, now=NOW)
    upsert_actions(conn, "AAA", [Action("2026-11-26", "split", 4.0)], NOW + 10)
    assert run_checks(conn, 1, date(2026, 11, 26), recent_sessions=1) == []


def test_interval_mismatch_flagged_without_split(conn):
    _daily(conn, ["2026-11-25"], price=100.0, volume=78 * 10)
    _intraday(conn, "5m", "2026-11-25 14:30", 5, 78, price=400.0, volume=10)
    issues = run_checks(conn, 1, date(2026, 11, 26), recent_sessions=1)
    assert [(i.kind, i.interval) for i in issues] == [("interval_mismatch", "5m")]


def test_issues_persisted_with_run_id(conn):
    _daily(conn, ["2026-11-24"])
    issues = run_checks(conn, 7, date(2026, 11, 26))
    rows = conn.execute(
        "SELECT run_id, symbol, interval, kind, detail, ts FROM quality_issues").fetchall()
    assert issues and len(rows) == len(issues)
    assert all(r[0] == 7 and r[1] == "AAA" for r in rows)
    assert sorted(r[3] for r in rows) == sorted(i.kind for i in issues)


def test_interval_mismatch_1h(conn):
    _daily(conn, ["2026-11-25"], price=100.0, volume=70)
    _intraday(conn, "1h", "2026-11-25 14:30", 60, 7, price=400.0, volume=10)
    issues = run_checks(conn, 1, date(2026, 11, 26), recent_sessions=1)
    assert [(i.kind, i.interval) for i in issues] == [("interval_mismatch", "1h")]
    _intraday(conn, "1h", "2026-11-25 14:30", 60, 7, price=100.0, volume=10)
    assert run_checks(conn, 2, date(2026, 11, 26), recent_sessions=1) == []


@pytest.mark.parametrize("daily_vol,flagged", [
    (975, False),    # ratio 0.8: missing auction prints are normal
    (1950, True),    # ratio 0.4
    (650, True),     # ratio 1.2
    (710, False),    # ratio 1.0986, just inside the upper bound
])
def test_volume_ratio_rule(conn, daily_vol, flagged):
    _daily(conn, ["2026-11-25"], price=100.0, volume=int(round(daily_vol)))
    _intraday(conn, "5m", "2026-11-25 14:30", 5, 78, price=100.0, volume=10)  # sum 780
    issues = run_checks(conn, 1, date(2026, 11, 26), recent_sessions=1)
    assert [(i.kind, i.interval) for i in issues] == (
        [("interval_mismatch", "5m")] if flagged else [])


def test_missing_day_window(conn):
    _daily(conn, ["2026-09-01", "2026-11-24", "2026-11-25"])
    full = run_checks(conn, 1, date(2026, 11, 26))
    win = run_checks(conn, 2, date(2026, 11, 26), missing_day_sessions=10)
    n = lambda iss: sum(i.kind == "missing_day" for i in iss)  # noqa: E731
    assert n(full) > 30
    assert 0 < n(win) <= 10 and n(win) < n(full)
    assert all(i.ts >= _ts("2026-11-09") for i in win if i.kind == "missing_day")
