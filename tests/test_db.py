import sqlite3
import subprocess
import sys
import textwrap
import time

import pytest

from mktdata.db import connect_readonly, connect_writer, transaction

TABLES = {
    "symbols", "bars", "bar_revisions", "corporate_actions",
    "universe_snapshots", "runs", "quality_issues",
}

INSERT_BAR = "INSERT INTO bars VALUES (?,?,?,?,?,?,?,?,?,?)"


def _bar(i):
    return ("AAA", "1d", i, 1.0, 2.0, 0.5, 1.5, 100, 1.5, 0)


def test_writer_enables_wal(tmp_path):
    conn = connect_writer(tmp_path / "sub" / "market.db")
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    names = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    assert TABLES <= names
    conn.close()


def test_readonly_cannot_write(tmp_path):
    p = tmp_path / "m.db"
    connect_writer(p).close()
    ro = connect_readonly(p)
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        ro.execute("INSERT INTO symbols(symbol, kind, first_seen) VALUES ('A','stock','2020-01-01')")
    ro.close()


def test_readonly_path_with_special_characters(tmp_path):
    d = tmp_path / "my data #1 100%?x"
    p = d / "m.db"
    connect_writer(p).close()
    ro = connect_readonly(p)
    assert ro.execute("SELECT COUNT(*) FROM symbols").fetchone()[0] == 0
    ro.close()


def test_writer_raises_if_wal_not_enabled(tmp_path, monkeypatch):
    class Conn:
        def execute(self, sql):
            class R:
                def fetchone(self):
                    return ("delete",)
            return R()

        def close(self):
            pass

    monkeypatch.setattr("mktdata.db.sqlite3.connect", lambda *a, **k: Conn())
    with pytest.raises(RuntimeError, match="WAL"):
        connect_writer(tmp_path / "x.db")


def test_readonly_missing_file_raises(tmp_path):
    p = tmp_path / "nope.db"
    with pytest.raises(FileNotFoundError):
        connect_readonly(p)
    assert not p.exists()


def test_transaction_rolls_back_on_error(tmp_path):
    conn = connect_writer(tmp_path / "m.db")
    with pytest.raises(RuntimeError):
        with transaction(conn):
            conn.execute(INSERT_BAR, _bar(1))
            raise RuntimeError("boom")
    assert conn.execute("SELECT count(*) FROM bars").fetchone()[0] == 0
    conn.close()


READER = textwrap.dedent("""
    import sys, time
    from pathlib import Path
    from mktdata.db import connect_readonly
    conn = connect_readonly(Path(sys.argv[1]))
    print("ready", flush=True)
    deadline = time.monotonic() + 0.5
    n = 0
    while time.monotonic() < deadline:
        conn.execute("SELECT count(*) FROM bars").fetchone()
        n += 1
    print(n)
""")


def test_reader_not_blocked_by_writer(tmp_path):
    p = tmp_path / "m.db"
    w = connect_writer(p)
    with transaction(w):
        for i in range(1000):
            w.execute(INSERT_BAR, _bar(i))
        # reader process runs while the write transaction is still open
        proc = subprocess.run(
            [sys.executable, "-c", READER, str(p)],
            capture_output=True, text=True, timeout=20,
        )
        assert proc.returncode == 0, proc.stderr
        assert int(proc.stdout.split()[-1]) > 0
    assert w.execute("SELECT count(*) FROM bars").fetchone()[0] == 1000
    w.close()


HOLDER = textwrap.dedent("""
    import sys
    from pathlib import Path
    from mktdata.db import connect_readonly
    conn = connect_readonly(Path(sys.argv[1]))
    conn.execute("BEGIN")
    conn.execute("SELECT count(*) FROM bars").fetchone()
    print("ready", flush=True)
    sys.stdin.readline()  # hold the read transaction open until told to stop
    conn.execute("COMMIT")
""")


def test_writer_not_blocked_by_long_reader(tmp_path):
    p = tmp_path / "m.db"
    w = connect_writer(p)
    proc = subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(p)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )
    try:
        assert proc.stdout.readline().strip() == "ready"
        t0 = time.monotonic()
        with transaction(w):
            for i in range(1000):
                w.execute(INSERT_BAR, _bar(i))
        assert time.monotonic() - t0 < 5  # far below busy_timeout
        assert w.execute("SELECT count(*) FROM bars").fetchone()[0] == 1000
    finally:
        proc.communicate("\n", timeout=20)
    assert proc.returncode == 0
    w.close()
