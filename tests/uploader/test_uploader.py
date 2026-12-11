"""Unit tests for uploading with tools/arrow_flights.py: the head walk and
board line (the same cases as src/lib/binlog.test.ts, and the fixture logs),
the state cache, card discovery on fake trees, the key file check, and whole
runs against a fake API (tests/uploader/fake_api.py) for outcomes, exit codes,
retries, and that the key and the storage tokens never show up in any output.

The whole runs go through tools/flights_upload.py, the v2.8 name that's now a
shim for `arrow_flights.py upload`: every line, exit code and message here is
what v2.8 said. The functions are tested in arrow_flights.py itself.
tests/uploader/test_pull.py has pull, list and the Windows parts.

Standard library only, like the tool. Run with tests/uploader/run.sh, or
  python3 -I -B -m unittest discover -s tests/uploader -p 'test_*.py'
Tests that need POSIX file modes, flock or symlinks skip themselves on
Windows; the Windows ones skip elsewhere.
"""
import base64
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
try:
    import msvcrt
except ImportError:  # not Windows
    msvcrt = None

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
SCRIPT = os.path.join(REPO, "tools", "flights_upload.py")  # the v2.8 name: a shim now
TOOL = os.path.join(REPO, "tools", "arrow_flights.py")
sys.path.insert(0, HERE)

from fake_api import FakeApi, fake_jwt  # noqa: E402

_spec = importlib.util.spec_from_file_location("arrow_flights", TOOL)
fu = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fu)

WINDOWS = os.name == "nt"
posix_only = unittest.skipIf(WINDOWS, "POSIX file modes, flock or symlinks")
windows_only = unittest.skipUnless(WINDOWS, "Windows only")


def hold_lock(path):
    """Take the lock a run takes (flock, or msvcrt on Windows); returns the fd."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_EX)
    else:
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    return fd


def home_env(tmp):
    """Environment for 'no key file anywhere': HOME, and on Windows APPDATA and LOCALAPPDATA."""
    return {"HOME": tmp, "USERPROFILE": tmp, "APPDATA": os.path.join(tmp, "AppData", "Roaming"),
            "LOCALAPPDATA": os.path.join(tmp, "AppData", "Local")}

# ---------------------------------------------------------------------------
# Synthetic DataFlash, as in binlog.test.ts: an FMT for GPS and MSG, then
# GPS messages with a given week/ms and MSG messages with given text.
# ---------------------------------------------------------------------------
GPS_TYPE, GPS_LEN = 130, 46  # Q8 B1 I4 H2 B1 c2 L4 L4 e4 f4 f4 f4 B1 = 43 + 3
MSG_TYPE, MSG_LEN = 91, 75  # Q8 Z64 + 3
GWK, GMS = 2400, 100_000_000  # 2026-01-05T03:46:22Z
EXPECTED_MS = (315964800 + GWK * 604800 - 18) * 1000 + GMS
UID = "003D004A 33335101 31313837"


def cstr(s, n):
    b = s.encode("latin-1")[:n]
    return b + b"\0" * (n - len(b))


def fmt(t, length, name, form, cols):
    return bytes([0xA3, 0x95, 0x80, t, length]) + cstr(name, 4) + cstr(form, 16) + cstr(cols, 64)


def gps_fmt():
    return fmt(GPS_TYPE, GPS_LEN, "GPS", "QBIHBcLLefffB", "TimeUS,Status,GMS,GWk,NSats,HDop,Lat,Lng,Alt,Spd,GCrs,VZ,U")


def gps(gwk, gms, lat=0.0, lng=0.0):
    return (bytes([0xA3, 0x95, GPS_TYPE])
            + struct.pack("<QBIHBhii", 123456789, 3, gms, gwk, 12, 120, round(lat * 1e7), round(lng * 1e7))
            + b"\0" * 17)


def msg_fmt():
    return fmt(MSG_TYPE, MSG_LEN, "MSG", "QZ", "TimeUS,Message")


def msg(text):
    return bytes([0xA3, 0x95, MSG_TYPE]) + struct.pack("<Q", 1_000_000) + cstr(text, 64)


def make_log(path, uid=UID, board="Pixhawk6C", gwk=GWK, gms=GMS, size=4096, mtime=None):
    """A small log: version line, board line (unless uid is None), a GPS fix,
    then random bytes up to `size` so every file differs."""
    parts = [msg_fmt(), gps_fmt(), msg("ArduCopter V4.6.3 (92b0cd78)")]
    if uid:
        parts.append(msg(f"{board} {uid}"))
    parts.append(gps(gwk, gms, 37.1, -122.6))
    data = b"".join(parts)
    data += os.urandom(max(size - len(data), 0))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    old = time.time() - 3600 if mtime is None else mtime
    os.utime(path, (old, old))
    return path


# ---------------------------------------------------------------------------
class TestBoardLine(unittest.TestCase):
    def test_splits_board_and_id_uppercasing_the_id(self):
        self.assertEqual(fu.parse_board_line("Pixhawk6C 003D004A 33335101 31313837"), ("Pixhawk6C", UID))
        self.assertEqual(fu.parse_board_line("Pixhawk6C-arrow 00470043 33335105 33313737"),
                         ("Pixhawk6C-arrow", "00470043 33335105 33313737"))
        self.assertEqual(fu.parse_board_line("CubeOrange 003d004a 3333510b 31313837")[1],
                         "003D004A 3333510B 31313837")

    def test_rejects_what_binlog_ts_rejects(self):
        for text in ["", "ArduCopter V4.6.3 (92b0cd78)", "ChibiOS: 88b84600", "Pixhawk6C 003D004A 33335101",
                     "Pixhawk6C 003D004A 33335101 31313837 1234", "Pixhawk6C 003D004A 33335101 3131383Z",
                     "Pixhawk6C 003D004A 33335101 313138370", "Pixhawk6C  003D004A 33335101 31313837",
                     "Pixhawk6C 003D004A 33335101 31313837\n", " 003D004A 33335101 31313837", None]:
            with self.subTest(text=text):
                self.assertIsNone(fu.parse_board_line(text))


class TestHeadWalk(unittest.TestCase):
    def walk(self, *parts):
        return fu.walk_head(b"".join(parts))

    def test_gps_time(self):
        info = self.walk(gps_fmt(), gps(GWK, GMS, 37.123456, -122.654321))
        self.assertEqual(info["gps_ms"], EXPECTED_MS)
        self.assertEqual(fu.iso_ms(info["gps_ms"]), "2026-01-05T03:46:22.000Z")

    def test_skips_gwk_0_and_uses_the_first_valid_one(self):
        info = self.walk(gps_fmt(), gps(0, 0, 1.5, 1.5), gps(GWK, GMS, 51.5, -0.12))
        self.assertEqual(info["gps_ms"], EXPECTED_MS)

    def test_keeps_the_first_timed_message(self):
        info = self.walk(gps_fmt(), gps(GWK, GMS), gps(GWK, GMS + 5000, 40.0, -105.0))
        self.assertEqual(info["gps_ms"], EXPECTED_MS)

    def test_no_gps_messages(self):
        self.assertEqual(self.walk(gps_fmt()), {"fc_uid": None, "fc_board": None, "gps_ms": None})

    def test_gps_time_out_of_range_is_ignored(self):
        self.assertIsNone(self.walk(gps_fmt(), gps(1500, 0))["gps_ms"])  # 2008: before 2010
        now = (EXPECTED_MS / 1000) - 3 * 86400  # the log is 3 days in this clock's future
        self.assertIsNone(fu.walk_head(gps_fmt() + gps(GWK, GMS), now=now)["gps_ms"])

    def test_board_line_from_msg_at_log_start(self):
        info = self.walk(msg_fmt(), msg("ArduCopter V4.6.3 (92b0cd78)"), msg("ChibiOS: 88b84600"),
                         msg("Pixhawk6C 003D004A 33335101 31313837"), msg("Param space used: 1829/5376"))
        self.assertEqual((info["fc_uid"], info["fc_board"], info["gps_ms"]), (UID, "Pixhawk6C", None))

    def test_first_board_line_only(self):
        info = self.walk(msg_fmt(), msg("Pixhawk6C-arrow 00470043 33335105 33313737"),
                         msg("Pixhawk6C 003D004A 33335101 31313837"))
        self.assertEqual((info["fc_uid"], info["fc_board"]), ("00470043 33335105 33313737", "Pixhawk6C-arrow"))

    def test_uppercases(self):
        self.assertEqual(self.walk(msg_fmt(), msg("Pixhawk6C 003d004a 33335101 31313837"))["fc_uid"], UID)

    def test_none_without_board_line(self):
        info = self.walk(gps_fmt(), msg_fmt(), msg("ArduCopter V4.6.3 (92b0cd78)"), gps(GWK, GMS, 37.1, -122.6))
        self.assertEqual((info["fc_uid"], info["fc_board"], info["gps_ms"]), (None, None, EXPECTED_MS))

    def test_walks_past_the_gps_fix_for_a_later_board_line(self):
        info = self.walk(gps_fmt(), msg_fmt(), gps(GWK, GMS, 37.1, -122.6), msg("Pixhawk6C " + UID))
        self.assertEqual((info["fc_uid"], info["gps_ms"]), (UID, EXPECTED_MS))

    def test_walks_past_the_board_line_for_the_gps_time(self):
        info = self.walk(gps_fmt(), msg_fmt(), msg("Pixhawk6C " + UID), gps(0, 0), gps(GWK, GMS + 5000, 40, -105))
        self.assertEqual((info["fc_uid"], info["gps_ms"]), (UID, EXPECTED_MS + 5000))

    def test_resyncs_over_junk_and_unknown_types(self):
        junk = b"\x00\xa3\x95\x07garbage\xa3" + bytes([0xA3, 0x95, 0x42]) + os.urandom(50).replace(b"\xa3", b"")
        info = self.walk(junk, msg_fmt(), junk, msg("Pixhawk6C " + UID), junk, gps_fmt(), gps(GWK, GMS))
        self.assertEqual((info["fc_uid"], info["gps_ms"]), (UID, EXPECTED_MS))

    def test_a_head_cut_mid_message(self):
        data = msg_fmt() + gps_fmt() + msg("Pixhawk6C " + UID) + gps(GWK, GMS)
        for cut in range(0, len(data), 7):
            fu.walk_head(data[:cut])  # never raises
        self.assertIsNone(fu.walk_head(data[:-1])["gps_ms"])
        self.assertEqual(fu.walk_head(data[:-1])["fc_uid"], UID)

    def test_random_bytes(self):
        for _ in range(50):
            self.assertIsNone(fu.walk_head(os.urandom(20000))["fc_uid"])


# Real logs (fixtures/ is gitignored: these skip where it's absent). Every
# fixture comes from one unit; the GPS start times are what binlog.ts's
# extractLogInfo says for the same files (Dec 11, all 101 fixtures agree).
FIXTURES = {
    "00000021.BIN": "2026-04-13T18:02:47.000Z",
    "00000009.BIN": "2026-04-02T17:44:58.400Z",
    "00000012.BIN": "2026-04-02T19:19:08.200Z",
}
FIXTURE_DIR = os.path.join(REPO, "fixtures", "nas-logs")
HAVE_FIXTURES = all(os.path.exists(os.path.join(FIXTURE_DIR, n)) for n in FIXTURES)


@unittest.skipUnless(HAVE_FIXTURES, "fixtures/nas-logs isn't here")
class TestFixtures(unittest.TestCase):
    def test_board_line_and_start_time(self):
        for name, started in FIXTURES.items():
            with self.subTest(name=name):
                path = os.path.join(FIXTURE_DIR, name)
                sha, info = fu.read_log(path)
                self.assertEqual((info["fc_board"], info["fc_uid"]), ("Pixhawk6C", UID))
                self.assertEqual(fu.iso_ms(info["gps_ms"]), started)
                self.assertGreater(os.path.getsize(path), 200_000)
                with open(path, "rb") as f:
                    self.assertEqual(sha, hashlib.sha256(f.read()).hexdigest())


# ---------------------------------------------------------------------------
class TestState(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="upl-state-")
        self.addCleanup(shutil.rmtree, self.tmp)
        self.out = fu.Output()
        self.path = os.path.join(self.tmp, "cache", "state.json")

    @posix_only
    def test_round_trip_and_mode(self):
        s = fu.State(self.path, self.out)
        s.remember("/Volumes/NO NAME/APM/LOGS/00000001.BIN", size=10, mtime_ns=5, fingerprint="f", sha256="a" * 64)
        s.save()
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        again = fu.State(self.path, self.out)
        hit = again.recall("/Volumes/NO NAME/APM/LOGS/00000001.BIN", 10, 5, "f")
        self.assertEqual(hit["sha256"], "a" * 64)
        for size, mtime, fp in [(11, 5, "f"), (10, 6, "f"), (10, 5, "g")]:
            self.assertIsNone(again.recall("/Volumes/NO NAME/APM/LOGS/00000001.BIN", size, mtime, fp))

    def test_corrupt_file_starts_over(self):
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w") as f:
            f.write("{not json")
        s = fu.State(self.path, self.out)
        self.assertEqual(s.files, {})
        x = os.path.abspath(os.path.join(self.tmp, "x.bin"))  # the state keys files by absolute path
        s.remember(x, size=1)
        s.save()
        self.assertIn(x, fu.State(self.path, self.out).files)

    def test_keeps_the_newest(self):
        s = fu.State(self.path, self.out)
        with mock.patch.object(fu.State, "KEEP", 3):
            for i in range(5):
                s.files[f"/f{i}.bin"] = {"seen": i}
            s.save()
        self.assertEqual(sorted(fu.State(self.path, self.out).files), ["/f2.bin", "/f3.bin", "/f4.bin"])

    def test_another_card_with_the_same_names_misses(self):
        """Same path, size and mtime, other bytes: the fingerprint tells them apart."""
        a = make_log(os.path.join(self.tmp, "Volumes", "NO NAME", "APM", "LOGS", "00000001.BIN"), size=300_000)
        st = os.stat(a)
        fp_a = fu.fingerprint(a, st.st_size)
        s = fu.State(self.path, self.out)
        s.remember(a, size=st.st_size, mtime_ns=st.st_mtime_ns, fingerprint=fp_a, sha256="a" * 64)
        make_log(a, size=300_000)
        os.utime(a, ns=(st.st_atime_ns, st.st_mtime_ns))
        st2 = os.stat(a)
        self.assertEqual((st2.st_size, st2.st_mtime_ns), (st.st_size, st.st_mtime_ns))
        self.assertIsNone(s.recall(a, st2.st_size, st2.st_mtime_ns, fu.fingerprint(a, st2.st_size)))

    def test_default_path_is_the_users_cache(self):
        p = fu.default_state_path()
        if WINDOWS:
            with mock.patch.dict(os.environ, {"LOCALAPPDATA": r"C:\Users\pilot\AppData\Local"}):
                self.assertEqual(fu.default_state_path(),
                                 r"C:\Users\pilot\AppData\Local\arrow-flights\upload-state.json")
        elif sys.platform == "darwin":
            self.assertTrue(p.startswith(os.path.expanduser("~/Library/Caches/arrow-flights/")))
        else:
            with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": "/tmp/xdg"}):
                self.assertEqual(fu.default_state_path(), "/tmp/xdg/arrow-flights/upload-state.json")


# ---------------------------------------------------------------------------
class TestFindLogs(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="upl-cards-")
        self.addCleanup(shutil.rmtree, self.root)

    def touch(self, *parts):
        p = os.path.join(self.root, *parts)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(b"x")
        return p

    def test_macos_cards(self):
        a = self.touch("Volumes", "NO NAME", "APM", "LOGS", "00000001.BIN")
        self.touch("Volumes", "NO NAME", "APM", "LOGS", "._00000001.BIN")  # AppleDouble
        self.touch("Volumes", "NO NAME", "APM", "LOGS", "LASTLOG.TXT")
        b = self.touch("Volumes", "QUIVER3", "APM", "LOGS", "00000007.bin")
        self.touch("Volumes", "Backup", "Documents", "x.bin")  # no APM/LOGS: not a card
        self.touch("Volumes", ".hidden", "APM", "LOGS", "00000001.BIN")
        dirs, problems = fu.card_log_dirs(self.root, platform="darwin")
        self.assertEqual(dirs, [os.path.dirname(a), os.path.dirname(b)])
        self.assertEqual(problems, [])
        files, problems = fu.gather([], True, self.root) if sys.platform == "darwin" else (None, None)
        if files is not None:
            self.assertEqual(files, [a, b])

    def test_linux_cards(self):
        a = self.touch("media", "pi", "NO NAME", "APM", "LOGS", "00000001.BIN")
        b = self.touch("run", "media", "arrow", "CARD", "APM", "LOGS", "00000002.BIN")
        c = self.touch("media", "usb0", "APM", "LOGS", "00000003.BIN")
        self.touch("media", "pi", "OTHER", "DCIM", "x.bin")
        dirs, _ = fu.card_log_dirs(self.root, platform="linux")
        self.assertEqual(sorted(dirs), sorted(os.path.dirname(p) for p in (a, b, c)))

    def test_folders_recursive_any_case_hidden_skipped(self):
        logs = [self.touch("logs", "a.BIN"), self.touch("logs", "2026", "b.bin"), self.touch("logs", "c.Bin")]
        self.touch("logs", "d.tlog")
        self.touch("logs", ".e.bin")
        self.touch("logs", ".Trashes", "f.bin")
        files, problems = fu.gather([os.path.join(self.root, "logs")], False)
        self.assertEqual(files, sorted(logs))
        self.assertEqual(problems, [])

    @posix_only
    def test_each_file_once(self):
        a = self.touch("logs", "a.BIN")
        os.symlink(a, os.path.join(self.root, "link.BIN"))
        files, _ = fu.gather([os.path.join(self.root, "logs"), a, os.path.join(self.root, "link.BIN")], False)
        self.assertEqual(len(files), 1)

    def test_paths_that_are_not_logs(self):
        with self.assertRaisesRegex(fu.ConfigError, "no such file or folder"):
            fu.gather([os.path.join(self.root, "nope")], False)
        with self.assertRaisesRegex(fu.ConfigError, "isn't a .bin log"):
            fu.gather([self.touch("notes.txt")], False)

    @posix_only
    @unittest.skipIf(getattr(os, "geteuid", lambda: -1)() == 0, "root reads everything")
    def test_unreadable_places_are_problems_not_silence(self):
        logs = os.path.dirname(self.touch("Volumes", "LOCKED", "APM", "LOGS", "00000001.BIN"))
        os.chmod(logs, 0)
        self.addCleanup(os.chmod, logs, 0o755)
        dirs, problems = fu.card_log_dirs(self.root, platform="darwin")
        files, problems = fu.gather([logs], False)
        self.assertEqual(files, [])
        self.assertEqual([p for p, _ in problems], [logs])
        vol = os.path.join(self.root, "Volumes", "SHUT")
        os.makedirs(os.path.join(vol, "APM", "LOGS"))
        os.chmod(vol, 0)
        self.addCleanup(os.chmod, vol, 0o755)
        dirs, problems = fu.card_log_dirs(self.root, platform="darwin")
        self.assertIn(os.path.join(vol, "APM", "LOGS"), [p for p, _ in problems])


# ---------------------------------------------------------------------------
def new_key():
    return "aft_" + base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("=")


class TestKeyFile(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="upl-key-")
        self.addCleanup(shutil.rmtree, self.tmp)
        self.key = new_key()
        self.path = os.path.join(self.tmp, "key")
        with open(self.path, "w") as f:
            f.write(self.key + "\n")
        self.env = mock.patch.dict(os.environ, {}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)
        os.environ.pop("FLIGHTS_UPLOAD_KEY", None)
        os.environ.pop("FLIGHTS_KEY", None)

    @posix_only
    def test_600_and_400_are_fine(self):
        for mode in (0o600, 0o400):
            os.chmod(self.path, mode)
            self.assertEqual(fu.load_key(self.path), self.key)

    @posix_only
    def test_open_to_others_is_refused_with_the_fix(self):
        for mode in (0o644, 0o640, 0o604, 0o660):
            os.chmod(self.path, mode)
            for compat in (True, False):
                with self.assertRaises(fu.ConfigError) as cm:
                    fu.load_key(self.path, compat=compat)
                self.assertIn(f"chmod 600 '{self.path}'", str(cm.exception))
                self.assertIn(f"{mode:04o}", str(cm.exception))
                self.assertNotIn(self.key, str(cm.exception))

    def test_missing_and_malformed(self):
        with self.assertRaisesRegex(fu.ConfigError, "no upload key at .*profile page"):
            fu.load_key(os.path.join(self.tmp, "none"), compat=True)  # flights_upload.py's words
        with self.assertRaisesRegex(fu.ConfigError, "no key at .*profile page.*FLIGHTS_KEY"):
            fu.load_key(os.path.join(self.tmp, "none"))
        bad = self.key[:-1] + "!"
        with open(self.path, "w") as f:
            f.write(bad)
        if not WINDOWS:
            os.chmod(self.path, 0o600)
        with self.assertRaises(fu.ConfigError) as cm:
            fu.load_key(self.path)
        self.assertNotIn(bad, str(cm.exception))

    def test_env_and_precedence(self):
        if not WINDOWS:
            os.chmod(self.path, 0o600)
        other, third = new_key(), new_key()
        os.environ["FLIGHTS_UPLOAD_KEY"] = other + "\n"
        self.assertEqual(fu.load_key(None), other)
        self.assertEqual(fu.load_key(self.path), self.key)  # --key-file wins
        os.environ["FLIGHTS_KEY"] = third
        self.assertEqual(fu.load_key(None), third)  # the new name first
        self.assertEqual(fu.load_key(None, compat=True), other)  # flights_upload.py: only its own

    def test_server_config(self):
        args = lambda **kw: mock.Mock(**dict({"api_url": None, "anon_key": None}, **kw))  # noqa: E731
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(fu.server_config(args()), (fu.DEFAULT_API_URL, fu.DEFAULT_ANON_KEY))
            with self.assertRaisesRegex(fu.ConfigError, "needs its anon key"):
                fu.server_config(args(api_url="http://127.0.0.1:54321"))
            with self.assertRaisesRegex(fu.ConfigError, "plain http"):
                fu.server_config(args(api_url="http://supabase.arrowair.com", anon_key="x"))
            self.assertEqual(fu.server_config(args(api_url="http://localhost:54321/", anon_key="x")),
                             ("http://localhost:54321", "x"))

    def test_the_embedded_anon_key_is_the_public_one(self):
        payload = fu.DEFAULT_ANON_KEY.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        self.assertEqual(claims["role"], "anon")


# ---------------------------------------------------------------------------
# Whole runs against the fake API
# ---------------------------------------------------------------------------
UID3 = "EEEE0003 EEEE0003 EEEE0003"
UID9 = "99990009 99990009 99990009"
UNKNOWN = "00470043 33335105 33313737"
AIRCRAFT = [
    {"id": "a1", "serial": "Q-0001", "name": "Quiver 1", "fc_uid": UID},
    {"id": "a2", "serial": "Q-0002", "name": None, "fc_uid": None},
    {"id": "a3", "serial": "Q-0003", "name": "Quiver 3", "fc_uid": UID3},
]
HIDDEN = [{"id": "h9", "serial": "Q-0009", "name": None, "fc_uid": UID9}]  # linked, but not writable


class CliCase(unittest.TestCase):
    """A fake API, a key file, a state file and a logs folder per test."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="upl-cli-")
        self.addCleanup(shutil.rmtree, self.tmp)
        self.key, self.anon = new_key(), fake_jwt({"role": "anon", "iss": "supabase"})
        self.api = FakeApi(self.key, self.anon, AIRCRAFT, HIDDEN).start()
        self.addCleanup(self.api.stop)
        self.key_file = os.path.join(self.tmp, "key")
        with open(self.key_file, "w") as f:
            f.write(self.key + "\n")
        if not WINDOWS:
            os.chmod(self.key_file, 0o600)
        self.state = os.path.join(self.tmp, "state", "upload-state.json")
        self.logs = os.path.join(self.tmp, "logs")
        os.makedirs(self.logs)
        self.outputs = []

    def env(self, **extra):
        e = {k: v for k, v in os.environ.items() if not k.startswith("FLIGHTS_")}
        e.update(FLIGHTS_API_URL=self.api.url, FLIGHTS_ANON_KEY=self.anon)
        e.update(extra)
        return e

    def cli(self, *args, key_file=True, env=None):
        cmd = [sys.executable, "-I", "-B", SCRIPT]
        if key_file:
            cmd += ["--key-file", self.key_file]
        if args[:1] != ("whoami",):
            cmd += ["--state", self.state]
        p = subprocess.run(cmd + list(args), capture_output=True, text=True, encoding="utf-8",
                           env=env or self.env(), timeout=120)
        self.assert_no_secrets(p.stdout + p.stderr)
        return p

    def assert_no_secrets(self, text):
        self.outputs.append(text)
        for secret in [self.key, self.anon, *self.api.tokens]:
            self.assertNotIn(secret, text)
        self.assertIsNone(fu.SECRET_SHAPES.search(text), text)
        self.assertNotIn("eyJ", text)

    def lines(self, p):
        return [ln for ln in p.stdout.splitlines() if ln.strip()]

    def outcomes(self, p):
        """{file name: outcome} from the lines before the summary."""
        return {os.path.basename(ln[15:].split("  ", 1)[0]): ln[:13].strip() for ln in self.lines(p)[:-1]}

    def log(self, name, **kw):
        return make_log(os.path.join(self.logs, name), **kw)


class TestCli(CliCase):
    def test_uploads_by_flight_controller_then_already_there(self):
        small = self.log("00000001.BIN", size=50_000)
        big = self.log("00000002.BIN", size=7 * 1024 * 1024 + 123)
        p = self.cli(self.logs)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        lines = self.lines(p)
        self.assertEqual(len(lines), 3)
        for path, line in zip((small, big), lines):
            self.assertTrue(line.startswith(f"uploaded       {path}  -> Quiver 1 (Q-0001) (by its flight controller)"),
                            line)
        self.assertEqual(lines[-1], "2 uploaded, 0 already there, 0 unmatched, 0 too new, 0 failed")

        begins = self.api.calls("key_begin_upload")
        self.assertEqual([b["p_file_name"] for b in begins], ["00000001.BIN", "00000002.BIN"])
        for b, path in zip(begins, (small, big)):
            with open(path, "rb") as f:
                data = f.read()
            self.assertEqual((b["p_aircraft_id"], b["p_fc_uid"], b["p_fc_board"], b["p_allow_mismatch"]),
                             ("a1", UID, "Pixhawk6C", False))
            self.assertEqual((b["p_checksum"], b["p_size_bytes"]), (hashlib.sha256(data).hexdigest(), len(data)))
            self.assertEqual(b["p_started_at"], "2026-01-05T03:46:22.000Z")
            self.assertNotIn("p_title", b)  # the server titles it with the file name
            row = next(r for r in self.api.logs.values() if r["checksum"] == b["p_checksum"])
            self.assertEqual((row["status"], self.api.objects[row["object_path"]]), ("uploaded", data))
        self.assertEqual(begins[0]["p_session_id"], begins[1]["p_session_id"])  # one per aircraft

        # tus for every size: token in x-signature only, 6 MB chunks, our own host
        posts, patches = self.api.tus_calls("POST"), self.api.tus_calls("PATCH")
        self.assertEqual(len(posts), 2)
        self.assertEqual(len(patches), 3)  # 1 + 2
        bodies = [b for m, pth, h, b in self.api.requests if m == "PATCH"]
        self.assertEqual([len(b) for b in bodies[1:]], [6 * 1024 * 1024, 1024 * 1024 + 123])
        for method, path, headers, body in self.api.requests:
            self.assertNotIn(self.key, path)
            self.assertNotIn(self.key, json.dumps(headers))
            self.assertNotIn("Bearer " + self.key, json.dumps(headers))
            for token in self.api.tokens:
                self.assertNotIn(token, path)
            if path.startswith("/rest/v1/rpc/"):
                self.assertEqual(json.loads(body)["p_key"], self.key)
                self.assertNotIn("x-signature", {k.lower() for k in headers})
            else:
                self.assertIn({k.lower(): v for k, v in headers.items()}.get("x-signature"), self.api.tokens)
        self.assertFalse(any("/object/upload/sign/" in p for _, p, _, _ in self.api.requests))  # no PUT

        before = len(self.api.requests)
        p = self.cli(self.logs)
        self.assertEqual(p.returncode, 0)
        self.assertEqual([ln.split()[0:2] for ln in self.lines(p)[:2]], [["already", "there"]] * 2)
        self.assertEqual(self.lines(p)[-1], "0 uploaded, 2 already there, 0 unmatched, 0 too new, 0 failed")
        self.assertEqual([p for _, p, _, _ in self.api.requests[before:]],
                         ["/rest/v1/rpc/key_whoami", "/rest/v1/rpc/key_known_checksums"])

    def test_too_big_is_reported_not_failed(self):
        # over the app's limit: no retry can upload it, so it's not a failure
        path = self.log("00000003.BIN", size=50_000)
        os.truncate(path, 400 * 1024 * 1024 + 1)  # sparse: nothing is written
        old = time.time() - 3600
        os.utime(path, (old, old))
        p = self.cli(self.logs)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        lines = self.lines(p)
        self.assertTrue(lines[0].startswith(f"too big        {path}  400.0 MB is over the app's 400 MB limit"),
                        lines[0])
        self.assertEqual(lines[-1], "0 uploaded, 0 already there, 0 unmatched, 0 too new, 0 failed, 1 too big")
        self.assertEqual(self.api.calls("key_begin_upload"), [])
        j = self.cli(self.logs, "--json")
        self.assertEqual(json.loads(self.lines(j)[-1])["summary"]["too_big"], 1)

    def test_unmatched_then_fallback(self):
        f = self.log("00000003.BIN", uid=UNKNOWN, board="Pixhawk6C-arrow")
        p = self.cli(self.logs)
        self.assertEqual(p.returncode, 0)
        line = self.lines(p)[0]
        self.assertTrue(line.startswith(f"unmatched      {f}  flight controller Pixhawk6C-arrow {UNKNOWN} isn't linked"),
                        line)
        self.assertIn("--aircraft SERIAL", line)
        self.assertEqual(self.api.calls("key_begin_upload"), [])

        p = self.cli(self.logs, "--aircraft", "q-0002")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("-> Q-0002 (by --aircraft)", self.lines(p)[0])
        (b,) = self.api.calls("key_begin_upload")
        self.assertEqual((b["p_aircraft_id"], b["p_fc_uid"], b["p_allow_mismatch"]), ("a2", UNKNOWN, False))

    def test_a_match_is_never_overridden(self):
        self.log("00000004.BIN")
        p = self.cli(self.logs, "--aircraft", "Q-0002", "--force-aircraft")
        self.assertIn("-> Quiver 1 (Q-0001) (by its flight controller)", self.lines(p)[0])
        (b,) = self.api.calls("key_begin_upload")
        self.assertEqual((b["p_aircraft_id"], b["p_allow_mismatch"]), ("a1", False))

    def test_fallback_linked_to_another_flight_controller_needs_force(self):
        self.log("00000005.BIN", uid=UNKNOWN)
        p = self.cli(self.logs, "--aircraft", "Q-0003")
        self.assertEqual(p.returncode, 0)
        self.assertIn(f"Quiver 3 (Q-0003) is linked to flight controller {UID3}", self.lines(p)[0])
        self.assertIn("--force-aircraft", self.lines(p)[0])
        self.assertEqual(self.api.calls("key_begin_upload"), [])
        p = self.cli(self.logs, "--aircraft", "Q-0003", "--force-aircraft")
        self.assertIn("-> Quiver 3 (Q-0003) (by --aircraft)", self.lines(p)[0])
        (b,) = self.api.calls("key_begin_upload")
        self.assertEqual((b["p_aircraft_id"], b["p_allow_mismatch"]), ("a3", True))

    def test_linked_to_an_aircraft_the_key_cant_write(self):
        self.log("00000006.BIN", uid=UID9)
        p = self.cli(self.logs, "--aircraft", "Q-0002")
        self.assertEqual(p.returncode, 0)
        self.assertIn(f"unmatched      {os.path.join(self.logs, '00000006.BIN')}  flight controller {UID9} is "
                      "linked to Q-0009", self.lines(p)[0])

    def test_no_board_line(self):
        self.log("00000007.BIN", uid=None)
        p = self.cli(self.logs)
        self.assertIn("no board line in its first 8 MB", self.lines(p)[0])
        p = self.cli(self.logs, "--aircraft", "Q-0003")
        self.assertIn("uploaded", self.lines(p)[0])
        (b,) = self.api.calls("key_begin_upload")
        self.assertEqual((b["p_aircraft_id"], b["p_fc_uid"], b["p_fc_board"]), ("a3", None, None))

    def test_too_new_empty_and_clock_skew(self):
        self.log("00000008.BIN", mtime=time.time() - 30)
        self.log("00000009.BIN", mtime=time.time() + 3 * 3600)  # a card's FAT time zone
        empty = os.path.join(self.logs, "00000010.BIN")
        open(empty, "wb").close()
        os.utime(empty, (time.time() - 3600,) * 2)
        p = self.cli(self.logs)
        self.assertEqual(p.returncode, 0)
        self.assertEqual(self.outcomes(p), {"00000008.BIN": "too new", "00000009.BIN": "uploaded",
                                            "00000010.BIN": "empty"})
        self.assertRegex(p.stdout, r"00000008.BIN  changed 3\d s ago; a later run takes it")
        self.assertEqual(self.lines(p)[-1], "1 uploaded, 0 already there, 0 unmatched, 1 too new, 0 failed, 1 empty")
        p = self.cli(self.logs, "--min-age", "0")
        self.assertEqual(self.outcomes(p), {"00000008.BIN": "uploaded", "00000009.BIN": "already there",
                                            "00000010.BIN": "empty"})

    def test_dry_run_changes_nothing(self):
        self.log("00000011.BIN")
        self.log("00000012.BIN", uid=UNKNOWN)
        self.log("00000013.BIN", mtime=time.time())
        p = self.cli(self.logs, "--dry-run", "--aircraft", "Q-0002")
        self.assertEqual(p.returncode, 0)
        self.assertEqual(self.outcomes(p), {"00000011.BIN": "would upload", "00000012.BIN": "would upload",
                                            "00000013.BIN": "too new"})
        self.assertIn("00000011.BIN  -> Quiver 1 (Q-0001) (by its flight controller)", p.stdout)
        self.assertIn("00000012.BIN  -> Q-0002 (by --aircraft)", p.stdout)
        self.assertEqual(self.lines(p)[-1], "dry run: 2 to upload, 0 already there, 0 unmatched, 1 too new, 0 failed")
        self.assertEqual(self.api.calls("key_begin_upload"), [])
        self.assertEqual(self.api.tus_calls(), [])
        self.assertFalse(os.path.exists(self.state))

    def test_json_and_log(self):
        self.log("00000014.BIN")
        self.log("00000015.BIN", uid=UNKNOWN)
        log = os.path.join(self.tmp, "logs-out", "upload.log")
        p = self.cli(self.logs, "--json", "--log", log)
        objs = [json.loads(ln) for ln in self.lines(p)]
        self.assertEqual([o.get("outcome") for o in objs[:2]], ["uploaded", "unmatched"])
        self.assertEqual(objs[0]["aircraft"]["serial"], "Q-0001")
        self.assertEqual((objs[0]["via"], objs[0]["fc_uid"]), ("matched", UID))
        self.assertEqual(objs[1]["fc_uid"], UNKNOWN)
        self.assertEqual(objs[-1]["summary"]["uploaded"], 1)
        self.assertEqual((objs[-1]["summary"]["unmatched"], objs[-1]["exit"]), (1, 0))
        with open(log) as f:
            logged = [json.loads(ln) for ln in f]
        self.assertEqual([dict(o, time=None) for o in logged], [dict(o, time=None) for o in objs])
        self.assert_no_secrets(open(log).read())

        p = self.cli(self.logs, "--log", log)
        with open(log) as f:
            text = f.read().splitlines()[-3:]
        self.assertEqual([t.split(" ", 1)[1] for t in text], self.lines(p))
        self.assert_no_secrets("\n".join(text))

    def test_a_failure_is_reported_and_the_run_goes_on(self):
        self.log("00000016.BIN")
        self.log("00000017.BIN")
        self.api.patch_refuse = "00000016"
        p = self.cli(self.logs)
        self.assertEqual(p.returncode, 1)
        lines = self.lines(p)
        self.assertTrue(lines[0].startswith("failed "), lines[0])
        self.assertIn("storage refused a chunk at 0: HTTP 400", lines[0])
        self.assertTrue(lines[1].startswith("uploaded "))
        self.assertEqual(lines[-1], "1 uploaded, 0 already there, 0 unmatched, 0 too new, 1 failed")
        (fail,) = self.api.calls("key_fail_upload")
        row = self.api.logs[fail["p_log_id"]]
        self.assertEqual(row["status"], "error")
        self.assertTrue(row["error"].startswith("upload didn't finish: storage refused a chunk"))
        # next run: the key's unfinished upload resumes with a fresh tus upload
        self.api.patch_refuse = None
        posts = len(self.api.tus_calls("POST"))
        p = self.cli(self.logs)
        self.assertEqual(p.returncode, 0)
        self.assertIn("(by its flight controller), resumed", self.lines(p)[0])
        self.assertEqual(len(self.api.tus_calls("POST")), posts + 1)
        self.assertEqual(row["status"], "uploaded")

    def test_resumed_starts_a_fresh_tus_upload_and_object_there_goes_to_finish(self):
        self.log("00000018.BIN")
        self.log("00000019.BIN")
        self.api.begin_resumed.add("00000018.BIN")
        self.api.object_exists.add("00000019.BIN")
        p = self.cli(self.logs)
        self.assertEqual(p.returncode, 0, p.stdout)
        posts = self.api.tus_calls("POST")
        self.assertEqual(len(posts), 1)  # only 18; 19's object is there already
        self.assertEqual(self.api.tus_calls("HEAD"), [])
        self.assertEqual(len(self.api.calls("key_finish_upload")), 2)
        self.assertIn("resumed", self.lines(p)[0])

    def test_exit_2_for_key_and_config_problems(self):
        self.log("00000020.BIN")
        if not WINDOWS:  # no mode bits to check there
            os.chmod(self.key_file, 0o644)
            p = self.cli(self.logs)
            self.assertEqual(p.returncode, 2)
            self.assertIn("chmod 600", p.stderr)
            self.assertEqual(self.api.requests, [])
            os.chmod(self.key_file, 0o600)

        p = self.cli(self.logs, key_file=False, env=self.env(**home_env(self.tmp)))
        self.assertEqual((p.returncode, "no upload key at" in p.stderr), (2, True))

        p = self.cli(self.logs, "--aircraft", "Q-9999")
        self.assertEqual(p.returncode, 2)
        self.assertIn("--aircraft Q-9999 isn't one this key can upload to (it can: Q-0001, Q-0002, Q-0003)", p.stderr)

        for args in ([os.path.join(self.tmp, "nope")], [self.key_file], []):
            self.assertEqual(self.cli(*args).returncode, 2, args)

        self.api.revoked = True
        p = self.cli(self.logs)
        self.assertEqual(p.returncode, 2)
        self.assertIn("upload key not accepted", p.stderr)
        self.assertIn("profile page", p.stderr)

        p = self.cli(self.logs, "--json")
        self.assertEqual(p.returncode, 2)
        self.assertEqual(json.loads(self.lines(p)[-1])["exit"], 2)

    def test_key_from_the_environment(self):
        self.log("00000021.BIN")
        env = self.env(FLIGHTS_UPLOAD_KEY=self.key, **home_env(self.tmp))
        p = self.cli(self.logs, key_file=False, env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("uploaded", p.stdout)

    def test_a_second_run_leaves_it_to_the_first(self):
        self.log("00000022.BIN")
        fd = hold_lock(self.state + ".lock")
        try:
            p = self.cli(self.logs)
        finally:
            os.close(fd)
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""))
        self.assertEqual(self.api.requests, [])
        self.assertTrue(os.path.exists(self.state + ".again"))  # the note for the run holding the lock
        self.assertEqual(self.cli(self.logs).returncode, 0)
        self.assertFalse(os.path.exists(self.state + ".again"))

    def test_secrets_never_show_even_when_the_server_echoes_them(self):
        self.log("00000023.BIN")
        self.log("00000024.BIN")
        self.log("LEAK.BIN")
        self.api.echo_secrets = True
        self.api.patch_refuse = "00000024"
        self.api.begin_errors["LEAK.BIN"] = (400, {"message": f"bad request with {self.key} and {self.anon}"})
        log = os.path.join(self.tmp, "leak.log")
        for extra in ([], ["--json"], ["--verbose"], ["--verbose", "--json"], ["--dry-run", "-v"]):
            p = self.cli(self.logs, "--log", log, *extra)
            if "--dry-run" not in extra:
                self.assertIn("[redacted]", p.stdout + p.stderr)
        self.api.revoked = True
        p = self.cli(self.logs, "-v", "--log", log)
        self.assertEqual(p.returncode, 2)
        p = self.cli("whoami", "-v", "--log", log)
        self.assertEqual(p.returncode, 2)
        with open(log) as f:
            self.assert_no_secrets(f.read())
        self.assertGreater(len(self.api.tokens), 0)

    def test_whoami(self):
        p = self.cli("whoami")
        self.assertEqual(p.returncode, 0, p.stderr)
        out = p.stdout
        self.assertIn(f"key       test key ({self.key[:12]}…), expires never", out)
        self.assertIn("owner     Operator Test", out)
        self.assertIn(f"Quiver 1 (Q-0001)  {UID}", out)
        self.assertIn("Q-0002             no flight controller linked", out)
        self.assertNotIn(self.key, out)
        p = self.cli("whoami", "--json")
        self.assertEqual(json.loads(p.stdout)["key"]["prefix"], self.key[:12])
        self.api.revoked = True
        self.assertEqual(self.cli("whoami").returncode, 2)

    @unittest.skipUnless(sys.platform in ("darwin", "linux"), "card mounts are macOS and Linux")
    def test_cards(self):
        mount = ["Volumes", "NO NAME"] if sys.platform == "darwin" else ["media", "pi", "NO NAME"]
        card = os.path.join(self.tmp, "root", *mount, "APM", "LOGS")
        make_log(os.path.join(card, "00000025.BIN"))
        with open(os.path.join(card, "._00000025.BIN"), "wb") as f:
            f.write(b"\0\x05\x16\x07" + b"\0" * 4092)
        p = self.cli("--cards", env=self.env(FLIGHTS_CARDS_ROOT=os.path.join(self.tmp, "root")))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.lines(p)[-1], "1 uploaded, 0 already there, 0 unmatched, 0 too new, 0 failed")
        self.assertTrue(self.lines(p)[0].endswith("(by its flight controller)"))
        # no card at all: nothing to do, and no network
        before = len(self.api.requests)
        p = self.cli("--cards", env=self.env(FLIGHTS_CARDS_ROOT=os.path.join(self.tmp, "empty")))
        self.assertEqual((p.returncode, self.lines(p)), (0, ["0 uploaded, 0 already there, 0 unmatched, 0 too new, 0 failed"]))
        self.assertEqual(len(self.api.requests), before)

    @windows_only
    def test_cards_on_windows(self):
        # FLIGHTS_CARDS_ROOT's folders stand for drive letters there
        card = os.path.join(self.tmp, "root", "E", "APM", "LOGS")
        make_log(os.path.join(card, "00000025.BIN"))
        os.makedirs(os.path.join(self.tmp, "root", "F", "DCIM"))
        p = self.cli("--cards", env=self.env(FLIGHTS_CARDS_ROOT=os.path.join(self.tmp, "root")))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.lines(p)[-1], "1 uploaded, 0 already there, 0 unmatched, 0 too new, 0 failed")
        self.assertIn(os.path.join(card, "00000025.BIN"), self.lines(p)[0])

    def test_never_writes_to_the_source(self):
        files = [self.log(f"000000{n}.BIN") for n in (26, 27)]
        self.log("00000028.BIN", uid=UNKNOWN)
        self.api.patch_refuse = "00000027"
        before = {f: (os.stat(os.path.join(self.logs, f)).st_mtime_ns, open(os.path.join(self.logs, f), "rb").read())
                  for f in os.listdir(self.logs)}
        listing = sorted(os.listdir(self.logs))
        self.cli(self.logs)
        self.cli(self.logs, "--aircraft", "Q-0002")
        self.assertEqual(sorted(os.listdir(self.logs)), listing)
        for f, (mtime, data) in before.items():
            p = os.path.join(self.logs, f)
            self.assertEqual((os.stat(p).st_mtime_ns, open(p, "rb").read()), (mtime, data))
        self.assertEqual(len(files), 2)


class InProcessCase(CliCase):
    """main() in this process, for what a subprocess can't show quickly:
    retries without the real backoff, and which files get read."""

    def setUp(self):
        super().setUp()
        self.addCleanup(signal.signal, signal.SIGTERM, signal.getsignal(signal.SIGTERM))
        patcher = mock.patch.dict(os.environ, self.env(), clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        delays = mock.patch.object(fu, "RETRY_DELAYS", (0, 0, 0))
        delays.start()
        self.addCleanup(delays.stop)

    def main(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = fu.main(["--key-file", self.key_file, "--state", self.state, *args])
        self.assert_no_secrets(out.getvalue() + err.getvalue())
        return code, out.getvalue(), err.getvalue()


class TestInProcess(InProcessCase):
    def test_transient_trouble_is_retried(self):
        self.log("00000030.BIN", size=7 * 1024 * 1024)
        self.api.patch_status_once = [503, 502]
        self.api.patch_drop_once = 1  # the server takes a chunk, the answer is lost: 409, HEAD, go on
        code, out, err = self.main(self.logs, "-v")
        self.assertEqual(code, 0, out + err)
        self.assertIn("1 uploaded", out)
        self.assertGreaterEqual(len(self.api.tus_calls("HEAD")), 1)
        (row,) = self.api.logs.values()
        self.assertEqual(row["status"], "uploaded")
        with open(os.path.join(self.logs, "00000030.BIN"), "rb") as f:
            self.assertEqual(self.api.objects[row["object_path"]], f.read())

    def test_server_gone(self):
        self.log("00000031.BIN")
        self.api.stop()
        code, out, err = self.main(self.logs)
        self.assertEqual(code, 1)
        self.assertIn("can't reach 127.0.0.1", err)

    def test_the_state_saves_reading_a_card_again(self):
        self.log("00000032.BIN", size=100_000)
        self.log("00000033.BIN", size=100_000, uid=UNKNOWN)
        reads = []
        real = fu.read_log
        with mock.patch.object(fu, "read_log", side_effect=lambda p: reads.append(p) or real(p)):
            self.assertEqual(self.main(self.logs)[0], 0)
            self.assertEqual(len(reads), 2)
            code, out, _ = self.main(self.logs)
            self.assertEqual(len(reads), 2)  # nothing read end to end again
        self.assertIn("already there", out)
        with open(self.state) as f:
            files = json.load(f)["files"]
        outcomes = sorted(e["outcome"] for e in files.values())
        self.assertEqual(outcomes, ["already there", "unmatched"])
        self.assertTrue(all(len(e["sha256"]) == 64 for e in files.values()))

    def test_a_card_that_goes_in_meanwhile_gets_a_pass(self):
        self.log("00000035.BIN")
        real_go, second = fu.Run.go, []

        def go(run, files, problems):
            if not second:
                # another card goes in while this run is busy: its run finds the lock taken
                self.log("00000036.BIN")
                second.append(self.cli(self.logs))
            return real_go(run, files, problems)

        with mock.patch.object(fu.Run, "go", go):
            code, out, err = self.main(self.logs)
        self.assertEqual((second[0].returncode, second[0].stdout), (0, ""))
        self.assertEqual(code, 0, out + err)
        self.assertEqual(out.splitlines()[-1], "2 uploaded, 0 already there, 0 unmatched, 0 too new, 0 failed")
        self.assertEqual(len(self.api.calls("key_begin_upload")), 2)
        self.assertFalse(os.path.exists(self.state + ".again"))

    def test_interrupted_upload_is_marked(self):
        self.log("00000034.BIN", size=7 * 1024 * 1024)
        real = fu.Api.request

        def stop_at_patch(api, method, *a, **kw):
            if method == "PATCH":
                raise KeyboardInterrupt
            return real(api, method, *a, **kw)

        with mock.patch.object(fu.Api, "request", stop_at_patch):
            code, out, err = self.main(self.logs)
        self.assertEqual(code, 1)
        self.assertIn("interrupted", err)
        (row,) = self.api.logs.values()
        self.assertEqual(row["error"], "upload didn't finish: interrupted")


@unittest.skipUnless(sys.platform == "darwin", "notifications are macOS")
class TestNotify(InProcessCase):
    def test_notifies_only_when_there_is_news(self):
        self.log("00000040.BIN")
        self.log("00000041.BIN", uid=UNKNOWN)
        with mock.patch.object(fu.subprocess, "run") as run:
            self.assertEqual(self.main(self.logs, "--notify")[0], 0)
            (call,) = run.call_args_list
            argv = call.args[0]
            self.assertEqual(argv[0], "/usr/bin/osascript")
            self.assertEqual(argv[-2], f"1 log uploaded; 1 unmatched (flight controller {UNKNOWN}: link it on "
                                       "its aircraft's page)")
            self.assertEqual(argv[-1], "Arrow flight logs")
            run.reset_mock()
            self.assertEqual(self.main(self.logs, "--notify")[0], 0)  # already there + unmatched again
            self.assertEqual(len(run.call_args_list), 1)
            os.remove(os.path.join(self.logs, "00000041.BIN"))
            run.reset_mock()
            self.main(self.logs, "--notify")  # nothing new: quiet
            self.assertEqual(run.call_args_list, [])


if __name__ == "__main__":
    unittest.main()
