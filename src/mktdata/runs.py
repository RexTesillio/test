"""Run log in the `runs` table and consecutive-failure-day counting."""
from __future__ import annotations

import sqlite3

from mktdata.db import transaction


def start_run(conn: sqlite3.Connection, command: str, now: int) -> int:
    with transaction(conn):
        cur = conn.execute(
            "INSERT INTO runs(command, started_at, status) VALUES (?, ?, 'running')",
            (command, now))
        return int(cur.lastrowid)


def finish_run(conn: sqlite3.Connection, run_id: int, status: str, now: int, *,
               symbols_processed: int = 0, rows_inserted: int = 0,
               rows_revised: int = 0, issues: int = 0,
               error: str | None = None) -> None:
    with transaction(conn):
        conn.execute(
            "UPDATE runs SET finished_at=?, status=?, symbols_processed=?, rows_inserted=?,"
            " rows_revised=?, issues=?, error=? WHERE run_id=?",
            (now, status, symbols_processed, rows_inserted, rows_revised, issues,
             error, run_id))


def failure_streak_days(conn: sqlite3.Connection, command: str) -> int:
    """Distinct UTC dates, newest backwards, with no 'ok' run; stops at a date having one."""
    rows = conn.execute(
        "SELECT date(started_at, 'unixepoch') AS d, MAX(status = 'ok') FROM runs"
        " WHERE command=? GROUP BY d ORDER BY d DESC", (command,)).fetchall()
    streak = 0
    for _, has_ok in rows:
        if has_ok:
            break
        streak += 1
    return streak
