"""Unit tests for pulling with tools/arrow_flights.py (pull, list, whoami's
scopes) against the fake API, and for the parts that differ on Windows:
the key file, card drives, locks, file names and UTF-8 output.

What they hold it to: files land at <out>/<serial>/<date>/<stem>.bin
(.raw.bin for raw) with the bytes storage has, raw ones checked against the
app's sha256; manifest.jsonl has a line per log; a second run fetches
nothing; links are asked for just before their downloads and asked for again
when they've run out; a log without raw access is reported, never swapped for
its GPS-stripped copy; the key and every link's token stay out of all output.

Standard library only, like the tool. Run with tests/uploader/run.sh, or
  python3 -I -B -m unittest discover -s tests/uploader -p 'test_*.py'
"""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
TOOL = os.path.join(REPO, "tools", "arrow_flights.py")
SHIM = os.path.join(REPO, "tools", "flights_upload.py")
sys.path.insert(0, HERE)

from fake_api import FakeApi, fake_jwt  # noqa: E402
from test_uploader import AIRCRAFT, UID, hold_lock, make_log, new_key  # noqa: E402

_spec = importlib.util.spec_from_file_location("arrow_flights", TOOL)
af = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(af)

WINDOWS = os.name == "nt"
posix_only = unittest.skipIf(WINDOWS, "POSIX only")
windows_only = unittest.skipUnless(WINDOWS, "Windows only")

# Flight start times: local noon on given days, so the folder date is the same
# in every time zone the tests run in
def local_noon(day):
    return datetime.strptime(day, "%Y-%m-%d").replace(hour=12).astimezone().isoformat()


class PullCase(unittest.TestCase):
    """A fake API with a download key, a key file and an output folder per test."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pull-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.key, self.anon = new_key(), fake_jwt({"role": "anon", "iss": "supabase"})
        self.api = FakeApi(self.key, self.anon, AIRCRAFT).start()
        self.api.scopes = ["download"]
        self.addCleanup(self.api.stop)
        self.key_file = os.path.join(self.tmp, "key")
        with open(self.key_file, "w") as f:
            f.write(self.key + "\n")
        if not WINDOWS:
            os.chmod(self.key_file, 0o600)
        self.out_dir = os.path.join(self.tmp, "out")
        self.outputs = []

    def env(self, **extra):
        e = {k: v for k, v in os.environ.items() if not k.startswith("FLIGHTS_")}
        e.update(FLIGHTS_API_URL=self.api.url, FLIGHTS_ANON_KEY=self.anon)
        e.update(extra)
        return e

    def cli(self, *args, script=TOOL, key_file=True):
        """The tool as a command: its command first (when it's arrow_flights.py
        and one is given), then the key file and, for pull, the output folder."""
        head = list(args[:1]) if script == TOOL and args[:1] and args[0] in af.COMMANDS else []
        cmd = [sys.executable, "-I", "-B", script, *head]
        if key_file:
            cmd += ["--key-file", self.key_file]
        if head == ["pull"]:
            cmd += ["--out", self.out_dir]
        p = subprocess.run(cmd + list(args[len(head):]), capture_output=True, text=True, encoding="utf-8",
                           env=self.env(), timeout=120)
        self.assert_no_secrets(p.stdout + p.stderr)
        return p

    def assert_no_secrets(self, text):
        self.outputs.append(text)
        for secret in [self.key, self.anon, *self.api.tokens, *self.api.download_tokens]:
            self.assertNotIn(secret, text)
        self.assertIsNone(af.SECRET_SHAPES.search(text), text)
        self.assertNotIn("eyJ", text)
        self.assertNotIn("token=", text)

    def lines(self, p):
        return [ln for ln in p.stdout.splitlines() if ln.strip()]

    def outcomes(self, p):
        """{file (relative): outcome} from the lines before the summary."""
        return {ln[15:].split("  ", 1)[0]: ln[:13].strip() for ln in self.lines(p)[:-1]}

    def manifest(self):
        with open(os.path.join(self.out_dir, "manifest.jsonl"), encoding="utf-8") as f:
            return [json.loads(ln) for ln in f]

    def logs(self):
        """Three logs on two aircraft: two parsed with GPS-stripped copies, one
        of them GPS-private and not the owner's; one still parsing."""
        a = self.api.add_log("223040001", "00000021.BIN", local_noon("2026-12-02"), raw=os.urandom(70_000),
                             sanitized=os.urandom(60_000), can_raw=True, gps_private=False,
                             params={"ATC_RAT_RLL_P": 0.135, "INS_GYRO_FILTER": 20}, fc_uid=UID)
        b = self.api.add_log("223040001", "00000022.BIN", local_noon("2026-12-03"), raw=os.urandom(50_000),
                             sanitized=os.urandom(40_000), can_raw=False, params={"ATC_RAT_RLL_P": 0.12})
        c = self.api.add_log("QVR-0003", "00000005.BIN", local_noon("2026-12-04"), raw=os.urandom(30_000),
                             sanitized=None, status="parsing")
        return a, b, c

    def file(self, *parts):
        return os.path.join(self.out_dir, *parts)

    def read(self, *parts):
        with open(self.file(*parts), "rb") as f:
            return f.read()


class TestPull(PullCase):
    def test_gps_stripped_by_default_into_serial_date_files_with_a_manifest(self):
        a, b, c = self.logs()
        p = self.cli("pull", "--aircraft", "223040001", "--aircraft", "QVR-0003")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.outcomes(p), {  # parsed logs only, by default
            "223040001/2026-12-03/00000022.bin": "pulled",
            "223040001/2026-12-02/00000021.bin": "pulled"})
        self.assertTrue(self.lines(p)[-1].startswith("2 pulled (97.7 KB), 0 already there, 0 no raw access, "
                                                     "0 not available, 0 failed"), self.lines(p)[-1])
        self.assertEqual(self.read("223040001", "2026-12-02", "00000021.bin"),
                         self.api.blobs[("flight-logs-sanitized", a["_path"])])
        self.assertEqual(self.read("223040001", "2026-12-03", "00000022.bin"),
                         self.api.blobs[("flight-logs-sanitized", b["_path"])])
        self.assertFalse(os.path.exists(self.file("QVR-0003")))
        # the filters, as sent
        (body,) = self.api.calls("key_list_logs")
        self.assertEqual(body["p_filter"], {"aircraft": ["223040001", "QVR-0003"]})
        # one request for both links, after the list
        (links,) = self.api.calls("key_download_urls")
        self.assertEqual((sorted(links["p_log_ids"]), links["p_variant"]), (sorted([a["log_id"], b["log_id"]]), "sanitized"))
        # any status: the one still parsing has no copy yet, and no link is asked for it
        p = self.cli("pull", "--aircraft", "QVR-0003", "--status", "any")
        self.assertEqual(self.outcomes(p), {"QVR-0003/2026-12-04/00000005.bin": "not available"})
        self.assertIn("no GPS-stripped copy yet: the log is parsing, not parsed", p.stdout)
        self.assertEqual(len(self.api.calls("key_download_urls")), 1)
        man = {e["log_id"]: e for e in self.manifest()}
        self.assertEqual(set(man), {a["log_id"], b["log_id"]})
        e = man[a["log_id"]]
        self.assertEqual((e["variant"], e["path"], e["bytes"], e["flight_id"], e["aircraft"]["serial"]),
                         ("sanitized", "223040001/2026-12-02/00000021.bin", 60_000, a["flight_id"], "223040001"))
        self.assertEqual(e["sha256"], hashlib.sha256(self.api.blobs[("flight-logs-sanitized", a["_path"])]).hexdigest())
        for k in ("started_at", "title", "pilot", "site", "duration_s", "battery", "health_score", "fc_uid",
                  "fc_board", "file_name", "status", "gps_private", "raw_size", "raw_sha256", "sanitized_size",
                  "can_raw", "pulled_at"):
            self.assertIn(k, e)
        # the signed GETs: the link alone, no apikey, no Authorization
        gets = [(pth, h) for m, pth, h, _ in self.api.requests if pth.startswith("/storage/v1/object/sign/")]
        self.assertEqual(len(gets), 2)
        for pth, headers in gets:
            low = {k.lower() for k in headers}
            self.assertNotIn("apikey", low)
            self.assertNotIn("authorization", low)
        for m, pth, headers, body in self.api.requests:
            self.assertNotIn(self.key, pth)
            self.assertNotIn(self.key, json.dumps(headers))

    def test_a_second_run_fetches_nothing(self):
        self.logs()
        self.assertEqual(self.cli("pull", "--aircraft", "223040001").returncode, 0)
        before = len(self.api.requests)
        p = self.cli("pull", "--aircraft", "223040001")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(set(self.outcomes(p).values()), {"already there"})
        self.assertTrue(self.lines(p)[-1].startswith("0 pulled (0 B), 2 already there"), self.lines(p)[-1])
        self.assertEqual([pth for _, pth, _, _ in self.api.requests[before:]], ["/rest/v1/rpc/key_list_logs"])
        self.assertEqual(len(self.manifest()), 2)  # still one line per log

    def test_a_changed_copy_is_fetched_again_into_the_same_file(self):
        a, _, _ = self.logs()
        self.cli("pull", "--aircraft", "223040001")
        new = os.urandom(61_000)  # parsed again: a new GPS-stripped copy
        self.api.blobs[("flight-logs-sanitized", a["_path"])] = new
        a["sanitized_size"] = len(new)
        p = self.cli("pull", "--aircraft", "223040001")
        self.assertEqual(self.outcomes(p)["223040001/2026-12-02/00000021.bin"], "pulled")
        self.assertEqual(self.read("223040001", "2026-12-02", "00000021.bin"), new)
        self.assertFalse([n for n in os.listdir(self.file("223040001", "2026-12-02")) if n.endswith(".part")])

    def test_raw_only_where_allowed_reported_not_swapped_and_checked(self):
        a, b, _ = self.logs()
        p = self.cli("pull", "--raw", "--aircraft", "223040001")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.outcomes(p), {"223040001/2026-12-03/00000022.raw.bin": "no raw access",
                                            "223040001/2026-12-02/00000021.raw.bin": "pulled"})
        self.assertIn("the flight is GPS-private", p.stdout)
        self.assertEqual(self.read("223040001", "2026-12-02", "00000021.raw.bin"),
                         self.api.blobs[("flight-logs", a["_path"])])
        # nothing for the refused one: no raw, and no GPS-stripped copy in its place
        self.assertEqual(sorted(os.listdir(self.file("223040001"))), ["2026-12-02"])
        (links,) = self.api.calls("key_download_urls")
        self.assertEqual((links["p_log_ids"], links["p_variant"]), ([a["log_id"]], "raw"))
        (e,) = self.manifest()
        self.assertEqual((e["variant"], e["sha256"], e["path"]),
                         ("raw", a["raw_sha256"], "223040001/2026-12-02/00000021.raw.bin"))
        # --json says the same
        p = self.cli("pull", "--raw", "--aircraft", "223040001", "--json")
        objs = [json.loads(ln) for ln in self.lines(p)]
        self.assertEqual([o.get("outcome") for o in objs[:2]], ["no raw access", "already there"])
        self.assertEqual(objs[1]["sha256"], a["raw_sha256"])
        self.assertEqual(objs[-1]["summary"]["no_raw_access"], 1)

    def test_dry_run_says_what_and_how_much(self):
        self.logs()
        p = self.cli("pull", "--dry-run", "--raw", "--aircraft", "223040001")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.outcomes(p), {"223040001/2026-12-03/00000022.raw.bin": "no raw access",
                                            "223040001/2026-12-02/00000021.raw.bin": "would pull"})
        self.assertTrue(self.lines(p)[-1].startswith("dry run: 1 to pull (68.4 KB)"), self.lines(p)[-1])
        self.assertEqual(self.api.calls("key_download_urls"), [])
        self.assertFalse(os.path.exists(self.out_dir))

    def test_params_next_to_each_log_once(self):
        a, b, _ = self.logs()
        p = self.cli("pull", "--params", "--aircraft", "223040001")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        with open(self.file("223040001", "2026-12-02", "00000021.params.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"ATC_RAT_RLL_P": 0.135, "INS_GYRO_FILTER": 20})
        self.assertIn("00000021.bin  58.6 KB, params", p.stdout)
        man = {e["log_id"]: e for e in self.manifest()}
        self.assertEqual(man[a["log_id"]]["params"], "223040001/2026-12-02/00000021.params.json")
        self.assertEqual(len(self.api.calls("key_log_params")), 1)
        p = self.cli("pull", "--params", "--aircraft", "223040001")
        self.assertEqual(len(self.api.calls("key_log_params")), 1)  # written once
        self.assertEqual(man[a["log_id"]]["params"], {e["log_id"]: e for e in self.manifest()}[a["log_id"]]["params"])
        # raw next to it shares the parameters file
        p = self.cli("pull", "--params", "--raw", "--flight", a["flight_id"])
        self.assertEqual(self.outcomes(p), {"223040001/2026-12-02/00000021.raw.bin": "pulled"})
        self.assertEqual(len(self.api.calls("key_log_params")), 1)

    def test_a_log_without_params_says_so(self):
        log = self.api.add_log("223040001", "00000030.BIN", local_noon("2026-12-05"), raw=b"r" * 100, sanitized=b"s" * 90)
        p = self.cli("pull", "--params", "--flight", log["flight_id"])
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("00000030.bin  90 B; no parameters in it", p.stdout)

    def test_flags_become_the_filter(self):
        self.logs()
        p = self.cli("pull", "--aircraft", "223040001", "--type", "Quiver", "--type", "Caribou",
                     "--since", "2026-12-01", "--until", "2026-12-07", "--uploaded-since", "2026-12-02T08:30-06:00",
                     "--fc", UID, "--flight", "f1", "--status", "any", "--dry-run")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        (body,) = self.api.calls("key_list_logs")
        f = body["p_filter"]
        midnight = lambda d: datetime.strptime(d, "%Y-%m-%d").astimezone().isoformat(timespec="seconds")  # noqa: E731
        self.assertEqual(f, {"aircraft": ["223040001"], "types": ["Quiver", "Caribou"],
                             "started_from": midnight("2026-12-01"), "started_to": midnight("2026-12-08"),
                             "uploaded_since": "2026-12-02T08:30:00-06:00", "fc_uid": [UID], "flights": ["f1"],
                             "status": ["any"]})
        self.assertEqual((body["p_cursor"], body["p_limit"]), (None, 500))

    def test_no_filter_needs_all(self):
        self.logs()
        p = self.cli("pull")
        self.assertEqual(p.returncode, 2)
        self.assertIn("pull with no filter fetches every log on the app", p.stderr)
        self.assertEqual(self.api.requests, [])
        p = self.cli("pull", "--all", "--dry-run")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.api.calls("key_list_logs")[0]["p_filter"], {})

    def test_same_file_name_same_day_gets_the_log_id_and_keeps_it(self):
        x = self.api.add_log("223040001", "00000001.BIN", local_noon("2026-12-05"), raw=b"x" * 10, sanitized=b"X" * 9)
        y = self.api.add_log("223040001", "00000001.BIN",
                             (datetime.fromisoformat(local_noon("2026-12-05")) + timedelta(hours=1)).isoformat(),
                             raw=b"y" * 10, sanitized=b"Y" * 9)
        p = self.cli("pull", "--aircraft", "223040001")
        got = self.outcomes(p)
        self.assertEqual(got, {"223040001/2026-12-05/00000001.bin": "pulled",
                               f"223040001/2026-12-05/00000001_{x['log_id'][:8]}.bin": "pulled"})  # y is newer: first
        self.assertEqual(self.read("223040001", "2026-12-05", "00000001.bin"), b"Y" * 9)
        # a later run with only x keeps x's name (the manifest remembers it)
        p = self.cli("pull", "--flight", x["flight_id"])
        self.assertEqual(self.outcomes(p), {f"223040001/2026-12-05/00000001_{x['log_id'][:8]}.bin": "already there"})
        self.assertEqual(len(y["log_id"]), 36)

    def test_names_that_dont_work_everywhere_are_made_safe(self):
        log = self.api.add_log('Q:3/4"*', "con.BIN", local_noon("2026-12-05"), raw=b"r", sanitized=b"s")
        p = self.cli("pull", "--flight", log["flight_id"])
        self.assertEqual(self.outcomes(p), {"Q_3_4_/2026-12-05/_con.bin": "pulled"})

    def test_paging_and_limit(self):
        for i in range(5):
            self.api.add_log("223040001", f"0000000{i}.BIN", local_noon(f"2026-12-0{i + 1}"), raw=b"r" * 10,
                             sanitized=b"s" * 10)
        with mock.patch.object(af, "LIST_PAGE", 2):
            api = af.Api(self.api.url, self.anon, self.key, af.Output())
            logs, more = af.list_logs(api, {"aircraft": ["223040001"]})
            self.assertEqual((len(logs), more), (5, False))
            self.assertEqual([c["p_cursor"] for c in self.api.calls("key_list_logs")], [None, "2", "4"])
            logs, more = af.list_logs(api, {"aircraft": ["223040001"]}, limit=3)
            self.assertEqual((len(logs), more), (3, True))
            self.assertEqual([c["p_limit"] for c in self.api.calls("key_list_logs")[3:]], [2, 1])

    def test_keys_that_cant_pull_or_upload(self):
        self.logs()
        self.api.scopes = ["upload"]
        p = self.cli("pull", "--aircraft", "223040001")
        self.assertEqual(p.returncode, 2)
        self.assertIn("key not accepted: This key can't download logs (its scopes: upload). Make a key with "
                      "\"Download logs\" ticked", p.stderr)
        self.api.scopes = ["download"]
        logs = os.path.join(self.tmp, "logs")
        make_log(os.path.join(logs, "00000001.BIN"))
        for script, args in ((TOOL, ("upload", "--state", os.path.join(self.tmp, "s.json"), logs)),
                             (SHIM, ("--state", os.path.join(self.tmp, "s.json"), logs))):
            p = self.cli(*args, script=script)
            self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
            self.assertIn("not accepted: This key can't upload logs (its scopes: download)", p.stderr)

    def test_revoked(self):
        self.logs()
        self.api.revoked = True
        p = self.cli("pull", "--aircraft", "223040001", "--json")
        self.assertEqual(p.returncode, 2)
        self.assertIn("key not accepted: it may be mistyped, revoked or expired", p.stderr)
        self.assertEqual(json.loads(self.lines(p)[-1])["exit"], 2)

    def test_another_pull_into_the_same_folder_waits(self):
        self.logs()
        os.makedirs(self.out_dir)
        fd = hold_lock(os.path.join(self.out_dir, ".arrow-flights.lock"))
        try:
            p = self.cli("pull", "--aircraft", "223040001")
        finally:
            os.close(fd)
        self.assertEqual(p.returncode, 2)
        self.assertIn("another pull is writing to", p.stderr)

    def test_secrets_never_show(self):
        a, _, _ = self.logs()
        self.api.echo_secrets = True
        self.api.get_status_once = [400]  # a refusal that isn't about the link: says so, scrubbed
        self.api.invalid_links_once = 1  # storage repeats the token back: renewed, scrubbed
        self.api.list_errors = {"types": (400, {"message": "no aircraft type x"})}  # echoes the key
        log = os.path.join(self.tmp, "pull.log")
        for extra in ([], ["--json"], ["-v"], ["-v", "--json"], ["--raw", "-v"], ["--params", "-v"],
                      ["--type", "x", "-v"]):
            p = self.cli("pull", "--aircraft", "223040001", "--log", log, *extra)
            self.assertIn(p.returncode, (0, 1))
        self.assertIn("[redacted]", p.stderr)
        with open(log, encoding="utf-8") as f:
            self.assert_no_secrets(f.read())
        self.assertGreater(len(self.api.download_tokens), 2)


class TestLinksInProcess(PullCase):
    """main() in this process: links running out, and retries without the real waits."""

    def setUp(self):
        super().setUp()
        self.addCleanup(signal.signal, signal.SIGTERM, signal.getsignal(signal.SIGTERM))
        patcher = mock.patch.dict(os.environ, self.env(), clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        delays = mock.patch.object(af, "RETRY_DELAYS", (0, 0, 0))
        delays.start()
        self.addCleanup(delays.stop)

    def main(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = af.main(["pull", "--key-file", self.key_file, "--out", self.out_dir, *args])
        self.assert_no_secrets(out.getvalue() + err.getvalue())
        return code, out.getvalue(), err.getvalue()

    def test_an_expired_link_is_asked_for_again(self):
        a, b, _ = self.logs()
        self.api.link_expired_once = 1
        code, out, err = self.main("--aircraft", "223040001", "--jobs", "1")
        self.assertEqual(code, 0, out + err)
        self.assertIn("2 pulled", out)
        calls = self.api.calls("key_download_urls")
        self.assertEqual(len(calls), 2)  # the batch, then one log again
        self.assertEqual(len(calls[1]["p_log_ids"]), 1)

    def test_a_link_near_its_end_is_renewed_before_the_download(self):
        self.logs()
        with mock.patch.object(af, "URL_SPARE_S", 10 ** 6):  # every link counts as nearly out
            code, out, err = self.main("--aircraft", "223040001")
        self.assertEqual(code, 0, out + err)
        calls = self.api.calls("key_download_urls")
        self.assertEqual([len(c["p_log_ids"]) for c in calls], [2, 1, 1])

    def test_bytes_that_dont_match_fail_and_leave_nothing(self):
        a, _, _ = self.logs()
        self.api.corrupt.add(a["log_id"])
        code, out, err = self.main("--raw", "--flight", a["flight_id"])
        self.assertEqual(code, 1, out + err)
        self.assertIn("failed         223040001/2026-12-02/00000021.raw.bin  the bytes don't match the log's "
                      "sha256 on the app", out)
        self.assertEqual(len([m for m, pth, _, _ in self.api.requests if "/object/sign/" in pth]), 4)  # + 3 tries
        self.assertFalse(os.path.exists(self.file("223040001", "2026-12-02", "00000021.raw.bin")))
        self.assertFalse(os.path.exists(self.file("223040001", "2026-12-02", "00000021.raw.bin.part")))
        self.assertFalse(os.path.exists(os.path.join(self.out_dir, "manifest.jsonl")))

    def test_trouble_is_retried(self):
        self.logs()
        self.api.get_status_once = [503, 502]
        code, out, err = self.main("--aircraft", "223040001", "--jobs", "1")
        self.assertEqual(code, 0, out + err)
        self.assertIn("2 pulled", out)

    def test_server_gone(self):
        self.logs()
        self.api.stop()
        code, out, err = self.main("--aircraft", "223040001")
        self.assertEqual(code, 1)
        self.assertIn("can't reach 127.0.0.1", err)

    def test_links_come_in_batches_just_before_their_downloads(self):
        for i in range(30):
            self.api.add_log("223040001", f"{i:08d}.BIN", local_noon("2026-12-05"), raw=b"r" * 10, sanitized=b"s" * 10)
        order = []
        real_download = af.Api.download

        def download(api, path, *a, **kw):
            order.append("get")
            return real_download(api, path, *a, **kw)

        real_links = af.Pull.links

        def links(pull, ids):
            order.append(f"links {len(ids)}")
            return real_links(pull, ids)

        with mock.patch.object(af.Api, "download", download), mock.patch.object(af.Pull, "links", links):
            code, out, err = self.main("--aircraft", "223040001", "--jobs", "2")
        self.assertEqual(code, 0, out + err)
        # --jobs 2: 8 a batch, each batch's links right before its downloads
        self.assertEqual([x for x in order if x != "get"], ["links 8", "links 8", "links 8", "links 6"])
        self.assertEqual(order[:9], ["links 8"] + ["get"] * 8)
        self.assertEqual(self.api.grants.count((self.api.server_logs[0]["log_id"], "sanitized")), 1)


class TestList(PullCase):
    def test_lines_json_and_limit(self):
        a, b, c = self.logs()
        p = self.cli("list", "--aircraft", "223040001")
        self.assertEqual(p.returncode, 0, p.stderr)
        lines = self.lines(p)
        self.assertEqual(len(lines), 3)
        self.assertRegex(lines[0], r"^2026-12-03 12:00  223040001     00000022\.BIN       1:02    39\.1 KB  parsed    "
                                   r"GPS private  raw no   " + b["log_id"])
        self.assertIn("GPS public   raw yes", lines[1])
        self.assertEqual(lines[-1], "2 logs")
        self.assertEqual(self.api.calls("key_list_logs")[0]["p_limit"], 100)
        p = self.cli("list", "--status", "any", "--limit", "2", "--json")
        objs = [json.loads(ln) for ln in self.lines(p)]
        self.assertEqual([o.get("log_id") for o in objs[:2]], [c["log_id"], b["log_id"]])
        self.assertEqual(objs[-1], {"count": 2, "more": True})
        self.assertNotIn("_path", objs[0])


class TestWhoami(PullCase):
    def test_scopes_and_the_v28_words(self):
        p = self.cli("whoami")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn(f"key       test key ({self.key[:12]}…), expires never", p.stdout)
        self.assertIn("scopes    download", p.stdout)
        self.assertIn("aircraft  none to upload to: this key only downloads", p.stdout)
        self.api.scopes = ["upload", "download"]
        p = self.cli("whoami")
        self.assertIn("scopes    upload, download", p.stdout)
        self.assertIn(f"Quiver 1 (Q-0001)  {UID}", p.stdout)
        # flights_upload.py says what v2.8 said: no scopes line
        p = self.cli("whoami", script=SHIM)
        self.assertNotIn("scopes", p.stdout)
        self.assertIn("owner     Operator Test", p.stdout)


class TestShim(unittest.TestCase):
    """flights_upload.py and arrow_flights.py upload: the same run, the same lines."""

    def test_same_output_for_the_same_run(self):
        runs = []
        shared = tempfile.mkdtemp(prefix="shim-logs-")
        self.addCleanup(shutil.rmtree, shared, True)
        logs = os.path.join(shared, "logs")  # the same files for both
        make_log(os.path.join(logs, "00000001.BIN"), uid=UID, size=20_000)
        make_log(os.path.join(logs, "00000002.BIN"), uid="00470043 33335105 33313737", size=20_000)
        for script, first in ((SHIM, []), (TOOL, ["upload"])):
            tmp = tempfile.mkdtemp(prefix="shim-")
            self.addCleanup(shutil.rmtree, tmp, True)
            key, anon = new_key(), fake_jwt({"role": "anon"})
            api = FakeApi(key, anon, AIRCRAFT).start()
            self.addCleanup(api.stop)
            with open(os.path.join(tmp, "key"), "w") as f:
                f.write(key)
            if not WINDOWS:
                os.chmod(os.path.join(tmp, "key"), 0o600)
            env = {k: v for k, v in os.environ.items() if not k.startswith("FLIGHTS_")}
            env.update(FLIGHTS_API_URL=api.url, FLIGHTS_ANON_KEY=anon)
            out = []
            for extra in ([], ["--json"], ["--dry-run"]):
                p = subprocess.run([sys.executable, "-I", "-B", script, *first, "--key-file", os.path.join(tmp, "key"),
                                    "--state", os.path.join(tmp, "state.json"), logs, *extra],
                                   capture_output=True, text=True, encoding="utf-8", env=env, timeout=60)
                text = p.stdout.replace(tmp, "<tmp>")
                text = re.sub(r'"(flight_id|log_id)": "[^"]+"', r'"\1": "<id>"', text)
                out.append((p.returncode, text))
            p = subprocess.run([sys.executable, "-I", "-B", script, *first, "--key-file", os.path.join(tmp, "nokey"),
                                logs], capture_output=True, text=True, encoding="utf-8", env=env, timeout=60)
            out.append((p.returncode, p.stderr.replace(tmp, "<tmp>").split(": ", 1)[1]))
            runs.append(out)
        self.assertEqual(runs[0][:3], runs[1][:3])
        self.assertEqual(runs[0][0][0], 0)
        self.assertIn("1 uploaded, 0 already there, 1 unmatched", runs[0][0][1])
        # the one difference: v2.8's words for the key
        self.assertTrue(runs[0][3][1].startswith("no upload key at"), runs[0][3])
        self.assertTrue(runs[1][3][1].startswith("no key at"), runs[1][3])

    def test_without_arrow_flights_next_to_it(self):
        tmp = tempfile.mkdtemp(prefix="shim-")
        self.addCleanup(shutil.rmtree, tmp, True)
        shutil.copy(SHIM, tmp)
        p = subprocess.run([sys.executable, "-I", "-B", os.path.join(tmp, "flights_upload.py"), "whoami"],
                           capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(p.returncode, 2)
        self.assertIn("arrow_flights.py, which isn't next to it", p.stderr)

    def test_command_line(self):
        p = subprocess.run([sys.executable, "-I", "-B", TOOL], capture_output=True, text=True, encoding="utf-8",
                           timeout=60)
        self.assertEqual(p.returncode, 2)
        self.assertIn("{upload,pull,list,edit,whoami}", p.stderr)
        for args, words in ((["pull", "--help"], "--raw"), (["list", "-h"], "--uploaded-since"),
                            (["upload", "-h"], "--cards"), (["--version"], af.VERSION)):
            p = subprocess.run([sys.executable, "-I", "-B", TOOL, *args], capture_output=True, text=True,
                               encoding="utf-8", timeout=60)
            self.assertEqual(p.returncode, 0, args)
            self.assertIn(words, p.stdout)
        p = subprocess.run([sys.executable, "-I", "-B", TOOL, "pull", "--jobs", "9", "--all"],
                           capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(p.returncode, 2)
        self.assertIn("--jobs is 1 to 8", p.stderr)


class TestTimesAndNames(unittest.TestCase):
    def test_parse_ts(self):
        utc = timezone.utc
        self.assertEqual(af.parse_ts("2026-12-10T20:09:41.056667+00:00"),
                         datetime(2026, 12, 10, 20, 9, 41, 56667, tzinfo=utc))
        self.assertEqual(af.parse_ts("2026-12-10T20:09:41.5+00:00").microsecond, 500000)  # Postgres trims zeros
        self.assertEqual(af.parse_ts("2026-12-10T20:09:41Z"), datetime(2026, 12, 10, 20, 9, 41, tzinfo=utc))
        self.assertEqual(af.parse_ts("2026-12-10 20:09:41+00").utcoffset(), timedelta(0))
        self.assertEqual(af.parse_ts("2026-12-10T14:09-0600"), datetime(2026, 12, 10, 20, 9, tzinfo=utc))
        self.assertIsNotNone(af.parse_ts("2026-12-10T14:09").tzinfo)  # local
        self.assertIsNone(af.parse_ts(None))
        for bad in ("yesterday", "2026-13-01T00:00", "12/10/2026"):
            with self.assertRaises(ValueError):
                af.parse_ts(bad)

    def test_parse_when(self):
        now = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)
        self.assertEqual(af.parse_when("7d", "--since", now=now), "2026-12-04T12:00:00+00:00")
        self.assertEqual(af.parse_when("12h", "--since", now=now), "2026-12-11T00:00:00+00:00")
        local = datetime(2026, 12, 1).astimezone()
        self.assertEqual(af.parse_when("2026-12-01", "--since"), local.isoformat(timespec="seconds"))
        self.assertEqual(af.parse_when("2026-12-01", "--until", end_of_day=True),
                         datetime(2026, 12, 2).astimezone().isoformat(timespec="seconds"))
        self.assertEqual(af.parse_when("2026-12-01T08:00:00Z", "--since"), "2026-12-01T08:00:00+00:00")
        for bad in ("last week", "2026-02-30", "", "7w"):
            with self.assertRaisesRegex(af.ConfigError, "give a date"):
                af.parse_when(bad, "--since")

    def test_safe_part(self):
        self.assertEqual(af.safe_part("QVR-US01-0002"), "QVR-US01-0002")
        self.assertEqual(af.safe_part('a<b>c:d"e/f\\g|h?i*j'), "a_b_c_d_e_f_g_h_i_j")
        self.assertEqual(af.safe_part("NUL"), "_NUL")
        self.assertEqual(af.safe_part("com1.bin"), "_com1.bin")
        self.assertEqual(af.safe_part(" .. "), "_")
        self.assertEqual(af.safe_part("trailing. "), "trailing")

    def test_fmt_duration(self):
        self.assertEqual([af.fmt_duration(s) for s in (None, 0, 61.5, 3725)], ["-", "0:00", "1:02", "1:02:05"])


class TestWindowsParts(unittest.TestCase):
    """The Windows code paths; the ones that need Windows itself skip elsewhere."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="win-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_cards_are_removable_drives(self):
        e = os.path.join(self.tmp, "E")
        os.makedirs(os.path.join(e, "APM", "LOGS"))
        os.makedirs(os.path.join(self.tmp, "F", "DCIM"))  # a camera card: no logs folder
        found, problems = af.card_log_dirs(platform="win32", drives=[e, os.path.join(self.tmp, "F")])
        self.assertEqual((found, problems), ([os.path.join(e, "APM", "LOGS")], []))
        # FLIGHTS_CARDS_ROOT: its folders stand for drives
        found, _ = af.card_log_dirs(self.tmp, platform="win32")
        self.assertEqual(found, [os.path.join(e, "APM", "LOGS")])

    @windows_only
    def test_removable_drives_asks_windows(self):
        drives = af.removable_drives()
        self.assertIsInstance(drives, list)
        self.assertTrue(all(re.fullmatch(r"[A-Z]:\\", d) for d in drives), drives)

    @windows_only
    def test_key_file_in_appdata_without_a_mode_check(self):
        with mock.patch.dict(os.environ, {"APPDATA": self.tmp}, clear=False):
            os.environ.pop("FLIGHTS_KEY", None)
            os.environ.pop("FLIGHTS_UPLOAD_KEY", None)
            self.assertEqual(af.default_key_file(), os.path.join(self.tmp, "arrow-flights", "key"))
            key = new_key()
            os.makedirs(os.path.join(self.tmp, "arrow-flights"))
            with open(af.default_key_file(), "w") as f:
                f.write(key + "\n")
            self.assertEqual(af.load_key(None), key)
        with mock.patch.dict(os.environ, {"LOCALAPPDATA": self.tmp}):
            self.assertEqual(af.default_state_path(), os.path.join(self.tmp, "arrow-flights", "upload-state.json"))

    @posix_only
    def test_key_file_in_the_config_folder(self):
        self.assertEqual(af.default_key_file(), os.path.expanduser("~/.config/arrow-flights/key"))

    def test_a_lock_is_held_once(self):
        path = os.path.join(self.tmp, "x.lock")
        first = af.lock_file(path)
        self.assertIsNotNone(first)
        try:
            if WINDOWS:
                # msvcrt locks are per handle: a second handle in this process is refused too
                self.assertIsNone(af.lock_file(path))
            else:
                # flock is per open file description: try from another process
                p = subprocess.run([sys.executable, "-I", "-c",
                                    "import fcntl, os, sys; fd = os.open(sys.argv[1], os.O_RDWR)\n"
                                    "try:\n fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
                                    "except OSError:\n sys.exit(3)", path], timeout=30)
                self.assertEqual(p.returncode, 3)
        finally:
            os.close(first)
        again = af.lock_file(path)
        self.assertIsNotNone(again)
        os.close(again)

    def test_utf8_output_on_any_console(self):
        """A console that isn't UTF-8 (Windows' cp1252) still gets every character."""
        code = ("import importlib.util, sys\n"
                f"spec = importlib.util.spec_from_file_location('af', {TOOL!r})\n"
                "af = importlib.util.module_from_spec(spec); spec.loader.exec_module(af)\n"
                "sys.stdout.reconfigure(encoding='cp1252')\n"
                "af.utf8_output(); print('key … Zeynep Ş')\n")
        p = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.decode("utf-8").strip(), "key … Zeynep Ş")


if __name__ == "__main__":
    unittest.main()
