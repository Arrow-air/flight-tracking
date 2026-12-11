-- Flight Tracking v2.5 — logs file themselves by flight controller
--
-- At log start ArduPilot writes a board line as a MSG message:
--   'Pixhawk6C 003D004A 33335101 31313837'
-- The board name changes with the firmware build ('Pixhawk6C-arrow' on
-- another unit); the three words are the MCU's unique ID and don't, so they
-- name the flight controller whatever it runs. That's the flight controller
-- ID here, always stored as three uppercase hex words with single spaces (what
-- src/lib/binlog.ts and parser/arrow_parser/fc.py both produce), so matching
-- is a plain text compare.
--
-- aircraft.fc_uid: the flight controller fitted to the aircraft. The upload
-- page files a log whose ID matches under that aircraft without asking. Who
-- may set it is already decided by "operators manufacturers update aircraft"
-- (20260810210300_rls.sql): operators of that aircraft, manufacturers and
-- admins; no new policy. Nothing links an ID on its own: a person does it on
-- the upload page or the aircraft page, or the lead runs parser/backfill_fc.py
-- once. One aircraft per flight controller at a time: the partial unique index
-- allows any number of aircraft without one, and moving a flight controller
-- to another airframe means clearing it on the old one first.
--
-- flight_logs.fc_uid / fc_board: what the parser read from the log's board
-- line, null when the log has none. The parser uses them to flag a log filed
-- under another aircraft than the one its flight controller is linked to, and
-- the backfill uses them to suggest links from logs already uploaded.
--
-- Production has no supabase_migrations table; apply by hand, once:
--   psql --single-transaction -v ON_ERROR_STOP=1 -f 20261211120000_v25_flight_controller_id.sql

alter table public.aircraft
  add column fc_uid text
    constraint aircraft_fc_uid_format
    check (fc_uid ~ '^[0-9A-F]{8} [0-9A-F]{8} [0-9A-F]{8}$');

create unique index aircraft_fc_uid_key on public.aircraft (fc_uid)
  where fc_uid is not null;

comment on column public.aircraft.fc_uid is
  'Flight controller ID: the three hex words of the board line its logs start '
  'with (e.g. 003D004A 33335101 31313837). Logs from it file here on upload.';

alter table public.flight_logs
  add column fc_uid text
    constraint flight_logs_fc_uid_format
    check (fc_uid ~ '^[0-9A-F]{8} [0-9A-F]{8} [0-9A-F]{8}$'),
  add column fc_board text;

comment on column public.flight_logs.fc_uid is
  'Flight controller ID from this log''s board line (parser-written).';
comment on column public.flight_logs.fc_board is
  'Board name from the same line, e.g. Pixhawk6C or Pixhawk6C-arrow (parser-written).';

-- PostgREST caches the schema: without this the API can't see the new columns
-- until it restarts. Delivered when the transaction commits.
notify pgrst, 'reload schema';
