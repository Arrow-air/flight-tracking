"""v2.5: flight controller ID from the log's board line.

Covers:
- fc.board_line: the board-line pattern, uppercasing, what doesn't match.
- parse_log: fc_uid / fc_board from the first board line only (synthetic
  DataFlash logs read through pymavlink, plus a real fixture).
- db.write_results: fc_uid / fc_board / the warning land on flight_logs after
  migration 20261211120000, and nothing new is sent before it.
- db.fc_mismatch + watcher.fc_warning: the warning for a log whose flight
  controller is linked to another aircraft; read-only, best effort.
- Storage.download_head: Range header, and never more than max_bytes even if
  the server ignores the Range.
- backfill_fc.py: the log pass, --suggest and --apply-aircraft decisions.
- The migration defines what the code sends.

Fixture-dependent tests skip cleanly when fixtures/ (gitignored) is absent.
"""

from __future__ import annotations

import os
import struct
import sys
from datetime import datetime, timedelta, timezone

import pytest

from arrow_parser import db, fc
from arrow_parser import storage as storage_mod
from arrow_parser.storage import ObjectMissingError, Storage
from arrow_parser.summary import parse_log

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import backfill_fc  # noqa: E402
import watcher  # noqa: E402

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
FIXTURES = os.path.join(REPO_ROOT, "fixtures", "nas-logs")
SMALL = os.path.join(FIXTURES, "00000021.BIN")
BIG = os.path.join(FIXTURES, "00000012.BIN")
MIGRATION = os.path.join(REPO_ROOT, "supabase", "migrations",
                         "20261211120000_v25_flight_controller_id.sql")
# Every fixture log comes from this one unit.
FIXTURE_UID = "003D004A 33335101 31313837"

needs_fixtures = pytest.mark.skipif(
    not (os.path.exists(SMALL) and os.path.exists(BIG)),
    reason="fixtures/nas-logs (gitignored) not present on this machine")


# ---------------------------------------------------------------------------
# tiny DataFlash logs: FMT for FMT and MSG, then MSG messages


MSG_TYPE = 91


def _fmt(type_id: int, name: str, fmt: str, cols: str, length: int) -> bytes:
    return (bytes([0xA3, 0x95, 0x80, type_id, length])
            + name.encode().ljust(4, b"\0")
            + fmt.encode().ljust(16, b"\0")
            + cols.encode().ljust(64, b"\0"))


def tiny_log(path, *texts: str) -> str:
    data = (_fmt(0x80, "FMT", "BBnNZ", "Type,Length,Name,Format,Columns", 89)
            + _fmt(MSG_TYPE, "MSG", "QZ", "TimeUS,Message", 75))
    for i, text in enumerate(texts):
        data += (bytes([0xA3, 0x95, MSG_TYPE]) + struct.pack("<Q", 1000 * (i + 1))
                 + text.encode().ljust(64, b"\0"))
    path.write_bytes(data)
    return str(path)


# ---------------------------------------------------------------------------
# board_line


@pytest.mark.parametrize("text,expected", [
    ("Pixhawk6C 003D004A 33335101 31313837", ("Pixhawk6C", FIXTURE_UID)),
    ("Pixhawk6C-arrow 00470043 33335105 33313737",
     ("Pixhawk6C-arrow", "00470043 33335105 33313737")),
    ("CubeOrange 003d004a 3333510b 31313837",
     ("CubeOrange", "003D004A 3333510B 31313837")),
])
def test_board_line_matches(text, expected):
    assert fc.board_line(text) == expected


@pytest.mark.parametrize("text", [
    None, "", "ArduCopter V4.6.3 (92b0cd78)", "ChibiOS: 88b84600",
    "Param space used: 1829/5376",
    "Pixhawk6C 003D004A 33335101",                 # two words
    "Pixhawk6C 003D004A 33335101 31313837 1234",   # four
    "Pixhawk6C 003D004A 33335101 3131383Z",        # not hex
    "Pixhawk6C 003D004A 33335101 313138370",       # nine digits
    "Pixhawk6C  003D004A 33335101 31313837",       # double space
    "Pixhawk6C 003D004A 33335101 31313837\n",      # trailing newline
    " 003D004A 33335101 31313837",                 # no board name
])
def test_board_line_rejects(text):
    assert fc.board_line(text) is None


def test_stored_form_matches_the_migration_check():
    _, uid = fc.board_line("x 003d004a 33335101 31313837")
    assert fc.FC_UID.fullmatch(uid)


def test_warning_text():
    assert fc.mismatch_warning(FIXTURE_UID, fc.aircraft_label("Q-0003", "Quiver 3")) == (
        "This log came from flight controller 003D004A 33335101 31313837, "
        "which is linked to Quiver 3 (Q-0003).")
    assert fc.aircraft_label("Q-0004", None) == "Q-0004"


# ---------------------------------------------------------------------------
# parse_log / board_from_log


def test_parse_log_takes_the_first_board_line(tmp_path):
    path = tiny_log(tmp_path / "two.bin",
                    "ArduCopter V4.6.3 (92b0cd78)",
                    "ChibiOS: 88b84600",
                    "Pixhawk6C 003d004a 33335101 31313837",
                    "Pixhawk6C-arrow 00470043 33335105 33313737")
    s = parse_log(path)["summary"]
    assert s["fc_uid"] == FIXTURE_UID
    assert s["fc_board"] == "Pixhawk6C"
    assert s["vehicle"] == "ArduCopter"
    assert fc.board_from_log(path) == ("Pixhawk6C", FIXTURE_UID)


def test_parse_log_without_board_line(tmp_path):
    path = tiny_log(tmp_path / "none.bin", "ArduCopter V4.6.3 (92b0cd78)",
                    "Frame: QUAD/X")
    s = parse_log(path)["summary"]
    assert s["fc_uid"] is None and s["fc_board"] is None
    assert fc.board_from_log(path) is None


def test_board_from_log_on_a_cut_head(tmp_path):
    full = tiny_log(tmp_path / "full.bin", "ArduCopter V4.6.3 (92b0cd78)",
                    "Pixhawk6C 003D004A 33335101 31313837", "Frame: QUAD/X")
    data = open(full, "rb").read()
    cut = tmp_path / "cut.bin"
    cut.write_bytes(data[:-30])  # last message cut short
    assert fc.board_from_log(str(cut)) == ("Pixhawk6C", FIXTURE_UID)


@needs_fixtures
def test_fixture_board_line():
    s = parse_log(SMALL)["summary"]
    assert (s["fc_board"], s["fc_uid"]) == ("Pixhawk6C", FIXTURE_UID)


@needs_fixtures
def test_fixture_two_mb_head(tmp_path):
    head = tmp_path / "head.bin"
    with open(BIG, "rb") as f:
        head.write_bytes(f.read(backfill_fc.HEAD_BYTES))
    assert fc.board_from_log(str(head)) == ("Pixhawk6C", FIXTURE_UID)


# ---------------------------------------------------------------------------
# db.write_results / db.fc_mismatch


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.rowcount = 1
        self._rows: list = []

    def execute(self, sql, params=None):
        if "information_schema.columns" in sql:
            self._rows = list(self.conn.columns.get(params[0], {}).items())
            return
        self.conn.executed.append((sql, params))
        if self.conn.fail_on and self.conn.fail_on in sql:
            raise RuntimeError("boom")
        self._rows = list(self.conn.answers.pop(0)) if self.conn.answers else []
        if sql.lstrip().upper().startswith("UPDATE"):
            self.rowcount = self.conn.update_rowcount

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeConn:
    def __init__(self, columns, answers=None, fail_on=None, update_rowcount=1):
        self.columns = columns  # table -> {col: udt_name}
        self.answers = list(answers or [])  # rows per non-introspection query
        self.executed: list = []
        self.fail_on = fail_on
        self.update_rowcount = update_rowcount
        self.commits = 0
        self.rollbacks = 0

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


LOG_COLS = {"id": "uuid", "status": "flight_log_status", "error": "text",
            "sanitized_path": "text"}
LOG_COLS_V25 = {**LOG_COLS, "fc_uid": "text", "fc_board": "text"}
SUMMARY_COLS = {"log_id": "uuid", "duration_s": "numeric"}
RESULT = {
    "summary": {
        "duration_s": 5.5, "armed_duration_s": 0.0, "distance_m": 0.0,
        "max_alt_m": 0.3, "max_speed_ms": 1.2, "vehicle": "ArduCopter",
        "battery": {}, "health": {}, "modes": [], "events": [], "errors": [],
        "fc_uid": FIXTURE_UID, "fc_board": "Pixhawk6C",
    },
    "series": [],
    "params": {},
}


def log_update(conn):
    [(sql, params)] = [e for e in conn.executed if e[0].startswith("UPDATE flight_logs")]
    sets = sql.split(" SET ", 1)[1].split(" WHERE ", 1)[0].split(", ")
    return sets, params


def test_write_results_saves_fc_and_warning():
    conn = FakeConn({"flight_logs": LOG_COLS_V25, "flight_log_summary": SUMMARY_COLS})
    db.write_results(conn, "log-1", RESULT, sanitized_path="f/x.bin", warning="careful")
    sets, params = log_update(conn)
    assert sets == ["status='parsed'", "sanitized_path=%s", "fc_uid=%s",
                    "fc_board=%s", "error=%s"]
    assert params == ["f/x.bin", FIXTURE_UID, "Pixhawk6C", "careful", "log-1"]
    assert conn.commits == 1


def test_write_results_clears_error_without_warning():
    conn = FakeConn({"flight_logs": LOG_COLS_V25, "flight_log_summary": SUMMARY_COLS})
    db.write_results(conn, "log-1", RESULT, sanitized_path=None)
    sets, params = log_update(conn)
    assert "error=%s" in sets and params[sets.index("error=%s") - 1] is None


def test_write_results_before_the_migration_sends_no_fc_columns():
    conn = FakeConn({"flight_logs": LOG_COLS, "flight_log_summary": SUMMARY_COLS})
    db.write_results(conn, "log-1", RESULT, sanitized_path="f/x.bin")
    sets, _ = log_update(conn)
    assert not any("fc_" in s for s in sets)


def test_summary_row_does_not_carry_fc():
    row = db.build_summary_row("log-1", RESULT["summary"])
    assert "fc_uid" not in row and "fc_board" not in row


def test_fc_mismatch_names_the_other_aircraft():
    conn = FakeConn({"aircraft": {"fc_uid": "text"}}, answers=[[("Q-0003", "Quiver 3")]])
    msg = db.fc_mismatch(conn, "flight-1", FIXTURE_UID)
    assert msg == fc.mismatch_warning(FIXTURE_UID, "Quiver 3 (Q-0003)")
    [(sql, params)] = conn.executed
    assert sql.startswith("SELECT") and params == (FIXTURE_UID, "flight-1")


def test_fc_mismatch_none_when_linked_here_or_nowhere():
    conn = FakeConn({"aircraft": {"fc_uid": "text"}}, answers=[[], []])
    assert db.fc_mismatch(conn, "flight-1", FIXTURE_UID) is None
    # second lookup: the flight's own aircraft, only when linked to another ID
    sql, params = conn.executed[1]
    assert "a.fc_uid <> %s" in sql and params == ("flight-1", FIXTURE_UID)


def test_fc_mismatch_flags_aircraft_linked_to_another_controller():
    other = "00470043 33335105 33313737"
    conn = FakeConn({"aircraft": {"fc_uid": "text"}},
                    answers=[[], [("Q-0001", "Quiver 1", other)]])
    msg = db.fc_mismatch(conn, "flight-1", FIXTURE_UID)
    assert msg == fc.other_fc_warning(FIXTURE_UID, "Quiver 1 (Q-0001)", other)
    assert msg == (f"This log came from flight controller {FIXTURE_UID}, but "
                   f"Quiver 1 (Q-0001) is linked to flight controller {other}.")


def test_fc_mismatch_skips_lookup_without_uid_or_column():
    conn = FakeConn({"aircraft": {"serial": "text"}})
    assert db.fc_mismatch(conn, "flight-1", FIXTURE_UID) is None
    assert db.fc_mismatch(conn, "flight-1", None) is None
    assert conn.executed == []


def test_watcher_warning_is_best_effort():
    conn = FakeConn({"aircraft": {"fc_uid": "text"}}, fail_on="FROM aircraft")
    assert watcher.fc_warning(conn, {"id": "l", "flight_id": "f"},
                              {"fc_uid": FIXTURE_UID}) is None
    assert conn.rollbacks == 1


def test_parser_never_links_an_aircraft():
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for rel in ("watcher.py", "arrow_parser/db.py", "arrow_parser/summary.py",
                "arrow_parser/pipeline.py", "arrow_parser/fc.py"):
        with open(os.path.join(here, rel)) as f:
            assert "update aircraft" not in f.read().lower(), rel


# ---------------------------------------------------------------------------
# Storage.download_head


class FakeResponse:
    def __init__(self, status, chunks=(), body=""):
        self.status_code = status
        self._chunks = list(chunks)
        self.text = body
        self.reason = "x"
        self.pulled = 0

    @property
    def ok(self):
        return 200 <= self.status_code < 400

    def iter_content(self, _size):
        for c in self._chunks:
            self.pulled += 1
            yield c

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def store(monkeypatch):
    monkeypatch.setenv("SUPABASE_URL", "https://storage.test")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "service-key")
    return Storage()


def test_download_head_asks_for_a_range(store, monkeypatch):
    seen = {}

    def fake_get(url, headers=None, **kw):
        seen.update(url=url, headers=headers)
        return FakeResponse(206, [b"abc", b"def"])
    monkeypatch.setattr(storage_mod.requests, "get", fake_get)
    assert store.download_head("f1/a.BIN", 4) == b"abcd"
    assert seen["headers"]["Range"] == "bytes=0-3"
    assert seen["url"] == "https://storage.test/storage/v1/object/flight-logs/f1/a.BIN"


def test_download_head_stops_when_range_is_ignored(store, monkeypatch):
    resp = FakeResponse(200, [b"x" * 10] * 100)
    monkeypatch.setattr(storage_mod.requests, "get", lambda *a, **k: resp)
    assert len(store.download_head("f1/a.BIN", 25)) == 25
    assert resp.pulled == 3


def test_download_head_missing_object(store, monkeypatch):
    body = '{"statusCode":"404","error":"not_found","message":"Object not found"}'
    monkeypatch.setattr(storage_mod.requests, "get",
                        lambda *a, **k: FakeResponse(400, body=body))
    with pytest.raises(ObjectMissingError):
        store.download_head("f1/a.BIN", 25)


# ---------------------------------------------------------------------------
# backfill_fc.py


A1 = {"id": "a1", "serial": "Q-0001", "name": "Quiver 1", "fc_uid": None}
A2 = {"id": "a2", "serial": "Q-0002", "name": None, "fc_uid": None}
A3 = {"id": "a3", "serial": "Q-0003", "name": None, "fc_uid": "AAAAAAAA BBBBBBBB CCCCCCCC"}
U1 = FIXTURE_UID
U2 = "00470043 33335105 33313737"
T0 = datetime(2026, 4, 1, tzinfo=timezone.utc)


def lg(aircraft, uid, days, board="Pixhawk6C"):
    return {"aircraft_id": aircraft["id"], "fc_uid": uid,
            "fc_board": board if uid else None, "t": T0 + timedelta(days=days)}


def test_summarize_newest_and_counts():
    logs = [lg(A1, U1, 1), lg(A1, U1, 2), lg(A1, U2, 0), lg(A1, None, 3),
            lg(A2, U2, 5), {"aircraft_id": "a2", "fc_uid": None, "fc_board": None, "t": None}]
    summary, conflicts = backfill_fc.summarize([A1, A2], logs)
    s1, s2 = summary
    assert (s1["logs"], s1["with_id"], s1["newest"]) == (4, 3, U1)
    assert s1["ids"] == {U1: 2, U2: 1}
    assert (s2["logs"], s2["with_id"], s2["newest"]) == (2, 1, U2)
    assert conflicts == {U2: {"a1": 1, "a2": 1}}


def test_plan_links_only_where_unambiguous():
    logs = [lg(A1, U1, 3), lg(A1, U2, 1), lg(A2, U2, 2),
            lg(A3, U1, 1)]
    plan = {p["aircraft"]["id"]: p
            for p in backfill_fc.plan_links(backfill_fc.summarize([A1, A2, A3], logs)[0])}
    # A1's newest is U1, the newest on A3 as well, and A3 is already linked
    assert not plan["a1"]["link"] and "also the newest on Q-0003" in plan["a1"]["why"]
    assert plan["a2"]["link"] and plan["a2"]["fc_uid"] == U2
    assert not plan["a3"]["link"] and plan["a3"]["why"].startswith("already linked")


def test_plan_links_respects_existing_links_and_empty_aircraft():
    a4 = {"id": "a4", "serial": "Q-0004", "name": None, "fc_uid": None}
    a5 = {"id": "a5", "serial": "Q-0005", "name": None, "fc_uid": None}
    logs = [lg(a4, A3["fc_uid"], 1)]
    plan = backfill_fc.plan_links(backfill_fc.summarize([A3, a4, a5], logs)[0])
    why = {p["aircraft"]["id"]: (p["link"], p["why"]) for p in plan}
    assert why["a4"] == (False, f"{A3['fc_uid']} is linked to Q-0003")
    assert why["a5"] == (False, "no log with a flight controller ID")


def test_suggest_lines_are_short():
    logs = [lg(A1, U1, 2), lg(A1, U2, 1), lg(A2, U2, 3)]
    lines = backfill_fc.suggest_lines(*backfill_fc.summarize([A1, A2], logs))
    assert lines[0] == "Quiver 1 (Q-0001): 2 log(s), 2 with an ID; linked: none"
    assert lines[1] == f"  newest log: {U1} (Pixhawk6C), on 1 of 2"
    assert lines[2] == f"  also: {U2} ×1"
    assert lines[-1] == f"CONFLICT {U2} is on logs of Quiver 1 (Q-0001) ×1, Q-0002 ×1"
    assert len(lines) <= 3 * 2 + 1


def test_apply_links_dry_run_writes_nothing():
    plan = backfill_fc.plan_links(backfill_fc.summarize([A1], [lg(A1, U1, 1)])[0])
    conn = FakeConn({})
    out: list[str] = []
    assert backfill_fc.apply_links(conn, plan, write=False, out=out.append) == 1
    assert conn.executed == []
    assert out == [f"Quiver 1 (Q-0001): link {U1} (newest log; on 1 of 1 log(s) with an ID)",
                   "Dry run: would link 1 aircraft (add --write)."]


def test_apply_links_write_only_where_still_unset():
    plan = backfill_fc.plan_links(
        backfill_fc.summarize([A1, A2], [lg(A1, U1, 1), lg(A2, U2, 1)])[0])
    conn = FakeConn({}, update_rowcount=1)
    out: list[str] = []
    backfill_fc.apply_links(conn, plan[:1], write=True, out=out.append)
    [(sql, params)] = conn.executed
    assert "UPDATE aircraft SET fc_uid" in sql and "fc_uid IS NULL" in sql
    assert params == (U1, "a1")
    assert out[0].startswith("Quiver 1 (Q-0001): linked ") and out[-1] == "Linked 1 aircraft."
    conn = FakeConn({}, update_rowcount=0)
    out = []
    backfill_fc.apply_links(conn, plan[1:], write=True, out=out.append)
    assert out == ["Q-0002: skip, linked meanwhile", "Linked 0 aircraft."]


PENDING = [("l1", "f1/a.BIN", "a1", "Q-0001", "Quiver 1"),
           ("l2", "f1/b.BIN", "a1", "Q-0001", "Quiver 1"),
           ("l3", "f2/c.BIN", "a2", "Q-0002", None),
           ("l4", "f2/d.BIN", "a2", "Q-0002", None)]
BOARDS = {"f1/a.BIN": ("Pixhawk6C", U1), "f1/b.BIN": None,
          "f2/c.BIN": ObjectMissingError("gone"), "f2/d.BIN": ("Pixhawk6C-arrow", U2)}


def fake_reader(_storage, path):
    found = BOARDS[path]
    if isinstance(found, Exception):
        raise found
    return found, 2 * 1024 * 1024


def test_backfill_logs_dry_run():
    conn = FakeConn({}, answers=[PENDING])
    out: list[str] = []
    totals = backfill_fc.backfill_logs(conn, None, write=False, out=out.append,
                                       reader=fake_reader)
    assert totals == {"logs": 4, "found": 2, "saved": 0, "bytes": 3 * 2 * 1024 * 1024}
    assert [sql for sql, _ in conn.executed if sql.startswith("UPDATE")] == []
    assert out == [
        f"Quiver 1 (Q-0001): 2 log(s) read; ID {U1} (Pixhawk6C) ×1; 1 without a board line",
        f"Q-0002: 2 log(s) read; ID {U2} (Pixhawk6C-arrow) ×1; 1 missing from storage",
        "4 log(s), 6.0 MB read, 2 with a flight controller ID: dry run, nothing saved (add --write).",
    ]


def test_backfill_logs_write():
    conn = FakeConn({}, answers=[PENDING])
    out: list[str] = []
    totals = backfill_fc.backfill_logs(conn, None, write=True, limit=4,
                                       out=out.append, reader=fake_reader)
    updates = [params for sql, params in conn.executed if sql.startswith("UPDATE")]
    assert updates == [(U1, "Pixhawk6C", "l1"), (U2, "Pixhawk6C-arrow", "l4")]
    assert totals["saved"] == 2 and out[-1].endswith("saved on 2.")
    select_sql, select_params = conn.executed[0]
    assert "fc_uid IS NULL" in select_sql and "'uploading'" in select_sql
    assert select_params == (4,)


@needs_fixtures
def test_read_board_from_a_fixture_head(tmp_path):
    class LocalStorage:
        def download_head(self, path, max_bytes):
            with open(path, "rb") as f:
                return f.read(max_bytes)
    board, n = backfill_fc.read_board(LocalStorage(), BIG)
    assert board == ("Pixhawk6C", FIXTURE_UID) and n == backfill_fc.HEAD_BYTES


# ---------------------------------------------------------------------------
# migration


def test_migration_defines_what_the_code_sends():
    with open(MIGRATION) as f:
        sql = f.read()
    pattern = "'^[0-9A-F]{8} [0-9A-F]{8} [0-9A-F]{8}$'"
    assert sql.count(pattern) == 2  # aircraft + flight_logs
    assert fc.FC_UID.pattern == pattern.strip("'")
    assert "alter table public.aircraft\n  add column fc_uid text" in sql
    assert ("create unique index aircraft_fc_uid_key on public.aircraft (fc_uid)\n"
            "  where fc_uid is not null;") in sql
    assert "add column fc_board text" in sql
    assert sql.rstrip().endswith("notify pgrst, 'reload schema';")
