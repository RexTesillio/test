from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest
import requests

from fakes import FakePriceSource
from mktdata.collect import OVERLAP_DAYS, collect
from mktdata.db import connect_writer
from mktdata.source import BAR_COLUMNS, Action
from mktdata.store import upsert_bars

NOW = 1_780_000_000
D = 86400 * 20000  # a day boundary, epoch seconds


@pytest.fixture
def conn(tmp_path):
    c = connect_writer(tmp_path / "m.db")
    yield c
    c.close()


def _add(conn, *syms):
    for s in syms:
        conn.execute("INSERT INTO symbols(symbol, kind, first_seen) VALUES(?,?,?)",
                     (s, "stock", "2026-01-01"))


def _df(ts_list):
    n = len(ts_list)
    return pd.DataFrame({
        "ts": ts_list, "open": [1.0] * n, "high": [2.0] * n, "low": [0.5] * n,
        "close": [1.5] * n, "volume": [10] * n, "adj_close": [1.5] * n,
    })[BAR_COLUMNS]


def _seed(conn, sym, interval, ts):
    upsert_bars(conn, sym, interval, _df([ts]), run_id=0, now=1)


def _starts(src, sym):
    return {c[2]: c[3] for c in src.calls if c[0] == "fetch_bars" and c[1] == sym}


def _run(conn, src, syms, mode="update", inactive_after=10):
    return collect(conn, src, syms, mode, run_id=1, now=NOW, inactive_after=inactive_after)


def _utc(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc)


def test_update_uses_overlap_window(conn):
    _add(conn, "AAA")
    for iv in ("1d", "1h", "5m"):
        _seed(conn, "AAA", iv, D)
    src = FakePriceSource()
    _run(conn, src, ["AAA"])
    starts = _starts(src, "AAA")
    for iv, days in (("1d", 10), ("1h", 5), ("5m", 3)):
        assert starts[iv] == _utc(D) - timedelta(days=days)
        assert starts[iv].tzinfo is not None
    assert OVERLAP_DAYS == {"1d": 10, "1h": 5, "5m": 3}


def test_new_symbol_gets_full_history(conn):
    _add(conn, "AAA")
    src = FakePriceSource()
    _run(conn, src, ["AAA"])
    assert _starts(src, "AAA") == {"1d": None, "1h": None, "5m": None}


def test_backfill_mode_ignores_last_ts(conn):
    _add(conn, "AAA")
    for iv in ("1d", "1h", "5m"):
        _seed(conn, "AAA", iv, D)
    src = FakePriceSource()
    _run(conn, src, ["AAA"], mode="backfill")
    assert _starts(src, "AAA") == {"1d": None, "1h": None, "5m": None}


def test_new_split_triggers_full_daily_refetch(conn):
    _add(conn, "AAA")
    for iv in ("1d", "1h", "5m"):
        _seed(conn, "AAA", iv, D)
    src = FakePriceSource(actions={"AAA": [Action("2026-12-01", "split", 2.0)]})
    res = _run(conn, src, ["AAA"])
    starts = _starts(src, "AAA")
    assert starts["1d"] is None
    assert starts["1h"] == _utc(D) - timedelta(days=5)
    assert starts["5m"] == _utc(D) - timedelta(days=3)
    assert res.new_actions == {"AAA": [Action("2026-12-01", "split", 2.0)]}
    # second run: action already known -> normal overlap
    src2 = FakePriceSource(actions={"AAA": [Action("2026-12-01", "split", 2.0)]})
    res2 = _run(conn, src2, ["AAA"])
    assert _starts(src2, "AAA")["1d"] == _utc(D) - timedelta(days=10)
    assert res2.new_actions == {}


def test_one_symbol_failure_does_not_stop_run(conn):
    _add(conn, "AAA", "BBB", "CCC")
    bars = {(s, "1d"): _df([D, D + 86400]) for s in ("AAA", "BBB", "CCC")}
    src = FakePriceSource(bars=bars, fail={"BBB"})
    res = _run(conn, src, ["AAA", "BBB", "CCC"])
    assert list(res.errors) == ["BBB"]
    assert "fake failure" in res.errors["BBB"]
    assert res.symbols_processed == 2
    assert res.rows_inserted == 4
    saved = {r[0] for r in conn.execute("SELECT DISTINCT symbol FROM bars")}
    assert saved == {"AAA", "CCC"}


def test_no_transaction_open_during_fetch(conn):
    _add(conn, "AAA", "BBB")
    seen = []
    src = FakePriceSource(
        bars={("AAA", "1d"): _df([D]), ("BBB", "1d"): _df([D])},
        on_fetch=lambda s, i: seen.append(conn.in_transaction))
    _run(conn, src, ["AAA", "BBB"])
    assert len(seen) == 6
    assert not any(seen)


def test_empty_daily_marks_inactive(conn):
    _add(conn, "AAA")
    src = FakePriceSource()
    r1 = _run(conn, src, ["AAA"], inactive_after=2)
    assert r1.inactivated == []
    r2 = _run(conn, src, ["AAA"], inactive_after=2)
    assert r2.inactivated == ["AAA"]
    assert conn.execute("SELECT status FROM symbols").fetchone()[0] == "inactive"


def test_inactive_symbol_skips_intraday_fetch(conn):
    _add(conn, "AAA")
    src = FakePriceSource()
    res = _run(conn, src, ["AAA"], inactive_after=1)
    assert res.inactivated == ["AAA"]
    assert set(_starts(src, "AAA")) == {"1d"}


def test_nonempty_daily_resets_streak(conn):
    _add(conn, "AAA")
    _run(conn, FakePriceSource(), ["AAA"], inactive_after=5)
    assert conn.execute("SELECT empty_streak FROM symbols").fetchone()[0] == 1
    _run(conn, FakePriceSource(bars={("AAA", "1d"): _df([D])}), ["AAA"], inactive_after=5)
    assert conn.execute("SELECT empty_streak FROM symbols").fetchone()[0] == 0


def _http_error(code):
    resp = requests.Response()
    resp.status_code = code
    return requests.exceptions.HTTPError(f"{code} error", response=resp)


def _raiser(exc):
    def on_fetch(symbol, interval):
        if interval == "1d":
            raise exc
    return on_fetch


def test_http_404_on_daily_counts_as_empty_not_error(conn):
    _add(conn, "AAA")
    src = FakePriceSource(on_fetch=_raiser(_http_error(404)))
    res = _run(conn, src, ["AAA"], inactive_after=2)
    assert res.errors == {}
    assert res.symbols_processed == 1
    assert conn.execute("SELECT empty_streak FROM symbols").fetchone()[0] == 1
    res = _run(conn, src, ["AAA"], inactive_after=2)
    assert res.inactivated == ["AAA"]


@pytest.mark.parametrize("exc", [_http_error(500), requests.exceptions.ConnectionError("down"),
                                 RuntimeError("boom")])
def test_other_errors_do_not_touch_empty_streak(conn, exc):
    _add(conn, "AAA")
    src = FakePriceSource(on_fetch=_raiser(exc))
    res = _run(conn, src, ["AAA"], inactive_after=1)
    assert "AAA" in res.errors
    assert res.symbols_processed == 0
    assert res.inactivated == []
    row = conn.execute("SELECT empty_streak, status FROM symbols").fetchone()
    assert row == (0, "active")


def test_actions_recorded_only_after_daily_refetch_succeeds(conn):
    _add(conn, "AAA")
    for iv in ("1d", "1h", "5m"):
        _seed(conn, "AAA", iv, D)
    acts = {"AAA": [Action("2026-12-01", "split", 2.0)]}
    bad = FakePriceSource(actions=acts, on_fetch=_raiser(RuntimeError("net down")))
    r1 = _run(conn, bad, ["AAA"])
    assert "AAA" in r1.errors and r1.new_actions == {}
    assert conn.execute("SELECT COUNT(*) FROM corporate_actions").fetchone()[0] == 0

    good = FakePriceSource(actions=acts, bars={("AAA", "1d"): _df([D])})
    r2 = _run(conn, good, ["AAA"])
    assert _starts(good, "AAA")["1d"] is None
    assert r2.new_actions == acts
    rec = conn.execute("SELECT recorded_at FROM corporate_actions").fetchone()[0]
    assert rec == NOW


def test_split_refetch_touches_unchanged_rows_so_reader_does_not_double_adjust(conn):
    from mktdata.reader import read_bars
    _add(conn, "AAA")
    day = D - 86400
    # rows already stored on the post-split basis (fetched before the split was recorded)
    _seed(conn, "AAA", "1d", day)
    bars = _df([day])  # identical values on refetch -> unchanged rows
    src = FakePriceSource(bars={("AAA", "1d"): bars},
                          actions={"AAA": [Action(_utc(D).strftime("%Y-%m-%d"), "split", 2.0)]})
    _run(conn, src, ["AAA"])
    assert conn.execute("SELECT fetched_at FROM bars").fetchone()[0] == NOW
    assert conn.execute("SELECT COUNT(*) FROM bar_revisions").fetchone()[0] == 0
    out = read_bars(conn, "AAA", "1d")
    assert out["close"].tolist() == [1.5] and out["volume"].tolist() == [10]
