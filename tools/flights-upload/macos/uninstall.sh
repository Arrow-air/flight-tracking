#!/bin/bash
# Takes the Mac card watcher out again: stops and removes the LaunchAgent and
# the copied tool (arrow_flights.py, or flights_upload.py from before v2.9).
# The key, the state and the log stay unless --all.
#
#   tools/flights-upload/macos/uninstall.sh [--all]
#
# The key still works on the server until it's revoked: revoke it on your
# profile page if this Mac shouldn't upload any more.
set -euo pipefail

LABEL="com.arrowair.flights-upload"
APP_DIR="$HOME/Library/Application Support/arrow-flights"
KEY_FILE="$HOME/.config/arrow-flights/key"
CACHE_DIR="$HOME/Library/Caches/arrow-flights"
LOG_DIR="$HOME/Library/Logs/arrow-flights"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

all=0
for arg in "$@"; do
  case "$arg" in
    --all) all=1 ;;
    *) echo "usage: $0 [--all]"; exit 2 ;;
  esac
done

launchctl bootout "gui/$UID/$LABEL" 2>/dev/null && echo "stopped $LABEL" || echo "$LABEL wasn't loaded"
rm -f "$PLIST"
rm -rf "$APP_DIR"
echo "removed $PLIST and $APP_DIR"

if [[ $all == 1 ]]; then
  rm -f "$KEY_FILE"
  rmdir "$(dirname "$KEY_FILE")" 2>/dev/null || true
  rm -rf "$CACHE_DIR" "$LOG_DIR"
  echo "removed the key, the state and the log"
else
  echo "kept: $KEY_FILE, $CACHE_DIR, $LOG_DIR (--all removes them)"
fi
echo "Revoke the key on your profile page if this Mac shouldn't upload any more."
