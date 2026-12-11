"""Parse one log in a child process (v2.7).

The parser image's pymavlink ships a compiled DataFlash indexer
(dfindexer_cy), and on a damaged or hostile .bin it can take the whole
process down in a way Python can't catch: on Dec 11, 2026 a file of random
bytes printed "Invalid length in FMT message" and the watcher container
restarted, leaving the log 'parsing' for good. Upload keys make uploads
scriptable, and a card pulled mid-write can hold exactly that kind of file,
so each log is parsed in a child process: a crash or a hang fails that one
log, with a message, and the watcher carries on with the next.

The child writes its result to a pickle in the log's temp directory and the
parent reads it back; nothing but the file path, the cell count and the
result crosses over.
"""

from __future__ import annotations

import multiprocessing
import os
import pickle
import traceback
from typing import Any, Callable

# A parse longer than this is stopped. It stays under the watcher's
# orphan sweep (ORPHAN_MINUTES in watcher.py), so a stopped parse is marked
# 'error' before the sweep could ever re-queue it.
DEFAULT_TIMEOUT_S = int(os.environ.get("PARSE_TIMEOUT_S", "1500"))

RESULT_NAME = "parse-result.pickle"


class ParseError(RuntimeError):
    """The parse raised in the child. str() keeps the old 'Type: message'
    text that flight_logs.error showed before the parse moved out."""

    def __init__(self, type_name: str, message: str, child_traceback: str = ""):
        super().__init__(f"{type_name}: {message}")
        self.type_name = type_name
        self.child_traceback = child_traceback


class ParseCrashed(RuntimeError):
    """The child died or ran out of time without a result."""


def _run_process_file(path: str, out_dir: str, cells: int | None,
                      verify: bool) -> dict[str, Any]:
    from .pipeline import process_file
    return process_file(path, out_dir=out_dir, cells=cells, verify=verify)


def _child(target: Callable[..., dict[str, Any]], path: str, out_dir: str,
           cells: int | None, verify: bool, result_path: str) -> None:
    try:
        payload = {"ok": True, "result": target(path, out_dir, cells, verify)}
    except Exception as e:  # noqa: BLE001 - reported to the parent
        payload = {"ok": False, "type": type(e).__name__, "message": str(e),
                   "traceback": traceback.format_exc()}
    tmp = result_path + ".part"
    with open(tmp, "wb") as f:
        pickle.dump(payload, f, protocol=pickle.HIGHEST_PROTOCOL)
    os.replace(tmp, result_path)


def process_file_isolated(path: str, out_dir: str, cells: int | None = None,
                          verify: bool = True,
                          timeout_s: float = DEFAULT_TIMEOUT_S,
                          target: Callable[..., dict[str, Any]] = _run_process_file,
                          ) -> dict[str, Any]:
    """pipeline.process_file, in a fresh child process (spawn: no inherited
    database connection or threads). Raises ParseError when the parse raised,
    ParseCrashed when the child died or took longer than timeout_s.
    `target` is for tests: a module-level function taking
    (path, out_dir, cells, verify)."""
    os.makedirs(out_dir, exist_ok=True)
    result_path = os.path.join(out_dir, RESULT_NAME)
    if os.path.exists(result_path):
        os.remove(result_path)
    ctx = multiprocessing.get_context("spawn")
    child = ctx.Process(target=_child, daemon=True,
                        args=(target, path, out_dir, cells, verify, result_path))
    child.start()
    child.join(timeout_s)
    if child.is_alive():
        child.kill()
        child.join(10)
        raise ParseCrashed(
            f"parsing took longer than {int(timeout_s)} s and was stopped")
    if not os.path.exists(result_path):
        code = child.exitcode
        how = (f"signal {-code}" if code is not None and code < 0
               else f"exit code {code}")
        raise ParseCrashed(
            f"the parser crashed on this file ({how}); it may be damaged "
            "or not an ArduPilot DataFlash log")
    with open(result_path, "rb") as f:
        payload = pickle.load(f)
    os.remove(result_path)
    if not payload["ok"]:
        raise ParseError(payload["type"], payload["message"],
                         payload.get("traceback", ""))
    return payload["result"]
