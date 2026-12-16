#!/usr/bin/env python3
"""Arrow flight logs with a key: upload them to flights.arrowair.com, or pull
them down for review.

    python3 -I arrow_flights.py upload [options] PATH...  files and folders (*.bin, any case)
    python3 -I arrow_flights.py upload --cards            every mounted SD card's APM/LOGS
    python3 -I arrow_flights.py pull [filters] [options]  logs from the app into a folder
    python3 -I arrow_flights.py list [filters]            what pull would fetch
    python3 -I arrow_flights.py edit --flight ID [details]  a flight's title, notes, tags, pilot
    python3 -I arrow_flights.py whoami                    the key's owner, scopes and aircraft

upload: each log files itself under the aircraft linked to its flight
controller (the board line at the start of the log, e.g. 'Pixhawk6C 003D004A
33335101 31313837'). A log from a flight controller no aircraft of yours is
linked to goes to --aircraft SERIAL when you give one; otherwise it's left
unmatched, with its ID printed so someone can link it on the aircraft page.
Logs already on the app are skipped by checksum. Nothing on the card is
changed or deleted. Without a command, the arguments are upload's (the v2.8
flights_upload.py took them that way).

pull: the logs that match the filters (--aircraft, --type, --since, --until,
--uploaded-since, --fc, --flight), GPS-stripped unless --raw, into
<out>/<serial>/<YYYY-MM-DD>/<file>.bin with a manifest.jsonl. Raw logs come
only where the key's owner may read them in the app; the others are reported,
never swapped for the GPS-stripped copy. A second run fetches only what's
missing.

edit: set a flight's title (--title), notes (--notes, --append-notes, or
--notes-file/--append-notes-file, '-' for stdin), tags (--tag replaces them,
--add-tag/--remove-tag change some, --no-tags) and pilot (--pilot me, a
name, a profile id, or none). upload takes the same flags for each flight it
makes: --title works with any upload key, the rest need Edit flight details.

The key: make one on your profile page (https://flights.arrowair.com/profile)
with Upload logs, Download logs, Edit flight details, or a mix, and save it in
~/.config/arrow-flights/key (chmod 600; on Windows %APPDATA%\\arrow-flights\\key),
or set FLIGHTS_KEY. The key, the storage tokens and the signed download links
it gets are never printed.

Exit 0 when nothing failed, 1 when something failed, 2 for a key or config
problem. Standard library only, Python 3.9+ (macOS's /usr/bin/python3,
Debian's python3, python.org's on Windows). docs/keys.md has the rest;
docs/agents.md is for scripts and AI agents.
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import glob
import hashlib
import http.client
import json
import os
import re
import signal
import ssl
import stat
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

try:
    import fcntl
except ImportError:  # Windows: msvcrt locks instead
    fcntl = None
try:
    import msvcrt
except ImportError:  # not Windows
    msvcrt = None

VERSION = "2.1"

# Production. The anon key is the publishable one every browser gets: it's in
# the web app's bundle on https://flights.arrowair.com (assets/index-*.js, the
# JWT next to https://supabase.arrowair.com, payload role anon; rotated Dec 14 2026).
# It only lets a client talk to the API; the key says who's calling.
DEFAULT_API_URL = "https://supabase.arrowair.com"
DEFAULT_ANON_KEY = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
    "eyJyb2xlIjoiYW5vbiIsImlzcyI6InN1cGFiYXNlIiwiaWF0IjoxNzk3MjY1MDg5LCJleHAiOjIxMTI2MjUwODl9."
    "t1DhKeAe7kjp3s0TlfjFf3DP3XonzMu45y76BX0AYxU"
)
PROFILE_URL = "https://flights.arrowair.com/profile"
KEY_PATTERN = re.compile(r"aft_[A-Za-z0-9_-]{43}")
USER_AGENT = f"arrow-flights/{VERSION} (python {sys.version.split()[0]})"
WINDOWS = os.name == "nt"

# What the server takes (migration 20261211130000_v26_upload_keys.sql):
# key_known_checksums answers up to 1000 at a time, key_begin_upload refuses
# files over storage's 400 MB limit, and storage's tus endpoint wants 6 MB
# chunks (src/lib/logs.ts). A bigger log is 'too big', not a failure: no
# retry can upload it, so it's reported, not retried every run. (The limit
# stays because the parser needs roughly 7-10x a log's size in memory.)
CHECK_BATCH = 1000
MAX_BYTES = 400 * 1024 * 1024
CHUNK_BYTES = 6 * 1024 * 1024

# And for pulling (20261211150000_v29_download_keys.sql): key_list_logs
# answers 500 logs a page, key_download_urls and key_log_params take 100 ids,
# and a download link is good for 10 minutes. Links are asked for a few at a
# time, just before their downloads start; one that has less than
# URL_SPARE_S left when its turn comes is asked for again.
LIST_PAGE = 500
URL_BATCH = 100
PARAMS_BATCH = 50
URL_SPARE_S = 120
MAX_JOBS = 8

# And for flight details (20261215220000_v30_edit_keys.sql): key_update_flight
# takes a title of 200 characters at most, notes of 20,000, tag names of 1 to
# 40 (lowercase, no commas or control characters), 10 tags on a flight.
TITLE_MAX = 200
NOTES_MAX = 20000
TAG_MAX = 40
TAGS_MAX = 10
CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
UUID_IN = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")

# Transient trouble (a dropped connection, a timeout, a 502 from the edge) is
# tried again after these many seconds; then the file fails and the next run
# picks it up where it stopped.
RETRY_DELAYS = (2, 5, 15)
RETRY_STATUSES = (429, 500, 502, 503, 504)

# Where SD cards mount: macOS under /Volumes, Linux desktops under
# /media/<user>/<label> (Debian, Raspberry Pi OS) or /run/media/<user>/<label>
# (Fedora, Arch), and /media/<label> when mounted by hand or by usbmount.
# Windows gives each card a drive letter (removable_drives). FLIGHTS_CARDS_ROOT
# looks under another folder instead of / (tests; on Windows its subfolders
# stand for drives).
CARD_MOUNTS = {
    "darwin": ["Volumes/*"],
    "linux": ["media/*/*", "run/media/*/*", "media/*"],
}
DRIVE_REMOVABLE = 2  # GetDriveTypeW

OUTCOMES = ("uploaded", "already there", "unmatched", "too new", "failed", "empty", "too big")
PULL_OUTCOMES = ("pulled", "already there", "no raw access", "not available", "failed")


class ConfigError(Exception):
    """A key or configuration problem: the run stops with exit code 2."""


class ApiError(Exception):
    """The server said no (a PostgREST error or a storage refusal)."""

    def __init__(self, status, code, message, hint=None):
        super().__init__(message)
        self.status, self.code, self.message, self.hint = status, code, message, hint


class KeyRefused(ApiError):
    """28000 / HTTP 403: unknown, revoked or expired key, its owner is gone,
    or it lacks the scope (the hint says which)."""


class NetError(Exception):
    """The server couldn't be reached, even after the retries."""


class UploadError(Exception):
    """Sending the bytes went wrong in a way retrying didn't fix."""


class DownloadError(Exception):
    """Fetching a log went wrong in a way retrying didn't fix."""


# ---------------------------------------------------------------------------
# The head of a log: board line and GPS start time, read the way
# src/lib/binlog.ts extractLogInfo reads them in the browser
# ---------------------------------------------------------------------------
HEAD1, HEAD2 = 0xA3, 0x95
FMT_TYPE = 0x80  # 128
FMT_LEN = 89  # 3 header + 86 payload
GPS_EPOCH_S = 315964800  # 1980-01-06 UTC
GPS_LEAP_S = 18
EARLIEST_MS = 1262304000000  # 2010-01-01 UTC: an earlier GPS time is junk
# Only the head: the FMT block, the board line and the first GPS messages live
# there.
HEAD_BYTES = 8 * 1024 * 1024

# DataFlash format char -> byte size (enough to walk field offsets)
TYPE_SIZES = {
    "a": 64, "b": 1, "B": 1, "h": 2, "H": 2, "i": 4, "I": 4, "f": 4, "d": 8,
    "n": 4, "N": 16, "Z": 64, "c": 2, "C": 2, "e": 4, "E": 4, "L": 4, "M": 1,
    "q": 8, "Q": 8,
}

BOARD_LINE = re.compile(r"(\S+) ([0-9A-Fa-f]{8}) ([0-9A-Fa-f]{8}) ([0-9A-Fa-f]{8})")


def parse_board_line(text):
    """(fc_board, fc_uid) when `text` is a board line, else None.

    ArduPilot writes it as a MSG at log start: 'Pixhawk6C 003D004A 33335101
    31313837'. The board name changes with the firmware build; the three words
    are the MCU's unique ID and don't, so they're the flight controller ID,
    uppercased with single spaces (aircraft.fc_uid). fullmatch, not match:
    Python's $ also matches before a trailing newline, binlog.ts's doesn't."""
    m = BOARD_LINE.fullmatch(text or "")
    if not m:
        return None
    return m.group(1), " ".join(w.upper() for w in m.groups()[1:])


def _cstr(buf, start, length):
    return bytes(buf[start:start + length]).split(b"\0", 1)[0].decode("latin-1")


def _gps_ms(buf, start, form, cols, latest_ms):
    """A GPS message's time in unix ms when it carries a GPS week, else None."""
    gwk = gms = None
    off = start
    for ch, col in zip(form, cols):
        size = TYPE_SIZES.get(ch)
        if not size or off + size > len(buf):
            return None  # unknown field char or cut short: bail out safely
        if col == "GWk" and ch == "H":
            gwk = struct.unpack_from("<H", buf, off)[0]
        if col == "GMS" and ch == "I":
            gms = struct.unpack_from("<I", buf, off)[0]
        off += size
    if gwk is None or gms is None or gwk == 0:
        return None
    ms = (GPS_EPOCH_S + gwk * 604800 - GPS_LEAP_S) * 1000 + gms
    return ms if EARLIEST_MS <= ms <= latest_ms else None


def _msg_text(buf, start, form, cols):
    """A MSG message's text (its Message column), or None."""
    off = start
    for ch, col in zip(form, cols):
        size = TYPE_SIZES.get(ch)
        if not size or off + size > len(buf):
            return None
        if col == "Message" and ch in "ZNn":
            return _cstr(buf, off, size)
        off += size
    return None


def walk_head(head, now=None):
    """The flight controller and GPS start time from the first bytes of a log.

    Collects FMT definitions, then decodes MSG messages until the first board
    line and GPS messages until one carries a GPS week, the way binlog.ts does
    (it also looks for a position fix, which nothing here needs). An unknown
    message type forces a resync on the next 0xA3 0x95 header. Returns
    {'fc_uid', 'fc_board', 'gps_ms'}, each None when the head doesn't have it."""
    latest_ms = int(((time.time() if now is None else now) + 2 * 86400) * 1000)
    formats = {}
    gps_ms = None
    board = None
    n = len(head)
    i = 0
    while i + 3 <= n:
        if head[i] != HEAD1 or head[i + 1] != HEAD2:
            i = head.find(b"\xa3\x95", i + 1)
            if i < 0:
                break
            continue
        msg_type = head[i + 2]
        if msg_type == FMT_TYPE:
            if i + FMT_LEN > n:
                break
            p = i + 3
            cols = [c for c in _cstr(head, p + 22, 64).split(",") if c]
            formats[head[p]] = (head[p + 1], _cstr(head, p + 2, 4), _cstr(head, p + 6, 16), cols)
            i += FMT_LEN
            continue
        fmt = formats.get(msg_type)
        if fmt is None or fmt[0] < 3:
            i += 3  # unknown type: resync on the next header
            continue
        length, name, form, cols = fmt
        if name == "GPS" and gps_ms is None and i + length <= n:
            gps_ms = _gps_ms(head, i + 3, form, cols, latest_ms)
        elif name == "MSG" and board is None and i + length <= n:
            text = _msg_text(head, i + 3, form, cols)
            if text is not None:
                board = parse_board_line(text)
        if gps_ms is not None and board is not None:
            break
        i += length
    return {
        "fc_uid": board[1] if board else None,
        "fc_board": board[0] if board else None,
        "gps_ms": gps_ms,
    }


def read_log(path):
    """(sha256, head info) in one pass over the file."""
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        head = f.read(HEAD_BYTES)
        digest.update(head)
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    try:
        info = walk_head(head)
    except (IndexError, ValueError, struct.error):
        # a head no log ever had: no board line, no GPS time (binlog.ts too)
        info = {"fc_uid": None, "fc_board": None, "gps_ms": None}
    return digest.hexdigest(), info


FINGERPRINT_BYTES = 64 * 1024


def fingerprint(path, size):
    """A hash of the file's first and last 64 KB. Cards are often all called
    NO NAME and number their logs from 00000001.BIN, and a flight controller
    without GPS time stamps them all alike, so path, size and mtime alone
    could hand one card's checksum to another card's log."""
    digest = hashlib.sha256(str(size).encode())
    with open(path, "rb") as f:
        digest.update(f.read(FINGERPRINT_BYTES))
        if size > FINGERPRINT_BYTES:
            f.seek(max(size - FINGERPRINT_BYTES, FINGERPRINT_BYTES))
            digest.update(f.read(FINGERPRINT_BYTES))
    return digest.hexdigest()


def iso_ms(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z")


# ---------------------------------------------------------------------------
# Finding logs
# ---------------------------------------------------------------------------
def is_log_name(name):
    # '._00000021.BIN' is the AppleDouble file macOS leaves on FAT cards
    return not name.startswith(".") and name.lower().endswith(".bin")


def find_logs(top, problems):
    """Every *.bin under a folder, any case, hidden ones left out. Folders
    that can't be listed go into `problems`."""
    found = []

    def onerror(err):
        problems.append((err.filename or top, err))

    for dirpath, dirnames, filenames in os.walk(top, onerror=onerror):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        found.extend(os.path.join(dirpath, n) for n in sorted(filenames) if is_log_name(n))
    return found


def removable_drives():
    """Windows: the roots of removable drives (SD card readers, USB sticks),
    like 'E:\\'. A fixed disk never counts, however its folders look."""
    import ctypes

    kernel32 = ctypes.windll.kernel32
    mask = kernel32.GetLogicalDrives()
    roots = []
    for i in range(26):
        if mask >> i & 1:
            root = f"{chr(ord('A') + i)}:\\"
            if kernel32.GetDriveTypeW(ctypes.c_wchar_p(root)) == DRIVE_REMOVABLE:
                roots.append(root)
    return roots


def card_log_dirs(root="/", platform=None, drives=None):
    """Every mounted card's APM/LOGS folder, and the ones we may not read.

    stat, not os.path.isdir: isdir says False when macOS hasn't let this
    program read removable volumes yet, and that has to be said, not skipped.
    On Windows the cards are the removable drives (`drives` stands in for
    them in tests)."""
    platform = platform or sys.platform
    if platform == "win32":
        if drives is None:
            drives = (removable_drives() if root in ("/", "", None)
                      else sorted(glob.glob(os.path.join(root, "*"))))
        mounts = list(drives)
    else:
        patterns = CARD_MOUNTS["darwin" if platform == "darwin" else "linux"]
        # split, so the separators come out the host's own (tests run these on Windows too)
        mounts = [m for pattern in patterns for m in sorted(glob.glob(os.path.join(root, *pattern.split("/"))))]
    found, problems, seen = [], [], set()
    for mount in mounts:
        logs = os.path.join(mount, "APM", "LOGS")
        try:
            st = os.stat(logs)
        except PermissionError as err:
            problems.append((logs, err))
            continue
        except OSError:
            continue
        real = os.path.realpath(logs)
        if stat.S_ISDIR(st.st_mode) and real not in seen:
            seen.add(real)
            found.append(logs)
    return found, problems


def gather(paths, cards, cards_root="/"):
    """The logs to look at, each once, in path order, and the places that
    couldn't be read."""
    files, problems = [], []
    for p in paths:
        try:
            st = os.stat(p)
        except FileNotFoundError:
            raise ConfigError(f"no such file or folder: {p}") from None
        except PermissionError as err:
            problems.append((p, err))  # macOS may not have let us read the card yet
            continue
        except OSError as err:
            raise ConfigError(f"can't use {p}: {err.strerror or err}") from None
        if stat.S_ISDIR(st.st_mode):
            files.extend(find_logs(p, problems))
        elif stat.S_ISREG(st.st_mode):
            if not p.lower().endswith(".bin"):
                raise ConfigError(f"{p} isn't a .bin log")
            files.append(p)
        else:
            raise ConfigError(f"{p} is neither a file nor a folder")
    if cards:
        dirs, card_problems = card_log_dirs(cards_root)
        problems.extend(card_problems)
        for d in dirs:
            files.extend(find_logs(d, problems))
    unique, seen = [], set()
    for f in files:
        real = os.path.realpath(f)
        if real not in seen:
            seen.add(real)
            unique.append(f)
    return sorted(unique), problems


# ---------------------------------------------------------------------------
# What earlier runs learned: path, size, mtime -> sha256 and outcome
# ---------------------------------------------------------------------------
def cache_dir():
    """The user's cache folder for this tool."""
    if WINDOWS:
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser(os.path.join("~", "AppData", "Local"))
    elif sys.platform == "darwin":
        base = os.path.expanduser("~/Library/Caches")
    else:
        base = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    return os.path.join(base, "arrow-flights")


def default_state_path():
    return os.path.join(cache_dir(), "upload-state.json")


class State:
    """Remembers each file's checksum and head by path, size, mtime and
    fingerprint, so a card that goes back in isn't read end to end again.
    The app stays the judge of what's uploaded: every run asks it."""

    KEEP = 20000  # entries, newest first; a busy card reader sees ~100 a week

    def __init__(self, path, out):
        self.path, self.out = path, out
        self.files = {}
        if not path:
            return
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if data.get("version") == 1 and isinstance(data.get("files"), dict):
                self.files = data["files"]
        except FileNotFoundError:
            pass
        except (OSError, ValueError, AttributeError) as err:
            out.info(f"state {path} unreadable ({err}); starting over")

    def recall(self, path, size, mtime_ns, fp):
        e = self.files.get(os.path.abspath(path))
        if e and e.get("size") == size and e.get("mtime_ns") == mtime_ns and e.get("fingerprint") == fp:
            return e
        return None

    def remember(self, path, **fields):
        e = self.files.setdefault(os.path.abspath(path), {})
        e.update(fields, seen=int(time.time()))

    def save(self):
        if not self.path:
            return
        files = self.files
        if len(files) > self.KEEP:
            newest = sorted(files.items(), key=lambda kv: kv[1].get("seen", 0), reverse=True)
            files = dict(newest[:self.KEEP])
            self.files = files
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = f"{self.path}.{os.getpid()}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "files": files}, f, separators=(",", ":"))
        os.replace(tmp, self.path)


def lock_file(path):
    """An exclusive lock on `path` (made if missing), or None when another
    process holds it. flock on macOS and Linux, msvcrt.locking on Windows;
    either way the lock goes when the process does, however it ends."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        elif msvcrt is not None:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    except OSError:
        os.close(fd)
        return None
    return fd


def take_lock(state_path):
    """An exclusive lock next to the state file, or None when another run
    holds it. Card mounts come in bursts (two partitions, a reader and a
    card), and two runs would upload the same files side by side.

    Every run first leaves a note (<state>.again) and the one holding the lock
    looks for it after each pass: a card that goes in while another is
    uploading gets its own pass then, not at the next mount."""
    try:
        os.makedirs(os.path.dirname(state_path) or ".", exist_ok=True)
        with open(state_path + ".again", "w"):
            pass
    except OSError:
        pass
    if fcntl is None and msvcrt is None:
        return -1  # no lock to take: go ahead
    return lock_file(state_path + ".lock")


# ---------------------------------------------------------------------------
# Output: one line per file, scrubbed
# ---------------------------------------------------------------------------
# Anything shaped like a key, or like a JWT (the anon key, storage tokens,
# signed download links), whole or cut short
SECRET_SHAPES = re.compile(r"aft_[A-Za-z0-9_-]{43}|eyJ[A-Za-z0-9_-]{8,}(?:\.[A-Za-z0-9_-]*)*")


class Output:
    """Everything the run says goes through here: stdout (one line per file
    and a summary, or JSON lines with --json), stderr for errors and
    --verbose, the --log file. All of it is scrubbed of the key, the anon key
    and every storage token first, so not even a server error that echoes
    one can put it on a screen or in a log. `name` starts error lines."""

    def __init__(self, json_mode=False, log_path=None, verbose=False, name="arrow_flights"):
        self.json_mode, self.verbose, self.name = json_mode, verbose, name
        self.secrets = []
        self.log = None
        self.lock = threading.Lock()  # pull's downloads say things from threads
        if log_path:
            try:
                os.makedirs(os.path.dirname(os.path.abspath(log_path)), exist_ok=True)
                self.log = open(log_path, "a", encoding="utf-8")
            except OSError as err:
                raise ConfigError(f"can't write the log {log_path}: {err.strerror or err}")

    def secret(self, value):
        if value and value not in self.secrets:
            with self.lock:
                self.secrets.append(value)

    def scrub(self, text):
        for s in list(self.secrets):
            text = text.replace(s, "[redacted]")
        return SECRET_SHAPES.sub("[redacted]", text)

    def _log(self, text):
        if self.log:
            stamp = datetime.now().astimezone().isoformat(timespec="seconds")
            self.log.write(f"{stamp} {text}\n")
            self.log.flush()

    def emit(self, text, obj=None):
        """A result: the line, or with --json the object."""
        if self.json_mode:
            text = self.scrub(json.dumps(obj, sort_keys=False))
            print(text, flush=True)
            if self.log:
                stamped = dict(obj, time=datetime.now().astimezone().isoformat(timespec="seconds"))
                self.log.write(self.scrub(json.dumps(stamped)) + "\n")
                self.log.flush()
            return
        text = self.scrub(text)
        print(text, flush=True)
        self._log(text)

    def error(self, text):
        text = self.scrub(text)
        print(f"{self.name}: {text}", file=sys.stderr, flush=True)
        self._log(f"error: {text}")

    def info(self, text):
        if self.verbose:
            print(self.scrub(text), file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# The server: PostgREST for the key_* functions, storage's tus endpoint
# ---------------------------------------------------------------------------
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: the next hop would get our headers, the
    storage token among them."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _headers(h):
    return {k.lower(): v for k, v in (h.items() if h else [])}


def _reason(err):
    reason = getattr(err, "reason", None) or err
    return str(reason) or type(err).__name__


def _short_path(path):
    path = path.split("?", 1)[0]
    if "/upload/resumable/sign/" in path:
        head, upload_id = path.rsplit("/", 1)
        return f"{head}/{upload_id[:10]}…"
    return path


class Api:
    def __init__(self, base_url, anon_key, key, out, timeout=60):
        self.base = base_url.rstrip("/")
        self.host = urllib.parse.urlsplit(self.base).netloc
        self.anon_key, self.key, self.out, self.timeout = anon_key, key, out, timeout
        self.opener = urllib.request.build_opener(_NoRedirect)

    def request(self, method, path, headers=None, data=None, timeout=None, retry=True):
        """(status, headers, body). Retries dropped connections, timeouts and
        429/5xx answers after RETRY_DELAYS; raises NetError when they run out."""
        h = {"apikey": self.anon_key, "User-Agent": USER_AGENT}
        h.update(headers or {})
        delays = list(RETRY_DELAYS) if retry else []
        while True:
            started = time.monotonic()
            req = urllib.request.Request(self.base + path, data=data, headers=h, method=method)
            try:
                with self.opener.open(req, timeout=timeout or self.timeout) as r:
                    status, rh, body = r.status, _headers(r.headers), r.read()
            except urllib.error.HTTPError as err:
                status, rh = err.code, _headers(err.headers)
                try:
                    body = err.read()
                except (OSError, http.client.HTTPException):
                    body = b""
            except (urllib.error.URLError, http.client.HTTPException, OSError) as err:
                self.out.info(f"{method} {_short_path(path)}: {_reason(err)}")
                # a certificate that doesn't check out won't check out in 2 s either
                if delays and not isinstance(getattr(err, "reason", err), ssl.SSLCertVerificationError):
                    time.sleep(delays.pop(0))
                    continue
                raise NetError(f"can't reach {self.host}: {_reason(err)}") from None
            self.out.info(f"{method} {_short_path(path)} -> {status} ({time.monotonic() - started:.2f} s)")
            if status in RETRY_STATUSES and delays:
                time.sleep(delays.pop(0))
                continue
            return status, rh, body

    def rpc(self, fn, args=None, retry=True, timeout=None):
        """Call a key_* function with the key in the JSON body (never in a URL)."""
        body = json.dumps(dict(args or {}, p_key=self.key)).encode()
        status, _, raw = self.request(
            "POST", f"/rest/v1/rpc/{fn}",
            {"Content-Type": "application/json", "Authorization": f"Bearer {self.anon_key}"},
            body, retry=retry, timeout=timeout)
        try:
            data = json.loads(raw or b"null")
        except ValueError:
            data = None
        if 200 <= status < 300:
            return data
        err = data if isinstance(data, dict) else {}
        code = str(err.get("code") or "")
        message = str(err.get("message") or err.get("msg") or raw.decode("utf-8", "replace").strip())
        # scrubbed before it's cut short: a cut token no longer looks like one
        message = self.out.scrub(message)[:300] or f"HTTP {status}"
        if status == 403 or code == "28000":
            raise KeyRefused(status, code, message, err.get("hint"))
        if status == 401:
            raise ConfigError(f"{self.host} refused the anon key ({message}); check --anon-key or "
                              "FLIGHTS_ANON_KEY")
        if status == 404 and code.startswith("PGRST"):
            since = ("v3.0" if fn == "key_update_flight" else
                     "v2.9" if fn in ("key_list_logs", "key_download_urls", "key_log_params") else "v2.6")
            raise ConfigError(f"{self.host} has no {fn}(): is it flight-tracking {since} or later? ({message})")
        raise ApiError(status, code, message, err.get("hint"))

    # -- tus ----------------------------------------------------------------
    def tus_offset(self, upath, token):
        status, h, body = self.request("HEAD", upath, {"Tus-Resumable": "1.0.0", "x-signature": token})
        if status != 200 or "upload-offset" not in h:
            raise UploadError(f"storage lost the upload (HEAD: HTTP {status})")
        return int(h["upload-offset"])

    def tus_send(self, path, size, begun):
        """Send the file with tus at begun['tus_path'], the token in the
        x-signature header, in 6 MB chunks. Small files go this way too, so the
        token never sits in a URL (edge and proxy logs keep URLs)."""
        token = begun["token"]
        meta = {
            "bucketName": begun.get("bucket") or "flight-logs",
            "objectName": begun["object_path"],
            "contentType": "application/octet-stream",
            "cacheControl": "3600",
        }
        status, h, body = self.request("POST", begun["tus_path"], {
            "Tus-Resumable": "1.0.0",
            "x-signature": token,
            "Upload-Length": str(size),
            "Upload-Metadata": ",".join(
                f"{k} {base64.b64encode(v.encode()).decode()}" for k, v in meta.items()),
        })
        if status != 201 or not h.get("location"):
            raise UploadError(f"storage didn't start the upload: {self.storage_message(status, body)}")
        # Only the path: storage builds the address from the request it saw,
        # which behind the edge can be http://...:8000 (README "Storage"), and
        # the token goes nowhere but the server it came from.
        loc = urllib.parse.urlsplit(h["location"]).path
        at = loc.find("/upload/resumable/")
        if at < 0:
            raise UploadError("storage gave no usable upload address")
        upath = "/storage/v1" + loc[at:]

        offset, conflicts = 0, 0
        with open(path, "rb") as f:
            while offset < size:
                f.seek(offset)
                chunk = f.read(CHUNK_BYTES)
                if not chunk:
                    raise UploadError("the file got shorter while it was uploading")
                status, h, body = self.request("PATCH", upath, {
                    "Tus-Resumable": "1.0.0",
                    "x-signature": token,
                    "Upload-Offset": str(offset),
                    "Content-Type": "application/offset+octet-stream",
                }, data=chunk, timeout=max(self.timeout, 120))
                if status == 204 and "upload-offset" in h:
                    offset = int(h["upload-offset"])
                elif status == 409 and conflicts < 3:
                    # A retried chunk the server had already taken (in part):
                    # ask where it stands and go on from there.
                    conflicts += 1
                    offset = self.tus_offset(upath, token)
                else:
                    raise UploadError(f"storage refused a chunk at {offset}: {self.storage_message(status, body)}")
        return upath

    def storage_message(self, status, body):
        """Storage's error, scrubbed and then cut short."""
        try:
            j = json.loads(body or b"null")
        except ValueError:
            j = None
        if isinstance(j, dict):
            text = str(j.get("message") or j.get("error") or "")
        else:
            text = (body or b"").decode("utf-8", "replace").strip()
        text = self.out.scrub(text)[:200]
        return f"HTTP {status}" + (f" {text}" if text else "")

    # -- signed downloads ------------------------------------------------------
    def download(self, path, dest, size=None, sha256=None, stop=None):
        """GET a signed download path (/storage/v1/object/sign/...?token=)
        into dest: first dest.part, then renamed once it has `size` bytes and,
        when given, that sha256. The link carries its own token, so nothing
        else goes with it, and only to the server it came from. Returns
        (bytes, sha256). Raises DownloadError for an answer that isn't the
        file (`expired` set when the link was refused as too old or bad),
        NetError when the server can't be reached or the transfer breaks off,
        OSError when the file can't be written."""
        part = dest + ".part"
        os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
        req = urllib.request.Request(self.base + path, headers={"User-Agent": USER_AGENT}, method="GET")
        started = time.monotonic()
        try:
            resp = self.opener.open(req, timeout=self.timeout)
        except urllib.error.HTTPError as err:
            try:
                body = err.read()
            except (OSError, http.client.HTTPException):
                body = b""
            self.out.info(f"GET {_short_path(path)} -> {err.code}")
            problem = DownloadError(f"storage refused the download: {self.storage_message(err.code, body)}")
            problem.status = err.code
            # a link storage won't take any more: InvalidJWT / ExpiredSignature (400)
            problem.expired = err.code in (400, 401, 403) and re.search(
                rb"(?i)jwt|signature|expired", body or b"") is not None
            raise problem from None
        except (urllib.error.URLError, http.client.HTTPException, OSError) as err:
            raise NetError(f"can't reach {self.host}: {_reason(err)}") from None
        digest, n = hashlib.sha256(), 0
        try:
            with resp, open(part, "wb") as f:
                while True:
                    if stop is not None and stop.is_set():
                        raise KeyboardInterrupt
                    try:
                        block = resp.read(1 << 20)
                    except (http.client.HTTPException, OSError) as err:
                        raise NetError(f"the download from {self.host} broke off: {_reason(err)}") from None
                    if not block:
                        break
                    f.write(block)
                    digest.update(block)
                    n += len(block)
        except BaseException:
            _remove(part)
            raise
        self.out.info(f"GET {_short_path(path)} -> 200, {human_size(n)} in {time.monotonic() - started:.1f} s")
        got = digest.hexdigest()
        if size is not None and n != size:
            _remove(part)
            raise DownloadError(f"got {n} bytes, but the app has {size}")
        if sha256 and got != sha256:
            _remove(part)
            raise DownloadError("the bytes don't match the log's sha256 on the app")
        os.replace(part, dest)
        return n, got


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass



# ---------------------------------------------------------------------------
# One log file through the run
# ---------------------------------------------------------------------------
def aircraft_label(a):
    """'Quiver 3 (Q-0003)', or just the serial (the app's and the parser's form)."""
    return f"{a['name']} ({a['serial']})" if a.get("name") else a["serial"]


def human_size(n):
    if n < 1024:
        return f"{n} B"
    for unit in ("KB", "MB", "GB"):
        n /= 1024
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}"


class LogFile:
    def __init__(self, path):
        self.path = path
        self.size = self.mtime = self.mtime_ns = None
        self.sha256 = self.fc_uid = self.fc_board = self.gps_ms = None
        self.outcome = None
        self.message = ""
        self.aircraft = None
        self.via = None
        self.flight_id = self.log_id = None
        self.resumed = False
        self.known_flight_id = None  # an earlier run's upload of it, from the state file
        self.details = self.details_error = None  # key_update_flight's answer, or why it failed

    @property
    def board(self):
        return " ".join(x for x in (self.fc_board, self.fc_uid) if x)

    def started_at(self):
        """The GPS start time, else the file's mtime, as the upload page does."""
        return iso_ms(self.gps_ms if self.gps_ms is not None else int(self.mtime * 1000))

    def to_json(self, dry_run):
        a = self.aircraft
        return {
            "file": self.path,
            "outcome": self.outcome,
            "size": self.size,
            "sha256": self.sha256,
            "fc_uid": self.fc_uid,
            "fc_board": self.fc_board,
            "started_at": self.started_at() if self.sha256 else None,
            "aircraft": {"id": a["id"], "serial": a["serial"], "name": a.get("name")} if a else None,
            "via": self.via,
            "flight_id": self.flight_id,
            "log_id": self.log_id,
            "resumed": self.resumed,
            "message": self.message or None,
            "dry_run": dry_run,
        }


class Run:
    def __init__(self, args, out, api, state):
        self.args, self.out, self.api, self.state = args, out, api, state
        self.counts = {k: 0 for k in OUTCOMES}
        self.would_upload = 0
        self.unmatched_ids = []
        self.sessions = {}
        self.handled = set()  # each file and problem once per run, however many passes
        # --title and the other detail flags (arrow_flights.py upload only): the
        # title goes with key_begin_upload, which any upload key may set; with
        # an edit key everything also goes to key_update_flight after finish
        self.details = getattr(args, "details", None)  # None: no detail flags
        self.title = (self.details or {}).get("title")
        self.can_edit = False  # the key has 'edit' (key_whoami, in go)
        self.details_failed = 0

    # -- reporting ------------------------------------------------------------
    def settle(self, lf, outcome, message=""):
        lf.outcome, lf.message = outcome, message
        if outcome == "would upload":
            self.would_upload += 1
        else:
            self.counts[outcome] += 1
        if outcome == "unmatched" and lf.fc_uid and lf.fc_uid not in self.unmatched_ids:
            self.unmatched_ids.append(lf.fc_uid)
        detail = message
        if lf.aircraft and outcome in ("uploaded", "would upload"):
            how = "its flight controller" if lf.via == "matched" else "--aircraft"
            detail = f"-> {aircraft_label(lf.aircraft)} (by {how})"
            if lf.resumed:
                detail += ", resumed"
            if message:
                detail += f"; {message}"
        if self.details is not None and outcome == "uploaded":
            if lf.details_error:
                detail += f"; details not set: {lf.details_error} (arrow_flights.py edit --flight {lf.flight_id})"
            elif lf.details and lf.details.get("changed"):
                detail += f"; {', '.join(lf.details['changed'])} set"
        line = f"{outcome:<13}  {lf.path}" + (f"  {detail}" if detail else "")
        obj = lf.to_json(self.args.dry_run)
        if self.details is not None:
            obj.update(details=lf.details, details_error=lf.details_error)
            if outcome == "already there" and not obj["flight_id"]:
                obj["flight_id"] = lf.known_flight_id
        self.out.emit(line, obj)
        if self.state and lf.sha256 and outcome != "would upload":
            self.state.remember(lf.path, outcome=outcome)

    def problem(self, where, err):
        """A folder or card that couldn't be read counts as a failure."""
        why = (err.strerror or str(err)) if isinstance(err, OSError) else str(err)
        hint = ""
        if sys.platform == "darwin" and isinstance(err, PermissionError) and where.startswith("/Volumes/"):
            hint = ("; macOS hasn't let python3 read removable volumes: allow it under System Settings > "
                    "Privacy & Security > Files and Folders")
        self.counts["failed"] += 1
        self.out.emit(f"{'failed':<13}  {where}  can't read it: {why}{hint}",
                      {"file": where, "outcome": "failed", "message": f"can't read it: {why}{hint}",
                       "dry_run": self.args.dry_run})

    # -- steps ----------------------------------------------------------------
    def look(self, lf, now):
        """stat: too new, empty or too big settle here."""
        try:
            st = os.stat(lf.path)
        except OSError as err:
            self.settle(lf, "failed", f"can't read it: {err.strerror or err}")
            return False
        lf.size, lf.mtime, lf.mtime_ns = st.st_size, st.st_mtime, st.st_mtime_ns
        age = now - st.st_mtime
        # Either side of now: a card's times come from the flight controller's
        # clock and FAT keeps no time zone, so a finished log can look hours
        # ahead; only a time within --min-age of now means it may be growing.
        if abs(age) < self.args.min_age:
            self.settle(lf, "too new", f"changed {max(int(age), 0)} s ago; a later run takes it")
            return False
        if st.st_size == 0:
            self.settle(lf, "empty", "0 bytes")
            return False
        if st.st_size > MAX_BYTES:
            self.settle(lf, "too big", f"{human_size(st.st_size)} is over the app's 400 MB limit, so it "
                                       "can't go on the app as it is")
            return False
        return True

    def identify(self, lf):
        """Checksum and head, from the state when this exact file was read before."""
        try:
            fp = fingerprint(lf.path, lf.size)
            known = self.state.recall(lf.path, lf.size, lf.mtime_ns, fp) if self.state else None
            if known and known.get("sha256"):
                self.out.info(f"{lf.path}: checksum from the state file")
                lf.sha256, lf.fc_uid, lf.fc_board, lf.gps_ms = (
                    known["sha256"], known.get("fc_uid"), known.get("fc_board"), known.get("gps_ms"))
                lf.known_flight_id = known.get("flight_id")
                return True
            started = time.monotonic()
            lf.sha256, head = read_log(lf.path)
            lf.fc_uid, lf.fc_board, lf.gps_ms = head["fc_uid"], head["fc_board"], head["gps_ms"]
            self.out.info(f"{lf.path}: read {human_size(lf.size)} in {time.monotonic() - started:.1f} s"
                          f" ({lf.board or 'no board line'})")
            if os.stat(lf.path).st_mtime_ns != lf.mtime_ns:
                self.settle(lf, "too new", "it changed while being read; a later run takes it")
                return False
        except OSError as err:
            self.settle(lf, "failed", f"can't read it: {err.strerror or err}")
            return False
        if self.state:
            self.state.remember(lf.path, size=lf.size, mtime_ns=lf.mtime_ns, fingerprint=fp,
                                sha256=lf.sha256, fc_uid=lf.fc_uid, fc_board=lf.fc_board, gps_ms=lf.gps_ms)
        return True

    def place(self, lf, by_fc, fallback):
        """(aircraft, via) or (None, why). A match by flight controller always
        wins; --aircraft only takes what matched nothing."""
        matched = by_fc.get(lf.fc_uid) if lf.fc_uid else None
        if matched:
            return matched, "matched"
        if fallback:
            linked = fallback.get("fc_uid")
            if lf.fc_uid and linked and linked != lf.fc_uid and not self.args.force_aircraft:
                return None, (f"{aircraft_label(fallback)} is linked to flight controller {linked}, but this "
                              f"log is from {lf.board}; --force-aircraft files it there anyway")
            return fallback, "fallback"
        if lf.fc_uid:
            return None, (f"flight controller {lf.board} isn't linked to an aircraft this key can upload "
                          "to: link it on the aircraft's page, or pass --aircraft SERIAL")
        return None, ("no board line in its first 8 MB, so no flight controller ID: pass --aircraft "
                      "SERIAL to file it")

    def upload(self, lf):
        a = lf.aircraft
        session = self.sessions.setdefault(a["id"], str(uuid.uuid4()))
        args = {
            "p_aircraft_id": a["id"],
            "p_file_name": os.path.basename(lf.path),
            "p_checksum": lf.sha256,
            "p_size_bytes": lf.size,
            "p_started_at": lf.started_at(),
            "p_fc_uid": lf.fc_uid,
            "p_fc_board": (lf.fc_board or "")[:64] or None,
            "p_session_id": session,
            "p_allow_mismatch": bool(lf.via == "fallback" and self.args.force_aircraft),
        }
        if self.title:
            args["p_title"] = self.title
        try:
            begun = self.api.rpc("key_begin_upload", args)
        except KeyRefused:
            raise
        except ApiError as err:
            if err.status == 409 or err.code == "23505":
                self.settle(lf, "already there", err.message)
            elif re.match(r"flight controller .* is linked to ", err.message) or \
                    " is linked to flight controller " in err.message:
                self.settle(lf, "unmatched", err.message)
            else:
                self.settle(lf, "failed", err.message)
            return
        except NetError as err:
            self.settle(lf, "failed", str(err))
            return
        self.out.secret(begun.get("token"))
        lf.flight_id, lf.log_id, lf.resumed = begun.get("flight_id"), begun.get("log_id"), bool(begun.get("resumed"))
        try:
            if begun.get("object_exists"):
                self.out.info(f"{lf.path}: already in storage, finishing")
            else:
                self.api.tus_send(lf.path, lf.size, begun)
                st = os.stat(lf.path)
                if st.st_size != lf.size or st.st_mtime_ns != lf.mtime_ns:
                    raise UploadError("the file changed while it was uploading")
            done = self.api.rpc("key_finish_upload", {"p_log_id": lf.log_id})
        except KeyRefused:
            raise
        except (ApiError, NetError, UploadError, OSError) as err:
            message = err.message if isinstance(err, ApiError) else (
                f"can't read it: {err.strerror or err}" if isinstance(err, OSError) else str(err))
            self.give_up(lf, message)
            self.settle(lf, "failed", message)
            return
        except BaseException:
            self.give_up(lf, "interrupted")
            raise
        if done.get("status") not in ("uploaded", "parsing", "parsed"):
            self.settle(lf, "failed", f"the app has it as {done.get('status')}")
            return
        if self.state:
            self.state.remember(lf.path, flight_id=lf.flight_id)
        self.set_details(lf)
        self.settle(lf, "uploaded")

    def set_details(self, lf):
        """The detail flags on the flight just uploaded, with an edit key (the
        title went with key_begin_upload; here it also reaches a resumed
        upload's flight). The log is up either way: a refusal here is
        reported on its line and makes the run exit 1, never undoes it."""
        if not self.details or not self.can_edit:
            return
        try:
            lf.details = self.api.rpc("key_update_flight", {"p_flight_id": lf.flight_id, "p_details": self.details})
        except KeyRefused:
            raise
        except (ApiError, NetError) as err:
            lf.details_error = err.message if isinstance(err, ApiError) else str(err)
            self.details_failed += 1

    def give_up(self, lf, message):
        """Tell the app the upload didn't finish, so the log says so; the next
        run resumes it. Best effort: the reason may be that the server is gone."""
        try:
            # the app shows this message on the log: scrubbed like any output
            self.api.rpc("key_fail_upload", {"p_log_id": lf.log_id, "p_error": self.out.scrub(message)[:300]},
                         retry=False, timeout=15)
        except Exception as err:  # noqa: BLE001 - nothing more to do about it
            self.out.info(f"{lf.path}: couldn't mark the upload failed: {err}")

    # -- the whole run --------------------------------------------------------
    def go(self, files, problems):
        for where, err in problems:
            if where not in self.handled:
                self.handled.add(where)
                self.problem(where, err)
        files = [f for f in files if os.path.realpath(f) not in self.handled]
        self.handled.update(os.path.realpath(f) for f in files)
        now = time.time()
        todo = [lf for lf in (LogFile(p) for p in files) if self.look(lf, now)]
        todo = [lf for lf in todo if self.identify(lf)]
        if self.state and not self.args.dry_run:
            self.state.save()
        if not todo:
            return

        me = self.api.rpc("key_whoami")
        self.can_edit = "edit" in ((me.get("key") or {}).get("scopes") or [])
        aircraft = me.get("aircraft") or []
        by_fc = {a["fc_uid"]: a for a in aircraft if a.get("fc_uid")}
        fallback = None
        if self.args.aircraft:
            fallback = pick_aircraft(aircraft, self.args.aircraft)

        known = set()
        sums = sorted({lf.sha256 for lf in todo})
        for i in range(0, len(sums), CHECK_BATCH):
            known.update(self.api.rpc("key_known_checksums", {"p_checksums": sums[i:i + CHECK_BATCH]}) or [])

        seen = set()
        for lf in todo:
            if lf.sha256 in known:
                self.settle(lf, "already there", self.unchanged_hint(lf))
                continue
            if lf.sha256 in seen:
                self.settle(lf, "already there", "same file as one above")
                continue
            seen.add(lf.sha256)
            target, how = self.place(lf, by_fc, fallback)
            if target is None:
                self.settle(lf, "unmatched", how)
                continue
            lf.aircraft, lf.via = target, how
            if self.args.dry_run:
                self.settle(lf, "would upload")
                continue
            self.upload(lf)
            if self.state and not self.args.dry_run:
                self.state.save()
        if self.state and not self.args.dry_run:
            self.state.save()

    def unchanged_hint(self, lf):
        """An 'already there' file's flight keeps its details: say how to set them."""
        if self.details is None:
            return ""
        return ("details not set (it was on the app already): arrow_flights.py edit --flight "
                + (lf.known_flight_id or "ID"))

    def summary(self, code):
        c = self.counts
        parts = []
        if self.args.dry_run:
            parts.append(f"dry run: {self.would_upload} to upload")
        else:
            parts.append(f"{c['uploaded']} uploaded")
        parts += [f"{c['already there']} already there", f"{c['unmatched']} unmatched",
                  f"{c['too new']} too new", f"{c['failed']} failed"]
        if c["empty"]:
            parts.append(f"{c['empty']} empty")
        if c["too big"]:
            parts.append(f"{c['too big']} too big")
        if self.details_failed:
            parts.append(f"{self.details_failed} without their details")
        obj = {"summary": {k.replace(" ", "_"): v for k, v in c.items()}, "dry_run": self.args.dry_run,
               "exit": code}
        if self.details is not None:
            obj["summary"]["details_not_set"] = self.details_failed
        if self.args.dry_run:
            obj["summary"]["to_upload"] = self.would_upload
        self.out.emit(", ".join(parts), obj)

    def exit_code(self):
        return 1 if self.counts["failed"] or self.details_failed else 0


def pick_aircraft(aircraft, wanted):
    """--aircraft: a serial (any case) or an aircraft id, among the ones the
    key can upload to."""
    for a in aircraft:
        if wanted in (a["serial"], a["id"]):
            return a
    folded = [a for a in aircraft if a["serial"].lower() == wanted.lower()]
    if len(folded) == 1:
        return folded[0]
    have = ", ".join(a["serial"] for a in aircraft) or "none"
    raise ConfigError(f"--aircraft {wanted} isn't one this key can upload to (it can: {have})")


# ---------------------------------------------------------------------------
# Notifications (macOS)
# ---------------------------------------------------------------------------
def notify(run, log_path):
    """A notification when the run did something someone should know about:
    uploaded, failed, or left logs nobody can place."""
    c = run.counts
    if sys.platform != "darwin" or not (c["uploaded"] or c["failed"] or c["unmatched"] or c["too big"]):
        return
    bits = []
    if c["uploaded"]:
        bits.append(f"{c['uploaded']} log{'s' if c['uploaded'] != 1 else ''} uploaded")
    if c["unmatched"]:
        what = f"{c['unmatched']} unmatched"
        if len(run.unmatched_ids) == 1:
            what += f" (flight controller {run.unmatched_ids[0]}: link it on its aircraft's page)"
        bits.append(what)
    if c["too big"]:
        bits.append(f"{c['too big']} over the 400 MB limit")
    if c["failed"]:
        bits.append(f"{c['failed']} failed" + (f", see {log_path}" if log_path else ""))
    try:
        subprocess.run(
            ["/usr/bin/osascript", "-e", "on run argv", "-e",
             "display notification (item 1 of argv) with title (item 2 of argv)", "-e", "end run",
             run.out.scrub("; ".join(bits)), "Arrow flight logs"],
            capture_output=True, timeout=15, check=False)
    except (OSError, subprocess.SubprocessError) as err:
        run.out.info(f"couldn't notify: {err}")


# ---------------------------------------------------------------------------
# Pulling logs: which, where they go, and fetching them
# ---------------------------------------------------------------------------
_TS = re.compile(r"(\d{4}-\d{2}-\d{2})(?:[T ](\d{2}:\d{2}(?::\d{2})?)(?:\.(\d+))?)?\s*(Z|[+-]\d{2}(?::?\d{2})?)?",
                 re.IGNORECASE)


def parse_ts(text):
    """An ISO 8601 time, as Python 3.9's fromisoformat can't always read it
    ('Z', a fraction of any length, Postgres's '+00'). Without an offset it's
    local time. None for nothing; ValueError for anything else."""
    if not text:
        return None
    m = _TS.fullmatch(str(text).strip())
    if not m:
        raise ValueError(f"not a time: {text}")
    day, hms, frac, off = m.groups()
    s = f"{day}T{hms or '00:00'}"
    if len(hms or "00:00") == 5:
        s += ":00"
    if frac:
        s += "." + (frac + "000000")[:6]
    if off:
        off = off.upper()
        if off == "Z":
            off = "+00:00"
        elif len(off) == 3:
            off += ":00"
        elif ":" not in off:
            off = f"{off[:3]}:{off[3:]}"
        s += off
    when = datetime.fromisoformat(s)
    return when if when.tzinfo else when.astimezone()


def parse_when(text, flag, end_of_day=False, now=None):
    """--since, --until, --uploaded-since: a date (your computer's local
    midnight; with end_of_day the midnight after, so --until 2026-12-07 takes
    all of the 7th), a time (local unless it has an offset), or a span back
    from now (7d, 12h). Returned as ISO 8601 with its offset."""
    t = (text or "").strip()
    m = re.fullmatch(r"(\d+)\s*([dh])", t, re.IGNORECASE)
    if m:
        now = now or datetime.now().astimezone()
        back = timedelta(days=int(m.group(1))) if m.group(2).lower() == "d" else timedelta(hours=int(m.group(1)))
        return (now - back).isoformat(timespec="seconds")
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", t):
            day = datetime.strptime(t, "%Y-%m-%d")
            if end_of_day:
                day += timedelta(days=1)
            return day.astimezone().isoformat(timespec="seconds")
        when = parse_ts(t)
        if when is None:
            raise ValueError(t)
        return when.isoformat(timespec="seconds")
    except (ValueError, OverflowError):
        raise ConfigError(f"{flag} {text!r}: give a date (2026-12-01), a time (2026-12-01T14:00, "
                          "or with an offset), or a span back from now (7d, 12h)") from None


def local_day(ts):
    """The local date of a time from the app, for folder names."""
    try:
        when = parse_ts(ts)
    except ValueError:
        return None
    return when.astimezone().strftime("%Y-%m-%d") if when else None


_UNSAFE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def safe_part(text):
    """One file or folder name that's fine on Windows, macOS and Linux."""
    part = _UNSAFE.sub("_", str(text or "")).strip(" .")
    if part.split(".")[0].upper() in _RESERVED:
        part = "_" + part
    return part or "_"


def file_sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def fmt_duration(seconds):
    if seconds is None:
        return "-"
    s = int(round(float(seconds)))
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def log_filter(args):
    """The pull/list flags as key_list_logs's p_filter."""
    f = {}
    if args.aircraft:
        f["aircraft"] = args.aircraft
    if args.type:
        f["types"] = args.type
    if args.since:
        f["started_from"] = parse_when(args.since, "--since")
    if args.until:
        f["started_to"] = parse_when(args.until, "--until", end_of_day=True)
    if args.uploaded_since:
        f["uploaded_since"] = parse_when(args.uploaded_since, "--uploaded-since")
    if args.fc:
        f["fc_uid"] = args.fc
    if args.flight:
        f["flights"] = args.flight
    if args.status:
        f["status"] = args.status
    return f


def list_logs(api, filt, limit=None):
    """(logs, more): every log that matches, newest flight first, page by
    page; with a limit, at most that many, and whether more matched."""
    logs, cursor = [], None
    while True:
        want = LIST_PAGE if limit is None else min(LIST_PAGE, limit - len(logs))
        reply = api.rpc("key_list_logs", {"p_filter": filt, "p_cursor": cursor, "p_limit": want}) or {}
        logs.extend(reply.get("logs") or [])
        cursor = reply.get("next_cursor")
        if not cursor:
            return logs, False
        if limit is not None and len(logs) >= limit:
            return logs, True


class Manifest:
    """<out>/manifest.jsonl: a line per log pulled (per variant) with what the
    app says about it and where it is here. Each finished file adds its line
    at once, so a run that's cut short still lists what it got; at the end the
    file is written again with one line per log. It's also how a log keeps its
    file name from one run to the next."""

    def __init__(self, out_dir):
        self.path = os.path.join(out_dir, "manifest.jsonl")
        self.entries = {}
        self.fh = None
        try:
            with open(self.path, encoding="utf-8") as f:
                for line in f:
                    try:
                        e = json.loads(line)
                        self.entries[(e["log_id"], e["variant"])] = e
                    except (ValueError, KeyError, TypeError):
                        continue  # a line cut short by a crash
        except FileNotFoundError:
            pass
        except (OSError, UnicodeDecodeError) as err:
            raise ConfigError(f"can't read {self.path}: {getattr(err, 'strerror', None) or err}") from None

    def get(self, log_id, variant):
        return self.entries.get((log_id, variant))

    def taken(self):
        """Every file name in it, and whose."""
        return {e["path"]: e.get("log_id") for e in self.entries.values() if e.get("path")}

    def add(self, entry):
        self.entries[(entry["log_id"], entry["variant"])] = entry
        if self.fh is None:
            self.fh = open(self.path, "a", encoding="utf-8")
        self.fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        self.fh.flush()

    def close(self):
        if self.fh is None:
            return
        self.fh.close()
        self.fh = None
        tmp = f"{self.path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            for e in self.entries.values():
                f.write(json.dumps(e, ensure_ascii=False) + "\n")
        os.replace(tmp, self.path)


class Wanted:
    """One log to pull: what the app says about it, where it goes, how it went."""

    def __init__(self, log, variant, rel):
        self.log, self.variant, self.rel = log, variant, rel
        self.outcome, self.message = None, ""
        self.size = self.sha256 = self.params = None
        self.url = None

    @property
    def log_id(self):
        return self.log["log_id"]

    @property
    def expected_size(self):
        return self.log.get("raw_size" if self.variant == "raw" else "sanitized_size")

    @property
    def expected_sha(self):
        return self.log.get("raw_sha256") if self.variant == "raw" else None


class Pull:
    def __init__(self, args, out, api):
        self.args, self.out, self.api = args, out, api
        self.variant = "raw" if args.raw else "sanitized"
        self.out_dir = os.path.abspath(os.path.expanduser(args.out))
        self.counts = {k: 0 for k in PULL_OUTCOMES}
        self.would = 0
        self.bytes = 0  # pulled; with --dry-run, to pull
        self.manifest = None
        self.stop = threading.Event()
        self.url_lock = threading.Lock()

    def path(self, rel):
        return os.path.join(self.out_dir, *rel.split("/"))

    # -- where each log goes --------------------------------------------------
    def place(self, log, taken):
        """<serial>/<local date of the flight>/<file stem>.bin (.raw.bin for
        raw): the name it had last time, else that one, unless another log
        has it; then the log id's first 8 characters go on the end."""
        known = self.manifest.get(log["log_id"], self.variant)
        if known and known.get("path"):
            return known["path"]
        serial = safe_part((log.get("aircraft") or {}).get("serial") or "unknown")
        day = local_day(log.get("started_at")) or "undated"
        stem = safe_part(os.path.splitext(log.get("file_name") or "")[0] or log["log_id"][:8])
        ext = ".raw.bin" if self.variant == "raw" else ".bin"
        rel = f"{serial}/{day}/{stem}{ext}"
        owner = taken.get(rel)
        if (owner is not None and owner != log["log_id"]) or (owner is None and self.occupied(rel, log)):
            rel = f"{serial}/{day}/{stem}_{log['log_id'][:8]}{ext}"
        return rel

    def occupied(self, rel, log):
        """A file no manifest line knows is at rel: is it someone else's?"""
        path = self.path(rel)
        if not os.path.exists(path):
            return False
        w = Wanted(log, self.variant, rel)
        return not self.matches(w, path)

    def matches(self, w, path):
        """The file at path is this log's: its size, and for raw its sha256."""
        size = w.expected_size
        try:
            if size is None or os.path.getsize(path) != size:
                return False
            return not w.expected_sha or file_sha256(path) == w.expected_sha
        except OSError:
            return False

    # -- the run ----------------------------------------------------------------
    def go(self):
        filt = log_filter(self.args)
        if not filt and not self.args.all:
            raise ConfigError("pull with no filter fetches every log on the app: give --aircraft, --since, "
                              "--flight or another filter, or --all if that's what you want")
        lock = None
        if not self.args.dry_run:
            try:
                os.makedirs(self.out_dir, exist_ok=True)
            except OSError as err:
                raise ConfigError(f"can't make {self.out_dir}: {err.strerror or err}") from None
            lock = lock_file(os.path.join(self.out_dir, ".arrow-flights.lock"))
            if lock is None:
                raise ConfigError(f"another pull is writing to {self.out_dir}; wait for it, or use another --out")
        try:
            logs, _ = list_logs(self.api, filt, self.args.limit)
            self.out.info(f"{len(logs)} log(s) match; {self.variant}; into {self.out_dir}")
            self.manifest = Manifest(self.out_dir)
            taken = self.manifest.taken()
            wanted = []
            for log in logs:
                w = Wanted(log, self.variant, self.place(log, taken))
                taken.setdefault(w.rel, log["log_id"])
                wanted.append(w)
            step = min(URL_BATCH, max(self.args.jobs * 4, 8))
            for i in range(0, len(wanted), step):
                self.chunk(wanted[i:i + step])
        finally:
            if self.manifest is not None and not self.args.dry_run:
                self.manifest.close()
            if lock is not None:
                os.close(lock)
        return 1 if self.counts["failed"] else 0

    def chunk(self, ws):
        """A few logs at a time: what's here already, the download links for
        the rest (asked for just now, so none sits around expiring), the
        downloads, their parameters, then a line for each."""
        todo = []
        for w in ws:
            known = self.manifest.get(w.log_id, self.variant)
            if self.matches(w, self.path(w.rel)):
                w.outcome, w.size = "already there", w.expected_size
                w.sha256 = w.expected_sha or (known or {}).get("sha256")
                w.params = (known or {}).get("params")
            elif self.variant == "raw" and not w.log.get("can_raw"):
                w.outcome = "no raw access"
                w.message = ("the flight is GPS-private: its raw log is for admins and the flight's owners "
                             "(the GPS-stripped copy is for everyone)")
            elif self.variant == "sanitized" and not w.log.get("sanitized"):
                w.outcome = "not available"
                w.message = (f"no GPS-stripped copy yet: the log is {w.log.get('status')}, not parsed"
                             if w.log.get("status") != "parsed" else "the log is parsed but has no GPS-stripped copy")
            elif self.variant == "raw" and w.log.get("raw_size") is None:
                w.outcome = "not available"
                w.message = f"the raw file isn't in storage (the log is {w.log.get('status')})"
            elif self.args.dry_run:
                w.outcome = "would pull"
            else:
                todo.append(w)
        if todo:
            self.fetch(todo)
        if self.args.params and not self.args.dry_run:
            self.write_params([w for w in ws if w.outcome in ("pulled", "already there")])
        for w in ws:
            self.settle(w)

    def links(self, ids):
        """key_download_urls for these log ids: {log id: answer}. Each link's
        token is a secret from here on."""
        reply = self.api.rpc("key_download_urls", {"p_log_ids": ids, "p_variant": self.variant}) or {}
        got, now = {}, time.monotonic()
        for item in reply.get("logs") or []:
            if item.get("path"):
                self.out.secret(item["path"].split("?token=", 1)[-1])
                item["_got"] = now
            got[item.get("log_id")] = item
        return got

    def refused(self, w, item):
        code = (item or {}).get("error")
        w.outcome = "no raw access" if code == "no_raw_access" else "not available"
        w.message = (item or {}).get("message") or "the app gave no download link for it"

    def fetch(self, todo):
        got = self.links([w.log_id for w in todo])
        ready = []
        for w in todo:
            item = got.get(w.log_id)
            if not item or not item.get("path"):
                self.refused(w, item)
            else:
                w.url = item
                ready.append(w)
        if not ready:
            return
        with concurrent.futures.ThreadPoolExecutor(max_workers=self.args.jobs) as pool:
            futures = [pool.submit(self.fetch_one, w) for w in ready]
            try:
                for f in concurrent.futures.as_completed(futures):
                    f.result()
            except BaseException:
                self.stop.set()  # the other downloads stop at their next block
                raise

    def fresh_link(self, w):
        """A new link for one log whose link ran out (or nearly)."""
        try:
            with self.url_lock:
                item = self.links([w.log_id]).get(w.log_id)
        except KeyRefused:
            raise
        except (ApiError, NetError) as err:
            w.outcome, w.message = "failed", f"couldn't get a new download link: {getattr(err, 'message', err)}"
            return None
        if not item or not item.get("path"):
            self.refused(w, item)
            return None
        return item

    def fetch_one(self, w):
        """In a worker thread: download w, asking for a new link when it's run
        out, trying again after network trouble. Sets w.outcome."""
        dest = self.path(w.rel)
        delays, renewed = list(RETRY_DELAYS), 0
        while True:
            if self.stop.is_set():
                raise KeyboardInterrupt
            if time.monotonic() - w.url["_got"] > int(w.url.get("expires_in") or 600) - URL_SPARE_S:
                w.url = self.fresh_link(w)
                if w.url is None:
                    return
            try:
                w.size, w.sha256 = self.api.download(w.url["path"], dest, w.url.get("size"), w.url.get("sha256"),
                                                     self.stop)
                w.outcome = "pulled"
                return
            except DownloadError as err:
                if getattr(err, "expired", False) and renewed < 2:
                    renewed += 1
                    w.url = self.fresh_link(w)
                    if w.url is None:
                        return
                    continue
                if delays and getattr(err, "status", None) in RETRY_STATUSES + (None,):
                    # a 5xx, or bytes that didn't add up: once more
                    time.sleep(delays.pop(0))
                    continue
                w.outcome, w.message = "failed", str(err)
                return
            except NetError as err:
                if delays:
                    time.sleep(delays.pop(0))
                    continue
                w.outcome, w.message = "failed", str(err)
                return
            except OSError as err:
                w.outcome, w.message = "failed", f"can't write {dest}: {err.strerror or err}"
                return

    def params_rel(self, w):
        stem = w.rel[:-len(".raw.bin")] if w.rel.endswith(".raw.bin") else os.path.splitext(w.rel)[0]
        return stem + ".params.json"

    def write_params(self, ws):
        """<file>.params.json next to each log: the parameters the parser read
        from it, name -> value. Written once; a log without any says so."""
        need = []
        for w in ws:
            rel = self.params_rel(w)
            if os.path.exists(self.path(rel)):
                w.params = rel
            else:
                need.append(w)
        for i in range(0, len(need), PARAMS_BATCH):
            batch = need[i:i + PARAMS_BATCH]
            try:
                reply = self.api.rpc("key_log_params", {"p_log_ids": [w.log_id for w in batch]}) or {}
            except KeyRefused:
                raise
            except (ApiError, NetError) as err:
                for w in batch:
                    w.outcome, w.message = "failed", f"couldn't get its parameters: {getattr(err, 'message', err)}"
                continue
            got = {item.get("log_id"): item for item in reply.get("logs") or []}
            for w in batch:
                item = got.get(w.log_id) or {}
                if not isinstance(item.get("params"), dict):
                    w.message = "no parameters in it" if item.get("error") == "no_params" else (
                        item.get("message") or "no parameters came back")
                    continue
                rel = self.params_rel(w)
                path = self.path(rel)
                tmp = f"{path}.part"
                try:
                    with open(tmp, "w", encoding="utf-8") as f:
                        json.dump(item["params"], f, indent=1, sort_keys=True)
                        f.write("\n")
                    os.replace(tmp, path)
                except OSError as err:
                    w.outcome, w.message = "failed", f"can't write {path}: {err.strerror or err}"
                    continue
                w.params = rel

    # -- reporting ----------------------------------------------------------------
    def settle(self, w):
        outcome = w.outcome
        if outcome == "would pull":
            self.would += 1
            self.bytes += w.expected_size or 0
        else:
            self.counts[outcome] += 1
            if outcome == "pulled":
                self.bytes += w.size or 0
        detail = w.message
        if outcome in ("pulled", "would pull"):
            detail = human_size(w.size if outcome == "pulled" else (w.expected_size or 0))
            if w.params:
                detail += ", params"
            if w.message:
                detail += f"; {w.message}"
        here = outcome in ("pulled", "already there")
        a = w.log.get("aircraft") or {}
        line = f"{outcome:<13}  {w.rel}" + (f"  {detail}" if detail else "")
        self.out.emit(line, {
            "log_id": w.log_id,
            "flight_id": w.log.get("flight_id"),
            "aircraft": a.get("serial"),
            "started_at": w.log.get("started_at"),
            "variant": self.variant,
            "outcome": outcome,
            "file": w.rel,
            "path": self.path(w.rel) if here else None,
            "size": w.size if here else w.expected_size,
            "sha256": w.sha256 if here else w.expected_sha,
            "params": self.path(w.params) if w.params else None,
            "message": w.message or None,
            "dry_run": self.args.dry_run,
        })
        if here and not self.args.dry_run:
            known = self.manifest.get(w.log_id, self.variant) or {}
            entry = dict(w.log)
            entry.update(variant=self.variant, path=w.rel, bytes=w.size, sha256=w.sha256, params=w.params,
                         pulled_at=known.get("pulled_at") if outcome == "already there" and known.get("pulled_at")
                         else datetime.now(timezone.utc).isoformat(timespec="seconds"))
            self.manifest.add(entry)

    def summary(self, code):
        c = self.counts
        if self.args.dry_run:
            head = f"dry run: {self.would} to pull ({human_size(self.bytes)})"
        else:
            head = f"{c['pulled']} pulled ({human_size(self.bytes)})"
        parts = [head, f"{c['already there']} already there", f"{c['no raw access']} no raw access",
                 f"{c['not available']} not available", f"{c['failed']} failed"]
        obj = {"summary": {k.replace(" ", "_"): v for k, v in c.items()}, "bytes": self.bytes,
               "variant": self.variant, "out": self.out_dir,
               "manifest": None if self.args.dry_run else os.path.join(self.out_dir, "manifest.jsonl"),
               "dry_run": self.args.dry_run, "exit": code}
        if self.args.dry_run:
            obj["summary"]["to_pull"] = self.would
        self.out.emit(", ".join(parts) + f"  ({self.variant}, {self.out_dir})", obj)

    def did_anything(self):
        return any(self.counts.values()) or self.would


def list_line(log):
    a = log.get("aircraft") or {}
    try:
        when = parse_ts(log.get("started_at"))
    except ValueError:
        when = None
    started = when.astimezone().strftime("%Y-%m-%d %H:%M") if when else "no start time"
    size = log.get("sanitized_size")
    return (f"{started:<16}  {a.get('serial') or '?':<12}  {log.get('file_name') or '?':<14}  "
            f"{fmt_duration(log.get('duration_s')):>7}  {human_size(size) if size else '-':>9}  "
            f"{log.get('status') or '?':<8}  {'GPS private' if log.get('gps_private') else 'GPS public':<11}  "
            f"raw {'yes' if log.get('can_raw') else 'no':<3}  {log.get('log_id')}")


def list_command(api, out, args):
    logs, more = list_logs(api, log_filter(args), args.limit)
    for log in logs:
        out.emit(list_line(log), log)
    tail = f"{len(logs)} log{'s' if len(logs) != 1 else ''}"
    if more:
        tail += f"; more match (--limit {args.limit})"
    out.emit(tail, {"count": len(logs), "more": more})
    return 0


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
def default_key_file():
    """~/.config/arrow-flights/key; on Windows %APPDATA%\\arrow-flights\\key."""
    if WINDOWS:
        base = os.environ.get("APPDATA") or os.path.expanduser(os.path.join("~", "AppData", "Roaming"))
        return os.path.join(base, "arrow-flights", "key")
    return os.path.expanduser("~/.config/arrow-flights/key")


def load_key(key_file, compat=False):
    """The key: --key-file, else FLIGHTS_KEY (or v2.8's FLIGHTS_UPLOAD_KEY),
    else the default file. A key file others can read is refused, the way ssh
    refuses an open private key. Not on Windows: there a file's mode bits say
    only whether it's read-only (who may read it is in its ACL), and a file
    in %APPDATA% sits in the user's own profile, which other accounts can't
    open unless someone shared it. compat: flights_upload.py's v2.8 words and
    variable, word for word."""
    names = ("FLIGHTS_UPLOAD_KEY",) if compat else ("FLIGHTS_KEY", "FLIGHTS_UPLOAD_KEY")
    noun, var = ("upload key", "FLIGHTS_UPLOAD_KEY") if compat else ("key", "FLIGHTS_KEY")
    env = next((n for n in names if os.environ.get(n)), None)
    if key_file is None and env:
        key, source = os.environ[env].strip(), env
    else:
        path = os.path.expanduser(key_file) if key_file else default_key_file()
        source = path
        save = "save it there" if WINDOWS else "save it there and chmod 600 it"
        try:
            st = os.stat(path)
        except FileNotFoundError:
            raise ConfigError(
                f"no {noun} at {path}. Make one on your profile page ({PROFILE_URL}), {save}, or set "
                f"{var}") from None
        except OSError as err:
            raise ConfigError(f"can't read the key file {path}: {err.strerror or err}") from None
        if not WINDOWS and st.st_mode & 0o077:
            raise ConfigError(
                f"{path} is open to other users (mode {stat.S_IMODE(st.st_mode):04o}), so they could "
                f"{'upload' if compat else 'use it'} as you. Fix it with: chmod 600 '{path}'")
        try:
            with open(path, encoding="utf-8") as f:
                key = f.read().strip()
        except (OSError, UnicodeDecodeError) as err:
            raise ConfigError(f"can't read the key file {path}: {getattr(err, 'strerror', None) or err}") from None
    if not KEY_PATTERN.fullmatch(key):
        raise ConfigError(f"{source} doesn't hold {'an upload key' if compat else 'a key'} (one line: aft_ and "
                          f"43 more characters, from {PROFILE_URL})")
    return key


def server_config(args):
    api_url = (args.api_url or os.environ.get("FLIGHTS_API_URL") or DEFAULT_API_URL).rstrip("/")
    anon = args.anon_key or os.environ.get("FLIGHTS_ANON_KEY")
    if not anon:
        if api_url != DEFAULT_API_URL:
            raise ConfigError(f"{api_url} needs its anon key too: --anon-key or FLIGHTS_ANON_KEY")
        anon = DEFAULT_ANON_KEY
    parts = urllib.parse.urlsplit(api_url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ConfigError(f"--api-url {api_url} isn't an http(s) address")
    if parts.scheme == "http" and parts.hostname not in ("localhost", "127.0.0.1", "::1"):
        raise ConfigError(f"won't send the key over plain http to {parts.hostname}; use https")
    return api_url, anon


COMMANDS = ("upload", "pull", "list", "edit", "whoami")
SHIM = "flights_upload.py"  # v2.8's name: upload's arguments, its words


def _common(p, compat=False):
    key_env = "FLIGHTS_UPLOAD_KEY" if compat else "FLIGHTS_KEY"
    p.add_argument("--key-file", metavar="FILE",
                   help=f"the {'upload ' if compat else ''}key (default {default_key_file()}, or env {key_env})")
    p.add_argument("--api-url", metavar="URL", help=f"the API (default {DEFAULT_API_URL}; env FLIGHTS_API_URL)")
    p.add_argument("--anon-key", metavar="KEY", help="that API's anon key (env FLIGHTS_ANON_KEY)")


def _output(p, what="one object per file, then a summary"):
    p.add_argument("--json", action="store_true", help=f"JSON lines: {what}")
    p.add_argument("--log", metavar="FILE", help="also append every line to FILE, time-stamped")
    p.add_argument("-v", "--verbose", action="store_true", help="say what happens, step by step (stderr)")
    p.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")


def _filters(p):
    g = p.add_argument_group(
        "which logs", "Each filter given has to match; one given twice matches either value. Times: a date "
                      "(2026-12-01, your computer's local midnight), a time (2026-12-01T14:00, local unless it "
                      "has an offset), or a span back from now (7d, 12h).")
    g.add_argument("--aircraft", action="append", metavar="SERIAL", help="an aircraft's serial (or id)")
    g.add_argument("--type", action="append", metavar="NAME", help="an aircraft type, like Quiver")
    g.add_argument("--since", metavar="WHEN", help="flights that started then or later")
    g.add_argument("--until", metavar="WHEN", help="flights that started before then (a date: through that day)")
    g.add_argument("--uploaded-since", metavar="WHEN", help="logs uploaded then or later")
    g.add_argument("--fc", action="append", metavar="ID",
                   help="a flight controller ID, like '003D004A 33335101 31313837'")
    g.add_argument("--flight", action="append", metavar="ID", help="a flight id (from the app's address bar)")
    g.add_argument("--status", action="append", metavar="STATUS",
                   help="log status: parsed (the default), uploading, uploaded, parsing, error, or any")
    g.add_argument("--limit", type=int, metavar="N", help="at most N logs, newest first")


def _details(p, upload=False):
    each = " on each flight it makes" if upload else ""
    g = p.add_argument_group(
        "flight details",
        ("Set on each flight the upload makes (not on logs that were on the app already: use edit for those). "
         "--title works with any upload key; the others need a key with Edit flight details.") if upload else
        "Only what's given changes. A key edits flights its owner can edit signed in.")
    g.add_argument("--title", metavar="TEXT", help=f"the title{each} (200 characters at most; '' clears it)")
    notes = g.add_mutually_exclusive_group()
    notes.add_argument("--notes", metavar="TEXT", help="the notes, replacing what's there ('' clears them)")
    notes.add_argument("--notes-file", metavar="FILE", help="the notes from a UTF-8 text file ('-': stdin)")
    notes.add_argument("--append-notes", metavar="TEXT",
                       help="added after the notes, after a blank line (rather than replacing anyone's)")
    notes.add_argument("--append-notes-file", metavar="FILE", help="the same, from a file ('-': stdin)")
    g.add_argument("--tag", action="append", metavar="NAME",
                   help="the flight's tags become these: repeat it or separate with commas (lowercased)")
    g.add_argument("--add-tag", action="append", metavar="NAME", help="add a tag, keeping the others")
    g.add_argument("--remove-tag", action="append", metavar="NAME", help="take a tag off")
    g.add_argument("--no-tags", action="store_true", help="take every tag off")
    g.add_argument("--pilot", metavar="WHO",
                   help="me, a person's name as their profile has it, their profile id, or none (with a key: "
                        "you, an admin or an operator of the aircraft)")


def _upload_parser(prog, compat):
    p = argparse.ArgumentParser(
        prog=prog,
        description="Upload ArduPilot .bin logs to flights.arrowair.com with an upload key. "
                    "'whoami' as the first argument shows the key's owner and aircraft instead.",
        epilog="Exit 0: nothing failed. 1: something failed. 2: a key or config problem.")
    p.add_argument("paths", nargs="*", metavar="PATH",
                   help="log files and folders (searched recursively for *.bin, any case)")
    p.add_argument("--cards", action="store_true", help="also every mounted card's APM/LOGS")
    p.add_argument("--aircraft", metavar="SERIAL",
                   help="file logs whose flight controller matches no aircraft here (never overrides a match)")
    p.add_argument("--force-aircraft", action="store_true",
                   help="with --aircraft: even when that aircraft is linked to another flight controller")
    p.add_argument("--min-age", type=float, default=120, metavar="SECONDS",
                   help="skip files changed within this many seconds; something may still be writing "
                        "them (default 120)")
    p.add_argument("--dry-run", action="store_true", help="show what would happen; upload nothing")
    _common(p, compat)
    p.add_argument("--state", metavar="FILE", default=None,
                   help=f"what earlier runs learned, and the lock (default {default_state_path()})")
    p.add_argument("--json", action="store_true", help="JSON lines: one object per file, then a summary")
    p.add_argument("--log", metavar="FILE", help="also append every line to FILE, time-stamped")
    p.add_argument("--notify", action="store_true",
                   help="macOS: a notification when logs were uploaded, failed or left unmatched")
    p.add_argument("-v", "--verbose", action="store_true", help="say what happens, step by step (stderr)")
    p.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    if not compat:
        _details(p, upload=True)
    return p


def _edit_parser(prog):
    p = argparse.ArgumentParser(
        prog=prog,
        description="Set a flight's title, notes, tags or pilot with a key that has Edit flight details. "
                    "Without detail flags it shows the flight's details and changes nothing.",
        epilog="Exit 0: done (or nothing to change). 1: the app refused or failed (the line says why). "
               "2: a key or config problem, a flag that doesn't work, or a key without Edit flight details.")
    p.add_argument("--flight", required=True, metavar="ID",
                   help="the flight's id: the end of its address in the app (the address itself works too)")
    _details(p)
    _common(p)
    _output(p, "the flight's details after the edit, and what changed")
    return p


def _pull_parser(prog):
    p = argparse.ArgumentParser(
        prog=prog,
        description="Pull logs from flights.arrowair.com with a download key: GPS-stripped copies unless "
                    "--raw, into <out>/<serial>/<date>/<file>.bin with a manifest.jsonl. Runs again "
                    "fetch only what's missing.",
        epilog="Exit 0: nothing failed (logs you can't have raw are reported, not failures). "
               "1: something failed. 2: a key or config problem.")
    _filters(p)
    p.add_argument("--all", action="store_true", help="no filter: every log on the app")
    p.add_argument("--raw", action="store_true",
                   help="the logs as uploaded, GPS and all, where you may have them (else the GPS-stripped copies)")
    p.add_argument("--params", action="store_true", help="also <file>.params.json: the parameters read from each log")
    p.add_argument("--out", metavar="DIR", default="arrow-flight-logs", help="where to put them (default ./arrow-flight-logs)")
    p.add_argument("--dry-run", action="store_true", help="what it would pull, and how much; download nothing")
    p.add_argument("--jobs", type=int, default=3, metavar="N", help=f"downloads at a time (default 3, at most {MAX_JOBS})")
    _common(p)
    _output(p, "one object per log, then a summary")
    return p


def _list_parser(prog):
    p = argparse.ArgumentParser(
        prog=prog, description="List the logs that match, newest flight first: what pull would fetch.",
        epilog="Exit 0: listed. 1: the server failed. 2: a key or config problem.")
    _filters(p)
    _common(p)
    _output(p, "one object per log (what key_list_logs says), then a count")
    p.set_defaults(limit=100)
    return p


def _whoami_parser(prog, compat):
    p = argparse.ArgumentParser(prog=prog, description="The key's owner, what it may do, and the aircraft it "
                                                       "can upload to.")
    _common(p, compat)
    _output(p, "what key_whoami says")
    return p


def parse_args(argv, prog="arrow_flights.py"):
    """`arrow_flights.py COMMAND ...`; without a command, upload's arguments
    (flights_upload.py v2.8 took them that way, 'whoami' first included)."""
    compat = prog == SHIM
    if not compat and not argv:
        print(f"usage: {prog} {{upload,pull,list,edit,whoami}} ... (-h after a command for its options)\n\n"
              + __doc__.split("\n\n", 1)[0], file=sys.stderr)
        raise SystemExit(2)
    if not compat and argv[0] in ("-h", "--help"):
        print(f"usage: {prog} {{upload,pull,list,edit,whoami}} ...\n\n{__doc__}")
        raise SystemExit(0)
    if not compat and argv[0] == "--version":
        print(f"{prog} {VERSION}")
        raise SystemExit(0)
    command, rest = "upload", argv
    if not compat and argv[0] in COMMANDS:
        command, rest = argv[0], argv[1:]
    sub = prog if compat or command == "upload" and rest is argv else f"{prog} {command}"

    if command == "upload":
        p = _upload_parser(sub, compat)
        args = p.parse_args(rest)
        args.command = "upload"
        if args.paths[:1] == ["whoami"]:
            args.command = "whoami"
            args.paths = args.paths[1:]
            if args.paths or args.cards:
                p.error("whoami takes no files")
        elif not args.paths and not args.cards:
            p.error("give files or folders to upload, or --cards")
        if args.force_aircraft and not args.aircraft:
            p.error("--force-aircraft goes with --aircraft SERIAL")
        if args.min_age < 0:
            p.error("--min-age can't be negative")
    elif command == "pull":
        p = _pull_parser(sub)
        args = p.parse_args(rest)
        if not 1 <= args.jobs <= MAX_JOBS:
            p.error(f"--jobs is 1 to {MAX_JOBS}")
    elif command == "list":
        p = _list_parser(sub)
        args = p.parse_args(rest)
    elif command == "edit":
        p = _edit_parser(sub)
        args = p.parse_args(rest)
        match = UUID_IN.search(args.flight)
        if not match:
            p.error("--flight takes the flight's id, like 0cddf652-…: the end of its address in the app")
        args.flight = match.group(0).lower()
    else:
        args = _whoami_parser(sub, compat).parse_args(rest)
    if command in ("pull", "list") and args.limit is not None and args.limit < 1:
        p.error("--limit is 1 or more")
    if command in ("upload", "edit") and not compat:
        if args.tag and (args.add_tag or args.remove_tag or args.no_tags):
            p.error("--tag sets the tags; --add-tag and --remove-tag change some, --no-tags takes them all off: "
                    "give one way")
        if args.no_tags and (args.add_tag or args.remove_tag):
            p.error("--no-tags takes every tag off; leave out --add-tag and --remove-tag")
        args.details = None
        if any(getattr(args, n) is not None for n in ("title", "notes", "notes_file", "append_notes",
                                                      "append_notes_file", "tag", "add_tag", "remove_tag",
                                                      "pilot")) or args.no_tags:
            args.details = {}  # read once the run starts (a notes file, stdin), in flight_details
    args.command = getattr(args, "command", command)
    args.compat = compat
    for name in ("dry_run", "notify", "state"):
        if not hasattr(args, name):
            setattr(args, name, None if name == "state" else False)
    return args


# ---------------------------------------------------------------------------
# Flight details (edit, and upload's detail flags)
# ---------------------------------------------------------------------------
def one_newline(text):
    """Windows line ends (a notes file saved there, text piped in) as the
    app's forms save them: \\n."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def read_notes(path, flag):
    """A notes file's text, or stdin's for '-': UTF-8 (a BOM dropped), else
    the console's own encoding (Windows PowerShell 5 pipes in its code page)."""
    try:
        if path == "-":
            data = sys.stdin.buffer.read() if hasattr(sys.stdin, "buffer") else sys.stdin.read().encode()
        else:
            with open(path, "rb") as f:
                data = f.read()
    except OSError as err:
        raise ConfigError(f"{flag} {path}: can't read it: {err.strerror or err}") from None
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        enc = getattr(sys.stdin, "encoding", None) if path == "-" else None
        try:
            return data.decode(enc or "cp1252")
        except (UnicodeDecodeError, LookupError):
            raise ConfigError(f"{flag} {path}: not UTF-8 text") from None


def tag_names(values, flag):
    """--tag a --tag 'B, c' -> ['a', 'b', 'c']: trimmed and lowercased as the
    app does, each once, 1 to 40 characters, no control characters."""
    out = []
    for value in values or []:
        for name in value.split(","):
            name = name.strip().lower()
            if not name:
                continue
            if len(name) > TAG_MAX or CONTROL_CHARS.search(name):
                raise ConfigError(f"{flag} {name!r}: a tag name is 1 to {TAG_MAX} characters, without control "
                                  "characters")
            if name not in out:
                out.append(name)
    return out


def flight_details(args):
    """The detail flags as key_update_flight's p_details: only what was given.
    What the app would refuse anyway (lengths, names, more than 10 tags) is
    refused here, before anything is uploaded or changed."""
    d = {}
    if args.title is not None:
        title = args.title.strip()
        if len(title) > TITLE_MAX or CONTROL_CHARS.search(title):
            raise ConfigError(f"--title is one line of {TITLE_MAX} characters at most")
        d["title"] = title or None
    notes = args.notes if args.notes is not None else (
        read_notes(args.notes_file, "--notes-file") if args.notes_file is not None else None)
    if notes is not None:
        notes = one_newline(notes).strip()
        if len(notes) > NOTES_MAX:
            raise ConfigError(f"notes are {NOTES_MAX:,} characters at most, not {len(notes):,}")
        d["notes"] = notes or None
    more = args.append_notes if args.append_notes is not None else (
        read_notes(args.append_notes_file, "--append-notes-file") if args.append_notes_file is not None else None)
    if more is not None:
        more = one_newline(more)
        if len(more.strip()) > NOTES_MAX:
            raise ConfigError(f"notes are {NOTES_MAX:,} characters at most, not {len(more.strip()):,}")
        d["append_notes"] = more
    if args.tag is not None or args.no_tags:
        d["tags"] = tag_names(args.tag, "--tag")
        if len(d["tags"]) > TAGS_MAX:
            raise ConfigError(f"a flight takes {TAGS_MAX} tags at most, not {len(d['tags'])}")
    if args.add_tag is not None:
        d["add_tags"] = tag_names(args.add_tag, "--add-tag")
    if args.remove_tag is not None:
        d["remove_tags"] = tag_names(args.remove_tag, "--remove-tag")
    both = set(d.get("add_tags", [])) & set(d.get("remove_tags", []))
    if both:
        raise ConfigError(f"{', '.join(sorted(both))}: both --add-tag and --remove-tag")
    if args.pilot is not None:
        who = args.pilot.strip()
        d["pilot"] = None if who.lower() in ("", "none") else who
    return d


def details_lines(d):
    """key_update_flight's answer, a line per detail."""
    notes = d.get("notes") or ""
    first = notes.strip().splitlines()[0] if notes.strip() else ""
    if len(first) > 60:
        first = first[:59] + "…"
    pilot = d.get("pilot") or {}
    return [
        f"  title   {d.get('title') or '-'}",
        f"  notes   {len(notes):,} characters: {first}" if notes else "  notes   -",
        f"  tags    {', '.join(d.get('tags') or []) or '-'}",
        f"  pilot   {(pilot.get('name') or pilot.get('id')) if pilot else '-'}",
    ]


def edit_command(api, out, args):
    details = flight_details(args) if args.details is not None else {}
    got = api.rpc("key_update_flight", {"p_flight_id": args.flight, "p_details": details}) or {}
    changed = got.get("changed") or []
    outcome = "edited" if changed else "unchanged"
    a = got.get("aircraft") or {}
    what = ", ".join(changed) if changed else ("nothing to change" if details else "its details")
    out.emit(f"{outcome:<10} {got.get('flight_id')}  {a.get('serial') or '?'}  {what}", dict(got, outcome=outcome))
    if not out.json_mode:
        for line in details_lines(got):
            out.emit(line)
    return 0


def check_edit_scope(api, details):
    """upload's detail flags other than --title need the key's 'edit' scope:
    refused before anything is uploaded (exit 2)."""
    if not set(details) - {"title"}:
        return
    me = api.rpc("key_whoami") or {}
    scopes = (me.get("key") or {}).get("scopes") or ["upload"]
    if "edit" not in scopes:
        flags = ", ".join(f for f, keys in (("--notes", ("notes", "append_notes")),
                                            ("--tag", ("tags", "add_tags", "remove_tags")),
                                            ("--pilot", ("pilot",))) if set(keys) & set(details))
        raise ConfigError(f"this key can't edit flight details (its scopes: {', '.join(scopes)}), so {flags} "
                          f"can't be set: make a key with \"Edit flight details\" ticked on your profile page "
                          f"({PROFILE_URL}). --title works with any upload key. Nothing was uploaded.")


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------
def whoami(api, out, compat=False):
    me = api.rpc("key_whoami")
    if out.json_mode:
        out.emit("", me)
        return 0
    k, owner = me.get("key") or {}, me.get("owner") or {}
    scopes = k.get("scopes") or ["upload"]  # a v2.6-v2.8 server: every key uploads
    expires = (k.get("expires_at") or "")[:10] or "never"
    out.emit(f"key       {k.get('name')} ({k.get('prefix')}…), expires {expires}")
    if not compat:
        out.emit(f"scopes    {', '.join(scopes)}")
    out.emit(f"owner     {owner.get('name') or owner.get('id')}")
    out.emit(f"server    {api.base}")
    if "edit" in scopes and not compat:
        out.emit("edits     title, notes, tags and pilot of flights the owner can edit")
    if "upload" not in scopes:
        out.emit("aircraft  none to upload to: "
                 + ("this key only downloads" if scopes == ["download"] else "this key doesn't upload"))
        return 0
    aircraft = me.get("aircraft") or []
    if not aircraft:
        out.emit("aircraft  none: the owner can't upload to any aircraft yet")
        return 0
    out.emit("aircraft  it can upload to, and their flight controllers:")
    width = max(len(aircraft_label(a)) for a in aircraft)
    for a in aircraft:
        out.emit(f"  {aircraft_label(a):<{width}}  {a.get('fc_uid') or 'no flight controller linked'}")
    return 0


def refused_message(err, compat):
    """What to say when the server turns the key down (28000)."""
    if (err.hint or "").startswith("This key can't"):
        # it works, but lacks the scope for this; the hint says which
        return f"{'upload key' if compat else 'key'} not accepted: {err.hint}"
    if compat:
        said = "" if err.message.lower().startswith("upload key not accepted") else f" ({err.message})"
        return (f"upload key not accepted{said}: it may be mistyped, revoked or expired. Make a new one "
                f"on your profile page ({PROFILE_URL})")
    return (f"key not accepted: it may be mistyped, revoked or expired. Make a new one on your profile page "
            f"({PROFILE_URL})")


def utf8_output():
    """UTF-8 on stdout and stderr whatever the console's code page (Windows'
    is often cp1252): names and the '…' in whoami print instead of failing."""
    for s in (sys.stdout, sys.stderr):
        if hasattr(s, "reconfigure") and (s.encoding or "").lower().replace("-", "") != "utf8":
            try:
                s.reconfigure(encoding="utf-8", errors="replace")
            except (ValueError, OSError):
                pass


def _sigterm(signum, frame):
    raise KeyboardInterrupt


def main(argv=None, prog="arrow_flights.py"):
    argv = sys.argv[1:] if argv is None else list(argv)
    utf8_output()
    args = parse_args(argv, prog)
    name = os.path.splitext(prog)[0]
    try:
        out = Output(json_mode=args.json, log_path=args.log, verbose=args.verbose, name=name)
    except ConfigError as err:
        print(f"{name}: {err}", file=sys.stderr)
        return 2
    holder = {}
    try:
        return _main(args, out, holder)
    finally:
        lock = holder.get("lock")
        if lock is not None and lock >= 0:
            os.close(lock)
        if out.log:
            out.log.close()


def _main(args, out, holder):
    run = None
    try:
        try:
            signal.signal(signal.SIGTERM, _sigterm)  # launchd and systemd stop a job with it
        except ValueError:
            pass  # not the main thread (tests)
        key = load_key(args.key_file, compat=args.compat)
        out.secret(key)
        api_url, anon = server_config(args)
        out.secret(anon)
        api = Api(api_url, anon, key, out)
        if args.command == "whoami":
            return whoami(api, out, compat=args.compat)
        if args.command == "list":
            return list_command(api, out, args)
        if args.command == "edit":
            return edit_command(api, out, args)
        if getattr(args, "details", None) is not None:
            # read the notes once (stdin), check every flag, then the scope: all before any file
            args.details = flight_details(args)
            check_edit_scope(api, args.details)
        if args.command == "pull":
            run = Pull(args, out, api)
            code = run.go()
            run.summary(code)
            return code

        state_path = os.path.expanduser(args.state) if args.state else default_state_path()
        if not args.dry_run:
            holder["lock"] = take_lock(state_path)
            if holder["lock"] is None:
                out.info("another run is going; this one leaves it to that")
                return 0
        run = Run(args, out, api, State(state_path, out))
        for _ in range(5):
            if not args.dry_run:
                try:
                    os.remove(state_path + ".again")
                except OSError:
                    pass
            files, problems = gather(args.paths, args.cards, os.environ.get("FLIGHTS_CARDS_ROOT", "/"))
            out.info(f"{len(files)} log file(s) found; server {api_url}; state {state_path}")
            run.go(files, problems)
            if args.dry_run or not os.path.exists(state_path + ".again"):
                break
            out.info("another run started meanwhile: looking again")
        code = run.exit_code()
        run.summary(code)
        if args.notify:
            notify(run, args.log)
        return code
    except KeyRefused as err:
        message, code = refused_message(err, args.compat), 2
    except ConfigError as err:
        message, code = str(err), 2
    except NetError as err:
        message, code = str(err), 1
    except ApiError as err:
        message, code = f"the server said: {err.message}" + (f" ({err.hint})" if err.hint else ""), 1
    except KeyboardInterrupt:
        message, code = "interrupted", 1
    except Exception as err:  # noqa: BLE001 - said scrubbed, never as a traceback
        message, code = f"unexpected {type(err).__name__}: {err}", 1
    out.error(message)
    if out.json_mode:
        out.emit("", {"error": out.scrub(message), "exit": code})
    if isinstance(run, Pull):
        if run.did_anything():
            run.summary(code)
    elif run is not None:
        # what got done before it stopped
        if run.state and not args.dry_run:
            try:
                run.state.save()
            except OSError:
                pass
        if any(run.counts.values()) or run.would_upload:
            run.summary(code)
    return code


if __name__ == "__main__":
    sys.exit(main())
