#!/usr/bin/env python3
"""Upload ArduPilot .bin logs to flights.arrowair.com with an upload key.

    python3 -I flights_upload.py [options] PATH...   files and folders (*.bin, any case)
    python3 -I flights_upload.py --cards             every mounted SD card's APM/LOGS
    python3 -I flights_upload.py whoami              the key's owner and its aircraft

Each log files itself under the aircraft linked to its flight controller (the
board line at the start of the log, e.g. 'Pixhawk6C 003D004A 33335101
31313837'). A log from a flight controller no aircraft of yours is linked to
goes to --aircraft SERIAL when you give one; otherwise it's left unmatched,
with its ID printed so someone can link it on the aircraft page. Logs already
on the app are skipped by checksum. Nothing on the card is changed or deleted.

The key: make one on your profile page (https://flights.arrowair.com/profile)
and save it in ~/.config/arrow-flights/key (chmod 600), or set
FLIGHTS_UPLOAD_KEY. The key and the storage tokens it gets are never printed.

Exit 0 when nothing failed, 1 when something failed, 2 for a key or config
problem. Standard library only, Python 3.9+ (macOS's /usr/bin/python3,
Debian's python3). README.md "Uploading with a key" has the rest.
"""

from __future__ import annotations

import argparse
import base64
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
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone

try:
    import fcntl
except ImportError:  # not on Windows; there a run just doesn't lock
    fcntl = None

VERSION = "1.0"

# Production. The anon key is the publishable one every browser gets: it's in
# the web app's bundle on https://flights.arrowair.com (assets/index-*.js, the
# JWT next to https://supabase.arrowair.com, payload role anon, Dec 11 2026).
# It only lets a client talk to the API; the upload key says who's uploading.
DEFAULT_API_URL = "https://supabase.arrowair.com"
DEFAULT_ANON_KEY = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
    ".eyJyb2xlIjoiYW5vbiIsImlzcyI6InN1cGFiYXNlIiwiaWF0IjoxNzg2MjA1NDM2LCJleHAiOjIxMDE1NjU0MzZ9"
    ".UARhm51vyOQ05kS5nOKZMskPs1dE_u4YQrigj8Q4dFc"
)
PROFILE_URL = "https://flights.arrowair.com/profile"
DEFAULT_KEY_FILE = "~/.config/arrow-flights/key"
KEY_PATTERN = re.compile(r"aft_[A-Za-z0-9_-]{43}")
USER_AGENT = f"arrow-flights-upload/{VERSION} (python {sys.version.split()[0]})"

# What the server takes (migration 20261211130000_v26_upload_keys.sql):
# key_known_checksums answers up to 1000 at a time, key_begin_upload refuses
# files over storage's 400 MB limit, and storage's tus endpoint wants 6 MB
# chunks (src/lib/logs.ts). A bigger log is 'too big', not a failure: no
# retry can upload it, so it's reported, not retried every run. (The limit
# stays because the parser needs roughly 7-10x a log's size in memory.)
CHECK_BATCH = 1000
MAX_BYTES = 400 * 1024 * 1024
CHUNK_BYTES = 6 * 1024 * 1024

# Transient trouble (a dropped connection, a timeout, a 502 from the edge) is
# tried again after these many seconds; then the file fails and the next run
# picks it up where it stopped.
RETRY_DELAYS = (2, 5, 15)
RETRY_STATUSES = (429, 500, 502, 503, 504)

# Where SD cards mount: macOS under /Volumes, Linux desktops under
# /media/<user>/<label> (Debian, Raspberry Pi OS) or /run/media/<user>/<label>
# (Fedora, Arch), and /media/<label> when mounted by hand or by usbmount.
# FLIGHTS_CARDS_ROOT looks under another folder instead of / (tests).
CARD_MOUNTS = {
    "darwin": ["Volumes/*"],
    "linux": ["media/*/*", "run/media/*/*", "media/*"],
}

OUTCOMES = ("uploaded", "already there", "unmatched", "too new", "failed", "empty", "too big")


class ConfigError(Exception):
    """A key or configuration problem: the run stops with exit code 2."""


class ApiError(Exception):
    """The server said no (a PostgREST error or a storage refusal)."""

    def __init__(self, status, code, message, hint=None):
        super().__init__(message)
        self.status, self.code, self.message, self.hint = status, code, message, hint


class KeyRefused(ApiError):
    """28000 / HTTP 403: unknown, revoked or expired key, or its owner is gone."""


class NetError(Exception):
    """The server couldn't be reached, even after the retries."""


class UploadError(Exception):
    """Sending the bytes went wrong in a way retrying didn't fix."""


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


def card_log_dirs(root="/", platform=None):
    """Every mounted card's APM/LOGS folder, and the ones we may not read.

    stat, not os.path.isdir: isdir says False when macOS hasn't let this
    program read removable volumes yet, and that has to be said, not skipped."""
    platform = platform or sys.platform
    patterns = CARD_MOUNTS["darwin" if platform == "darwin" else "linux"]
    found, problems, seen = [], [], set()
    for pattern in patterns:
        for mount in sorted(glob.glob(os.path.join(root, pattern))):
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
def default_state_path():
    if sys.platform == "darwin":
        base = os.path.expanduser("~/Library/Caches")
    else:
        base = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    return os.path.join(base, "arrow-flights", "upload-state.json")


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
    if fcntl is None:
        return -1  # no lock to take: go ahead
    os.makedirs(os.path.dirname(state_path) or ".", exist_ok=True)
    fd = os.open(state_path + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


# ---------------------------------------------------------------------------
# Output: one line per file, scrubbed
# ---------------------------------------------------------------------------
# Anything shaped like an upload key, or like a JWT (the anon key, storage
# tokens), whole or cut short
SECRET_SHAPES = re.compile(r"aft_[A-Za-z0-9_-]{43}|eyJ[A-Za-z0-9_-]{8,}(?:\.[A-Za-z0-9_-]*)*")


class Output:
    """Everything the run says goes through here: stdout (one line per file
    and a summary, or JSON lines with --json), stderr for errors and
    --verbose, the --log file. All of it is scrubbed of the key, the anon key
    and every storage token first, so not even a server error that echoes
    one can put it on a screen or in a log."""

    def __init__(self, json_mode=False, log_path=None, verbose=False):
        self.json_mode, self.verbose = json_mode, verbose
        self.secrets = []
        self.log = None
        if log_path:
            try:
                os.makedirs(os.path.dirname(os.path.abspath(log_path)), exist_ok=True)
                self.log = open(log_path, "a", encoding="utf-8")
            except OSError as err:
                raise ConfigError(f"can't write the log {log_path}: {err.strerror or err}")

    def secret(self, value):
        if value and value not in self.secrets:
            self.secrets.append(value)

    def scrub(self, text):
        for s in self.secrets:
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
        print(f"flights_upload: {text}", file=sys.stderr, flush=True)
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
            raise ConfigError(f"{self.host} has no {fn}(): is it flight-tracking v2.6 or later? ({message})")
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
        line = f"{outcome:<13}  {lf.path}" + (f"  {detail}" if detail else "")
        self.out.emit(line, lf.to_json(self.args.dry_run))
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
        self.settle(lf, "uploaded")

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
                self.settle(lf, "already there")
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
        obj = {"summary": {k.replace(" ", "_"): v for k, v in c.items()}, "dry_run": self.args.dry_run,
               "exit": code}
        if self.args.dry_run:
            obj["summary"]["to_upload"] = self.would_upload
        self.out.emit(", ".join(parts), obj)

    def exit_code(self):
        return 1 if self.counts["failed"] else 0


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
# Configuration
# ---------------------------------------------------------------------------
def load_key(key_file):
    """The upload key: --key-file, else FLIGHTS_UPLOAD_KEY, else the default
    file. A key file others can read is refused, the way ssh refuses an open
    private key."""
    if key_file is None and os.environ.get("FLIGHTS_UPLOAD_KEY"):
        key, source = os.environ["FLIGHTS_UPLOAD_KEY"].strip(), "FLIGHTS_UPLOAD_KEY"
    else:
        path = os.path.expanduser(key_file or DEFAULT_KEY_FILE)
        source = path
        try:
            st = os.stat(path)
        except FileNotFoundError:
            raise ConfigError(
                f"no upload key at {path}. Make one on your profile page ({PROFILE_URL}), save it "
                f"there and chmod 600 it, or set FLIGHTS_UPLOAD_KEY") from None
        except OSError as err:
            raise ConfigError(f"can't read the key file {path}: {err.strerror or err}") from None
        if st.st_mode & 0o077:
            raise ConfigError(
                f"{path} is open to other users (mode {stat.S_IMODE(st.st_mode):04o}), so they could "
                f"upload as you. Fix it with: chmod 600 '{path}'")
        try:
            with open(path, encoding="utf-8") as f:
                key = f.read().strip()
        except (OSError, UnicodeDecodeError) as err:
            raise ConfigError(f"can't read the key file {path}: {getattr(err, 'strerror', None) or err}") from None
    if not KEY_PATTERN.fullmatch(key):
        raise ConfigError(f"{source} doesn't hold an upload key (one line: aft_ and 43 more characters, "
                          f"from {PROFILE_URL})")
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


def parse_args(argv):
    p = argparse.ArgumentParser(
        prog="flights_upload.py",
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
    p.add_argument("--key-file", metavar="FILE",
                   help=f"the upload key (default {DEFAULT_KEY_FILE}, or env FLIGHTS_UPLOAD_KEY)")
    p.add_argument("--api-url", metavar="URL", help=f"the API (default {DEFAULT_API_URL}; env FLIGHTS_API_URL)")
    p.add_argument("--anon-key", metavar="KEY", help="that API's anon key (env FLIGHTS_ANON_KEY)")
    p.add_argument("--state", metavar="FILE", default=None,
                   help=f"what earlier runs learned, and the lock (default {default_state_path()})")
    p.add_argument("--json", action="store_true", help="JSON lines: one object per file, then a summary")
    p.add_argument("--log", metavar="FILE", help="also append every line to FILE, time-stamped")
    p.add_argument("--notify", action="store_true",
                   help="macOS: a notification when logs were uploaded, failed or left unmatched")
    p.add_argument("-v", "--verbose", action="store_true", help="say what happens, step by step (stderr)")
    p.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    args = p.parse_args(argv)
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
    return args


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------
def whoami(api, out):
    me = api.rpc("key_whoami")
    if out.json_mode:
        out.emit("", me)
        return 0
    k, owner = me.get("key") or {}, me.get("owner") or {}
    expires = (k.get("expires_at") or "")[:10] or "never"
    out.emit(f"key       {k.get('name')} ({k.get('prefix')}…), expires {expires}")
    out.emit(f"owner     {owner.get('name') or owner.get('id')}")
    out.emit(f"server    {api.base}")
    aircraft = me.get("aircraft") or []
    if not aircraft:
        out.emit("aircraft  none: the owner can't upload to any aircraft yet")
        return 0
    out.emit("aircraft  it can upload to, and their flight controllers:")
    width = max(len(aircraft_label(a)) for a in aircraft)
    for a in aircraft:
        out.emit(f"  {aircraft_label(a):<{width}}  {a.get('fc_uid') or 'no flight controller linked'}")
    return 0


def _sigterm(signum, frame):
    raise KeyboardInterrupt


def main(argv=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        out = Output(json_mode=args.json, log_path=args.log, verbose=args.verbose)
    except ConfigError as err:
        print(f"flights_upload: {err}", file=sys.stderr)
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
        key = load_key(args.key_file)
        out.secret(key)
        api_url, anon = server_config(args)
        out.secret(anon)
        api = Api(api_url, anon, key, out)
        if args.command == "whoami":
            return whoami(api, out)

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
        said = "" if err.message.lower().startswith("upload key not accepted") else f" ({err.message})"
        message = (f"upload key not accepted{said}: it may be mistyped, revoked or expired. Make a new one "
                   f"on your profile page ({PROFILE_URL})")
        code = 2
    except ConfigError as err:
        message, code = str(err), 2
    except NetError as err:
        message, code = str(err), 1
    except ApiError as err:
        message, code = f"the server said: {err.message}", 1
    except KeyboardInterrupt:
        message, code = "interrupted", 1
    except Exception as err:  # noqa: BLE001 - said scrubbed, never as a traceback
        message, code = f"unexpected {type(err).__name__}: {err}", 1
    out.error(message)
    if out.json_mode:
        out.emit("", {"error": out.scrub(message), "exit": code})
    if run is not None:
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
