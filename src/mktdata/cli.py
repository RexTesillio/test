"""Command line entry point: one JSON summary line on stdout, logs on stderr."""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from collections import Counter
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


def _iso(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", default=None, help="SQLite path (env MKTDATA_DB wins)")
    common.add_argument("--config", default=DEFAULT_CONFIG)
    p = argparse.ArgumentParser(prog="mktdata")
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
        out["status"] = "ok"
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
        out["status"] = "error" if symbols and res.symbols_processed == 0 else "ok"

    if command in ("validate", "daily"):
        issues = run_checks(conn, run_id, today=today)
        out["quality_issues"] = len(issues)
        out["issues_by_kind"] = dict(Counter(i.kind for i in issues))
        out.setdefault("status", "ok")


def main(argv: list[str] | None = None, *, source: PriceSource | None = None,
         holdings: HoldingsSource | None = None,
         now: Callable[[], float] = time.time) -> int:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(message)s")
    args = _build_parser().parse_args(argv)
    command = f"{args.command} {args.action}" if args.command == "universe" else args.command
    db_path = Path(os.environ.get("MKTDATA_DB") or args.db or DEFAULT_DB)
    cfg = load_universe_config(Path(args.config))
    conn = connect_writer(db_path)

    started = int(now())
    out: dict = {
        "symbols_processed": 0, "rows_inserted": 0, "rows_revised": 0,
        "quality_issues": 0, "issues_by_kind": {}, "errors": {}, "inactivated": [],
        "new_symbols": [],
    }
    status = "error"
    error: str | None = None
    try:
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
        except AlreadyRunning:
            log.error("another %s is running (lock held)", command)
            status = "skipped_locked"
            run_id = start_run(conn, command, started)
            finish_run(conn, run_id, status, int(now()))
        out.pop("status", None)
        if error is not None:
            out["errors"] = {**out["errors"], "_run": error}
        finished = int(now())
        streak = failure_streak_days(conn, command)
    finally:
        conn.close()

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
    print(json.dumps(summary, ensure_ascii=False), flush=True)
    return EXIT_CODES[status]
