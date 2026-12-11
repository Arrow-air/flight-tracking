# Arrow flight-log parser

Python + pymavlink service that turns uploaded ArduPilot DataFlash `.bin`
logs into flight-card data and a GPS-stripped sanitized copy.

## Pieces

- `run.py` — offline CLI: `parser/.venv/bin/python parser/run.py <file.bin>`
  (options: `--out DIR`, `--cells N`, `--no-verify`, `--quiet`).
  Writes `<name>.summary.json`, `.series.json`, `.params.json`,
  `.sanitized.bin` to `--out` (default `parser/out/<name>/`).
  Exit 0 = ok, 1 = parse failure, 2 = sanitize-verification failure.
- `watcher.py` — queue worker: claims `flight_logs.status='uploaded'` rows
  (`FOR UPDATE SKIP LOCKED`, multi-worker safe), downloads from Supabase
  storage, writes `flight_log_summary` / `flight_log_series` /
  `param_snapshots`, uploads the sanitized copy to the
  `flight-logs-sanitized` bucket (same object path as the raw log), flips
  status to `parsed`/`error`. Polls (default 5 s) and LISTENs on
  `flight_log_uploaded` (the trigger in migration
  `20260810210200_helpers.sql`) for instant wake. `ONESHOT=1` drains the
  queue and exits (used in tests).
- `arrow_parser/` — library: `summary.py` (one-pass extraction),
  `health.py` (scoring), `sanitize.py` (raw-byte location stripper),
  `pipeline.py` (parse→sanitize→verify), `db.py`, `storage.py`.

## Sanitization contract

Dropped wholesale: GPS/GPS2/GPSB, GPA/GPA2/GPAB, POS, ORGN, HOME, TERR,
RALY, GRAW/GRXH/GRXS. All other messages keep their bytes except fields
named like Lat/Lng/Lon (AHR2, CMD, MISE, SIM, ...), which are zeroed in
place. The verifier re-parses the sanitized file with pymavlink and
requires: zero surviving location messages/fields AND duration + battery
summary within 1% of the raw parse (RUN-CONTEXT requirement) — the
watcher refuses to mark a log `parsed` if this fails.

## Battery stats window

Some real logs capture the battery being switched off after landing
(voltage collapse 53–57 V → 22–26 V → 0 in the final seconds). Flight
battery stats (`volt_min` / `volt_max` / `sag_v` / `per_cell_*`) are
therefore computed over the armed span (first arm .. last disarm) and any
trailing collapse-to-zero suffix is trimmed (fallback for logs without arm
events). `battery.stats_window` records which window applied
(`armed` / `full_log`, `+collapse_trimmed` when a suffix was cut).
`volt_start` remains the first sample of the whole log; the `batt_volt`
series keeps the full trace including the collapse.

## Health score

100-point scale, deductions per failed check: vibration (>30 m/s²,
RUN-CONTEXT), accel clipping (>0), EKF variance (>0.5, RUN-CONTEXT),
compass innovation (EKF SM >0.5), motor-output spread (>15% of throttle
range — ASSUMPTION), RC RSSI dropouts (>5 events below 20% of peak —
ASSUMPTION). Deduction weights in `health.py` are ASSUMPTION; see file
header.

## Env (watcher)

| var | default |
| --- | --- |
| `DATABASE_URL` | `postgresql://postgres:postgres@127.0.0.1:54322/postgres` |
| `SUPABASE_URL` | `http://127.0.0.1:54321` |
| `SUPABASE_SERVICE_ROLE_KEY` | (required) |
| `STORAGE_BUCKET` | `flight-logs` (raw, per storage migration) |
| `SANITIZED_BUCKET` | `flight-logs-sanitized` (per storage migration) |
| `POLL_INTERVAL_S` | `5` |

DB writes introspect table columns; unknown summary fields fold into a
`summary` jsonb column when present. NOTE for schema/UI phases: as of
migration `20260811120000` the summary table has columns for
`start_time_utc` (timestamptz — db.py converts the parser's unix seconds,
see `build_summary_row`) and the coarse `takeoff_lat`/`takeoff_lon`;
`armed_duration_s`, `vehicle`, `max_alt_source`, `message_counts` still
have no columns (nor a `summary` overflow jsonb) and are dropped on DB
write (they remain in the CLI JSON). Adding columns or a `summary jsonb`
column makes db.py pick them up automatically.

## Takeoff coordinates (privacy)

The summary carries a COARSE takeoff coordinate (`takeoff_lat`/
`takeoff_lon`) for weather auto-fill: the first good GPS fix rounded to
2 decimal places (~1.1 km) INSIDE the parser (`summary.py`) — precise
coordinates never leave `parse_log`. flight_log_summary is fleet-visible
under RLS, so do not add precision; the DB column is `numeric(5,2)` as
defense in depth, and the sanitize verifier fails any sanitized file that
still parses to a takeoff coordinate.

## Flight controller ID (v2.5)

ArduPilot starts every log with a board line, a MSG like
`Pixhawk6C 003D004A 33335101 31313837`. The board name changes with the
firmware build (`Pixhawk6C-arrow` on another unit); the three words are the
MCU's unique ID, so they identify the flight controller (`arrow_parser/fc.py`;
`src/lib/binlog.ts` reads it the same way in the browser). On every parse the
watcher writes `flight_logs.fc_uid` (the three words, uppercased) and
`fc_board`, both null for a log without a board line. When `fc_uid` is linked
to another aircraft than the log's flight (`aircraft.fc_uid`), the log is still
parsed and `flight_logs.error` gets `This log came from flight controller <uid>,
which is linked to <aircraft>.`, which the flight card and the log status page
show as a warning. The parser never sets `aircraft.fc_uid`.

`backfill_fc.py` fills `fc_uid` / `fc_board` for logs parsed before v2.5,
reading only the first 2 MB of each raw object (HTTP Range), then suggests and
applies aircraft links. Dry run unless `--write`; same env as the watcher:

    python backfill_fc.py [--limit N] [--write]   # logs without fc_uid
    python backfill_fc.py --suggest               # per aircraft + conflicts
    python backfill_fc.py --apply-aircraft [--write]

`--apply-aircraft` links an aircraft to its newest log's flight controller only
when the aircraft has none yet, no other aircraft is linked to it, and it isn't
also the newest on another aircraft.

## Tests

`cd parser && .venv/bin/python -m pytest` (deps:
`pip install -r requirements-dev.txt`). Fixture-based tests skip when
`fixtures/nas-logs/` (gitignored) is absent. `tests/gate_round*.py` are
older standalone harnesses, not pytest tests.

## Docker

`docker build -t arrow-parser parser/` — deployed on Openship next to the
self-hosted Supabase (build only in this run; no deploy).
