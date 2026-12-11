#!/usr/bin/env bash
# Upload key tests (v2.6): the SQL matrix, then the HTTP end to end on the
# local dev stack. Run from the main checkout (the stack is named after its
# directory, see README "Development").
# Usage: tests/keys/run.sh [--no-reset] [--sql-only] [--expect-parsed]
#   --no-reset       skip `supabase db reset` (the matrix cleans up after itself)
#   --sql-only       skip the HTTP end to end
#   --expect-parsed  have the end to end wait for the dev parser (parser/watcher.py)
# Exit 0 = everything passed.
set -uo pipefail

REPO="$(cd "$(dirname "$0")/../.." && pwd)"
DB_CONTAINER="supabase_db_flight-tracking"
reset=1 e2e=1 e2e_args=()
for arg in "$@"; do
  case "$arg" in
    --no-reset) reset=0 ;;
    --sql-only) e2e=0 ;;
    --expect-parsed) e2e_args+=(--expect-parsed) ;;
    *) echo "usage: $0 [--no-reset] [--sql-only] [--expect-parsed]"; exit 2 ;;
  esac
done

if [[ $reset == 1 ]]; then
  echo "== supabase db reset (fresh DB) =="
  (cd "$REPO" && /opt/homebrew/bin/supabase db reset) || { echo "db reset FAILED"; exit 2; }
fi

echo "== upload keys matrix =="
docker exec -i "$DB_CONTAINER" psql -U postgres -d postgres -v ON_ERROR_STOP=1 -X -q -At \
  -f - < "$REPO/tests/keys/keys_matrix.sql"
rc=$?
echo "== matrix exit code: $rc =="

if [[ $e2e == 1 ]]; then
  echo "== upload keys end to end (HTTP) =="
  python3 "$REPO/tests/keys/e2e.py" ${e2e_args[@]+"${e2e_args[@]}"}
  erc=$?
  echo "== end to end exit code: $erc =="
  [[ $rc == 0 ]] && rc=$erc
fi
exit $rc
