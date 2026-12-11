"""Flight controller ID from a log's board line.

At log start ArduPilot writes the board line as a MSG message:
'Pixhawk6C 003D004A 33335101 31313837'. The first token is the board name,
which changes with the firmware build ('Pixhawk6C-arrow 00470043 33335105
33313737' on another unit); the three hex words are the MCU's unique ID, which
doesn't. Uppercased with single spaces, that ID is the flight controller ID in
aircraft.fc_uid and flight_logs.fc_uid (migration 20261211120000).
src/lib/binlog.ts reads the same line the same way in the browser.

Nothing here links an ID to an aircraft: that's a person's choice (upload
page, aircraft page) or the lead's reviewed backfill (backfill_fc.py).
"""

from __future__ import annotations

import re

from pymavlink import mavutil

BOARD_LINE = re.compile(
    r"^(\S+) ([0-9A-Fa-f]{8}) ([0-9A-Fa-f]{8}) ([0-9A-Fa-f]{8})$")
# The stored form; the migration's check constraints use the same pattern.
FC_UID = re.compile(r"^[0-9A-F]{8} [0-9A-F]{8} [0-9A-F]{8}$")


def board_line(text: str | None) -> tuple[str, str] | None:
    """(fc_board, fc_uid) when `text` is a board line, else None.

    fullmatch, not match: Python's $ also matches before a trailing newline,
    which the browser's regex doesn't."""
    m = BOARD_LINE.fullmatch(text or "")
    if not m:
        return None
    return m.group(1), " ".join(w.upper() for w in m.groups()[1:])


def board_from_log(path: str) -> tuple[str, str] | None:
    """The first board line in a .bin, which may be only the head of one
    (pymavlink stops cleanly at a cut message). None when there's none.
    `path` must end in .bin: pymavlink picks its reader by extension."""
    mlog = mavutil.mavlink_connection(path)
    while True:
        m = mlog.recv_match(type="MSG")
        if m is None:
            return None
        found = board_line(str(getattr(m, "Message", "")))
        if found:
            return found


def aircraft_label(serial: str, name: str | None) -> str:
    """'Quiver 3 (Q-0003)', or just the serial when the aircraft has no name."""
    return f"{name} ({serial})" if name else serial


def mismatch_warning(fc_uid: str, aircraft: str) -> str:
    """Stored in flight_logs.error on a parsed log; the flight card and the
    log status page show it as a warning."""
    return (f"This log came from flight controller {fc_uid}, "
            f"which is linked to {aircraft}.")


def other_fc_warning(fc_uid: str, aircraft: str, linked_uid: str) -> str:
    """Same place, for a log from a flight controller no aircraft is linked
    to, filed under an aircraft linked to a different one."""
    return (f"This log came from flight controller {fc_uid}, but {aircraft} "
            f"is linked to flight controller {linked_uid}.")
