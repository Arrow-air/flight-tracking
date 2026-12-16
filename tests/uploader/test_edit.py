"""Unit tests for flight details with tools/arrow_flights.py (v3.0): the edit
command, upload's detail flags, and whoami's edit scope, against the fake API
(tests/uploader/fake_api.py, which answers key_update_flight the way
20261215220000_v30_edit_keys.sql does).

What they hold it to: edit sends exactly the details given (trimmed,
lowercased tags, notes from a file or stdin) and says what changed; flags that
can't work are refused before anything is sent (exit 2); a key without Edit
flight details is refused with the scope named (exit 2), and for upload before
any file is uploaded, --title aside, which any upload key sets; the details go
on each flight the upload makes, after its log is finished; a flight whose
details couldn't be set is reported and makes the run exit 1; logs already on
the app keep theirs and their line says to use edit; the v2.8 shim has no
detail flags; the key never shows up in any output.

Standard library only, like the tool. Run with tests/uploader/run.sh, or
  python3 -I -B -m unittest discover -s tests/uploader -p 'test_*.py'
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
TOOL = os.path.join(REPO, "tools", "arrow_flights.py")
SHIM = os.path.join(REPO, "tools", "flights_upload.py")
sys.path.insert(0, HERE)

from fake_api import FakeApi, fake_jwt  # noqa: E402
from test_uploader import AIRCRAFT, make_log, new_key  # noqa: E402

_spec = importlib.util.spec_from_file_location("arrow_flights", TOOL)
af = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(af)

WINDOWS = os.name == "nt"
FLIGHT = "0cddf652-1111-4222-8333-444455556666"


class EditCase(unittest.TestCase):
    """A fake API with an edit key (and upload), a key file, a logs folder."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="edit-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.key, self.anon = new_key(), fake_jwt({"role": "anon", "iss": "supabase"})
        self.api = FakeApi(self.key, self.anon, AIRCRAFT).start()
        self.api.scopes = ["upload", "edit"]
        self.addCleanup(self.api.stop)
        self.key_file = os.path.join(self.tmp, "key")
        with open(self.key_file, "w") as f:
            f.write(self.key + "\n")
        if not WINDOWS:
            os.chmod(self.key_file, 0o600)
        self.state = os.path.join(self.tmp, "state", "upload-state.json")
        self.logs = os.path.join(self.tmp, "logs")
        os.makedirs(self.logs)

    def env(self):
        e = {k: v for k, v in os.environ.items() if not k.startswith("FLIGHTS_")}
        e.update(FLIGHTS_API_URL=self.api.url, FLIGHTS_ANON_KEY=self.anon)
        return e

    def cli(self, command, *args, script=TOOL, stdin=None):
        cmd = [sys.executable, "-I", "-B", script] + ([command] if command else []) + ["--key-file", self.key_file]
        if command == "upload" or script == SHIM:
            cmd += ["--state", self.state]
        p = subprocess.run(cmd + list(args), capture_output=True, text=True, encoding="utf-8", env=self.env(),
                           input=stdin, timeout=120)
        for secret in [self.key, self.anon, *self.api.tokens]:
            self.assertNotIn(secret, p.stdout + p.stderr)
        self.assertIsNone(af.SECRET_SHAPES.search(p.stdout + p.stderr), p.stdout + p.stderr)
        return p

    def edits(self):
        return self.api.calls("key_update_flight")

    def lines(self, p):
        return [ln for ln in p.stdout.splitlines() if ln.strip()]


class TestEdit(EditCase):
    def test_sets_exactly_the_details_given_and_says_what_changed(self):
        self.api.add_flight(FLIGHT, title="00000120-anon-stripped.bin")
        notes = os.path.join(self.tmp, "notes.md")
        with open(notes, "w", encoding="utf-8") as f:
            f.write("﻿Auto mission, 14 min.\nCompass fine.\n\n")
        p = self.cli("edit", "--flight", FLIGHT, "--title", "  Endurance run 3 ", "--notes-file", notes,
                     "--tag", "Auto, endurance", "--tag", "LONGSHOT", "--tag", "auto", "--pilot", "me")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.edits(), [{"p_flight_id": FLIGHT, "p_key": self.key, "p_details": {
            "title": "Endurance run 3", "notes": "Auto mission, 14 min.\nCompass fine.",
            "tags": ["auto", "endurance", "longshot"], "pilot": "me"}}])
        lines = self.lines(p)
        self.assertEqual(lines[0], f"edited     {FLIGHT}  Q-0001  title, notes, tags, pilot")
        self.assertEqual(lines[1:], ["  title   Endurance run 3", "  notes   35 characters: Auto mission, 14 min.",
                                     "  tags    auto, endurance, longshot", "  pilot   Operator Test"])
        self.assertEqual(self.api.flights[FLIGHT]["tags"], ["auto", "endurance", "longshot"])

    def test_json_is_the_apps_answer_with_the_outcome(self):
        self.api.add_flight(FLIGHT, title="t", notes="Calm.")
        p = self.cli("edit", "--flight", f"https://flights.arrowair.com/flights/{FLIGHT.upper()}",
                     "--append-notes", "Landed on the pad.", "--add-tag", "crash", "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        objs = [json.loads(ln) for ln in self.lines(p)]
        self.assertEqual(len(objs), 1)
        self.assertEqual(objs[0]["outcome"], "edited")
        self.assertEqual(objs[0]["flight_id"], FLIGHT)
        self.assertEqual(objs[0]["changed"], ["notes", "tags"])
        self.assertEqual(objs[0]["notes"], "Calm.\n\nLanded on the pad.")
        self.assertEqual(self.edits()[0]["p_details"], {"append_notes": "Landed on the pad.", "add_tags": ["crash"]})
        # the same again: nothing changes (an append isn't added twice)
        p = self.cli("edit", "--flight", FLIGHT, "--append-notes", "Landed on the pad.", "--json")
        self.assertEqual(json.loads(p.stdout)["outcome"], "unchanged")
        self.assertEqual(json.loads(p.stdout)["changed"], [])

    def test_notes_from_stdin_and_no_flags_shows_the_details(self):
        self.api.add_flight(FLIGHT, title="t", tags=["auto"])
        p = self.cli("edit", "--flight", FLIGHT, "--append-notes-file", "-", stdin="Wind 5 kt, gusting 9.\n")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.edits()[0]["p_details"], {"append_notes": "Wind 5 kt, gusting 9.\n"})
        p = self.cli("edit", "--flight", FLIGHT)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.edits()[1]["p_details"], {})
        self.assertEqual(self.lines(p)[0], f"unchanged  {FLIGHT}  Q-0001  its details")
        self.assertIn("  tags    auto", p.stdout)

    def test_windows_line_ends_reach_the_app_as_newlines(self):
        self.api.add_flight(FLIGHT, title="t")
        notes = os.path.join(self.tmp, "notes-crlf.txt")
        with open(notes, "wb") as f:
            f.write("Gusty.\r\nLanded long.\r\n".encode("utf-8"))
        p = self.cli("edit", "--flight", FLIGHT, "--notes-file", notes)
        self.assertEqual(p.returncode, 0, p.stderr)
        # text-mode stdin: \r\n on Windows, \n elsewhere
        p = self.cli("edit", "--flight", FLIGHT, "--append-notes-file", "-", stdin="One more.\nTwo.\n")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual([e["p_details"] for e in self.edits()],
                         [{"notes": "Gusty.\nLanded long."}, {"append_notes": "One more.\nTwo.\n"}])

    def test_no_tags_none_pilot_and_remove(self):
        self.api.add_flight(FLIGHT, title="t", tags=["auto", "crash"], pilot=dict(self.api.OWNER))
        p = self.cli("edit", "--flight", FLIGHT, "--remove-tag", "CRASH", "--pilot", "none")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.edits()[0]["p_details"], {"remove_tags": ["crash"], "pilot": None})
        self.assertIn("  pilot   -", p.stdout)
        p = self.cli("edit", "--flight", FLIGHT, "--no-tags", "--title", "")
        self.assertEqual(self.edits()[1]["p_details"], {"title": None, "tags": []})
        self.assertIn("  tags    -", p.stdout)

    def test_flags_that_cant_work_are_refused_before_anything_is_sent(self):
        self.api.add_flight(FLIGHT, title="t")
        cases = [
            (["--tag", "a", "--add-tag", "b"], "give one way"),
            (["--no-tags", "--remove-tag", "b"], "--no-tags"),
            (["--notes", "a", "--append-notes", "b"], "not allowed with"),
            (["--title", "x" * 201], "200 characters"),
            (["--title", "two\nlines"], "one line"),
            (["--tag", "a\tb"], "control characters"),
            (["--tag", "x" * 41], "1 to 40"),
            (["--tag", ",".join(f"t{i}" for i in range(11))], "10 tags at most"),
            (["--add-tag", "a", "--remove-tag", "A"], "both --add-tag and --remove-tag"),
            (["--notes", "n" * 20001], "20,000 characters"),
            (["--notes-file", os.path.join(self.tmp, "missing.md")], "can't read it"),
        ]
        for extra, words in cases:
            p = self.cli("edit", "--flight", FLIGHT, *extra)
            self.assertEqual(p.returncode, 2, (extra, p.stdout, p.stderr))
            self.assertIn(words, p.stderr, extra)
        p = self.cli("edit", "--flight", "not-a-flight", "--title", "x")
        self.assertEqual(p.returncode, 2)
        self.assertIn("--flight takes the flight's id", p.stderr)
        self.assertEqual(self.edits(), [])

    def test_a_key_without_edit_is_refused_with_the_scope_named(self):
        self.api.add_flight(FLIGHT, title="t")
        self.api.scopes = ["upload", "download"]
        p = self.cli("edit", "--flight", FLIGHT, "--title", "x")
        self.assertEqual(p.returncode, 2)
        self.assertIn("key not accepted: This key can't edit flight details (its scopes: upload, download). "
                      "Make a key with \"Edit flight details\" ticked", p.stderr)

    def test_the_apps_refusals_exit_1_with_its_words(self):
        self.api.add_flight(FLIGHT, title="t")
        p = self.cli("edit", "--flight", FLIGHT, "--pilot", "Julius")
        self.assertEqual(p.returncode, 1)
        self.assertIn("the server said: \"Julius\" can't be made this flight's pilot with a key (With a key, the "
                      "pilot is the key's owner", p.stderr)
        p = self.cli("edit", "--flight", "00000000-0000-4000-8000-000000000000", "--title", "x", "--json")
        self.assertEqual(p.returncode, 1)
        self.assertEqual(json.loads(self.lines(p)[-1]), {
            "error": "the server said: that flight isn't one you can edit (A key edits flights its owner can edit "
                     "signed in.)", "exit": 1})

    def test_a_server_hiccup_is_tried_again(self):
        self.api.add_flight(FLIGHT, title="t")
        self.api.edit_status_once = [502]
        p = self.cli("edit", "--flight", FLIGHT, "--add-tag", "auto")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(len(self.edits()), 2)
        self.assertEqual(self.api.flights[FLIGHT]["tags"], ["auto"])


class TestUploadDetails(EditCase):
    def test_title_goes_with_begin_and_works_with_an_upload_only_key(self):
        self.api.scopes = ["upload"]
        make_log(os.path.join(self.logs, "00000120.BIN"))
        p = self.cli("upload", self.logs, "--title", "Hover test")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.api.calls("key_begin_upload")[0]["p_title"], "Hover test")
        self.assertEqual(self.edits(), [])
        self.assertEqual([f["title"] for f in self.api.flights.values()], ["Hover test"])

    def test_other_details_need_the_edit_scope_and_nothing_is_uploaded_without_it(self):
        self.api.scopes = ["upload"]
        make_log(os.path.join(self.logs, "00000120.BIN"))
        for extra, flags in ((["--tag", "auto"], "--tag"), (["--notes", "x", "--pilot", "me"], "--notes, --pilot")):
            p = self.cli("upload", self.logs, *extra)
            self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
            self.assertIn(f"this key can't edit flight details (its scopes: upload), so {flags} can't be set: make "
                          "a key with \"Edit flight details\" ticked", p.stderr)
            self.assertIn("--title works with any upload key. Nothing was uploaded.", p.stderr)
        p = self.cli("upload", self.logs, "--tag", "auto", "--dry-run")
        self.assertEqual(p.returncode, 2)
        self.assertEqual(self.api.calls("key_begin_upload"), [])
        self.assertEqual(self.api.calls("key_known_checksums"), [])

    def test_each_new_flight_gets_the_details_after_its_log_is_finished(self):
        for n in (120, 121):
            make_log(os.path.join(self.logs, f"00000{n}.BIN"))
        p = self.cli("upload", self.logs, "--title", "Endurance", "--append-notes", "Auto mission.",
                     "--tag", "auto,endurance", "--pilot", "me")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        begins = self.api.calls("key_begin_upload")
        self.assertEqual([b["p_title"] for b in begins], ["Endurance", "Endurance"])
        flights = [r["flight_id"] for r in sorted(self.api.logs.values(), key=lambda r: r["args"]["p_file_name"])]
        self.assertEqual([e["p_flight_id"] for e in self.edits()], flights)
        self.assertEqual(self.edits()[0]["p_details"], {"title": "Endurance", "append_notes": "Auto mission.",
                                                       "tags": ["auto", "endurance"], "pilot": "me"})
        # the requests: begin, finish, then the details, for each file
        order = [p_ for m, p_, h, b in self.api.requests if p_.startswith("/rest/v1/rpc/key_")
                 and not p_.endswith(("whoami", "checksums"))]
        self.assertEqual([x.rsplit("/", 1)[1] for x in order],
                         ["key_begin_upload", "key_finish_upload", "key_update_flight"] * 2)
        for line in self.lines(p)[:2]:
            self.assertTrue(line.endswith("(by its flight controller); notes, tags, pilot set"), line)
        for f in self.api.flights.values():
            self.assertEqual((f["title"], f["notes"], f["tags"], f["pilot"]["name"]),
                             ("Endurance", "Auto mission.", ["auto", "endurance"], "Operator Test"))
        self.assertEqual(self.lines(p)[-1], "2 uploaded, 0 already there, 0 unmatched, 0 too new, 0 failed")

    def test_json_lines_carry_the_flight_and_its_details(self):
        make_log(os.path.join(self.logs, "00000120.BIN"))
        p = self.cli("upload", self.logs, "--tag", "auto", "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        objs = [json.loads(ln) for ln in self.lines(p)]
        self.assertEqual(objs[0]["outcome"], "uploaded")
        self.assertEqual(objs[0]["details"]["flight_id"], objs[0]["flight_id"])
        self.assertEqual(objs[0]["details"]["tags"], ["auto"])
        self.assertIsNone(objs[0]["details_error"])
        self.assertEqual(objs[-1]["summary"]["details_not_set"], 0)

    def test_logs_already_there_keep_their_details_and_say_how_to_set_them(self):
        make_log(os.path.join(self.logs, "00000120.BIN"))
        p = self.cli("upload", self.logs)
        self.assertEqual(p.returncode, 0, p.stderr)
        flight = next(iter(self.api.flights))
        p = self.cli("upload", self.logs, "--tag", "auto", "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        obj = json.loads(self.lines(p)[0])
        self.assertEqual(obj["outcome"], "already there")
        self.assertEqual(obj["flight_id"], flight)
        self.assertEqual(obj["message"], f"details not set (it was on the app already): arrow_flights.py edit "
                                         f"--flight {flight}")
        self.assertEqual(self.edits(), [])
        p = self.cli("upload", self.logs)
        self.assertNotIn("details", p.stdout)  # no detail flags: the line v2.9 printed

    def test_details_that_fail_are_reported_and_exit_1_but_the_log_stays_up(self):
        make_log(os.path.join(self.logs, "00000120.BIN"))
        make_log(os.path.join(self.logs, "00000121.BIN"))
        p = self.cli("upload", self.logs, "--pilot", "Julius")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        lines = self.lines(p)
        for line in lines[:2]:
            self.assertTrue(line.startswith("uploaded"), line)
            self.assertIn("details not set: \"Julius\" can't be made this flight's pilot with a key "
                          "(arrow_flights.py edit --flight ", line)
        self.assertEqual(lines[-1], "2 uploaded, 0 already there, 0 unmatched, 0 too new, 0 failed, "
                                    "2 without their details")
        self.assertEqual(sorted(r["status"] for r in self.api.logs.values()), ["uploaded", "uploaded"])

    def test_the_v28_shim_has_no_detail_flags(self):
        make_log(os.path.join(self.logs, "00000120.BIN"))
        p = self.cli(None, self.logs, "--title", "x", script=SHIM)
        self.assertEqual(p.returncode, 2)
        self.assertIn("unrecognized arguments: --title", p.stderr)
        p = self.cli(None, self.logs, script=SHIM)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.edits(), [])


class TestWhoamiEdit(EditCase):
    def test_says_the_edit_scope(self):
        self.api.scopes = ["edit"]
        p = self.cli("whoami")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("scopes    edit", p.stdout)
        self.assertIn("edits     title, notes, tags and pilot of flights the owner can edit", p.stdout)
        self.assertIn("aircraft  none to upload to: this key doesn't upload", p.stdout)
        self.api.scopes = ["upload", "download", "edit"]
        p = self.cli("whoami", "--json")
        self.assertEqual(json.loads(p.stdout)["key"]["scopes"], ["upload", "download", "edit"])

    def test_pull_manifest_carries_tags(self):
        self.api.scopes = ["download"]
        self.api.add_log("223040001", "00000021.BIN", "2026-12-02T12:00:00+00:00", raw=os.urandom(1000),
                         sanitized=os.urandom(900), tags=["endurance", "auto"])
        out = os.path.join(self.tmp, "out")
        p = self.cli("pull", "--all", "--out", out)
        self.assertEqual(p.returncode, 0, p.stderr)
        with open(os.path.join(out, "manifest.jsonl"), encoding="utf-8") as f:
            entry = json.loads(f.readline())
        self.assertEqual(entry["tags"], ["auto", "endurance"])


if __name__ == "__main__":
    unittest.main()
