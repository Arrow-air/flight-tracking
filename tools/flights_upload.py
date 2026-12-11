#!/usr/bin/env python3
"""flights_upload.py: the v2.8 name of `arrow_flights.py upload`.

    python3 -I flights_upload.py [options] PATH...   files and folders (*.bin, any case)
    python3 -I flights_upload.py --cards             every mounted SD card's APM/LOGS
    python3 -I flights_upload.py whoami              the key's owner and its aircraft

It runs arrow_flights.py from the same folder with the same arguments, and
says everything the way v2.8 did (lines, --json, exit codes, messages), so
scripts and card watchers written for it keep working. New setups use
arrow_flights.py; docs/keys.md has how.
"""
import importlib.util
import os
import sys


def _load():
    # Loaded by path: python3 -I puts neither this folder nor the current
    # one on sys.path, so a plain import wouldn't find it (and couldn't pick
    # up a stray arrow_flights.py from elsewhere either).
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "arrow_flights.py")
    if not os.path.isfile(path):
        print(f"flights_upload: this is now a shim for arrow_flights.py, which isn't next to it ({path}); "
              "get it from https://github.com/Arrow-air/flight-tracking/tree/main/tools", file=sys.stderr)
        raise SystemExit(2)
    spec = importlib.util.spec_from_file_location("arrow_flights", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


if __name__ == "__main__":
    sys.exit(_load().main(prog="flights_upload.py"))
