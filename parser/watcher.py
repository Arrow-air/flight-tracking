#!/usr/bin/env python3
"""Queue watcher: parse flight_logs rows with status='uploaded'.

Contract (RUN-CONTEXT "Parser" / V2-PLAN "Parser service"):
  poll flight_logs WHERE status='uploaded' (FOR UPDATE SKIP LOCKED, so
  N workers are safe) -> download raw .bin from storage -> parse ->
  write flight_log_summary / flight_log_series / param_snapshots ->
  upload sanitized copy -> set sanitized_path, status='parsed'.
  Any failure -> status='error' (never silent).

v2.5: also writes the log's flight controller (flight_logs.fc_uid/fc_board,
from its board line). A log whose flight controller is linked to another
aircraft than its flight's, or filed under an aircraft linked to a different
flight controller, still parses, with a warning in flight_logs.error. The
parser never links a flight controller to an aircraft.

v2.7: each log is parsed in a child process (arrow_parser/isolate.py): the
image's compiled pymavlink indexer can kill the process on a damaged .bin,
which used to restart the container and leave the log 'parsing' for good. Now
a crash or a hang fails that one log with a message. Logs left 'parsing' by a
restart (a deploy mid-parse) go back in the queue after ORPHAN_MINUTES.

Also LISTENs on channel 'flight_log_uploaded' (the pg_notify emitted by
migration 20260810210200_helpers.sql when a row enters status='uploaded')
to wake instantly; plain polling works without it.

Env: DATABASE_URL, SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY,
     STORAGE_BUCKET, SANITIZED_BUCKET, POLL_INTERVAL_S (default 5),
     ONESHOT=1 (drain+exit), PARSE_TIMEOUT_S (default 1500),
     ORPHAN_MINUTES (default 30; kept above the parse timeout).
"""

from __future__ import annotations

import logging
import os
import select
import sys
import tempfile
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from arrow_parser import db, isolate  # noqa: E402
from arrow_parser.storage import ObjectMissingError, Storage  # noqa: E402

log = logging.getLogger("watcher")
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s")

# Channel per migration 20260810210200_helpers.sql (tg_notify_flight_log_uploaded)
LISTEN_CHANNEL = os.environ.get("LISTEN_CHANNEL", "flight_log_uploaded")


def sanitized_object_path(object_path: str) -> str:
    """Sanitized copy lives in the 'flight-logs-sanitized' bucket at the
    SAME object path as the raw log (bucket separation per migration
    20260810210500_storage.sql; the path is recorded in
    flight_logs.sanitized_path)."""
    return object_path


def error_message(e: Exception) -> str:
    """Text stored in flight_logs.error. A missing raw object gets the same
    "upload didn't finish" wording the frontend writes for a failed upload,
    so the flight page offers Re-attach instead of a pointless Retry parse."""
    if isinstance(e, ObjectMissingError):
        return ("upload didn't finish: the raw .bin is not in storage "
                f"({e}). Re-attach the same .bin to resume.")
    if isinstance(e, (isolate.ParseError, isolate.ParseCrashed)):
        # ParseError already reads 'Type: message', as before v2.7;
        # ParseCrashed says what happened in words.
        return str(e)
    return f"{type(e).__name__}: {e}"


def orphan_minutes() -> int:
    """How long a log may sit in 'parsing' before it counts as orphaned.
    Always above the parse timeout, so a parse that's still running (or was
    stopped and marked 'error') is never re-queued under it."""
    minutes = int(os.environ.get("ORPHAN_MINUTES", "30"))
    floor = isolate.DEFAULT_TIMEOUT_S // 60 + 5
    return max(minutes, floor)


def requeue_orphans(conn) -> None:
    """Best effort: put logs a restart left in 'parsing' back in the queue."""
    try:
        ids = db.requeue_orphans(conn, orphan_minutes())
    except Exception as e:  # noqa: BLE001 - never stop the watcher over this
        conn.rollback()
        log.warning("orphan sweep failed: %s", e)
        return
    if ids:
        log.warning("re-queued %d log(s) left in 'parsing': %s",
                    len(ids), ", ".join(str(i) for i in ids))


def cells_for_log(conn, rec: dict) -> int | None:
    """aircraft_type.cells via flight -> aircraft -> aircraft_types.
    Tolerant of the schema not being fully landed."""
    flight_id = rec.get("flight_id")
    if flight_id is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT at.cells FROM flights f "
                "JOIN aircraft a ON a.id = f.aircraft_id "
                "JOIN aircraft_types at ON at.id = a.type_id "
                "WHERE f.id = %s", (flight_id,))
            row = cur.fetchone()
            return row[0] if row else None
    except Exception:
        conn.rollback()
        return None


def fc_warning(conn, rec: dict, summary: dict) -> str | None:
    """flight_logs.error text for a log filed under another aircraft than
    the one its flight controller is linked to. Best effort: if the lookup
    fails, the parse still lands, just without the warning."""
    try:
        return db.fc_mismatch(conn, rec.get("flight_id"), summary.get("fc_uid"))
    except Exception as e:  # noqa: BLE001 - never fail a parse over this
        conn.rollback()
        log.warning("flight controller check failed for %s: %s", rec.get("id"), e)
        return None


def process_one(conn, storage: Storage, rec: dict) -> None:
    log_id = rec["id"]
    object_path = rec.get("object_path") or rec.get("path")
    if not object_path:
        raise RuntimeError("flight_logs row has no object_path")
    log.info("claimed log %s (%s)", log_id, object_path)

    with tempfile.TemporaryDirectory(prefix="arrow-parse-") as tmp:
        raw_path = os.path.join(tmp, "raw.bin")
        storage.download(object_path, raw_path)

        cells = cells_for_log(conn, rec)
        result = isolate.process_file_isolated(raw_path, out_dir=tmp,
                                               cells=cells, verify=True)

        ver = result["verification"]
        if ver and not ver["ok"]:
            raise RuntimeError(
                "sanitized verification failed: " + "; ".join(ver["problems"]))

        san_obj = sanitized_object_path(object_path)
        storage.upload(san_obj, result["sanitized_path"],
                       bucket=storage.sanitized_bucket)
        warning = fc_warning(conn, rec, result["summary"])
        db.write_results(conn, log_id, result, sanitized_path=san_obj,
                         warning=warning)
    s = result["summary"]
    log.info("parsed log %s: dur=%.1fs health=%s fc=%s%s", log_id,
             s["duration_s"], s["health"]["score"], s.get("fc_uid"),
             " (linked to another aircraft)" if warning else "")


def main() -> int:
    poll_s = float(os.environ.get("POLL_INTERVAL_S", "5"))
    oneshot = os.environ.get("ONESHOT") == "1"
    storage = Storage()
    conn = db.connect()
    try:
        with conn.cursor() as cur:
            cur.execute(f"LISTEN {LISTEN_CHANNEL}")
        conn.commit()
    except Exception:
        conn.rollback()

    log.info("watcher up (poll=%ss oneshot=%s bucket=%s)",
             poll_s, oneshot, storage.bucket)
    requeue_orphans(conn)
    next_sweep = time.monotonic() + 600
    while True:
        if time.monotonic() >= next_sweep:
            requeue_orphans(conn)
            next_sweep = time.monotonic() + 600
        try:
            rec = db.claim_next_uploaded(conn)
        except Exception as e:
            # table may not exist yet while schema phase runs
            conn.rollback()
            log.warning("queue poll failed (%s) — retrying in %ss",
                        e, poll_s)
            if oneshot:
                return 1
            time.sleep(poll_s)
            continue

        if rec is None:
            if oneshot:
                log.info("queue empty — oneshot exit")
                return 0
            # sleep, but wake early on NOTIFY
            try:
                select.select([conn.fileno()], [], [], poll_s)
                conn.execute("SELECT 1")  # consume any notifies
            except Exception:
                time.sleep(poll_s)
            continue

        try:
            process_one(conn, storage, rec)
        except Exception as e:  # noqa: BLE001 - worker boundary
            log.error("log %s failed: %s\n%s%s", rec.get("id"), e,
                      traceback.format_exc(),
                      getattr(e, "child_traceback", "") or "")
            try:
                db.mark_error(conn, rec["id"], error_message(e))
            except Exception as e2:  # noqa: BLE001
                log.error("could not mark error on %s: %s", rec.get("id"), e2)
                conn = db.connect()


if __name__ == "__main__":
    sys.exit(main())
