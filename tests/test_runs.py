from mktdata.db import connect_writer
from mktdata.runs import failure_streak_days, finish_run, start_run

DAY = 86400
D1 = 1_700_000_000 // DAY * DAY  # a UTC midnight


def _insert(conn, command, started_at, status):
    conn.execute(
        "INSERT INTO runs(command, started_at, finished_at, status) VALUES (?,?,?,?)",
        (command, started_at, started_at + 1, status))


def _seed(conn, items, command="update"):
    for day, offset, status in items:
        _insert(conn, command, D1 + day * DAY + offset, status)


def test_start_and_finish_run(tmp_path):
    conn = connect_writer(tmp_path / "m.db")
    rid = start_run(conn, "update", 100)
    row = conn.execute("SELECT command, started_at, finished_at, status FROM runs WHERE run_id=?", (rid,)).fetchone()
    assert row == ("update", 100, None, "running")
    finish_run(conn, rid, "error", 160, symbols_processed=3, rows_inserted=5,
               rows_revised=1, issues=2, error="bad")
    row = conn.execute(
        "SELECT finished_at, status, symbols_processed, rows_inserted, rows_revised, issues, error"
        " FROM runs WHERE run_id=?", (rid,)).fetchone()
    assert row == (160, "error", 3, 5, 1, 2, "bad")
    conn.close()


def test_failure_streak_counts_days(tmp_path):
    conn = connect_writer(tmp_path / "m.db")
    assert failure_streak_days(conn, "update") == 0
    _seed(conn, [(0, 10, "ok"), (1, 10, "error"), (2, 10, "error"),
                 (2, 500, "error"), (3, 10, "skipped_locked")])
    _seed(conn, [(3, 10, "ok")], command="backfill")  # other command ignored
    assert failure_streak_days(conn, "update") == 3
    _seed(conn, [(3, 20, "error"), (3, 30, "ok")])
    assert failure_streak_days(conn, "update") == 0
    conn.close()


def test_failure_streak_stops_at_day_with_ok(tmp_path):
    conn = connect_writer(tmp_path / "m.db")
    _seed(conn, [(0, 10, "error"), (1, 10, "error"), (1, 99, "ok"), (2, 10, "error")])
    assert failure_streak_days(conn, "update") == 1
    conn.close()
