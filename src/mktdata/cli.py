"""Command line entry point: one JSON summary line on stdout, logs on stderr."""
from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import time
from collections import Counter
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from mktdata.collect import collect
from mktdata.config import load_universe_config
from mktdata.db import connect_writer
from mktdata.holdings import HoldingsSource, WebHoldingsSource
from mktdata.lock import AlreadyRunning, single_instance
from mktdata.quality import run_checks
from mktdata.runs import failure_streak_days, finish_run, start_run
from mktdata.source import PriceSource, YFinanceSource
from mktdata.universe import apply_aliases, refresh_universe, target_symbols

log = logging.getLogger("mktdata")

DEFAULT_DB = "data/market.db"
DEFAULT_CONFIG = "config/universe.toml"
EXIT_CODES = {"ok": 0, "error": 1, "skipped_locked": 3}
WARNING_STREAK = 3
MAX_FAILED_FRACTION = 0.5  # R7: more than half the requested symbols failed -> error
DAILY_MISSING_DAY_SESSIONS = 30  # R8: daily checks missing_day over the last 30 sessions


def _iso(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    # SUPPRESS: an option given at one parser level must not be overwritten by another level's default.
    common.add_argument("--db", default=argparse.SUPPRESS,
                        help="SQLite path (env MKTDATA_DB wins)")
    common.add_argument("--config", default=argparse.SUPPRESS)
    p = argparse.ArgumentParser(prog="mktdata")
    p.set_defaults(db=None, config=DEFAULT_CONFIG)
    sub = p.add_subparsers(dest="command", required=True)
    uni = sub.add_parser("universe", parents=[common])
    uni_sub = uni.add_subparsers(dest="action", required=True)
    uni_sub.add_parser("refresh", parents=[common])
    for name in ("backfill", "update"):
        sp = sub.add_parser(name, parents=[common])
        sp.add_argument("--symbols", default=None, help="comma-separated symbols")
    sub.add_parser("validate", parents=[common])
    sub.add_parser("daily", parents=[common])
    return p


def _symbols(args, conn) -> list[str]:
    if getattr(args, "symbols", None):
        return [s.strip() for s in args.symbols.split(",") if s.strip()]
    return target_symbols(conn)


def _work(command: str, args, conn, cfg, source: PriceSource | None,
          holdings: HoldingsSource | None, now: Callable[[], float], run_id: int,
          out: dict) -> None:
    """Fill `out` (summary fields) in place so partial progress survives a crash."""
    today = datetime.fromtimestamp(int(now()), tz=timezone.utc).date()
    if command == "universe refresh":
        res = refresh_universe(conn, cfg, holdings or WebHoldingsSource(),
                               today.isoformat(), int(now()))
        out["new_symbols"] = list(res["new_symbols"])
        out["errors"] = dict(res["errors"])
        failed_etfs = [e for e in cfg.sector_etfs if e in out["errors"]]
        all_sectors_failed = bool(cfg.sector_etfs) and len(failed_etfs) == len(cfg.sector_etfs)
        out["status"] = "error" if "NDX" in out["errors"] or all_sectors_failed else "ok"
        return

    if command in ("backfill", "update", "daily"):
        mode = "backfill" if command == "backfill" else "update"
        apply_aliases(conn, cfg.aliases)
        symbols = _symbols(args, conn)
        res = collect(conn, source or YFinanceSource(), symbols, mode, run_id,
                      int(now()), cfg.inactive_after_empty)
        out["symbols_processed"] = res.symbols_processed
        out["rows_inserted"] = res.rows_inserted
        out["rows_revised"] = res.rows_revised
        out["errors"] = dict(res.errors)
        out["inactivated"] = list(res.inactivated)
        failed = len(res.errors)
        out["status"] = ("error" if symbols and (res.symbols_processed == 0
                                                 or failed / len(symbols) > MAX_FAILED_FRACTION)
                         else "ok")

    if command in ("validate", "daily"):
        issues = run_checks(conn, run_id, today=today,
                            missing_day_sessions=(DAILY_MISSING_DAY_SESSIONS
                                                  if command == "daily" else None))
        out["quality_issues"] = len(issues)
        out["issues_by_kind"] = dict(Counter(i.kind for i in issues))
        out.setdefault("status", "ok")


def _on_sigterm(signum, frame):  # noqa: ARG001
    raise SystemExit(128 + signum)


def main(argv: list[str] | None = None, *, source: PriceSource | None = None,
         holdings: HoldingsSource | None = None,
         now: Callable[[], float] = time.time) -> int:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(message)s")
    args = _build_parser().parse_args(argv)
    command = f"{args.command} {args.action}" if args.command == "universe" else args.command
    real_stdout = sys.stdout
    try:
        old_handler = signal.signal(signal.SIGTERM, _on_sigterm)
    except ValueError:  # not the main thread
        old_handler = None

    started = int(now())
    out: dict = {
        "symbols_processed": 0, "rows_inserted": 0, "rows_revised": 0,
        "quality_issues": 0, "issues_by_kind": {}, "errors": {}, "inactivated": [],
        "new_symbols": [],
    }
    status = "error"
    error: str | None = None
    fatal: BaseException | None = None
    run_id: int | None = None
    finished_row = False
    streak = 0
    conn = None
    try:
        with redirect_stdout(sys.stderr):  # library prints must not corrupt the JSON line
            db_path = Path(os.environ.get("MKTDATA_DB") or args.db or DEFAULT_DB)
            cfg = load_universe_config(Path(args.config))
            conn = connect_writer(db_path)
            try:
                with single_instance(Path(str(db_path) + ".lock")):
                    run_id = start_run(conn, command, started)
                    try:
                        _work(command, args, conn, cfg, source, holdings, now, run_id, out)
                        status = out.pop("status", "ok")
                    except Exception as e:  # noqa: BLE001 - recorded, then reported as error
                        log.exception("%s failed", command)
                        status, error = "error", f"{type(e).__name__}: {e}"
                    finish_run(conn, run_id, status, int(now()),
                               symbols_processed=out["symbols_processed"],
                               rows_inserted=out["rows_inserted"],
                               rows_revised=out["rows_revised"],
                               issues=out["quality_issues"], error=error)
                    finished_row = True
            except AlreadyRunning:
                log.error("another %s is running (lock held)", command)
                status = "skipped_locked"
                run_id = start_run(conn, command, started)
                finish_run(conn, run_id, status, int(now()))
                finished_row = True
            streak = failure_streak_days(conn, command)
    except BaseException as e:  # noqa: BLE001 - every outcome must still emit one JSON line
        fatal = e
        log.error("%s aborted: %s: %s", command, type(e).__name__, e)
        status, error = "error", f"{type(e).__name__}: {e}"
        if conn is not None:
            try:
                if run_id is not None and not finished_row:
                    finish_run(conn, run_id, status, int(now()),
                               symbols_processed=out["symbols_processed"],
                               rows_inserted=out["rows_inserted"],
                               rows_revised=out["rows_revised"],
                               issues=out["quality_issues"], error=error)
                streak = failure_streak_days(conn, command)
            except Exception:  # noqa: BLE001
                log.exception("could not record failure")
    finally:
        if conn is not None:
            conn.close()
        if old_handler is not None:
            signal.signal(signal.SIGTERM, old_handler)

    out.pop("status", None)
    if error is not None:
        out["errors"] = {**out["errors"], "_run": error}
    finished = int(now())
    summary = {
        "command": command, "status": status, "run_id": run_id,
        "started_at": _iso(started), "finished_at": _iso(finished),
        "duration_s": finished - started,
        "symbols_processed": out["symbols_processed"], "rows_inserted": out["rows_inserted"],
        "rows_revised": out["rows_revised"], "quality_issues": out["quality_issues"],
        "issues_by_kind": out["issues_by_kind"], "errors": out["errors"],
        "inactivated": out["inactivated"], "new_symbols": out["new_symbols"],
        "failure_streak_days": streak, "warning": streak >= WARNING_STREAK,
    }
    print(json.dumps(summary, ensure_ascii=False), file=real_stdout, flush=True)
    if fatal is not None and not isinstance(fatal, Exception):
        raise fatal
    return EXIT_CODES[status]
