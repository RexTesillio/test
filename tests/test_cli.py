import json
import sqlite3

import pandas as pd
import pytest

from fakes import FakeHoldingsSource, FakePriceSource
from mktdata import cli
from mktdata.lock import single_instance
from mktdata.source import BAR_COLUMNS

NOW = 1_800_000_000  # 2027-01-15 UTC
KEYS = {"command", "status", "run_id", "started_at", "finished_at", "duration_s",
        "symbols_processed", "rows_inserted", "rows_revised", "quality_issues",
        "issues_by_kind", "errors", "inactivated", "new_symbols", "failure_streak_days",
        "warning"}


@pytest.fixture
def paths(tmp_path, monkeypatch):
    monkeypatch.delenv("MKTDATA_DB", raising=False)
    cfg = tmp_path / "u.toml"
    cfg.write_text('top_n = 2\ninactive_after_empty = 10\nindex_etfs = ["SPY", "QQQ"]\n'
                   'sector_etfs = ["XLK"]\n[aliases]\n')
    return tmp_path / "m.db", cfg


def _bars(n=3):
    day = 86400
    base = (NOW // day - 10) * day
    return pd.DataFrame({
        "ts": [base + i * day for i in range(n)], "open": [10.0] * n, "high": [11.0] * n,
        "low": [9.0] * n, "close": [10.5] * n, "volume": [100] * n, "adj_close": [10.5] * n,
    })[BAR_COLUMNS]


def run(paths, capsys, *args, source=None, holdings=None, now=lambda: float(NOW)):
    db, cfg = paths
    rc = cli.main([*args, "--db", str(db), "--config", str(cfg)], source=source,
                  holdings=holdings, now=now)
    captured = capsys.readouterr()
    lines = captured.out.strip().splitlines()
    assert len(lines) == 1
    return rc, json.loads(lines[0])


def _seed_universe(paths, capsys):
    holdings = FakeHoldingsSource(ndx=["AAPL"], etfs={"XLK": [("MSFT", 0.5)]})
    return run(paths, capsys, "universe", "refresh", holdings=holdings)


def test_universe_refresh_summary(paths, capsys):
    rc, js = _seed_universe(paths, capsys)
    assert rc == 0 and js["status"] == "ok" and js["command"] == "universe refresh"
    assert {"AAPL", "MSFT", "SPY", "QQQ", "XLK"} <= set(js["new_symbols"])
    assert set(js) == KEYS


def test_daily_prints_single_json_line(paths, capsys):
    _seed_universe(paths, capsys)
    src = FakePriceSource(bars={("SPY", "1d"): _bars()})
    rc, js = run(paths, capsys, "daily", source=src)
    assert rc == 0
    assert set(js) == KEYS
    assert js["status"] == "ok" and js["command"] == "daily"
    assert js["symbols_processed"] == 5 and js["rows_inserted"] == 3
    assert js["warning"] is False and js["failure_streak_days"] == 0
    assert js["started_at"].endswith("Z")


def test_fresh_db_without_universe_is_ok(paths, capsys):
    rc, js = run(paths, capsys, "update", source=FakePriceSource())
    assert rc == 0 and js["status"] == "ok" and js["symbols_processed"] == 0


def test_backfill_symbols_option(paths, capsys):
    src = FakePriceSource(bars={("SPY", "1d"): _bars()})
    rc, js = run(paths, capsys, "backfill", "--symbols", "SPY,TQQQ", source=src)
    assert rc == 0 and js["symbols_processed"] == 2
    assert {c[1] for c in src.calls if c[0] == "fetch_actions"} == {"SPY", "TQQQ"}


def test_validate_reports_issues_by_kind(paths, capsys):
    db, _ = paths
    run(paths, capsys, "update", source=FakePriceSource())
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO symbols(symbol, kind, first_seen) VALUES('SPY','etf','2027-01-01')")
    day = 86400
    ts = (NOW // day - 3) * day
    conn.execute("INSERT INTO bars VALUES('SPY','1d',?,10,9,11,10,100,10,1)", (ts,))
    conn.commit()
    conn.close()
    rc, js = run(paths, capsys, "validate")
    assert rc == 0 and js["quality_issues"] >= 1
    assert js["issues_by_kind"]["bad_ohlc"] == 1
    assert sum(js["issues_by_kind"].values()) == js["quality_issues"]


def test_locked_returns_3_and_records_skip(paths, capsys):
    db, _ = paths
    with single_instance(db.parent / (db.name + ".lock")):
        rc, js = run(paths, capsys, "daily", source=FakePriceSource())
    assert rc == 3 and js["status"] == "skipped_locked"
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT status FROM runs").fetchall() == [("skipped_locked",)]


def test_crash_records_error_and_releases_lock(paths, capsys, monkeypatch):
    _seed_universe(paths, capsys)

    def boom(*a, **k):
        raise RuntimeError("kaboom")

    monkeypatch.setattr("mktdata.cli.collect", boom)
    rc, js = run(paths, capsys, "daily", source=FakePriceSource())
    assert rc == 1 and js["status"] == "error"
    conn = sqlite3.connect(paths[0])
    row = conn.execute("SELECT status, error FROM runs WHERE command='daily'").fetchone()
    assert row[0] == "error" and "kaboom" in row[1]
    assert js["errors"]["_run"] == "RuntimeError: kaboom"
    monkeypatch.undo()
    rc, js = run(paths, capsys, "daily", source=FakePriceSource())
    assert rc == 0


def test_all_symbols_failed_is_error(paths, capsys):
    _seed_universe(paths, capsys)
    src = FakePriceSource(fail={"AAPL", "MSFT", "SPY", "QQQ", "XLK"})
    rc, js = run(paths, capsys, "daily", source=src)
    assert rc == 1 and js["status"] == "error"
    assert set(js["errors"]) == {"AAPL", "MSFT", "SPY", "QQQ", "XLK"}


def test_partial_failure_is_ok(paths, capsys):
    _seed_universe(paths, capsys)
    rc, js = run(paths, capsys, "daily", source=FakePriceSource(fail={"AAPL"}))
    assert rc == 0 and js["status"] == "ok" and list(js["errors"]) == ["AAPL"]


def test_failure_streak_in_summary(paths, capsys):
    _seed_universe(paths, capsys)
    conn = sqlite3.connect(paths[0])
    for d in (1, 2, 3):
        conn.execute("INSERT INTO runs(command, started_at, status) VALUES('daily',?,'error')",
                     (NOW - d * 86400,))
    conn.commit()
    conn.close()
    rc, js = run(paths, capsys, "daily",
                 source=FakePriceSource(fail={"AAPL", "MSFT", "SPY", "QQQ", "XLK"}))
    assert rc == 1
    assert js["failure_streak_days"] == 4 and js["warning"] is True


def test_db_env_var_respected(paths, capsys, monkeypatch, tmp_path):
    env_db = tmp_path / "env" / "e.db"
    monkeypatch.setenv("MKTDATA_DB", str(env_db))
    rc, _ = run(paths, capsys, "update", source=FakePriceSource())
    assert rc == 0 and env_db.exists() and not paths[0].exists()


def _assert_error_summary(rc, js):
    assert rc == 1 and js["status"] == "error" and set(js) == KEYS
    assert js["errors"]["_run"]
    assert js["warning"] is False and js["issues_by_kind"] == {}


def test_missing_config_still_emits_json(paths, capsys):
    db, _ = paths
    rc = cli.main(["update", "--db", str(db), "--config", str(db.parent / "nope.toml")],
                  source=FakePriceSource(), now=lambda: float(NOW))
    js = json.loads(capsys.readouterr().out.strip())
    _assert_error_summary(rc, js)
    assert js["errors"]["_run"].startswith("FileNotFoundError")


def test_unwritable_db_still_emits_json(paths, capsys, tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    rc, js = run((blocker / "sub" / "m.db", paths[1]), capsys, "update", source=FakePriceSource())
    _assert_error_summary(rc, js)


def test_universe_options_before_subcommand_respected(paths, capsys):
    db, cfg = paths
    rc = cli.main(["universe", "--db", str(db), "--config", str(cfg), "refresh"],
                  holdings=FakeHoldingsSource(ndx=["AAPL"], etfs={"XLK": [("MSFT", 0.5)]}), now=lambda: float(NOW))
    js = json.loads(capsys.readouterr().out.strip())
    assert rc == 0 and db.exists() and "AAPL" in js["new_symbols"]


def test_keyboard_interrupt_marks_run_and_emits_json(paths, capsys, monkeypatch):
    def interrupted(*a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr("mktdata.cli.collect", interrupted)
    with pytest.raises(KeyboardInterrupt):
        cli.main(["update", "--db", str(paths[0]), "--config", str(paths[1])],
                 source=FakePriceSource(), now=lambda: float(NOW))
    js = json.loads(capsys.readouterr().out.strip())
    assert js["status"] == "error" and "KeyboardInterrupt" in js["errors"]["_run"]
    row = sqlite3.connect(paths[0]).execute("SELECT status FROM runs").fetchone()
    assert row == ("error",)


def test_library_prints_do_not_corrupt_stdout(paths, capsys):
    src = FakePriceSource(on_fetch=lambda s, i: print("noise from library"))
    rc, js = run(paths, capsys, "backfill", "--symbols", "SPY", source=src)
    assert rc == 0 and js["status"] == "ok"


def test_universe_refresh_ndx_failure_is_error(paths, capsys):
    holdings = FakeHoldingsSource(ndx=["AAPL"], etfs={"XLK": [("MSFT", 0.5)]}, fail={"NDX"})
    rc, js = run(paths, capsys, "universe", "refresh", holdings=holdings)
    assert rc == 1 and js["status"] == "error" and "NDX" in js["errors"]


def test_universe_refresh_all_sectors_failed_is_error(paths, capsys):
    holdings = FakeHoldingsSource(ndx=["AAPL"], etfs={}, fail={"XLK"})
    rc, js = run(paths, capsys, "universe", "refresh", holdings=holdings)
    assert rc == 1 and js["status"] == "error" and list(js["errors"]) == ["XLK"]


def test_universe_refresh_partial_sector_failure_is_ok(paths, capsys):
    db, cfg = paths
    cfg.write_text(cfg.read_text().replace('["XLK"]', '["XLK", "XLE"]'))
    holdings = FakeHoldingsSource(ndx=["AAPL"], etfs={"XLK": [("MSFT", 0.5)]}, fail={"XLE"})
    rc, js = run(paths, capsys, "universe", "refresh", holdings=holdings)
    assert rc == 0 and js["status"] == "ok" and list(js["errors"]) == ["XLE"]


def test_more_than_half_symbols_failed_is_error(paths, capsys):
    _seed_universe(paths, capsys)  # 5 symbols
    rc, js = run(paths, capsys, "daily", source=FakePriceSource(fail={"AAPL", "MSFT", "SPY"}))
    assert rc == 1 and js["status"] == "error" and js["symbols_processed"] == 2


def test_exactly_half_symbols_failed_is_ok(paths, capsys):
    _seed_universe(paths, capsys)
    rc, js = run(paths, capsys, "update", "--symbols", "AAPL,MSFT",
                 source=FakePriceSource(fail={"AAPL"}))
    assert rc == 0 and js["status"] == "ok"


def test_daily_limits_missing_day_window_validate_does_not(paths, capsys, monkeypatch):
    seen = []
    real = cli.run_checks

    def spy(*a, **kw):
        seen.append(kw.get("missing_day_sessions", "unset"))
        return real(*a, **kw)

    monkeypatch.setattr(cli, "run_checks", spy)
    _seed_universe(paths, capsys)
    run(paths, capsys, "daily", source=FakePriceSource())
    run(paths, capsys, "validate")
    assert seen == [30, None]
