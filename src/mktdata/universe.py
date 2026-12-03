"""Symbol universe: snapshots, target list, inactivity tracking, aliases."""
from __future__ import annotations

import sqlite3

from .config import UniverseConfig
from .db import transaction
from .holdings import HoldingsSource


def _add_symbol(conn: sqlite3.Connection, symbol: str, kind: str, today: str) -> bool:
    cur = conn.execute(
        "INSERT OR IGNORE INTO symbols(symbol, kind, first_seen) VALUES(?,?,?)",
        (symbol, kind, today))
    return cur.rowcount > 0


def refresh_universe(conn: sqlite3.Connection, cfg: UniverseConfig, holdings: HoldingsSource,
                     today: str, now: int) -> dict:
    errors: dict[str, str] = {}

    # Network first, no transaction open.
    ndx: list[str] | None = None
    try:
        ndx = holdings.nasdaq100()
        if not ndx:
            ndx = None
            errors["NDX"] = "ValueError: empty result (snapshot left untouched)"
    except Exception as e:  # noqa: BLE001 - one failing source must not stop the others
        errors["NDX"] = f"{type(e).__name__}: {e}"
    sector: dict[str, list[tuple[str, float]]] = {}
    for etf in cfg.sector_etfs:
        try:
            rows = holdings.etf_holdings(etf)
            if not rows:
                errors[etf] = "ValueError: empty result (snapshot left untouched)"
            else:
                sector[etf] = rows
        except Exception as e:  # noqa: BLE001
            errors[etf] = f"{type(e).__name__}: {e}"

    new_symbols: list[str] = []
    top_symbols: set[str] = set()

    if ndx is not None:
        with transaction(conn):
            conn.execute("DELETE FROM universe_snapshots WHERE snapshot_date=? AND source='NDX'",
                         (today,))
            conn.executemany(
                "INSERT OR IGNORE INTO universe_snapshots VALUES(?,?,?,NULL)",
                [(today, "NDX", s) for s in ndx])
            for s in ndx:
                if _add_symbol(conn, s, "stock", today):
                    new_symbols.append(s)

    for etf, rows in sector.items():
        with transaction(conn):
            conn.execute("DELETE FROM universe_snapshots WHERE snapshot_date=? AND source=?",
                         (today, etf))
            conn.executemany(
                "INSERT OR IGNORE INTO universe_snapshots VALUES(?,?,?,?)",
                [(today, etf, s, w) for s, w in rows])
            for s, _ in rows[:cfg.top_n]:
                top_symbols.add(s)
                if _add_symbol(conn, s, "stock", today):
                    new_symbols.append(s)

    with transaction(conn):
        for etf in cfg.etfs:
            if _add_symbol(conn, etf, "etf", today):
                new_symbols.append(etf)

    return {"ndx": len(ndx) if ndx is not None else 0,
            "sector_symbols": len(top_symbols),
            "new_symbols": new_symbols,
            "errors": errors}


def target_symbols(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT symbol FROM symbols WHERE status='active' AND alias_of IS NULL ORDER BY symbol")
    return [r[0] for r in rows]


def record_fetch_result(conn: sqlite3.Connection, symbol: str, empty: bool,
                        threshold: int) -> bool:
    with transaction(conn):
        if not empty:
            conn.execute("UPDATE symbols SET empty_streak=0 WHERE symbol=?", (symbol,))
            return False
        conn.execute("UPDATE symbols SET empty_streak=empty_streak+1 WHERE symbol=?", (symbol,))
        row = conn.execute("SELECT empty_streak FROM symbols WHERE symbol=?", (symbol,)).fetchone()
        if row is not None and row[0] >= threshold:
            conn.execute("UPDATE symbols SET status='inactive' WHERE symbol=?", (symbol,))
            return True
        return False


def apply_aliases(conn: sqlite3.Connection, aliases: dict[str, str]) -> None:
    if not aliases:
        return
    with transaction(conn):
        for old, new in aliases.items():
            row = conn.execute("SELECT kind, first_seen FROM symbols WHERE symbol=?",
                               (old,)).fetchone()
            conn.execute(
                "INSERT OR IGNORE INTO symbols(symbol, kind, first_seen) VALUES(?,?,?)",
                (new, row[0] if row else "stock", row[1] if row else "1970-01-01"))
            if row is not None:
                conn.execute("UPDATE symbols SET alias_of=? WHERE symbol=?", (new, old))
