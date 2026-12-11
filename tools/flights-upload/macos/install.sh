#!/bin/bash
# The card watcher for a Mac with a card reader: every time a card is mounted,
# its flight logs go up to flights.arrowair.com with your upload key, each to
# the aircraft linked to its flight controller.
#
#   tools/flights-upload/macos/install.sh            (from the repo; again to update)
#
# What it does:
#   * copies tools/arrow_flights.py to ~/Library/Application Support/arrow-flights/
#     (and removes flights_upload.py there, the name before v2.9)
#   * asks for your key on stdin when ~/.config/arrow-flights/key is missing
#     (make one on your profile page with Upload logs ticked), saves it there
#     readable by you only (600), and checks it with the server (whoami)
#   * installs the LaunchAgent com.arrowair.flights-upload, which runs
#     /usr/bin/python3 -I arrow_flights.py upload --cards --notify on every
#     mount (StartOnMount), and loads it (launchctl bootstrap gui/$UID)
# Each run appends to ~/Library/Logs/arrow-flights/upload.log and posts a
# notification when it uploaded, failed, or left logs nobody can place.
#
# The first time a card goes in, macOS asks whether python3 may access files
# on a removable volume. Someone at the Mac has to click Allow, once. Until
# then (or after Don't Allow) every run logs "can't read it: Operation not
# permitted"; allow it later under System Settings > Privacy & Security >
# Files and Folders.
#
# Environment, all optional:
#   FLIGHTS_UPLOAD_ARGS   more arguments for every run, e.g. "--aircraft Q-0003"
#                         for logs whose flight controller isn't linked yet
#   FLIGHTS_API_URL, FLIGHTS_ANON_KEY   another server (a dev stack), kept in
#                         the LaunchAgent
# uninstall.sh takes it all out again.
set -euo pipefail

LABEL="com.arrowair.flights-upload"
HERE="$(cd "$(dirname "$0")" && pwd)"
SRC="$HERE/../../arrow_flights.py"
APP_DIR="$HOME/Library/Application Support/arrow-flights"
SCRIPT="$APP_DIR/arrow_flights.py"
OLD_SCRIPT="$APP_DIR/flights_upload.py"  # v2.8's name
KEY_FILE="$HOME/.config/arrow-flights/key"
STATE="$HOME/Library/Caches/arrow-flights/upload-state.json"
LOG_DIR="$HOME/Library/Logs/arrow-flights"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
PY=/usr/bin/python3

[[ "$(uname -s)" == Darwin ]] || { echo "This is the Mac installer; see tools/flights-upload/linux/ for Linux."; exit 2; }
[[ -f "$SRC" ]] || { echo "Can't find $SRC: run this from the flight-tracking repo."; exit 2; }
if ! "$PY" -I -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null; then
  echo "$PY isn't Python 3.9 or newer. Install the Command Line Tools first: xcode-select --install"
  exit 2
fi

echo "== copying arrow_flights.py to $APP_DIR"
mkdir -p "$APP_DIR" "$LOG_DIR" "$(dirname "$PLIST")"
install -m 755 "$SRC" "$SCRIPT"
if [[ -f "$OLD_SCRIPT" ]]; then
  rm -f "$OLD_SCRIPT"
  echo "(removed flights_upload.py, the name before v2.9)"
fi

if [[ ! -f "$KEY_FILE" ]]; then
  echo "== no key yet at $KEY_FILE"
  echo "Make one on your profile page (https://flights.arrowair.com/profile, Keys, Upload logs ticked),"
  printf "then paste it here (it won't show): "
  IFS= read -r -s key || true
  echo
  key="${key//[[:space:]]/}"
  if [[ ! "$key" =~ ^aft_[A-Za-z0-9_-]{43}$ ]]; then
    echo "That isn't a key (aft_ and 43 more characters). Nothing saved; run this again."
    exit 2
  fi
  (umask 077 && mkdir -p "$(dirname "$KEY_FILE")" && printf '%s\n' "$key" > "$KEY_FILE")
  unset key
  echo "Saved, readable by you only."
fi
chmod 600 "$KEY_FILE"

echo "== checking the key"
set +e
"$PY" -I "$SCRIPT" whoami --key-file "$KEY_FILE"
rc=$?
set -e
if [[ $rc == 2 ]]; then
  echo "The key wasn't accepted. Make a new one, then: rm '$KEY_FILE' and run this again."
  exit 2
elif [[ $rc != 0 ]]; then
  echo "(couldn't reach the server just now; the watcher will try when a card goes in)"
fi

echo "== installing the LaunchAgent $LABEL"
# plistlib writes the XML, so paths with spaces or ampersands come out right
"$PY" -I - "$PLIST" "$LABEL" "$SCRIPT" "$KEY_FILE" "$STATE" "$LOG_DIR" "${FLIGHTS_UPLOAD_ARGS:-}" <<'PY'
import os, plistlib, shlex, sys
plist, label, script, key_file, state, log_dir, extra = sys.argv[1:8]
job = {
    "Label": label,
    "ProgramArguments": ["/usr/bin/python3", "-I", script, "upload", "--cards", "--notify",
                         "--key-file", key_file, "--state", state,
                         "--log", os.path.join(log_dir, "upload.log")] + shlex.split(extra),
    # every mount: a card, but also a disk image or a backup disk; a run
    # that finds no APM/LOGS folder ends without going online
    "StartOnMount": True,
    "ProcessType": "Background",
    "LowPriorityIO": True,
    # the run writes its own lines to upload.log; only a crash ends up here
    "StandardOutPath": "/dev/null",
    "StandardErrorPath": os.path.join(log_dir, "launchd.err"),
}
env = {k: os.environ[k] for k in ("FLIGHTS_API_URL", "FLIGHTS_ANON_KEY") if os.environ.get(k)}
if env:
    job["EnvironmentVariables"] = env
with open(plist, "wb") as f:
    plistlib.dump(job, f)
PY
plutil -lint "$PLIST" >/dev/null

launchctl bootout "gui/$UID/$LABEL" 2>/dev/null || true
launchctl enable "gui/$UID/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$UID" "$PLIST"

cat <<EOF

Installed. Put a card in: its logs go up within a minute or two.
  log         $LOG_DIR/upload.log
  run it now  launchctl kickstart gui/$UID/$LABEL
  by hand     $PY -I "$SCRIPT" upload --cards --dry-run
  remove      $HERE/uninstall.sh

The first card makes macOS ask whether python3 may access files on a
removable volume: click Allow (once).
EOF
