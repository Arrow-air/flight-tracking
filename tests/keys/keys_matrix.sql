-- =============================================================================
-- Upload key matrix (v2.6, migration 20261211130000_v26_upload_keys.sql)
-- Run as postgres after `supabase db reset`, via tests/keys/run.sh, or alone:
--   docker exec -i supabase_db_flight-tracking psql -U postgres -d postgres \
--     -v ON_ERROR_STOP=1 -f - < tests/keys/keys_matrix.sql
-- Same harness as tests/rls/rls_matrix.sql: every test impersonates a seeded
-- user or anon the way PostgREST does (role + request.jwt.claims), acts,
-- comes back as postgres and records PASS/FAIL. The key functions are called
-- as anon, which is how an uploader calls them. The file raises at the end if
-- anything failed. It removes its own rows first and last, so it runs before
-- or after the RLS matrix and can run twice.
--
-- Areas:
--   life    making, limiting and revoking keys
--   check   which keys are accepted; the request acts as the owner afterwards
--   secret  the hash is unreadable and stays out of audit_log
--   whoami  key_whoami lists the aircraft the owner can write, retired ones left out
--   known   key_known_checksums
--   begin   key_begin_upload: rows, token, every refusal, dedupe
--   resume  this key's unfinished upload goes on in the same rows
--   finish  key_finish_upload / key_fail_upload
--   guard   flight_logs.upload_key_id is the key functions' alone
--   grants  who may execute what; definer functions pin search_path
-- =============================================================================

drop schema if exists tests_keys cascade;
create schema tests_keys;

create table tests_keys.results (
  n      int generated always as identity primary key,
  area   text not null,
  name   text not null,
  ok     boolean not null,
  detail text
);

create table tests_keys.f (k text primary key, id uuid not null);
insert into tests_keys.f values
  ('thomas', '11111111-1111-1111-1111-111111111111'),  -- admin + manufacturer
  ('julius', '22222222-2222-2222-2222-222222222222'),  -- manufacturer only
  ('oper',   '33333333-3333-3333-3333-333333333333'),  -- operator
  ('kban',   '44444444-0000-4000-8000-000000000001'),  -- test user, banned later
  ('kdel',   '44444444-0000-4000-8000-000000000002'),  -- test user, deleted later
  ('ac1',    'ae000000-0000-4000-8000-000000000001'),  -- active, oper's, FC A
  ('ac2',    'ae000000-0000-4000-8000-000000000002'),  -- active, not oper's
  ('ac3',    'ae000000-0000-4000-8000-000000000003'),  -- retired, oper's
  ('ac4',    'ae000000-0000-4000-8000-000000000004'),  -- maintenance, oper's
  ('ac5',    'ae000000-0000-4000-8000-000000000005'),  -- active, oper's, no FC
  ('ac6',    'ae000000-0000-4000-8000-000000000006'),  -- active, julius's, FC B
  ('sess',   '5e000000-0000-4000-8000-000000000001');
insert into tests_keys.f select 'quiver', id from public.aircraft_types where name = 'Quiver';

-- Keys made during the run: slot -> the key text (shown once) and its id
create table tests_keys.k (slot text primary key, key text not null, id uuid not null);

create or replace function tests_keys.fid(p_k text) returns uuid
language sql stable as $$ select id from tests_keys.f where k = p_k $$;
create or replace function tests_keys.key(p_slot text) returns text
language sql stable as $$ select key from tests_keys.k where slot = p_slot $$;
create or replace function tests_keys.kid(p_slot text) returns uuid
language sql stable as $$ select id from tests_keys.k where slot = p_slot $$;
-- a stand-in file checksum
create or replace function tests_keys.sum(p text) returns text
language sql immutable as $$ select encode(extensions.digest('keys-matrix ' || p, 'sha256'), 'hex') $$;

create or replace function tests_keys.impersonate(p_uid uuid) returns void
language plpgsql as $$
begin
  perform set_config('request.jwt.claims',
    json_build_object('sub', p_uid::text, 'role', 'authenticated')::text, false);
  perform set_config('request.jwt.claim.sub', p_uid::text, false);
  perform set_config('role', 'authenticated', false);
end $$;

create or replace function tests_keys.impersonate_anon() returns void
language plpgsql as $$
begin
  perform set_config('request.jwt.claims', '{"role":"anon"}', false);
  perform set_config('request.jwt.claim.sub', '', false);
  perform set_config('role', 'anon', false);
end $$;

create or replace function tests_keys.unimpersonate() returns void
language plpgsql as $$
begin
  perform set_config('role', 'postgres', false);
  perform set_config('request.jwt.claims', '', false);
  perform set_config('request.jwt.claim.sub', '', false);
end $$;

create or replace function tests_keys.record(p_area text, p_name text, p_ok boolean, p_detail text)
returns void language sql as
$$ insert into tests_keys.results (area, name, ok, detail) values (p_area, p_name, coalesce(p_ok, false), p_detail) $$;

-- The calls, each as the caller an uploader or a person would be. A refusal
-- comes back as {"sqlstate", "message", "hint"} instead of raising.
create or replace function tests_keys.err(p_state text, p_msg text, p_hint text) returns jsonb
language sql immutable as $$
  select jsonb_build_object('sqlstate', p_state, 'message', p_msg, 'hint', nullif(p_hint, ''))
$$;

create or replace function tests_keys.create_as(p_who text, p_name text, p_mode text default 'default',
                                                p_at timestamptz default null)
returns jsonb language plpgsql as $$
declare r jsonb; s text; m text; h text;
begin
  if p_who = 'anon' then
    perform tests_keys.impersonate_anon();
  else
    perform tests_keys.impersonate(tests_keys.fid(p_who));
  end if;
  begin
    if p_mode = 'never' then
      r := public.create_upload_key(p_name, null);
    elsif p_mode = 'at' then
      r := public.create_upload_key(p_name, p_at);
    else
      r := public.create_upload_key(p_name);
    end if;
  exception when others then
    get stacked diagnostics s = returned_sqlstate, m = message_text, h = pg_exception_hint;
    r := tests_keys.err(s, m, h);
  end;
  perform tests_keys.unimpersonate();
  return r;
end $$;

-- Make a key for a slot (name 'kt <slot>', cleaned up by name) and keep it.
create or replace function tests_keys.new_key(p_slot text, p_who text, p_mode text default 'default',
                                              p_at timestamptz default null)
returns jsonb language plpgsql as $$
declare r jsonb;
begin
  r := tests_keys.create_as(p_who, 'kt ' || p_slot, p_mode, p_at);
  if r ? 'key' then
    insert into tests_keys.k (slot, key, id) values (p_slot, r ->> 'key', (r ->> 'id')::uuid);
  end if;
  return r;
end $$;

create or replace function tests_keys.revoke_as(p_who text, p_id uuid) returns jsonb
language plpgsql as $$
declare r jsonb; s text; m text; h text;
begin
  perform tests_keys.impersonate(tests_keys.fid(p_who));
  begin
    r := public.revoke_upload_key(p_id);
  exception when others then
    get stacked diagnostics s = returned_sqlstate, m = message_text, h = pg_exception_hint;
    r := tests_keys.err(s, m, h);
  end;
  perform tests_keys.unimpersonate();
  return r;
end $$;

create or replace function tests_keys.whoami(p_key text) returns jsonb
language plpgsql as $$
declare r jsonb; s text; m text; h text;
begin
  perform tests_keys.impersonate_anon();
  begin
    r := public.key_whoami(p_key);
  exception when others then
    get stacked diagnostics s = returned_sqlstate, m = message_text, h = pg_exception_hint;
    r := tests_keys.err(s, m, h);
  end;
  perform tests_keys.unimpersonate();
  return r;
end $$;

create or replace function tests_keys.known(p_key text, p_sums text[]) returns jsonb
language plpgsql as $$
declare r jsonb; s text; m text; h text;
begin
  perform tests_keys.impersonate_anon();
  begin
    r := to_jsonb(public.key_known_checksums(p_key, p_sums));
  exception when others then
    get stacked diagnostics s = returned_sqlstate, m = message_text, h = pg_exception_hint;
    r := tests_keys.err(s, m, h);
  end;
  perform tests_keys.unimpersonate();
  return r;
end $$;

create or replace function tests_keys.begin_upload(
  p_key text, p_ac uuid, p_file text, p_sum text, p_size bigint,
  p_fc text default null, p_allow boolean default false, p_title text default null,
  p_started timestamptz default null, p_session uuid default null, p_board text default null)
returns jsonb language plpgsql as $$
declare r jsonb; s text; m text; h text;
begin
  perform tests_keys.impersonate_anon();
  begin
    r := public.key_begin_upload(p_key, p_ac, p_file, p_sum, p_size, p_started, p_fc, p_board,
                                 p_session, p_title, p_allow);
  exception when others then
    get stacked diagnostics s = returned_sqlstate, m = message_text, h = pg_exception_hint;
    r := tests_keys.err(s, m, h);
  end;
  perform tests_keys.unimpersonate();
  return r;
end $$;

create or replace function tests_keys.finish(p_key text, p_log uuid) returns jsonb
language plpgsql as $$
declare r jsonb; s text; m text; h text;
begin
  perform tests_keys.impersonate_anon();
  begin
    r := public.key_finish_upload(p_key, p_log);
  exception when others then
    get stacked diagnostics s = returned_sqlstate, m = message_text, h = pg_exception_hint;
    r := tests_keys.err(s, m, h);
  end;
  perform tests_keys.unimpersonate();
  return r;
end $$;

create or replace function tests_keys.fail(p_key text, p_log uuid, p_error text) returns jsonb
language plpgsql as $$
declare r jsonb; s text; m text; h text;
begin
  perform tests_keys.impersonate_anon();
  begin
    r := public.key_fail_upload(p_key, p_log, p_error);
  exception when others then
    get stacked diagnostics s = returned_sqlstate, m = message_text, h = pg_exception_hint;
    r := tests_keys.err(s, m, h);
  end;
  perform tests_keys.unimpersonate();
  return r;
end $$;

-- What storage leaves behind when an upload lands (no bytes needed here).
create or replace function tests_keys.put_object(p_path text, p_size bigint, p_owner uuid) returns void
language sql as $$
  insert into storage.objects (bucket_id, name, owner, owner_id, metadata)
  values ('flight-logs', p_path, p_owner, p_owner::text,
          jsonb_build_object('size', p_size, 'mimetype', 'application/octet-stream'));
$$;

create or replace function tests_keys.drop_object(p_path text) returns void
language plpgsql as $$
begin
  perform set_config('storage.allow_delete_query', 'true', true);
  delete from storage.objects where bucket_id = 'flight-logs' and name = p_path;
end $$;

-- Checks a token's HS256 signature with the secret, independently of
-- app.storage_upload_token.
create or replace function tests_keys.b64url_decode(p text) returns bytea
language sql immutable as $$
  select decode(rpad(translate(p, '-_', '+/'), ((char_length(p) + 3) / 4) * 4, '='), 'base64')
$$;
create or replace function tests_keys.jwt_part(p_token text, p_n int) returns jsonb
language sql immutable as $$
  select convert_from(tests_keys.b64url_decode(split_part(p_token, '.', p_n)), 'UTF8')::jsonb
$$;
create or replace function tests_keys.jwt_signed(p_token text) returns boolean
language sql stable as $$
  select translate(rtrim(replace(encode(extensions.hmac(
           convert_to(split_part(p_token, '.', 1) || '.' || split_part(p_token, '.', 2), 'UTF8'),
           convert_to(current_setting('app.settings.jwt_secret'), 'UTF8'), 'sha256'), 'base64'),
           E'\n', ''), '='), '+/', '-_')
         = split_part(p_token, '.', 3)
$$;

-- Everything this file creates, so a run that stopped halfway doesn't break
-- the next one.
create or replace function tests_keys.cleanup() returns void
language plpgsql as $$
declare
  v_ac uuid[] := array(select id from tests_keys.f where k like 'ac%');
begin
  perform set_config('storage.allow_delete_query', 'true', true);
  delete from storage.objects o
   where o.bucket_id = 'flight-logs'
     and split_part(o.name, '/', 1) in (select f.id::text from public.flights f
                                         where f.aircraft_id = any (v_ac));
  delete from public.flights where aircraft_id = any (v_ac);
  delete from public.aircraft_operators where aircraft_id = any (v_ac);
  delete from public.aircraft where id = any (v_ac);
  delete from public.upload_keys where name like 'kt %';
  delete from auth.users where id in (tests_keys.fid('kban'), tests_keys.fid('kdel'));
  update public.user_profiles set gps_default_private = true where id = tests_keys.fid('oper');
end $$;

grant usage on schema tests_keys to public;
grant select on all tables in schema tests_keys to public;
grant execute on all functions in schema tests_keys to public;

-- =============================================================================
-- Fixtures (as postgres)
-- =============================================================================
select tests_keys.cleanup();

insert into auth.users (
  instance_id, id, aud, role, email, encrypted_password, email_confirmed_at,
  raw_app_meta_data, raw_user_meta_data, created_at, updated_at,
  confirmation_token, recovery_token, email_change, email_change_token_new
)
values
  ('00000000-0000-0000-0000-000000000000', tests_keys.fid('kban'), 'authenticated',
   'authenticated', 'keys-ban@example.com', '', now(),
   '{"provider":"email","providers":["email"]}', '{"name":"Key Ban"}', now(), now(), '', '', '', ''),
  ('00000000-0000-0000-0000-000000000000', tests_keys.fid('kdel'), 'authenticated',
   'authenticated', 'keys-del@example.com', '', now(),
   '{"provider":"email","providers":["email"]}', '{"name":"Key Del"}', now(), now(), '', '', '', '');

insert into public.aircraft (id, serial, name, type_id, status, fc_uid, created_by)
values
  (tests_keys.fid('ac1'), 'KEY-AC1', 'Key test 1', tests_keys.fid('quiver'), 'active',
   'AAAA0001 BBBB0001 CCCC0001', tests_keys.fid('thomas')),
  (tests_keys.fid('ac2'), 'KEY-AC2', null, tests_keys.fid('quiver'), 'active', null, tests_keys.fid('thomas')),
  (tests_keys.fid('ac3'), 'KEY-AC3', null, tests_keys.fid('quiver'), 'retired', null, tests_keys.fid('thomas')),
  (tests_keys.fid('ac4'), 'KEY-AC4', null, tests_keys.fid('quiver'), 'maintenance', null, tests_keys.fid('thomas')),
  (tests_keys.fid('ac5'), 'KEY-AC5', null, tests_keys.fid('quiver'), 'active', null, tests_keys.fid('thomas')),
  (tests_keys.fid('ac6'), 'KEY-AC6', 'Key test 6', tests_keys.fid('quiver'), 'active',
   'AAAA0006 BBBB0006 CCCC0006', tests_keys.fid('thomas'));

insert into public.aircraft_operators (aircraft_id, user_id, granted_by)
select tests_keys.fid(a), tests_keys.fid('oper'), tests_keys.fid('thomas')
  from unnest(array['ac1', 'ac3', 'ac4', 'ac5']) a;
insert into public.aircraft_operators (aircraft_id, user_id, granted_by)
values (tests_keys.fid('ac6'), tests_keys.fid('julius'), tests_keys.fid('thomas'));

-- A log uploaded on the web page (no key), already parsed
do $$
declare v_flight uuid;
begin
  insert into public.flights (aircraft_id, title, created_by, gps_private)
  values (tests_keys.fid('ac5'), 'web upload', tests_keys.fid('oper'), true)
  returning id into v_flight;
  insert into public.flight_logs (flight_id, object_path, checksum, size_bytes, uploaded_by, status)
  values (v_flight, v_flight || '/' || left(tests_keys.sum('web'), 12) || '_web.BIN',
          tests_keys.sum('web'), 500, tests_keys.fid('oper'), 'parsed');
  insert into tests_keys.f values ('webflight', v_flight);
end $$;

-- =============================================================================
-- life — making, limiting and revoking keys
-- =============================================================================

-- K01 [life+] an operator makes a key: shown once in full, a year by default
do $$
declare r jsonb; ok bool; uk public.upload_keys;
begin
  r := tests_keys.new_key('oper1', 'oper');
  select * into uk from public.upload_keys where id = (r ->> 'id')::uuid;
  ok := (r ->> 'key') ~ '^aft_[A-Za-z0-9_-]{43}$'
        and r ->> 'prefix' = left(r ->> 'key', 12)
        and uk.user_id = tests_keys.fid('oper')
        and uk.name = 'kt oper1'
        and uk.prefix = r ->> 'prefix'
        and uk.secret_hash = encode(extensions.digest(r ->> 'key', 'sha256'), 'hex')
        and uk.expires_at between now() + interval '364 days' and now() + interval '366 days'
        and uk.revoked_at is null and uk.last_used_at is null;
  perform tests_keys.record('life', 'K01+ create_upload_key: aft_ key once, sha256 stored, 1 year default', ok,
    'prefix=' || coalesce(r ->> 'prefix', '?') || ' expires=' || coalesce(uk.expires_at::text, 'NULL')
    || coalesce(' ' || (r ->> 'message'), ''));
end $$;

-- K02 [life+] null expiry = never; a chosen expiry is kept
do $$
declare r1 jsonb; r2 jsonb; ok bool;
begin
  r1 := tests_keys.new_key('never', 'oper', 'never');
  r2 := tests_keys.new_key('in90', 'oper', 'at', now() + interval '90 days');
  ok := r1 ? 'key' and (r1 -> 'expires_at') = 'null'::jsonb
        and (select expires_at from public.upload_keys where id = (r1 ->> 'id')::uuid) is null
        and (select expires_at from public.upload_keys where id = (r2 ->> 'id')::uuid) = now() + interval '90 days';
  perform tests_keys.record('life', 'K02+ expiry: null never expires, 90 days kept', ok,
    coalesce(r1 ->> 'message', '') || coalesce(r2 ->> 'message', ''));
end $$;

-- K03 [life-] bad names and past expiries are refused, nothing stored
do $$
declare ok bool := true; d text := ''; r jsonb; n text;
begin
  foreach n in array array['', '   ', repeat('x', 61)] loop
    r := tests_keys.create_as('oper', n);
    ok := ok and r ->> 'sqlstate' = '22023';
    d := d || coalesce(r ->> 'sqlstate', 'ACCEPTED') || ' ';
  end loop;
  r := tests_keys.create_as('oper', 'kt past', 'at', now() - interval '1 minute');
  ok := ok and r ->> 'sqlstate' = '22023';
  d := d || coalesce(r ->> 'sqlstate', 'ACCEPTED');
  ok := ok and not exists (select 1 from public.upload_keys where name = 'kt past' or name = repeat('x', 61));
  perform tests_keys.record('life', 'K03- empty/blank/61-char name and past expiry refused (22023)', ok, d);
end $$;

-- K04 [life-] anon can't make keys
do $$
declare r jsonb; ok bool;
begin
  r := tests_keys.create_as('anon', 'kt anon');
  ok := r ->> 'sqlstate' = '42501' and not exists (select 1 from public.upload_keys where name = 'kt anon');
  perform tests_keys.record('life', 'K04- anon create_upload_key denied (42501)', ok,
    coalesce(r ->> 'sqlstate', 'ACCEPTED') || ': ' || coalesce(r ->> 'message', ''));
end $$;

-- K05 [life] 20 active keys per person; revoked and expired ones don't count
do $$
declare ok bool; d text; r jsonb; i int; c0 int; c int;
begin
  select count(*) into c0 from public.upload_keys
   where user_id = tests_keys.fid('oper') and revoked_at is null
     and (expires_at is null or expires_at > now());
  for i in 1..(20 - c0) loop
    r := tests_keys.new_key('lim' || i, 'oper');
  end loop;
  select count(*) into c from public.upload_keys
   where user_id = tests_keys.fid('oper') and revoked_at is null
     and (expires_at is null or expires_at > now());
  r := tests_keys.create_as('oper', 'kt lim over');
  ok := c0 <= 18 and c = 20 and r ->> 'sqlstate' = 'P0001' and r ->> 'message' like '%20 active upload keys%';
  d := 'active ' || c0 || '->' || c || ', 21st=' || coalesce(r ->> 'sqlstate', 'ACCEPTED');

  perform tests_keys.revoke_as('oper', tests_keys.kid('lim1'));
  r := tests_keys.new_key('limA', 'oper');
  ok := ok and r ? 'key';
  d := d || ', after a revoke=' || coalesce(r ->> 'sqlstate', 'ok');

  update public.upload_keys set expires_at = now() - interval '1 second' where id = tests_keys.kid('lim2');
  r := tests_keys.new_key('limB', 'oper');
  ok := ok and r ? 'key';
  d := d || ', after an expiry=' || coalesce(r ->> 'sqlstate', 'ok');

  r := tests_keys.create_as('oper', 'kt lim over');
  ok := ok and r ->> 'sqlstate' = 'P0001';
  d := d || ', full again=' || coalesce(r ->> 'sqlstate', 'ACCEPTED');
  -- the rest of the file needs room again
  update public.upload_keys set revoked_at = now() where name like 'kt lim%';
  perform tests_keys.record('life', 'K05 20 active keys max; revoked/expired free a slot', ok, d);
end $$;

-- K06 [life+] the owner revokes; revoking again keeps the first time
do $$
declare r jsonb; ok bool; t1 timestamptz; t2 timestamptz;
begin
  perform tests_keys.new_key('rv1', 'oper');
  r := tests_keys.revoke_as('oper', tests_keys.kid('rv1'));
  t1 := (r ->> 'revoked_at')::timestamptz;
  update public.upload_keys set revoked_at = revoked_at - interval '1 hour' where id = tests_keys.kid('rv1');
  t1 := t1 - interval '1 hour';
  r := tests_keys.revoke_as('oper', tests_keys.kid('rv1'));
  t2 := (select revoked_at from public.upload_keys where id = tests_keys.kid('rv1'));
  ok := t1 is not null and t2 = t1 and (r ->> 'revoked_at')::timestamptz = t1;
  perform tests_keys.record('life', 'K06+ owner revokes; a second revoke keeps the first time', ok,
    't1=' || coalesce(t1::text, 'NULL') || ' t2=' || coalesce(t2::text, 'NULL'));
end $$;

-- K07 [life-] someone else (not admin) can't revoke it, and learns nothing
do $$
declare r jsonb; ok bool;
begin
  perform tests_keys.new_key('rv2', 'oper');
  r := tests_keys.revoke_as('julius', tests_keys.kid('rv2'));
  ok := r ->> 'sqlstate' = 'P0002'
        and (select revoked_at from public.upload_keys where id = tests_keys.kid('rv2')) is null;
  perform tests_keys.record('life', 'K07- non-admin revoking another''s key refused (P0002), unchanged', ok,
    coalesce(r ->> 'sqlstate', 'ACCEPTED') || ': ' || coalesce(r ->> 'message', ''));
end $$;

-- K08 [life+] an admin revokes anyone's key; the trail says who
do $$
declare r jsonb; ok bool;
begin
  r := tests_keys.revoke_as('thomas', tests_keys.kid('rv2'));
  ok := (r ->> 'revoked_at') is not null
        and exists (select 1 from public.audit_log
                     where table_name = 'upload_keys' and action = 'UPDATE'
                       and row_id = tests_keys.kid('rv2')::text
                       and actor = tests_keys.fid('thomas')
                       and diff -> 'new' ->> 'revoked_at' is not null);
  perform tests_keys.record('life', 'K08+ admin revokes another''s key, audited with admin as actor', ok,
    coalesce(r ->> 'sqlstate', 'ok') || coalesce(': ' || (r ->> 'message'), ''));
end $$;

-- =============================================================================
-- check — which keys are accepted
-- =============================================================================

-- K09 [check-] revoked and expired keys are refused
do $$
declare r1 jsonb; r2 jsonb; ok bool;
begin
  r1 := tests_keys.whoami(tests_keys.key('rv1'));
  perform tests_keys.new_key('exp1', 'oper', 'at', now() + interval '1 hour');
  update public.upload_keys set expires_at = now() - interval '1 minute' where id = tests_keys.kid('exp1');
  r2 := tests_keys.whoami(tests_keys.key('exp1'));
  ok := r1 ->> 'sqlstate' = '28000' and r2 ->> 'sqlstate' = '28000';
  perform tests_keys.record('check', 'K09- revoked and expired keys refused (28000)', ok,
    coalesce(r1 ->> 'sqlstate', 'ACCEPTED') || ' / ' || coalesce(r2 ->> 'sqlstate', 'ACCEPTED'));
end $$;

-- K10 [check-] unknown, malformed, null and one-character-off keys: refused
-- with the very same message as revoked/expired ones
do $$
declare ok bool := true; d text := ''; r jsonb; v_k text; msgs text[] := '{}'; good text := tests_keys.key('oper1');
begin
  foreach v_k in array array[
    'aft_' || repeat('A', 43),
    'nope',
    '',
    left(good, 20) || case when substr(good, 21, 1) = 'A' then 'B' else 'A' end || substr(good, 22),
    good || 'x',
    upper(good),
    tests_keys.key('rv1'),
    tests_keys.key('exp1')] loop
    r := tests_keys.whoami(v_k);
    ok := ok and r ->> 'sqlstate' = '28000';
    msgs := msgs || coalesce(r ->> 'message', 'ACCEPTED');
  end loop;
  r := tests_keys.whoami(null);
  ok := ok and r ->> 'sqlstate' = '28000';
  msgs := msgs || coalesce(r ->> 'message', 'ACCEPTED');
  select string_agg(distinct m, ' | ') into d from unnest(msgs) m;
  ok := ok and (select count(distinct m) from unnest(msgs) m) = 1;
  perform tests_keys.record('check', 'K10- unknown/malformed/null/altered keys refused, one message for all', ok, d);
end $$;

-- K11 [check-] a banned or deleted owner's keys stop working
do $$
declare ok bool; r0 jsonb; r1 jsonb; r2 jsonb; r3 jsonb; r4 jsonb;
begin
  perform tests_keys.new_key('ban1', 'kban');
  perform tests_keys.new_key('del1', 'kdel');
  r0 := tests_keys.whoami(tests_keys.key('ban1'));
  update auth.users set banned_until = now() + interval '1 day' where id = tests_keys.fid('kban');
  r1 := tests_keys.whoami(tests_keys.key('ban1'));
  update auth.users set banned_until = now() - interval '1 second' where id = tests_keys.fid('kban');
  r2 := tests_keys.whoami(tests_keys.key('ban1'));
  r3 := tests_keys.whoami(tests_keys.key('del1'));
  update auth.users set deleted_at = now() where id = tests_keys.fid('kdel');
  r4 := tests_keys.whoami(tests_keys.key('del1'));
  ok := r0 ? 'owner' and r1 ->> 'sqlstate' = '28000' and r2 ? 'owner'
        and r3 ? 'owner' and r4 ->> 'sqlstate' = '28000';
  perform tests_keys.record('check', 'K11- banned owner refused (and back after the ban), deleted owner refused', ok,
    concat_ws(' ', coalesce(r0 ->> 'sqlstate', 'ok'), coalesce(r1 ->> 'sqlstate', 'ACCEPTED'),
              coalesce(r2 ->> 'sqlstate', 'ok'), coalesce(r3 ->> 'sqlstate', 'ok'),
              coalesce(r4 ->> 'sqlstate', 'ACCEPTED')));
end $$;

-- K12 [check+] inside a key function the request is the owner's (whoami
-- reads auth.uid()); when it returns, the caller is back, so nothing else in
-- the same transaction runs as the owner. Two calls batched in one
-- transaction (what a GraphQL request can do): a key call, then
-- create_upload_key, makes the key for the caller, not the key's owner.
do $$
declare r jsonb; u_anon uuid; u_signed uuid; ok bool; batched jsonb; v_owner uuid;
begin
  perform tests_keys.impersonate_anon();
  r := public.key_whoami(tests_keys.key('oper1'));
  u_anon := auth.uid();
  perform tests_keys.unimpersonate();

  perform tests_keys.impersonate(tests_keys.fid('julius'));
  perform public.key_whoami(tests_keys.key('oper1'));
  u_signed := auth.uid();
  batched := public.create_upload_key('kt batched');
  perform tests_keys.unimpersonate();
  v_owner := (select user_id from public.upload_keys where id = (batched ->> 'id')::uuid);

  ok := (r -> 'owner' ->> 'id')::uuid = tests_keys.fid('oper')
        and u_anon is null and u_signed = tests_keys.fid('julius')
        and v_owner = tests_keys.fid('julius');
  perform tests_keys.record('check', 'K12+ auth.uid() = owner inside a key call only; a batched second call is the caller''s', ok,
    'inside=' || coalesce(r -> 'owner' ->> 'id', 'NULL') || ' after(anon)=' || coalesce(u_anon::text, 'NULL')
    || ' after(julius)=' || coalesce(u_signed::text, 'NULL') || ' batched key owner=' || coalesce(v_owner::text, 'NULL'));
end $$;

-- K12b [check+] the same for every key function, on success and on refusal:
-- after begin, finish and fail return (or are refused), the caller is back
do $$
declare ok bool := true; d text := ''; u uuid; r jsonb;
begin
  perform tests_keys.impersonate(tests_keys.fid('julius'));
  perform public.key_known_checksums(tests_keys.key('oper1'), '{}');
  u := auth.uid(); ok := ok and u = tests_keys.fid('julius'); d := d || 'known->' || coalesce(u::text, 'NULL');
  begin
    perform public.key_begin_upload(tests_keys.key('oper1'), tests_keys.fid('ac2'), 'x.bin', tests_keys.sum('k12b'), 1);
  exception when others then null;  -- refused: ac2 isn't oper's
  end;
  u := auth.uid(); ok := ok and u = tests_keys.fid('julius'); d := d || ' refused begin->' || coalesce(u::text, 'NULL');
  begin
    perform public.key_finish_upload(tests_keys.key('oper1'), gen_random_uuid());
  exception when others then null;
  end;
  u := auth.uid(); ok := ok and u = tests_keys.fid('julius'); d := d || ' refused finish->' || coalesce(u::text, 'NULL');
  perform tests_keys.unimpersonate();

  -- and after each successful call (an admin calling with oper's key)
  perform tests_keys.impersonate(tests_keys.fid('thomas'));
  r := public.key_begin_upload(tests_keys.key('oper1'), tests_keys.fid('ac5'), 'k12b.bin', tests_keys.sum('k12b'), 1);
  u := auth.uid(); ok := ok and u = tests_keys.fid('thomas'); d := d || ' begin->' || coalesce(u::text, 'NULL');
  perform public.key_fail_upload(tests_keys.key('oper1'), (r ->> 'log_id')::uuid, 'test');
  u := auth.uid(); ok := ok and u = tests_keys.fid('thomas'); d := d || ' fail->' || coalesce(u::text, 'NULL');
  perform tests_keys.unimpersonate();
  perform tests_keys.put_object(r ->> 'object_path', 1, tests_keys.fid('oper'));
  perform tests_keys.impersonate(tests_keys.fid('thomas'));
  perform public.key_finish_upload(tests_keys.key('oper1'), (r ->> 'log_id')::uuid);
  u := auth.uid(); ok := ok and u = tests_keys.fid('thomas'); d := d || ' finish->' || coalesce(u::text, 'NULL');
  perform tests_keys.unimpersonate();
  ok := ok and (select uploaded_by from public.flight_logs where id = (r ->> 'log_id')::uuid) = tests_keys.fid('oper')
           and (select status::text from public.flight_logs where id = (r ->> 'log_id')::uuid) = 'uploaded';
  perform tests_keys.record('check', 'K12b the caller is back after every key call, done or refused', ok, d);
end $$;

-- K13 [check+] last_used_at: set on use, moved at most once a minute
do $$
declare ok bool; t0 timestamptz; t1 timestamptz; t2 timestamptz;
begin
  t0 := (select last_used_at from public.upload_keys where id = tests_keys.kid('oper1'));
  update public.upload_keys set last_used_at = now() - interval '30 seconds' where id = tests_keys.kid('oper1');
  perform tests_keys.whoami(tests_keys.key('oper1'));
  t1 := (select last_used_at from public.upload_keys where id = tests_keys.kid('oper1'));
  update public.upload_keys set last_used_at = now() - interval '2 minutes' where id = tests_keys.kid('oper1');
  perform tests_keys.whoami(tests_keys.key('oper1'));
  t2 := (select last_used_at from public.upload_keys where id = tests_keys.kid('oper1'));
  ok := t0 is not null and t1 = now() - interval '30 seconds' and t2 = now();
  perform tests_keys.record('check', 'K13+ last_used_at set on use, at most once a minute', ok,
    concat_ws(' ', t0, t1, t2));
end $$;

-- =============================================================================
-- secret — the hash never reaches a client or the audit trail
-- =============================================================================

-- K14 [secret-] signed in, even the owner can't read secret_hash; '*' fails;
-- the listed columns work
do $$
declare ok bool := true; d text := ''; c int; h text;
begin
  perform tests_keys.impersonate(tests_keys.fid('oper'));
  begin
    select secret_hash into h from public.upload_keys limit 1;
    ok := false; d := d || 'secret_hash READ; ';
  exception when others then
    ok := ok and sqlstate = '42501'; d := d || sqlstate || ' ';
  end;
  begin
    execute 'select * from public.upload_keys limit 1';
    ok := false; d := d || 'select * READ; ';
  exception when others then
    ok := ok and sqlstate = '42501'; d := d || sqlstate || ' ';
  end;
  begin
    select count(*) into c from (
      select id, user_id, name, prefix, created_at, last_used_at, expires_at, revoked_at
        from public.upload_keys) s;
    ok := ok and c > 0; d := d || 'listed=' || c;
  exception when others then
    ok := false; d := d || 'listing failed ' || sqlstate;
  end;
  perform tests_keys.unimpersonate();
  perform tests_keys.record('secret', 'K14- authenticated: secret_hash and * denied (42501), listed columns readable', ok, d);
end $$;

-- K15 [secret-] anon reads nothing from upload_keys
do $$
declare ok bool; d text; c int;
begin
  perform tests_keys.impersonate_anon();
  begin
    select count(*) into c from (select id from public.upload_keys) s;
    ok := false; d := 'anon READ ' || c;
  exception when others then
    ok := sqlstate = '42501'; d := sqlstate || ': ' || sqlerrm;
  end;
  perform tests_keys.unimpersonate();
  perform tests_keys.record('secret', 'K15- anon SELECT upload_keys denied (42501)', ok, d);
end $$;

-- K16 [secret+] RLS: your own keys; admins see everyone's
do $$
declare ok bool; c_oper int; c_oper_all int; c_jul int; c_admin int;
begin
  perform tests_keys.impersonate(tests_keys.fid('oper'));
  select count(*) filter (where user_id = tests_keys.fid('oper')), count(*)
    into c_oper, c_oper_all from (select id, user_id from public.upload_keys) s;
  perform tests_keys.unimpersonate();
  perform tests_keys.impersonate(tests_keys.fid('julius'));
  select count(*) into c_jul from (select id from public.upload_keys
                                    where user_id = tests_keys.fid('oper')) s;
  perform tests_keys.unimpersonate();
  perform tests_keys.impersonate(tests_keys.fid('thomas'));
  select count(*) into c_admin from (select id from public.upload_keys
                                      where user_id = tests_keys.fid('oper')) s;
  perform tests_keys.unimpersonate();
  ok := c_oper > 0 and c_oper = c_oper_all and c_jul = 0 and c_admin = c_oper;
  perform tests_keys.record('secret', 'K16+ owners see only their keys, admins see all', ok,
    format('oper own=%s all=%s julius sees oper''s=%s admin sees oper''s=%s', c_oper, c_oper_all, c_jul, c_admin));
end $$;

-- K17 [secret-] no direct writes, even by an admin or the owner
do $$
declare ok bool := true; d text := '';
begin
  perform tests_keys.impersonate(tests_keys.fid('thomas'));
  begin
    insert into public.upload_keys (name, prefix, secret_hash)
    values ('kt direct', 'aft_AAAAAAAA', repeat('a', 64));
    ok := false; d := d || 'INSERT ok; ';
  exception when others then ok := ok and sqlstate = '42501'; d := d || sqlstate || ' ';
  end;
  begin
    update public.upload_keys set revoked_at = null where id = tests_keys.kid('rv1');
    ok := false; d := d || 'UPDATE ok; ';
  exception when others then ok := ok and sqlstate = '42501'; d := d || sqlstate || ' ';
  end;
  begin
    delete from public.upload_keys where id = tests_keys.kid('rv1');
    ok := false; d := d || 'DELETE ok; ';
  exception when others then ok := ok and sqlstate = '42501'; d := d || sqlstate || ' ';
  end;
  perform tests_keys.unimpersonate();
  ok := ok and (select revoked_at from public.upload_keys where id = tests_keys.kid('rv1')) is not null;
  perform tests_keys.record('secret', 'K17- direct INSERT/UPDATE/DELETE on upload_keys denied (42501)', ok, d);
end $$;

-- K18 [secret-] no audit row carries a key hash; creates and revokes are
-- there, last_used_at bumps aren't
do $$
declare ok bool; c_hash int; c_field int; c_ins int; c_upd_oper1 int;
begin
  select count(*) into c_hash from public.audit_log a
   where exists (select 1 from public.upload_keys k where strpos(a.diff::text, k.secret_hash) > 0);
  select count(*) into c_field from public.audit_log
   where table_name = 'upload_keys'
     and (diff ? 'secret_hash' or diff -> 'old' ? 'secret_hash' or diff -> 'new' ? 'secret_hash');
  select count(*) into c_ins from public.audit_log
   where table_name = 'upload_keys' and action = 'INSERT'
     and row_id = tests_keys.kid('oper1')::text and actor = tests_keys.fid('oper');
  -- oper1 was used several times (K10-K13) and never revoked
  select count(*) into c_upd_oper1 from public.audit_log
   where table_name = 'upload_keys' and action = 'UPDATE' and row_id = tests_keys.kid('oper1')::text;
  ok := c_hash = 0 and c_field = 0 and c_ins = 1 and c_upd_oper1 = 0;
  perform tests_keys.record('secret', 'K18- audit_log: no hash anywhere; create audited, last_used bumps not', ok,
    format('rows with a hash=%s with the field=%s oper1 inserts=%s oper1 updates=%s', c_hash, c_field, c_ins, c_upd_oper1));
end $$;

-- K19 [secret-] column and table privileges, as the catalog has them
do $$
declare ok bool;
begin
  ok := not has_column_privilege('authenticated', 'public.upload_keys', 'secret_hash', 'select')
    and not has_column_privilege('anon', 'public.upload_keys', 'secret_hash', 'select')
    and not has_column_privilege('anon', 'public.upload_keys', 'name', 'select')
    and has_column_privilege('authenticated', 'public.upload_keys', 'name', 'select')
    and not has_table_privilege('authenticated', 'public.upload_keys', 'insert')
    and not has_table_privilege('authenticated', 'public.upload_keys', 'update')
    and not has_table_privilege('authenticated', 'public.upload_keys', 'delete')
    and not has_table_privilege('anon', 'public.upload_keys', 'select');
  perform tests_keys.record('secret', 'K19- privileges: no secret_hash for anon/authenticated, no writes', ok, null);
end $$;

-- =============================================================================
-- whoami
-- =============================================================================

-- K20 [whoami+] the aircraft the owner can write (not retired), with FC and type
do $$
declare r jsonb; ok bool; ids uuid[]; ac1 jsonb;
begin
  r := tests_keys.whoami(tests_keys.key('oper1'));
  select array_agg((a ->> 'id')::uuid order by a ->> 'serial') into ids
    from jsonb_array_elements(r -> 'aircraft') a
   where (a ->> 'id')::uuid in (select id from tests_keys.f where k like 'ac%');
  select a into ac1 from jsonb_array_elements(r -> 'aircraft') a
   where (a ->> 'id')::uuid = tests_keys.fid('ac1');
  ok := ids = array[tests_keys.fid('ac1'), tests_keys.fid('ac4'), tests_keys.fid('ac5')]
        and ac1 ->> 'fc_uid' = 'AAAA0001 BBBB0001 CCCC0001' and ac1 ->> 'type' = 'Quiver'
        and ac1 ->> 'serial' = 'KEY-AC1' and ac1 ->> 'name' = 'Key test 1'
        and r -> 'owner' ->> 'name' = 'Operator Test'
        and r -> 'key' ->> 'id' = tests_keys.kid('oper1')::text
        and r -> 'key' ->> 'prefix' = left(tests_keys.key('oper1'), 12)
        and strpos(r::text, tests_keys.key('oper1')) = 0;
  perform tests_keys.record('whoami', 'K20+ whoami: owner, key, writable aircraft that aren''t retired (maintenance included)', ok,
    'fixture aircraft=' || coalesce(ids::text, 'none') || coalesce(' ' || (r ->> 'message'), ''));
end $$;

-- K21 [whoami+] an admin's key sees every aircraft that isn't retired
do $$
declare r jsonb; ok bool; ids uuid[];
begin
  perform tests_keys.new_key('admin1', 'thomas');
  r := tests_keys.whoami(tests_keys.key('admin1'));
  select array_agg((a ->> 'id')::uuid order by a ->> 'serial') into ids
    from jsonb_array_elements(r -> 'aircraft') a
   where (a ->> 'id')::uuid in (select id from tests_keys.f where k like 'ac%');
  ok := ids = array[tests_keys.fid('ac1'), tests_keys.fid('ac2'), tests_keys.fid('ac4'), tests_keys.fid('ac5'), tests_keys.fid('ac6')];
  perform tests_keys.record('whoami', 'K21+ admin key: every aircraft but retired', ok, coalesce(ids::text, 'none'));
end $$;

-- =============================================================================
-- begin — key_begin_upload
-- =============================================================================

-- K22 [begin+] the flight and log as the upload page makes them, as the owner
do $$
declare r jsonb; ok bool; fl public.flights; lg public.flight_logs; p jsonb; h jsonb; d text;
begin
  perform tests_keys.new_key('oper2', 'oper');
  -- the owner's GPS default decides gps_private (the upload page's default is
  -- private; prove it follows the profile)
  update public.user_profiles set gps_default_private = false where id = tests_keys.fid('oper');
  r := tests_keys.begin_upload(tests_keys.key('oper1'), tests_keys.fid('ac1'), '00000001.BIN',
         tests_keys.sum('one'), 1000, 'AAAA0001 BBBB0001 CCCC0001', false, null,
         '2026-12-01 10:00:00+00', tests_keys.fid('sess'), 'Pixhawk6C');
  update public.user_profiles set gps_default_private = true where id = tests_keys.fid('oper');
  select * into fl from public.flights where id = (r ->> 'flight_id')::uuid;
  select * into lg from public.flight_logs where id = (r ->> 'log_id')::uuid;
  p := tests_keys.jwt_part(r ->> 'token', 2);
  h := tests_keys.jwt_part(r ->> 'token', 1);
  ok := fl.aircraft_id = tests_keys.fid('ac1') and fl.created_by = tests_keys.fid('oper')
    and fl.pilot_id is null and fl.site_id is null and fl.title = '00000001.BIN'
    and fl.started_at = '2026-12-01 10:00:00+00' and fl.session_id = tests_keys.fid('sess')
    and fl.gps_private = false
    and lg.flight_id = fl.id and lg.status = 'uploading' and lg.uploaded_by = tests_keys.fid('oper')
    and lg.upload_key_id = tests_keys.kid('oper1') and lg.size_bytes = 1000
    and lg.checksum = tests_keys.sum('one') and lg.fc_uid is null
    and lg.object_path = fl.id || '/' || left(tests_keys.sum('one'), 12) || '_00000001.BIN'
    and r ->> 'object_path' = lg.object_path and r ->> 'bucket' = 'flight-logs'
    and (r ->> 'resumed')::boolean = false and (r ->> 'object_exists')::boolean = false
    and r ->> 'put_path' = '/storage/v1/object/upload/sign/flight-logs/' || lg.object_path || '?token=' || (r ->> 'token')
    and r ->> 'tus_path' = '/storage/v1/upload/resumable/sign'
    and (r ->> 'token_expires_in')::int = 7200;
  d := 'flight/log rows ' || ok;
  ok := ok and tests_keys.jwt_signed(r ->> 'token')
    and h = '{"alg":"HS256","typ":"JWT"}'::jsonb
    and p ->> 'owner' = tests_keys.fid('oper')::text
    and p ->> 'url' = 'flight-logs/' || lg.object_path
    and (p -> 'upsert') = 'false'::jsonb
    and (p ->> 'exp')::bigint - (p ->> 'iat')::bigint = 7200
    and (r ->> 'token_expires_at')::timestamptz = to_timestamp((p ->> 'exp')::bigint)
    and not (p ? 'sub') and not (p ? 'role');
  d := d || ', token ' || ok;
  -- the audit trail names the owner, through auth.uid()
  ok := ok and exists (select 1 from public.audit_log where table_name = 'flights' and action = 'INSERT'
                         and row_id = fl.id::text and actor = tests_keys.fid('oper'))
           and exists (select 1 from public.audit_log where table_name = 'flight_logs' and action = 'INSERT'
                         and row_id = lg.id::text and actor = tests_keys.fid('oper'));
  insert into tests_keys.f select 'log1', lg.id where lg.id is not null;
  insert into tests_keys.f select 'flight1', fl.id where fl.id is not null;
  perform tests_keys.record('begin', 'K22+ begin: flight + uploading log as the owner, signed path-bound token, audited', ok,
    d || coalesce(' ' || (r ->> 'message'), ''));
end $$;

-- K23 [begin+] title, the logs.ts file name cleaning, .bin in any case; an
-- unknown flight controller on an unlinked aircraft is accepted and NOT linked
do $$
declare r1 jsonb; r2 jsonb; ok bool; fl public.flights;
begin
  r1 := tests_keys.begin_upload(tests_keys.key('oper1'), tests_keys.fid('ac5'), 'my log (1).BIN',
          tests_keys.sum('two'), 2000, 'AAAA0009 BBBB0009 CCCC0009', false, '  Hover test  ');
  r2 := tests_keys.begin_upload(tests_keys.key('oper1'), tests_keys.fid('ac5'), 'lower.bin',
          tests_keys.sum('lower'), 10);
  select * into fl from public.flights where id = (r1 ->> 'flight_id')::uuid;
  ok := fl.title = 'Hover test'
    and r1 ->> 'object_path' = fl.id || '/' || left(tests_keys.sum('two'), 12) || '_my_log_1_.BIN'
    and r2 ->> 'object_path' like '%\_lower.bin'
    and (select fc_uid from public.aircraft where id = tests_keys.fid('ac5')) is null;
  insert into tests_keys.f select 'log2', (r1 ->> 'log_id')::uuid where r1 ? 'log_id';
  perform tests_keys.record('begin', 'K23+ title trimmed, safeName as logs.ts, .bin any case, unknown FC not linked', ok,
    concat_ws(' ', r1 ->> 'object_path', r1 ->> 'message', r2 ->> 'message'));
end $$;

-- K24 [begin-] every refusal: nothing is created
do $$
declare
  ok bool := true; d text := ''; r jsonb; n_before int; n_after int;
  v_key text := tests_keys.key('oper1');
  s text := tests_keys.sum('refused');
  big bigint := 400 * 1024 * 1024;
begin
  select count(*) into n_before from public.flights
   where aircraft_id in (select id from tests_keys.f where k like 'ac%');

  -- [case, expected sqlstate, expected message fragment]
  r := tests_keys.begin_upload(v_key, tests_keys.fid('ac2'), 'a.bin', s, 1);
  ok := ok and r ->> 'sqlstate' = 'P0001' and r ->> 'message' like '%isn''t one you can upload to%';
  d := d || 'unassigned:' || coalesce(r ->> 'sqlstate', 'ACCEPTED') || ' ';
  r := tests_keys.begin_upload(v_key, gen_random_uuid(), 'a.bin', s, 1);
  ok := ok and r ->> 'sqlstate' = 'P0001' and r ->> 'message' like '%isn''t one you can upload to%';
  d := d || 'no such aircraft:' || coalesce(r ->> 'sqlstate', 'ACCEPTED') || ' ';
  r := tests_keys.begin_upload(v_key, tests_keys.fid('ac3'), 'a.bin', s, 1);
  ok := ok and r ->> 'sqlstate' = 'P0001' and r ->> 'message' like '%is retired%';
  d := d || 'retired:' || coalesce(r ->> 'sqlstate', 'ACCEPTED') || ' ';
  r := tests_keys.begin_upload(v_key, tests_keys.fid('ac1'), 'a.bin', upper(s), 1);
  ok := ok and r ->> 'sqlstate' = '22023';
  d := d || 'checksum upper:' || coalesce(r ->> 'sqlstate', 'ACCEPTED') || ' ';
  r := tests_keys.begin_upload(v_key, tests_keys.fid('ac1'), 'a.bin', left(s, 63), 1);
  ok := ok and r ->> 'sqlstate' = '22023';
  d := d || 'checksum short:' || coalesce(r ->> 'sqlstate', 'ACCEPTED') || ' ';
  r := tests_keys.begin_upload(v_key, tests_keys.fid('ac1'), 'a.bin', null, 1);
  ok := ok and r ->> 'sqlstate' = '22023';
  d := d || 'checksum null:' || coalesce(r ->> 'sqlstate', 'ACCEPTED') || ' ';
  r := tests_keys.begin_upload(v_key, tests_keys.fid('ac1'), 'a.bin', s, 0);
  ok := ok and r ->> 'sqlstate' = '22023';
  d := d || 'size 0:' || coalesce(r ->> 'sqlstate', 'ACCEPTED') || ' ';
  r := tests_keys.begin_upload(v_key, tests_keys.fid('ac1'), 'a.bin', s, big + 1);
  ok := ok and r ->> 'sqlstate' = '22023';
  d := d || 'size 400MB+1:' || coalesce(r ->> 'sqlstate', 'ACCEPTED') || ' ';
  r := tests_keys.begin_upload(v_key, tests_keys.fid('ac1'), 'a.bin', s, null);
  ok := ok and r ->> 'sqlstate' = '22023';
  d := d || 'size null:' || coalesce(r ->> 'sqlstate', 'ACCEPTED') || ' ';
  r := tests_keys.begin_upload(v_key, tests_keys.fid('ac1'), 'notes.txt', s, 1);
  ok := ok and r ->> 'sqlstate' = '22023';
  d := d || 'not .bin:' || coalesce(r ->> 'sqlstate', 'ACCEPTED') || ' ';
  r := tests_keys.begin_upload(v_key, tests_keys.fid('ac1'), 'bin', s, 1);
  ok := ok and r ->> 'sqlstate' = '22023';
  d := d || 'no extension:' || coalesce(r ->> 'sqlstate', 'ACCEPTED') || ' ';
  r := tests_keys.begin_upload(v_key, tests_keys.fid('ac1'), null, s, 1);
  ok := ok and r ->> 'sqlstate' = '22023';
  d := d || 'no name:' || coalesce(r ->> 'sqlstate', 'ACCEPTED') || ' ';
  r := tests_keys.begin_upload(v_key, tests_keys.fid('ac1'), 'a.bin', s, 1, 'aaaa0001 bbbb0001 cccc0001');
  ok := ok and r ->> 'sqlstate' = '22023';
  d := d || 'fc lowercase:' || coalesce(r ->> 'sqlstate', 'ACCEPTED') || ' ';
  r := tests_keys.begin_upload(v_key, tests_keys.fid('ac1'), 'a.bin', s, 1, 'Pixhawk6C AAAA0001 BBBB0001 CCCC0001');
  ok := ok and r ->> 'sqlstate' = '22023';
  d := d || 'fc with board:' || coalesce(r ->> 'sqlstate', 'ACCEPTED') || ' ';
  -- ac6's flight controller, on ac1: never, even with p_allow_mismatch
  r := tests_keys.begin_upload(v_key, tests_keys.fid('ac1'), 'a.bin', s, 1, 'AAAA0006 BBBB0006 CCCC0006', true);
  ok := ok and r ->> 'sqlstate' = 'P0001' and r ->> 'message' like '%is linked to Key test 6 (KEY-AC6)%';
  d := d || 'fc of another aircraft:' || coalesce(r ->> 'sqlstate', 'ACCEPTED') || ' ';
  -- ...nor on an aircraft without a flight controller
  r := tests_keys.begin_upload(v_key, tests_keys.fid('ac5'), 'a.bin', s, 1, 'AAAA0006 BBBB0006 CCCC0006');
  ok := ok and r ->> 'sqlstate' = 'P0001' and r ->> 'message' like '%is linked to%';
  d := d || 'fc of another, unlinked target:' || coalesce(r ->> 'sqlstate', 'ACCEPTED') || ' ';
  -- ac1 is linked to A; a log from C
  r := tests_keys.begin_upload(v_key, tests_keys.fid('ac1'), 'a.bin', s, 1, 'AAAA000C BBBB000C CCCC000C');
  ok := ok and r ->> 'sqlstate' = 'P0001' and r ->> 'message' like '%is linked to flight controller AAAA0001%'
        and r ->> 'hint' like '%p_allow_mismatch%';
  d := d || 'aircraft linked to another fc:' || coalesce(r ->> 'sqlstate', 'ACCEPTED') || ' ';
  -- another person's key for the same aircraft (julius can't write ac1)
  perform tests_keys.new_key('jul1', 'julius');
  r := tests_keys.begin_upload(tests_keys.key('jul1'), tests_keys.fid('ac1'), 'a.bin', s, 1);
  ok := ok and r ->> 'sqlstate' = 'P0001';
  d := d || 'other person:' || coalesce(r ->> 'sqlstate', 'ACCEPTED') || ' ';
  -- and a key that isn't one
  r := tests_keys.begin_upload('aft_' || repeat('B', 43), tests_keys.fid('ac1'), 'a.bin', s, 1);
  ok := ok and r ->> 'sqlstate' = '28000';
  d := d || 'bad key:' || coalesce(r ->> 'sqlstate', 'ACCEPTED');

  select count(*) into n_after from public.flights
   where aircraft_id in (select id from tests_keys.f where k like 'ac%');
  ok := ok and n_after = n_before
           and not exists (select 1 from public.flight_logs where checksum = s);
  perform tests_keys.record('begin', 'K24- refusals: aircraft, status, checksum, size, name, FC format/link/mismatch, key; nothing created', ok,
    d || format(' flights %s->%s', n_before, n_after));
end $$;

-- K24b [begin+] an aircraft in maintenance still takes logs (a check flight
-- after a repair); only retired ones are closed (K24)
do $$
declare r jsonb; ok bool;
begin
  r := tests_keys.begin_upload(tests_keys.key('oper1'), tests_keys.fid('ac4'), 'maint.bin',
         tests_keys.sum('maintenance'), 10);
  ok := r ->> 'sqlstate' is null and r ->> 'flight_id' is not null
    and exists (select 1 from public.flights f where f.id = (r ->> 'flight_id')::uuid
                   and f.aircraft_id = tests_keys.fid('ac4'));
  perform tests_keys.record('begin', 'K24b+ maintenance aircraft takes logs', ok,
    coalesce(r ->> 'message', 'flight ' || (r ->> 'flight_id')));
end $$;

-- K25 [begin+] the uploader may file a log on a mismatched aircraft when it
-- says so; no flight controller given means no FC check
do $$
declare r1 jsonb; r2 jsonb; ok bool;
begin
  r1 := tests_keys.begin_upload(tests_keys.key('oper1'), tests_keys.fid('ac1'), '00000003.BIN',
          tests_keys.sum('three'), 3000, 'AAAA000C BBBB000C CCCC000C', true);
  r2 := tests_keys.begin_upload(tests_keys.key('oper1'), tests_keys.fid('ac1'), '00000004.BIN',
          tests_keys.sum('four'), 1000);
  ok := r1 ? 'log_id' and r2 ? 'log_id'
        and (select fc_uid from public.aircraft where id = tests_keys.fid('ac1')) = 'AAAA0001 BBBB0001 CCCC0001';
  insert into tests_keys.f select 'log3', (r1 ->> 'log_id')::uuid where r1 ? 'log_id';
  insert into tests_keys.f select 'log4', (r2 ->> 'log_id')::uuid where r2 ? 'log_id';
  perform tests_keys.record('begin', 'K25+ p_allow_mismatch files it anyway; no FC given skips the FC check', ok,
    concat_ws(' ', r1 ->> 'message', r2 ->> 'message'));
end $$;

-- K26 [begin-] a log already on the app (here: from the upload page) is
-- refused with its flight named
do $$
declare r jsonb; ok bool;
begin
  r := tests_keys.begin_upload(tests_keys.key('oper1'), tests_keys.fid('ac5'), 'web.BIN',
         tests_keys.sum('web'), 500);
  ok := r ->> 'sqlstate' = '23505' and r ->> 'message' like '%' || tests_keys.fid('webflight') || '%'
        and r ->> 'message' like '%KEY-AC5%';
  perform tests_keys.record('begin', 'K26- duplicate checksum refused (23505) naming its flight', ok,
    coalesce(r ->> 'sqlstate', 'ACCEPTED') || ': ' || coalesce(r ->> 'message', ''));
end $$;

-- K27 [begin-] without the JWT secret it says what's missing, and creates nothing
do $$
declare r jsonb; ok bool;
begin
  perform set_config('app.settings.jwt_secret', '', true);
  r := tests_keys.begin_upload(tests_keys.key('oper1'), tests_keys.fid('ac1'), 'nosecret.bin',
         tests_keys.sum('nosecret'), 1);
  ok := r ->> 'message' like '%app.settings.jwt_secret%'
        and not exists (select 1 from public.flight_logs where checksum = tests_keys.sum('nosecret'));
  perform tests_keys.record('begin', 'K27- no app.settings.jwt_secret: error names it, nothing created', ok,
    coalesce(r ->> 'sqlstate', 'ACCEPTED') || ': ' || coalesce(r ->> 'message', ''));
end $$;

-- =============================================================================
-- known — key_known_checksums
-- =============================================================================

-- K28 [known+] what's on the app, minus this key's own unfinished uploads
do $$
declare r1 jsonb; r2 jsonb; r3 jsonb; ok bool;
begin
  r1 := tests_keys.known(tests_keys.key('oper1'),
          array[tests_keys.sum('web'), tests_keys.sum('one'), tests_keys.sum('never-seen')]);
  -- for another key of the same person, oper1's unfinished upload is just "on the app"
  r2 := tests_keys.known(tests_keys.key('oper2'),
          array[tests_keys.sum('web'), tests_keys.sum('one'), tests_keys.sum('never-seen')]);
  r3 := tests_keys.known(tests_keys.key('oper1'), '{}');
  ok := r1 = to_jsonb(array[tests_keys.sum('web')])
        and r2 = to_jsonb((select array_agg(x order by x) from unnest(array[tests_keys.sum('web'), tests_keys.sum('one')]) x))
        and r3 = '[]'::jsonb;
  perform tests_keys.record('known', 'K28+ known checksums: on the app, not this key''s unfinished ones', ok,
    concat_ws(' | ', r1::text, r2::text, r3::text));
end $$;

-- K29 [known-] more than 1000, a malformed checksum, or none at all
do $$
declare r1 jsonb; r2 jsonb; r3 jsonb; ok bool;
begin
  r1 := tests_keys.known(tests_keys.key('oper1'),
          array(select tests_keys.sum(i::text) from generate_series(1, 1001) i));
  r2 := tests_keys.known(tests_keys.key('oper1'), array[upper(tests_keys.sum('web'))]);
  r3 := tests_keys.known(tests_keys.key('oper1'), null);
  ok := r1 ->> 'sqlstate' = '22023' and r2 ->> 'sqlstate' = '22023' and r3 ->> 'sqlstate' = '22023';
  perform tests_keys.record('known', 'K29- 1001 checksums, uppercase, null refused (22023)', ok,
    concat_ws(' ', r1 ->> 'sqlstate', r2 ->> 'sqlstate', r3 ->> 'sqlstate'));
end $$;

-- =============================================================================
-- resume — this key's own unfinished upload goes on in the same rows
-- =============================================================================

-- K30 [resume+] 'uploading', an upload error, and an error with no bytes
-- behind it all resume: same rows, a fresh token, resumed = true
do $$
declare r1 jsonb; r2 jsonb; r3 jsonb; ok bool; lg public.flight_logs;
begin
  r1 := tests_keys.begin_upload(tests_keys.key('oper1'), tests_keys.fid('ac1'), '00000001.BIN',
          tests_keys.sum('one'), 1000, 'AAAA0001 BBBB0001 CCCC0001');
  update public.flight_logs set status = 'error', error = 'upload didn''t finish: connection reset'
   where id = tests_keys.fid('log1');
  r2 := tests_keys.begin_upload(tests_keys.key('oper1'), tests_keys.fid('ac1'), '00000001.BIN',
          tests_keys.sum('one'), 1000);
  select * into lg from public.flight_logs where id = tests_keys.fid('log1');
  ok := (r1 ->> 'resumed')::boolean and (r2 ->> 'resumed')::boolean
        and (r1 ->> 'log_id')::uuid = tests_keys.fid('log1') and (r2 ->> 'log_id')::uuid = tests_keys.fid('log1')
        and (r1 ->> 'flight_id')::uuid = tests_keys.fid('flight1')
        and lg.status = 'uploading' and lg.error is null
        and tests_keys.jwt_signed(r2 ->> 'token')
        and (select count(*) from public.flight_logs where checksum = tests_keys.sum('one')) = 1;
  -- an 'error' whose bytes never landed, whatever it says
  update public.flight_logs set status = 'error', error = 'HTTPError: 400 Object not found'
   where id = tests_keys.fid('log1');
  r3 := tests_keys.begin_upload(tests_keys.key('oper1'), tests_keys.fid('ac1'), '00000001.BIN',
          tests_keys.sum('one'), 1000);
  ok := ok and (r3 ->> 'resumed')::boolean and (r3 ->> 'object_exists')::boolean = false;
  perform tests_keys.record('resume', 'K30+ own unfinished upload resumes: same rows, fresh token, back to uploading', ok,
    concat_ws(' ', r1 ->> 'message', r2 ->> 'message', r3 ->> 'message'));
end $$;

-- K31 [resume-] not from another key (even the same person's), not onto
-- another aircraft, not at another size
do $$
declare r1 jsonb; r2 jsonb; r3 jsonb; ok bool;
begin
  r1 := tests_keys.begin_upload(tests_keys.key('oper2'), tests_keys.fid('ac1'), '00000001.BIN',
          tests_keys.sum('one'), 1000);
  r2 := tests_keys.begin_upload(tests_keys.key('oper1'), tests_keys.fid('ac5'), '00000001.BIN',
          tests_keys.sum('one'), 1000);
  r3 := tests_keys.begin_upload(tests_keys.key('oper1'), tests_keys.fid('ac1'), '00000001.BIN',
          tests_keys.sum('one'), 1001);
  ok := r1 ->> 'sqlstate' = '23505'
        and r2 ->> 'sqlstate' = 'P0001' and r2 ->> 'message' like '%under another aircraft%'
        and r3 ->> 'sqlstate' = '22023';
  perform tests_keys.record('resume', 'K31- resume refused for another key (23505), aircraft (P0001), size (22023)', ok,
    concat_ws(' | ', r1 ->> 'message', r2 ->> 'message', r3 ->> 'message'));
end $$;

-- =============================================================================
-- finish — key_finish_upload / key_fail_upload
-- =============================================================================

-- K32 [finish-] nothing in storage, the wrong size, another key: refused,
-- the log stays 'uploading'
do $$
declare r1 jsonb; r2 jsonb; r3 jsonb; ok bool; v_path text; v_status text;
begin
  v_path := (select object_path from public.flight_logs where id = tests_keys.fid('log1'));
  r1 := tests_keys.finish(tests_keys.key('oper1'), tests_keys.fid('log1'));
  perform tests_keys.put_object(v_path, 999, tests_keys.fid('oper'));
  r2 := tests_keys.finish(tests_keys.key('oper1'), tests_keys.fid('log1'));
  perform tests_keys.drop_object(v_path);
  perform tests_keys.put_object(v_path, 1000, tests_keys.fid('oper'));
  r3 := tests_keys.finish(tests_keys.key('oper2'), tests_keys.fid('log1'));
  v_status := (select status::text from public.flight_logs where id = tests_keys.fid('log1'));
  ok := r1 ->> 'sqlstate' = 'P0001' and r1 ->> 'message' like '%isn''t in storage yet%'
        and r2 ->> 'sqlstate' = 'P0001' and r2 ->> 'message' like '%storage has 999 bytes%'
        and r3 ->> 'sqlstate' = 'P0002'
        and v_status = 'uploading';
  perform tests_keys.record('finish', 'K32- finish without object / wrong size / from another key refused; still uploading', ok,
    concat_ws(' | ', r1 ->> 'message', r2 ->> 'message', r3 ->> 'message', v_status));
end $$;

-- K33 [finish+] with the object there: 'uploaded' for the parser; again: no-op
do $$
declare r1 jsonb; r2 jsonb; ok bool; lg public.flight_logs;
begin
  update public.flight_logs set error = 'upload didn''t finish: stale' where id = tests_keys.fid('log1');
  r1 := tests_keys.finish(tests_keys.key('oper1'), tests_keys.fid('log1'));
  select * into lg from public.flight_logs where id = tests_keys.fid('log1');
  r2 := tests_keys.finish(tests_keys.key('oper1'), tests_keys.fid('log1'));
  ok := (r1 ->> 'queued')::boolean and r1 ->> 'status' = 'uploaded'
        and lg.status = 'uploaded' and lg.error is null
        and (r2 ->> 'queued')::boolean = false and r2 ->> 'status' = 'uploaded'
        and exists (select 1 from public.audit_log where table_name = 'flight_logs' and action = 'UPDATE'
                      and row_id = lg.id::text and actor = tests_keys.fid('oper')
                      and diff -> 'new' ->> 'status' = 'uploaded');
  perform tests_keys.record('finish', 'K33+ finish: uploaded (parser notified), error cleared; repeat is a no-op', ok,
    concat_ws(' | ', r1::text, r2::text));
end $$;

-- K34 [finish-] finished logs stay finished: begin refuses them, finish and
-- fail don't touch them, a parser failure isn't re-queued
do $$
declare r1 jsonb; r2 jsonb; r3 jsonb; r4 jsonb; r5 jsonb; r6 jsonb; ok bool; v_path text;
begin
  -- log1 is 'uploaded' now
  r1 := tests_keys.begin_upload(tests_keys.key('oper1'), tests_keys.fid('ac1'), '00000001.BIN',
          tests_keys.sum('one'), 1000);
  -- log4: bytes landed, the parser failed on it
  v_path := (select object_path from public.flight_logs where id = tests_keys.fid('log4'));
  perform tests_keys.put_object(v_path, 1000, tests_keys.fid('oper'));
  update public.flight_logs set status = 'error', error = 'ParseError: bad header' where id = tests_keys.fid('log4');
  r2 := tests_keys.begin_upload(tests_keys.key('oper1'), tests_keys.fid('ac1'), '00000004.BIN',
          tests_keys.sum('four'), 1000);
  r3 := tests_keys.finish(tests_keys.key('oper1'), tests_keys.fid('log4'));
  r4 := tests_keys.known(tests_keys.key('oper1'), array[tests_keys.sum('four')]);
  -- parsed
  update public.flight_logs set status = 'parsed' where id = tests_keys.fid('log1');
  r5 := tests_keys.finish(tests_keys.key('oper1'), tests_keys.fid('log1'));
  r6 := tests_keys.fail(tests_keys.key('oper1'), tests_keys.fid('log1'), 'late failure');
  ok := r1 ->> 'sqlstate' = '23505' and r2 ->> 'sqlstate' = '23505'
        and (r3 ->> 'queued')::boolean = false and r3 ->> 'status' = 'error'
        and r4 = to_jsonb(array[tests_keys.sum('four')])
        and (r5 ->> 'queued')::boolean = false and r5 ->> 'status' = 'parsed'
        and r6 ->> 'sqlstate' = 'P0002'
        and (select status::text from public.flight_logs where id = tests_keys.fid('log4')) = 'error'
        and (select status::text from public.flight_logs where id = tests_keys.fid('log1')) = 'parsed';
  perform tests_keys.record('finish', 'K34- finished/parsed/parse-failed logs: begin 23505, finish no-op, fail refused', ok,
    concat_ws(' | ', r1 ->> 'sqlstate', r2 ->> 'sqlstate', r3::text, r4::text, r5::text, r6 ->> 'sqlstate'));
end $$;

-- K35 [finish+] key_fail_upload: the message, trimmed, in the upload page's
-- words; resuming puts it back to 'uploading'
do $$
declare r1 jsonb; r2 jsonb; r3 jsonb; ok bool;
begin
  r1 := tests_keys.fail(tests_keys.key('oper1'), tests_keys.fid('log3'), '   HTTP 500 from storage   ');
  r2 := tests_keys.begin_upload(tests_keys.key('oper1'), tests_keys.fid('ac1'), '00000003.BIN',
          tests_keys.sum('three'), 3000, 'AAAA000C BBBB000C CCCC000C', true);
  r3 := tests_keys.fail(tests_keys.key('oper1'), tests_keys.fid('log3'), 'upload failed: socket closed');
  ok := r1 ->> 'status' = 'error' and r1 ->> 'error' = 'upload didn''t finish: HTTP 500 from storage'
        and (r2 ->> 'resumed')::boolean
        and r3 ->> 'error' = 'upload failed: socket closed';
  perform tests_keys.record('finish', 'K35+ fail: trimmed message as "upload didn''t finish: ..."; resumable', ok,
    concat_ws(' | ', r1 ->> 'error', r2 ->> 'resumed', r3 ->> 'error'));
end $$;

-- K36 [finish-] fail only for this key's own 'uploading' rows
do $$
declare r1 jsonb; r2 jsonb; ok bool;
begin
  -- log3 is 'error' now
  r1 := tests_keys.fail(tests_keys.key('oper1'), tests_keys.fid('log3'), 'again');
  -- log2 is uploading, but not oper2's
  r2 := tests_keys.fail(tests_keys.key('oper2'), tests_keys.fid('log2'), 'not mine');
  ok := r1 ->> 'sqlstate' = 'P0002' and r2 ->> 'sqlstate' = 'P0002'
        and (select status::text from public.flight_logs where id = tests_keys.fid('log2')) = 'uploading';
  perform tests_keys.record('finish', 'K36- fail refused on an errored row and from another key (P0002)', ok,
    concat_ws(' | ', r1 ->> 'message', r2 ->> 'message'));
end $$;

-- K37 [check-] the owner loses the aircraft: begin, finish and fail stop
do $$
declare r1 jsonb; r2 jsonb; r3 jsonb; ok bool; v_path text;
begin
  delete from public.aircraft_operators
   where aircraft_id = tests_keys.fid('ac5') and user_id = tests_keys.fid('oper');
  r1 := tests_keys.begin_upload(tests_keys.key('oper1'), tests_keys.fid('ac5'), 'later.bin',
          tests_keys.sum('later'), 1);
  v_path := (select object_path from public.flight_logs where id = tests_keys.fid('log2'));
  perform tests_keys.put_object(v_path, 2000, tests_keys.fid('oper'));
  r2 := tests_keys.finish(tests_keys.key('oper1'), tests_keys.fid('log2'));
  r3 := tests_keys.fail(tests_keys.key('oper1'), tests_keys.fid('log2'), 'x');
  insert into public.aircraft_operators (aircraft_id, user_id, granted_by)
  values (tests_keys.fid('ac5'), tests_keys.fid('oper'), tests_keys.fid('thomas'));
  ok := r1 ->> 'sqlstate' = 'P0001' and r2 ->> 'sqlstate' = 'P0002' and r3 ->> 'sqlstate' = 'P0002'
        and (select status::text from public.flight_logs where id = tests_keys.fid('log2')) = 'uploading';
  perform tests_keys.record('check', 'K37- after losing the aircraft: begin, finish, fail refused', ok,
    concat_ws(' | ', r1 ->> 'message', r2 ->> 'message', r3 ->> 'message'));
end $$;

-- =============================================================================
-- guard — flight_logs.upload_key_id
-- =============================================================================

-- K38 [guard-] a person (the upload page's role) can't set or change it; the
-- upload page's own insert still works
do $$
declare ok bool := true; d text := ''; v_flight uuid; v_log uuid;
begin
  perform tests_keys.impersonate(tests_keys.fid('oper'));
  begin
    insert into public.flights (aircraft_id, title, gps_private)
    values (tests_keys.fid('ac5'), 'web page flight', true) returning id into v_flight;
    insert into public.flight_logs (flight_id, object_path, checksum, size_bytes, status)
    values (v_flight, v_flight || '/web2.BIN', tests_keys.sum('web2'), 1, 'uploading')
    returning id into v_log;
    d := d || 'web insert ok; ';
  exception when others then ok := false; d := d || 'web insert ' || sqlstate || ': ' || sqlerrm || '; ';
  end;
  begin
    insert into public.flight_logs (flight_id, object_path, checksum, size_bytes, status, upload_key_id)
    values (v_flight, v_flight || '/web3.BIN', tests_keys.sum('web3'), 1, 'uploading', tests_keys.kid('oper1'));
    ok := false; d := d || 'insert with key ACCEPTED; ';
  exception when others then ok := ok and sqlstate = '42501'; d := d || sqlstate || ' ';
  end;
  begin
    update public.flight_logs set upload_key_id = tests_keys.kid('oper1') where id = v_log;
    ok := false; d := d || 'set key ACCEPTED; ';
  exception when others then ok := ok and sqlstate = '42501'; d := d || sqlstate || ' ';
  end;
  begin
    update public.flight_logs set upload_key_id = null where id = tests_keys.fid('log2');
    ok := false; d := d || 'clear key ACCEPTED; ';
  exception when others then ok := ok and sqlstate = '42501'; d := d || sqlstate || ' ';
  end;
  begin
    -- other columns of a key upload stay editable as before
    update public.flight_logs set error = null where id = tests_keys.fid('log2');
    d := d || 'other column ok';
  exception when others then ok := false; d := d || 'other column ' || sqlstate;
  end;
  perform tests_keys.unimpersonate();
  ok := ok and (select upload_key_id from public.flight_logs where id = tests_keys.fid('log2')) = tests_keys.kid('oper1');
  perform tests_keys.record('guard', 'K38- upload_key_id: authenticated insert/update denied (42501), web upload unaffected', ok, d);
end $$;

-- =============================================================================
-- grants — who may execute what
-- =============================================================================

-- K39 [grants] key functions: anon + authenticated; key making: authenticated;
-- helpers: nobody but the owner
do $$
declare ok bool := true; d text := ''; f text; r text;
begin
  foreach f in array array['public.key_whoami(text)', 'public.key_known_checksums(text,text[])',
      'public.key_begin_upload(text,uuid,text,text,bigint,timestamptz,text,text,uuid,text,boolean)',
      'public.key_finish_upload(text,uuid)', 'public.key_fail_upload(text,uuid,text)'] loop
    if not (has_function_privilege('anon', f, 'execute') and has_function_privilege('authenticated', f, 'execute')) then
      ok := false; d := d || f || ' not callable; ';
    end if;
    if has_function_privilege('service_role', f, 'execute') then
      ok := false; d := d || f || ' service_role; ';
    end if;
  end loop;
  foreach f in array array['public.create_upload_key(text,timestamptz)', 'public.revoke_upload_key(uuid)'] loop
    if has_function_privilege('anon', f, 'execute') or not has_function_privilege('authenticated', f, 'execute') then
      ok := false; d := d || f || ' wrong; ';
    end if;
  end loop;
  foreach f in array array['app.use_upload_key(text)', 'app.storage_upload_token(uuid,text,bigint,bigint)',
      'app.key_upload_unfinished(public.flight_logs,public.upload_keys)', 'app.base64url(bytea)',
      'public.tg_audit_upload_key()', 'public.tg_flight_log_upload_key_guard()'] loop
    foreach r in array array['anon', 'authenticated', 'service_role'] loop
      if has_function_privilege(r, f, 'execute') then
        ok := false; d := d || r || ' can run ' || f || '; ';
      end if;
    end loop;
  end loop;
  perform tests_keys.record('grants', 'K39 execute grants: key_* anon+authenticated, create/revoke authenticated, helpers nobody', ok, d);
end $$;

-- K40 [grants-] anon can't reach the helpers directly (no forged tokens)
do $$
declare ok bool; d text;
begin
  perform tests_keys.impersonate_anon();
  begin
    perform app.storage_upload_token(tests_keys.fid('oper'), 'flight-logs/x', 0, 9999999999);
    ok := false; d := 'storage_upload_token RAN';
  exception when others then ok := sqlstate = '42501'; d := sqlstate || ': ' || sqlerrm;
  end;
  begin
    perform app.use_upload_key(tests_keys.key('oper1'));
    ok := false; d := d || '; use_upload_key RAN';
  exception when others then ok := ok and sqlstate = '42501'; d := d || '; ' || sqlstate;
  end;
  perform tests_keys.unimpersonate();
  perform tests_keys.record('grants', 'K40- anon calling app.storage_upload_token / app.use_upload_key denied', ok, d);
end $$;

-- K41 [grants] every definer function pins search_path to ''
do $$
declare ok bool; d text;
begin
  select bool_and(p.prosecdef and p.proconfig = array['search_path=""']),
         string_agg(p.proname || '=' || p.prosecdef || coalesce(p.proconfig::text, '{}'), ' ')
    into ok, d
    from pg_proc p
   where p.oid in ('public.create_upload_key(text,timestamptz)'::regprocedure,
                   'public.revoke_upload_key(uuid)'::regprocedure,
                   'public.key_whoami(text)'::regprocedure,
                   'public.key_known_checksums(text,text[])'::regprocedure,
                   'public.key_begin_upload(text,uuid,text,text,bigint,timestamptz,text,text,uuid,text,boolean)'::regprocedure,
                   'public.key_finish_upload(text,uuid)'::regprocedure,
                   'public.key_fail_upload(text,uuid,text)'::regprocedure,
                   'public.tg_audit_upload_key()'::regprocedure);
  perform tests_keys.record('grants', 'K41 definer functions: SECURITY DEFINER with search_path ''''', ok, d);
end $$;

-- =============================================================================
-- Report, then clean up
-- =============================================================================
select tests_keys.cleanup();

select format('[%s] %s %s%s',
              case when ok then 'PASS' else 'FAIL' end, area, name,
              case when ok then '' else ' :: ' || coalesce(detail, '') end) as result
from tests_keys.results order by n;

select format('TOTAL=%s PASS=%s FAIL=%s',
              count(*), count(*) filter (where ok), count(*) filter (where not ok)) as summary
from tests_keys.results;

do $$
begin
  if exists (select 1 from tests_keys.results where not ok) then
    raise exception 'KEYS MATRIX: failures present (see rows above)';
  end if;
end $$;
