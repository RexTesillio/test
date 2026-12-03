from pathlib import Path

import pandas as pd
import pytest

from fakes import FakeHoldingsSource
from mktdata.config import UniverseConfig, load_universe_config
from mktdata.db import connect_writer
from mktdata.holdings import (WebHoldingsSource, parse_nasdaq100_tables,
                              parse_ssga_holdings)
from mktdata.universe import (apply_aliases, record_fetch_result, refresh_universe,
                              target_symbols)

TODAY = "2026-12-03"
NOW = 1_780_000_000


@pytest.fixture
def conn(tmp_path):
    c = connect_writer(tmp_path / "m.db")
    yield c
    c.close()


def cfg(**kw):
    base = dict(top_n=10, inactive_after_empty=10, etfs=["SPY", "XLK"], sector_etfs=["XLK"])
    base.update(kw)
    return UniverseConfig(**base)


def xlk():
    return [(f"K{i:02d}", 20.0 - i) for i in range(11)] + [("A1", 0.5)]


def test_refresh_adds_ndx_sector_top_and_etfs(conn):
    src = FakeHoldingsSource(ndx=["A1", "B1", "C1"], etfs={"XLK": xlk()})
    out = refresh_universe(conn, cfg(), src, TODAY, NOW)
    # A1 is rank 12 in XLK -> not in top 10, so NDX 3 + 10 sector + 2 ETFs
    assert len(target_symbols(conn)) == 3 + 10 + 2
    assert out["ndx"] == 3 and out["errors"] == {}
    kinds = dict(conn.execute("SELECT symbol, kind FROM symbols"))
    assert kinds["SPY"] == "etf" and kinds["B1"] == "stock"


def test_overlap_not_duplicated(conn):
    holdings = [("A1", 9.0)] + [(f"K{i:02d}", 8.0 - i) for i in range(11)]
    src = FakeHoldingsSource(ndx=["A1", "B1", "C1"], etfs={"XLK": holdings})
    refresh_universe(conn, cfg(etfs=["SPY"]), src, TODAY, NOW)
    assert len(target_symbols(conn)) == 3 + 9 + 1


def test_removed_symbol_stays_targeted(conn):
    refresh_universe(conn, cfg(), FakeHoldingsSource(["A1", "B1", "C1"], {"XLK": xlk()}), TODAY, NOW)
    refresh_universe(conn, cfg(), FakeHoldingsSource(["A1", "B1"], {"XLK": xlk()}),
                     "2026-12-10", NOW)
    assert "C1" in target_symbols(conn)


def test_snapshots_dated_and_idempotent(conn):
    src = FakeHoldingsSource(["A1", "B1"], {"XLK": xlk()})
    refresh_universe(conn, cfg(), src, TODAY, NOW)
    n = conn.execute("SELECT COUNT(*) FROM universe_snapshots").fetchone()[0]
    out = refresh_universe(conn, cfg(), src, TODAY, NOW)
    assert conn.execute("SELECT COUNT(*) FROM universe_snapshots").fetchone()[0] == n == 2 + 12
    assert out["new_symbols"] == []
    assert conn.execute(
        "SELECT weight FROM universe_snapshots WHERE source='NDX' LIMIT 1").fetchone()[0] is None
    assert conn.execute(
        "SELECT weight FROM universe_snapshots WHERE source='XLK' AND symbol='K00'"
    ).fetchone()[0] == 20.0
    assert {r[0] for r in conn.execute("SELECT snapshot_date FROM universe_snapshots")} == {TODAY}


def test_one_holdings_failure_continues(conn):
    src = FakeHoldingsSource(["A1"], {"XLK": xlk(), "XLE": [("E1", 5.0)]}, fail={"XLE"})
    out = refresh_universe(conn, cfg(sector_etfs=["XLK", "XLE"]), src, TODAY, NOW)
    assert "XLE" in out["errors"]
    assert "A1" in target_symbols(conn) and "K00" in target_symbols(conn)
    assert "E1" not in target_symbols(conn)


def test_ndx_failure_continues(conn):
    src = FakeHoldingsSource(["A1"], {"XLK": xlk()}, fail={"NDX"})
    out = refresh_universe(conn, cfg(), src, TODAY, NOW)
    assert "NDX" in out["errors"] and "K00" in target_symbols(conn)


def test_inactive_after_threshold(conn):
    refresh_universe(conn, cfg(), FakeHoldingsSource(["A1"], {}), TODAY, NOW)
    assert [record_fetch_result(conn, "A1", True, 3) for _ in range(2)] == [False, False]
    assert record_fetch_result(conn, "A1", False, 3) is False  # resets
    assert [record_fetch_result(conn, "A1", True, 3) for _ in range(3)] == [False, False, True]
    assert "A1" not in target_symbols(conn)
    assert conn.execute("SELECT status FROM symbols WHERE symbol='A1'").fetchone()[0] == "inactive"


def test_alias_excluded_from_targets(conn):
    refresh_universe(conn, cfg(), FakeHoldingsSource(["FB"], {}), TODAY, NOW)
    apply_aliases(conn, {"FB": "META"})
    t = target_symbols(conn)
    assert "FB" not in t and "META" in t
    apply_aliases(conn, {"FB": "META"})  # idempotent
    assert conn.execute("SELECT alias_of FROM symbols WHERE symbol='FB'").fetchone()[0] == "META"


def test_load_universe_config():
    c = load_universe_config(Path(__file__).parent.parent / "config" / "universe.toml")
    assert len(c.etfs) == 30 and c.top_n == 10 and c.inactive_after_empty == 10
    assert c.etfs[:3] == ["SPY", "QQQ", "SOXX"] and c.etfs[-1] == "SHY"
    assert len(c.sector_etfs) == 11 and c.aliases == {}


def test_parse_nasdaq100_tables():
    junk = pd.DataFrame({"Year": [2020]})
    good = pd.DataFrame({"Company": ["a", "b", "c", "d"],
                         "Ticker": ["AAPL", "BRK.B", None, "AAPL"]})
    assert parse_nasdaq100_tables([junk, good]) == ["AAPL", "BRK-B"]
    with pytest.raises(ValueError):
        parse_nasdaq100_tables([junk])


def test_parse_ssga_holdings():
    raw = pd.DataFrame([
        ["Fund Name:", "Tech SPDR", None, None],
        ["Ticker", "Name", "Identifier", "Weight"],
        ["MSFT", "Microsoft", "x", 5.0],
        ["BRK.B", "Berkshire", "y", 7.5],
        ["-", "US DOLLAR", "z", 0.1],
        [None, "Futures", "w", 0.2],
        ["AAPL", "Apple", "v", 6.0],
        ["IXTZ6", "Future", "u", -0.009],
    ])
    assert parse_ssga_holdings(raw) == [("BRK-B", 7.5), ("AAPL", 6.0), ("MSFT", 5.0)]


@pytest.mark.network
def test_web_holdings_real():
    s = WebHoldingsSource()
    assert len(s.nasdaq100()) > 90
    h = s.etf_holdings("XLK")
    assert h and h[0][1] >= h[-1][1]


def test_parsers_raise_on_empty_result():
    with pytest.raises(ValueError):
        parse_nasdaq100_tables([pd.DataFrame({"Ticker": [None, "-"]})])
    raw = pd.DataFrame([["Ticker", "Weight"], ["-", 1.0], ["XYZ", 0.0]])
    with pytest.raises(ValueError):
        parse_ssga_holdings(raw)


def test_empty_holdings_do_not_wipe_same_day_snapshot(conn):
    refresh_universe(conn, cfg(), FakeHoldingsSource(["A1", "B1"], {"XLK": xlk()}), TODAY, NOW)
    res = refresh_universe(conn, cfg(), FakeHoldingsSource([], {"XLK": []}), TODAY, NOW)
    assert set(res["errors"]) == {"NDX", "XLK"}
    n = lambda src: conn.execute(  # noqa: E731
        "SELECT COUNT(*) FROM universe_snapshots WHERE snapshot_date=? AND source=?",
        (TODAY, src)).fetchone()[0]
    assert n("NDX") == 2 and n("XLK") == 12
