"""v2.7: each log is parsed in a child process.

- isolate.process_file_isolated returns what process_file returns
- a parse that raises comes back as ParseError with the old 'Type: message'
- a child that dies (signal, os._exit) or hangs comes back as ParseCrashed,
  and the parent process is fine
- watcher.error_message words both; the orphan sweep re-queues only logs a
  restart left 'parsing', and stays above the parse timeout
"""

from __future__ import annotations

import glob
import os
import signal
import time

import pytest

from arrow_parser import db, isolate
from arrow_parser.pipeline import process_file
import watcher

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(os.path.dirname(HERE))
# Same fixture set and skip rule as test_v25_fc_uid.py (fixtures/ is gitignored).
FIXTURE_DIR = os.path.join(REPO_ROOT, "fixtures", "nas-logs")
FIXTURES = sorted(p for p in glob.glob(os.path.join(FIXTURE_DIR, "**", "*"), recursive=True)
                  if p.lower().endswith(".bin"))
needs_fixtures = pytest.mark.skipif(
    not FIXTURES, reason="fixtures/nas-logs (gitignored) not present on this machine")


# Module-level targets: spawn pickles them by reference, so the child can
# import them from this module.
def boom(path, out_dir, cells, verify):
    raise ValueError("bad FMT")


def segfault(path, out_dir, cells, verify):
    os.kill(os.getpid(), signal.SIGSEGV)


def hard_exit(path, out_dir, cells, verify):
    os._exit(3)


def hang(path, out_dir, cells, verify):
    time.sleep(60)


def small_fixture() -> str:
    return min(FIXTURES, key=os.path.getsize)


@needs_fixtures
def test_isolated_matches_in_process(tmp_path):
    path = small_fixture()
    direct = process_file(path, out_dir=str(tmp_path / "direct"), cells=14)
    isolated = isolate.process_file_isolated(path, out_dir=str(tmp_path / "iso"), cells=14)
    for key in ("duration_s", "fc_uid", "fc_board"):
        assert isolated["summary"].get(key) == direct["summary"].get(key)
    assert isolated["summary"]["battery"] == direct["summary"]["battery"]
    assert os.path.exists(isolated["sanitized_path"])
    assert not os.path.exists(os.path.join(str(tmp_path / "iso"), isolate.RESULT_NAME))


def test_raise_in_child_is_parse_error(tmp_path):
    with pytest.raises(isolate.ParseError) as ei:
        isolate.process_file_isolated("x.bin", str(tmp_path), target=boom)
    assert str(ei.value) == "ValueError: bad FMT"
    assert "ValueError" in ei.value.child_traceback
    assert watcher.error_message(ei.value) == "ValueError: bad FMT"


@pytest.mark.parametrize("target,expect", [(segfault, "signal 11"), (hard_exit, "exit code 3")])
def test_child_death_is_parse_crashed(tmp_path, target, expect):
    with pytest.raises(isolate.ParseCrashed) as ei:
        isolate.process_file_isolated("x.bin", str(tmp_path), target=target)
    assert expect in str(ei.value)
    msg = watcher.error_message(ei.value)
    assert msg.startswith("the parser crashed on this file") and "ParseCrashed" not in msg


def test_hang_is_stopped(tmp_path):
    t0 = time.monotonic()
    with pytest.raises(isolate.ParseCrashed) as ei:
        isolate.process_file_isolated("x.bin", str(tmp_path), target=hang, timeout_s=1)
    assert "took longer than 1 s" in str(ei.value)
    assert time.monotonic() - t0 < 20


def test_orphan_minutes_stays_above_the_parse_timeout(monkeypatch):
    monkeypatch.setenv("ORPHAN_MINUTES", "1")
    assert watcher.orphan_minutes() * 60 > isolate.DEFAULT_TIMEOUT_S
    monkeypatch.setenv("ORPHAN_MINUTES", "600")
    assert watcher.orphan_minutes() == 600


class _Cur:
    def __init__(self, conn):
        self.conn = conn

    def execute(self, sql, params=None):
        self.conn.executed.append((sql, params))

    def fetchall(self):
        return [("log-a",), ("log-b",)]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _Conn:
    def __init__(self):
        self.executed = []
        self.commits = 0
        self.rollbacks = 0

    def cursor(self):
        return _Cur(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


def test_requeue_orphans_sql():
    conn = _Conn()
    assert db.requeue_orphans(conn, 30) == ["log-a", "log-b"]
    [(sql, params)] = conn.executed
    assert "status='parsing'" in sql and "SET status='uploaded'" in sql
    assert "updated_at < now() - make_interval(mins => %s)" in sql
    assert params == (30,) and conn.commits == 1


def test_watcher_sweep_is_best_effort(monkeypatch):
    def fail(conn, minutes):
        raise RuntimeError("db down")
    monkeypatch.setattr(db, "requeue_orphans", fail)
    conn = _Conn()
    watcher.requeue_orphans(conn)  # must not raise
    assert conn.rollbacks == 1
