#!/usr/bin/env bash
# Uploader tests (tools/flights_upload.py): the unit tests under every
# python3 here (macOS's /usr/bin/python3 is 3.9, the oldest the uploader
# supports), then the end to end on the local dev stack. Run from the main
# checkout (the stack is named after its directory, see README "Development").
# Usage: tests/uploader/run.sh [--no-reset] [--unit-only] [--no-parse]
#   --no-reset   skip `supabase db reset` (the end to end cleans up after itself)
#   --unit-only  skip the end to end (no dev stack needed)
#   --no-parse   don't run the dev parser in the end to end
# Exit 0 = everything passed.
set -uo pipefail

REPO="$(cd "$(dirname "$0")/../.." && pwd)"
reset=1 e2e=1 e2e_args=()
for arg in "$@"; do
  case "$arg" in
    --no-reset) reset=0 ;;
    --unit-only) e2e=0 ;;
    --no-parse) e2e_args+=(--no-parse) ;;
    *) echo "usage: $0 [--no-reset] [--unit-only] [--no-parse]"; exit 2 ;;
  esac
done

rc=0
seen=""
for py in /usr/bin/python3 python3 python3.13 python3.9; do
  path="$(command -v "$py" 2>/dev/null)" || continue
  version="$("$path" -c 'import sys; print("%d.%d.%d" % sys.version_info[:3])' 2>/dev/null)" || continue
  case " $seen " in *" $version "*) continue ;; esac
  seen="$seen $version"
  echo "== unit tests, python $version ($path) =="
  (cd "$REPO" && "$path" -I -B -m unittest discover -s tests/uploader -p 'test_*.py' 2>&1 | tail -n 25)
  urc=${PIPESTATUS[0]}
  echo "== unit tests exit code: $urc =="
  [[ $urc == 0 ]] || rc=1
done

if [[ $e2e == 1 ]]; then
  if [[ $reset == 1 ]]; then
    echo "== supabase db reset (fresh DB) =="
    (cd "$REPO" && /opt/homebrew/bin/supabase db reset) || { echo "db reset FAILED"; exit 2; }
  fi
  echo "== uploader end to end (dev stack) =="
  python3 -B "$REPO/tests/uploader/e2e.py" ${e2e_args[@]+"${e2e_args[@]}"}
  erc=$?
  echo "== end to end exit code: $erc =="
  [[ $erc == 0 ]] || rc=1
fi
exit $rc
