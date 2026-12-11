#!/usr/bin/env python3
"""Backfill flight controller IDs for logs uploaded before v2.5.

For the lead to run once on prod, inside the arrow-parser container (same env
as the watcher: DATABASE_URL, SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY):

  python backfill_fc.py [--limit N] [--write]
      Read the board line of every log that has no fc_uid yet, from the first
      2 MB of its raw object (HTTP Range), and save fc_uid / fc_board on
      flight_logs.
  python backfill_fc.py --suggest
      Per aircraft: the flight controller of its newest log, how many of its
      logs carry it, and any flight controller found on two aircraft.
  python backfill_fc.py --apply-aircraft [--write]
      Set aircraft.fc_uid where that's unambiguous and not already set.

Nothing is written without --write. Output stays a few lines per aircraft.
The log pass only fills flight_logs; it never links an aircraft. Logs whose
flight controller turns out to belong to another aircraft get the parser's
warning only when they're parsed again.
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
from collections import Counter, defaultdict
from datetime import datetime, timezone
from typing import Any, Callable, Iterable

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from arrow_parser import db  # noqa: E402
from arrow_parser.fc import aircraft_label, board_from_log  # noqa: E402
from arrow_parser.storage import ObjectMissingError, Storage  # noqa: E402

# The board line sits in the first ~75 KB of every log seen so far; 2 MB
# leaves room for a long parameter dump ahead of it.
HEAD_BYTES = 2 * 1024 * 1024

Out = Callable[[str], None]


def label(a: dict) -> str:
    return aircraft_label(a["serial"], a.get("name"))


# ---------------------------------------------------------------------------
# log pass


def read_board(storage: Storage, object_path: str,
               max_bytes: int = HEAD_BYTES) -> tuple[tuple[str, str] | None, int]:
    """((fc_board, fc_uid) or None, bytes read) from the head of a raw log."""
    head = storage.download_head(object_path, max_bytes)
    # pymavlink picks its DataFlash reader by the .bin extension
    with tempfile.NamedTemporaryFile(suffix=".bin") as tmp:
        tmp.write(head)
        tmp.flush()
        return board_from_log(tmp.name), len(head)


def pending_logs(conn, limit: int | None) -> list[dict]:
    """Logs without an fc_uid, grouped by aircraft. 'uploading' rows are
    skipped: their bytes may not be there yet."""
    sql = ("SELECT fl.id, fl.object_path, a.id, a.serial, a.name "
           "FROM flight_logs fl "
           "JOIN flights f ON f.id = fl.flight_id "
           "JOIN aircraft a ON a.id = f.aircraft_id "
           "WHERE fl.fc_uid IS NULL AND fl.status <> 'uploading' "
           "ORDER BY a.serial, fl.uploaded_at, fl.id")
    params: tuple = ()
    if limit:
        sql += " LIMIT %s"
        params = (limit,)
    with conn.cursor() as cur:
        cur.execute(sql, params)
        rows = cur.fetchall()
    conn.commit()
    return [{"id": r[0], "object_path": r[1],
             "aircraft": {"id": r[2], "serial": r[3], "name": r[4]}}
            for r in rows]


class Tally:
    """One aircraft's results in the log pass."""

    def __init__(self, aircraft: dict) -> None:
        self.aircraft = aircraft
        self.read = 0
        self.ids: Counter[str] = Counter()
        self.boards: dict[str, str] = {}
        self.without = 0
        self.missing = 0
        self.failed = 0
        self.first_error: str | None = None

    def line(self) -> str:
        parts = [f"{label(self.aircraft)}: {self.read} log(s) read"]
        if self.ids:
            found = ", ".join(f"{uid} ({self.boards[uid]}) ×{n}"
                              for uid, n in self.ids.most_common())
            parts.append(f"ID {found}")
        if self.without:
            parts.append(f"{self.without} without a board line")
        if self.missing:
            parts.append(f"{self.missing} missing from storage")
        if self.failed:
            parts.append(f"{self.failed} failed ({self.first_error})")
        return "; ".join(parts)


def backfill_logs(conn, storage: Storage, *, write: bool,
                  limit: int | None = None, out: Out = print,
                  reader=read_board) -> dict[str, int]:
    rows = pending_logs(conn, limit)
    totals = {"logs": len(rows), "found": 0, "saved": 0, "bytes": 0}
    tally: Tally | None = None
    for row in rows:
        ac = row["aircraft"]
        if tally is None or tally.aircraft["id"] != ac["id"]:
            if tally is not None:
                out(tally.line())
            tally = Tally(ac)
        tally.read += 1
        try:
            board, nbytes = reader(storage, row["object_path"])
        except ObjectMissingError:
            tally.missing += 1
            continue
        except Exception as e:  # noqa: BLE001 - report and carry on
            tally.failed += 1
            tally.first_error = tally.first_error or f"{type(e).__name__}: {e}"[:160]
            continue
        totals["bytes"] += nbytes
        if board is None:
            tally.without += 1
            continue
        fc_board, fc_uid = board
        tally.ids[fc_uid] += 1
        tally.boards.setdefault(fc_uid, fc_board)
        totals["found"] += 1
        if write:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE flight_logs SET fc_uid = %s, fc_board = %s "
                    "WHERE id = %s AND fc_uid IS NULL",
                    (fc_uid, fc_board, row["id"]))
                totals["saved"] += cur.rowcount
            conn.commit()
    if tally is not None:
        out(tally.line())
    mb = totals["bytes"] / (1024 * 1024)
    done = (f"saved on {totals['saved']}" if write
            else "dry run, nothing saved (add --write)")
    out(f"{totals['logs']} log(s), {mb:.1f} MB read, "
        f"{totals['found']} with a flight controller ID: {done}.")
    return totals


# ---------------------------------------------------------------------------
# suggestions and links (pure: tested without a database)

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def summarize(aircraft: list[dict], logs: Iterable[dict]) -> tuple[list[dict], dict]:
    """Per aircraft (in the order given): log counts, the newest log's
    flight controller and how many logs carry each one. Plus, for every
    flight controller seen on logs of more than one aircraft, the count per
    aircraft id. Each log: {aircraft_id, fc_uid, fc_board, t}; `t` (newest
    wins) may be None."""
    stats = {a["id"]: {"aircraft": a, "logs": 0, "with_id": 0,
                       "newest": None, "newest_board": None,
                       "ids": Counter()} for a in aircraft}
    seen: dict[str, Counter] = defaultdict(Counter)
    for lg in sorted(logs, key=lambda x: x["t"] or _EPOCH, reverse=True):
        s = stats.get(lg["aircraft_id"])
        if s is None:
            continue
        s["logs"] += 1
        uid = lg.get("fc_uid")
        if not uid:
            continue
        s["with_id"] += 1
        s["ids"][uid] += 1
        seen[uid][lg["aircraft_id"]] += 1
        if s["newest"] is None:
            s["newest"], s["newest_board"] = uid, lg.get("fc_board")
    conflicts = {uid: per for uid, per in seen.items() if len(per) > 1}
    return [stats[a["id"]] for a in aircraft], conflicts


def plan_links(summary: list[dict]) -> list[dict]:
    """What --apply-aircraft would do, per aircraft: link the newest log's
    flight controller unless the aircraft already has one, another aircraft
    is linked to it, or it's also the newest on another aircraft."""
    by_link = {s["aircraft"]["fc_uid"]: s["aircraft"]
               for s in summary if s["aircraft"].get("fc_uid")}
    newest_on: dict[str, list[dict]] = defaultdict(list)
    for s in summary:
        if s["newest"]:
            newest_on[s["newest"]].append(s["aircraft"])
    plan = []
    for s in summary:
        a, uid = s["aircraft"], s["newest"]
        step = {"aircraft": a, "fc_uid": uid, "link": False, "why": ""}
        if a.get("fc_uid"):
            step["why"] = f"already linked to {a['fc_uid']}"
        elif not uid:
            step["why"] = "no log with a flight controller ID"
        elif uid in by_link:
            step["why"] = f"{uid} is linked to {label(by_link[uid])}"
        elif len(newest_on[uid]) > 1:
            others = [label(o) for o in newest_on[uid] if o["id"] != a["id"]]
            step["why"] = f"{uid} is also the newest on {', '.join(others)}"
        else:
            step["link"] = True
            step["why"] = (f"newest log; on {s['ids'][uid]} of "
                           f"{s['with_id']} log(s) with an ID")
        plan.append(step)
    return plan


def suggest_lines(summary: list[dict], conflicts: dict) -> list[str]:
    names = {s["aircraft"]["id"]: label(s["aircraft"]) for s in summary}
    order = {aid: i for i, aid in enumerate(names)}
    lines = []
    for s in summary:
        a = s["aircraft"]
        lines.append(f"{label(a)}: {s['logs']} log(s), {s['with_id']} with an ID; "
                     f"linked: {a.get('fc_uid') or 'none'}")
        if s["newest"]:
            board = f" ({s['newest_board']})" if s["newest_board"] else ""
            lines.append(f"  newest log: {s['newest']}{board}, on "
                         f"{s['ids'][s['newest']]} of {s['with_id']}")
            others = [f"{uid} ×{n}" for uid, n in s["ids"].most_common()
                      if uid != s["newest"]]
            if others:
                lines.append(f"  also: {', '.join(others)}")
    for uid, per in sorted(conflicts.items()):
        ranked = sorted(per.items(), key=lambda kv: (-kv[1], order.get(kv[0], 0)))
        where = ", ".join(f"{names.get(aid, aid)} ×{n}" for aid, n in ranked)
        lines.append(f"CONFLICT {uid} is on logs of {where}")
    if not conflicts:
        lines.append("No flight controller is on logs of two aircraft.")
    return lines


def link_lines(plan: list[dict]) -> list[str]:
    return [f"{label(p['aircraft'])}: "
            + (f"link {p['fc_uid']} ({p['why']})" if p["link"] else f"skip, {p['why']}")
            for p in plan]


# ---------------------------------------------------------------------------
# database side of --suggest / --apply-aircraft


def load(conn) -> tuple[list[dict], list[dict]]:
    with conn.cursor() as cur:
        cur.execute("SELECT id, serial, name, fc_uid FROM aircraft ORDER BY serial")
        aircraft = [{"id": r[0], "serial": r[1], "name": r[2], "fc_uid": r[3]}
                    for r in cur.fetchall()]
        cur.execute(
            "SELECT f.aircraft_id, fl.fc_uid, fl.fc_board, "
            "COALESCE(f.started_at, fl.uploaded_at) "
            "FROM flight_logs fl JOIN flights f ON f.id = fl.flight_id")
        logs = [{"aircraft_id": r[0], "fc_uid": r[1], "fc_board": r[2], "t": r[3]}
                for r in cur.fetchall()]
    conn.commit()
    return aircraft, logs


def apply_links(conn, plan: list[dict], *, write: bool, out: Out = print) -> int:
    linked = 0
    for line, step in zip(link_lines(plan), plan):
        if step["link"] and write:
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE aircraft SET fc_uid = %s "
                        "WHERE id = %s AND fc_uid IS NULL",
                        (step["fc_uid"], step["aircraft"]["id"]))
                    n = cur.rowcount
                conn.commit()
            except Exception as e:  # noqa: BLE001 - e.g. linked meanwhile
                conn.rollback()
                out(f"{label(step['aircraft'])}: FAILED to link "
                    f"{step['fc_uid']}: {type(e).__name__}: {e}".strip()[:300])
                continue
            if n:
                linked += 1
                out(line.replace(": link ", ": linked ", 1))
            else:
                out(f"{label(step['aircraft'])}: skip, linked meanwhile")
            continue
        out(line)
        if step["link"]:
            linked += 1
    if write:
        out(f"Linked {linked} aircraft.")
    else:
        out(f"Dry run: would link {linked} aircraft (add --write).")
    return linked


def schema_ready(conn) -> bool:
    return ("fc_uid" in db.table_columns(conn, "flight_logs")
            and "fc_uid" in db.table_columns(conn, "aircraft"))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Backfill flight controller IDs (dry run unless --write)")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--suggest", action="store_true",
                      help="per aircraft: its newest log's flight controller, counts, conflicts")
    mode.add_argument("--apply-aircraft", action="store_true",
                      help="set aircraft.fc_uid where unambiguous and not already set")
    ap.add_argument("--write", action="store_true", help="save changes")
    ap.add_argument("--limit", type=int, default=None,
                    help="log pass: read at most N logs")
    args = ap.parse_args(argv)

    conn = db.connect()
    if not schema_ready(conn):
        print("flight_logs.fc_uid / aircraft.fc_uid missing: apply migration "
              "20261211120000_v25_flight_controller_id.sql first.")
        return 2
    if args.suggest or args.apply_aircraft:
        if args.suggest and args.write:
            ap.error("--suggest never writes")
        summary, conflicts = summarize(*load(conn))
        if args.suggest:
            for line in suggest_lines(summary, conflicts):
                print(line)
            return 0
        apply_links(conn, plan_links(summary), write=args.write)
        return 0
    backfill_logs(conn, Storage(), write=args.write, limit=args.limit)
    return 0


if __name__ == "__main__":
    sys.exit(main())
