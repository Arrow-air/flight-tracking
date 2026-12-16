-- =============================================================================
-- Key matrix (v2.6 upload keys, migration 20261211130000_v26_upload_keys.sql;
-- v2.9 scopes and downloads, 20261211150000_v29_download_keys.sql; v3.0 flight
-- edits, 20261215220000_v30_edit_keys.sql)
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
--   scope   v2.9: upload and/or download; old keys stay upload-only; each
--           function takes only keys with its scope
--   list    key_list_logs: what the owner sees signed in, filters, paging
--   urls    key_download_urls: GPS-stripped for everyone's, raw only where
--           the owner may read raw; signed for one object, 10 minutes
--   params  key_log_params
--   trail   key_download_grants: every URL recorded, readable by the right
--           people, written by nobody else
--   edit    v3.0: key_update_flight sets title, notes, tags and pilot of
--           flights the owner can edit, nothing else; the pilot rule; limits;
--           key_flight_edits for admins; key_list_logs' tags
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
  ('sess',   '5e000000-0000-4000-8000-000000000001'),
  -- v2.9 downloads: two aircraft, a site, eight flights, nine logs
  ('acd1',   'ae000000-0000-4000-8000-0000000000d1'),  -- Quiver, active
  ('acd2',   'ae000000-0000-4000-8000-0000000000d2'),  -- Caribou, maintenance
  ('site',   '5e000000-0000-4000-8000-0000000000d1'),
  ('fd1', 'fd000000-0000-4000-8000-000000000001'), ('fd2', 'fd000000-0000-4000-8000-000000000002'),
  ('fd3', 'fd000000-0000-4000-8000-000000000003'), ('fd4', 'fd000000-0000-4000-8000-000000000004'),
  ('fd5', 'fd000000-0000-4000-8000-000000000005'), ('fd6', 'fd000000-0000-4000-8000-000000000006'),
  ('fd7', 'fd000000-0000-4000-8000-000000000007'), ('fd8', 'fd000000-0000-4000-8000-000000000008'),
  ('ld1', 'dd000000-0000-4000-8000-000000000001'), ('ld2', 'dd000000-0000-4000-8000-000000000002'),
  ('ld3', 'dd000000-0000-4000-8000-000000000003'), ('ld4', 'dd000000-0000-4000-8000-000000000004'),
  ('ld5', 'dd000000-0000-4000-8000-000000000005'), ('ld6', 'dd000000-0000-4000-8000-000000000006'),
  ('ld7', 'dd000000-0000-4000-8000-000000000007'), ('ld8', 'dd000000-0000-4000-8000-000000000008'),
  ('ld9', 'dd000000-0000-4000-8000-000000000009'),
  -- v3.0 edits: three aircraft, three people, four flights, a log
  ('ace1',   'ae000000-0000-4000-8000-0000000000e1'),  -- active: oper, ktw1, ktw2 operate it
  ('ace2',   'ae000000-0000-4000-8000-0000000000e2'),  -- active: julius operates it
  ('ace3',   'ae000000-0000-4000-8000-0000000000e3'),  -- retired: oper operates it
  ('ktw1',   '44444444-0000-4000-8000-000000000011'),  -- "Key Twin", operator of ace1
  ('ktw2',   '44444444-0000-4000-8000-000000000012'),  -- "Key Twin" too, operator of ace1
  ('kout',   '44444444-0000-4000-8000-000000000013'),  -- "Key Outsider", operates nothing
  ('fe1', 'fe000000-0000-4000-8000-000000000001'), ('fe2', 'fe000000-0000-4000-8000-000000000002'),
  ('fe3', 'fe000000-0000-4000-8000-000000000003'), ('fe4', 'fe000000-0000-4000-8000-000000000004'),
  ('le1', 'de000000-0000-4000-8000-000000000001');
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

-- v2.9: a key with chosen scopes, as the profile page makes one
create or replace function tests_keys.new_scoped_key(p_slot text, p_who text, p_scopes text[])
returns jsonb language plpgsql as $$
declare r jsonb; s text; m text; h text;
begin
  perform tests_keys.impersonate(tests_keys.fid(p_who));
  begin
    r := public.create_upload_key('kt ' || p_slot, now() + interval '1 year', p_scopes);
  exception when others then
    get stacked diagnostics s = returned_sqlstate, m = message_text, h = pg_exception_hint;
    r := tests_keys.err(s, m, h);
  end;
  perform tests_keys.unimpersonate();
  if r ? 'key' then
    insert into tests_keys.k (slot, key, id) values (p_slot, r ->> 'key', (r ->> 'id')::uuid);
  end if;
  return r;
end $$;

create or replace function tests_keys.list_logs(p_key text, p_filter jsonb default '{}',
                                                p_cursor text default null, p_limit int default 100)
returns jsonb language plpgsql as $$
declare r jsonb; s text; m text; h text;
begin
  perform tests_keys.impersonate_anon();
  begin
    r := public.key_list_logs(p_key, p_filter, p_cursor, p_limit);
  exception when others then
    get stacked diagnostics s = returned_sqlstate, m = message_text, h = pg_exception_hint;
    r := tests_keys.err(s, m, h);
  end;
  perform tests_keys.unimpersonate();
  return r;
end $$;

create or replace function tests_keys.urls(p_key text, p_ids uuid[], p_variant text default 'sanitized')
returns jsonb language plpgsql as $$
declare r jsonb; s text; m text; h text;
begin
  perform tests_keys.impersonate_anon();
  begin
    r := public.key_download_urls(p_key, p_ids, p_variant);
  exception when others then
    get stacked diagnostics s = returned_sqlstate, m = message_text, h = pg_exception_hint;
    r := tests_keys.err(s, m, h);
  end;
  perform tests_keys.unimpersonate();
  return r;
end $$;

create or replace function tests_keys.params(p_key text, p_ids uuid[])
returns jsonb language plpgsql as $$
declare r jsonb; s text; m text; h text;
begin
  perform tests_keys.impersonate_anon();
  begin
    r := public.key_log_params(p_key, p_ids);
  exception when others then
    get stacked diagnostics s = returned_sqlstate, m = message_text, h = pg_exception_hint;
    r := tests_keys.err(s, m, h);
  end;
  perform tests_keys.unimpersonate();
  return r;
end $$;

-- v3.0: key_update_flight, as an uploader or an agent calls it
create or replace function tests_keys.edit(p_key text, p_flight uuid, p_details jsonb)
returns jsonb language plpgsql as $$
declare r jsonb; s text; m text; h text;
begin
  perform tests_keys.impersonate_anon();
  begin
    r := public.key_update_flight(p_key, p_flight, p_details);
  exception when others then
    get stacked diagnostics s = returned_sqlstate, m = message_text, h = pg_exception_hint;
    r := tests_keys.err(s, m, h);
  end;
  perform tests_keys.unimpersonate();
  return r;
end $$;

-- The fixture names of the logs in a reply, in order ('ld2,ld3'), and with
-- what each got ('ld1=no_raw_access,ld2=ok').
create or replace function tests_keys.labels(p jsonb) returns text
language sql stable as $$
  select coalesce(string_agg(coalesce((select f.k from tests_keys.f f where f.id::text = e ->> 'log_id'), 'other'),
                             ',' order by n), '')
    from jsonb_array_elements(coalesce(p -> 'logs', '[]')) with ordinality x(e, n)
$$;
create or replace function tests_keys.outcomes(p jsonb) returns text
language sql stable as $$
  select coalesce(string_agg(coalesce((select f.k from tests_keys.f f where f.id::text = e ->> 'log_id'), 'other')
                             || '=' || coalesce(e ->> 'error', 'ok'), ',' order by n), '')
    from jsonb_array_elements(coalesce(p -> 'logs', '[]')) with ordinality x(e, n)
$$;

-- An object in either bucket, as storage leaves it
create or replace function tests_keys.put_obj(p_bucket text, p_path text, p_size bigint) returns void
language sql as $$
  insert into storage.objects (bucket_id, name, metadata)
  values (p_bucket, p_path, jsonb_build_object('size', p_size, 'mimetype', 'application/octet-stream'));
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
   where o.bucket_id in ('flight-logs', 'flight-logs-sanitized')
     and split_part(o.name, '/', 1) in (select f.id::text from public.flights f
                                         where f.aircraft_id = any (v_ac));
  delete from public.key_download_grants
   where key_id in (select id from public.upload_keys where name like 'kt %')
      or flight_id in (select f.id from public.flights f where f.aircraft_id = any (v_ac));
  delete from public.key_flight_edits
   where key_id in (select id from public.upload_keys where name like 'kt %')
      or flight_id in (select f.id from public.flights f where f.aircraft_id = any (v_ac));
  delete from public.flights where aircraft_id = any (v_ac);
  delete from public.tags where lower(name) like 'kt-%';
  delete from public.sites where name = 'Key matrix site';
  delete from public.aircraft_operators where aircraft_id = any (v_ac);
  delete from public.aircraft where id = any (v_ac);
  delete from public.upload_keys where name like 'kt %';
  delete from auth.users where id in (tests_keys.fid('kban'), tests_keys.fid('kdel'), tests_keys.fid('ktw1'),
                                     tests_keys.fid('ktw2'), tests_keys.fid('kout'));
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

-- K27 [begin-] without the JWT secret it says what's missing, and creates nothing.
-- Since Dec 14 2026 (20261214160000_jwt_secret_in_vault.sql) the secret comes
-- from Vault through app.jwt_secret(), never a setting: here that function
-- answers null for one call, in a block that's rolled back.
do $$
declare r jsonb; ok bool;
begin
  begin
    create or replace function app.jwt_secret() returns text
      language sql stable security definer set search_path = '' as $f$ select null::text $f$;
    r := tests_keys.begin_upload(tests_keys.key('oper1'), tests_keys.fid('ac1'), 'nosecret.bin',
           tests_keys.sum('nosecret'), 1);
    raise exception 'K27 undo';
  exception when others then
    if sqlerrm <> 'K27 undo' then
      r := tests_keys.err(sqlstate, sqlerrm, null);
    end if;
  end;
  ok := r ->> 'message' like '%jwt_secret in Vault%'
        and not exists (select 1 from public.flight_logs where checksum = tests_keys.sum('nosecret'))
        and coalesce(app.jwt_secret(), '') <> '';
  perform tests_keys.record('begin', 'K27- no JWT secret in Vault: error names it, nothing created', ok,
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
-- helpers: nobody but the owner. v2.9: one create_upload_key (the
-- two-argument one is gone, not left as an overload)
do $$
declare ok bool := true; d text := ''; f text; r text;
begin
  foreach f in array array['public.key_whoami(text)', 'public.key_known_checksums(text,text[])',
      'public.key_begin_upload(text,uuid,text,text,bigint,timestamptz,text,text,uuid,text,boolean)',
      'public.key_finish_upload(text,uuid)', 'public.key_fail_upload(text,uuid,text)',
      'public.key_list_logs(text,jsonb,text,integer)', 'public.key_download_urls(text,uuid[],text)',
      'public.key_log_params(text,uuid[])'] loop
    if not (has_function_privilege('anon', f, 'execute') and has_function_privilege('authenticated', f, 'execute')) then
      ok := false; d := d || f || ' not callable; ';
    end if;
    if has_function_privilege('service_role', f, 'execute') then
      ok := false; d := d || f || ' service_role; ';
    end if;
  end loop;
  foreach f in array array['public.create_upload_key(text,timestamptz,text[])', 'public.revoke_upload_key(uuid)'] loop
    if has_function_privilege('anon', f, 'execute') or not has_function_privilege('authenticated', f, 'execute') then
      ok := false; d := d || f || ' wrong; ';
    end if;
  end loop;
  if (select count(*) from pg_proc p where p.pronamespace = 'public'::regnamespace
                                       and p.proname = 'create_upload_key') <> 1 then
    ok := false; d := d || 'create_upload_key overloads; ';
  end if;
  foreach f in array array['app.use_upload_key(text)', 'app.storage_upload_token(uuid,text,bigint,bigint)',
      'app.key_upload_unfinished(public.flight_logs,public.upload_keys)', 'app.base64url(bytea)',
      'public.tg_audit_upload_key()', 'public.tg_flight_log_upload_key_guard()',
      'app.use_key(text,text)', 'app.key_can_read_raw(uuid,uuid)',
      'app.storage_download_token(text,bigint,bigint)', 'app.url_path(text)', 'app.log_file_name(text)',
      'app.key_filter_list(jsonb,text)', 'app.key_filter_time(jsonb,text)', 'app.key_log_ids(uuid[],integer)'] loop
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
  begin
    perform app.storage_download_token('flight-logs/x', 0, 9999999999);
    ok := false; d := d || '; storage_download_token RAN';
  exception when others then ok := ok and sqlstate = '42501'; d := d || '; ' || sqlstate;
  end;
  begin
    perform app.use_key(tests_keys.key('oper1'), null);
    ok := false; d := d || '; use_key RAN';
  exception when others then ok := ok and sqlstate = '42501'; d := d || '; ' || sqlstate;
  end;
  perform tests_keys.unimpersonate();
  perform tests_keys.record('grants', 'K40- anon calling app.storage_upload_token / storage_download_token / use_upload_key / use_key denied', ok, d);
end $$;

-- K41 [grants] every definer function pins search_path to ''
do $$
declare ok bool; d text;
begin
  select bool_and(p.prosecdef and p.proconfig = array['search_path=""']),
         string_agg(p.proname || '=' || p.prosecdef || coalesce(p.proconfig::text, '{}'), ' ')
    into ok, d
    from pg_proc p
   where p.oid in ('public.create_upload_key(text,timestamptz,text[])'::regprocedure,
                   'public.revoke_upload_key(uuid)'::regprocedure,
                   'public.key_whoami(text)'::regprocedure,
                   'public.key_known_checksums(text,text[])'::regprocedure,
                   'public.key_begin_upload(text,uuid,text,text,bigint,timestamptz,text,text,uuid,text,boolean)'::regprocedure,
                   'public.key_finish_upload(text,uuid)'::regprocedure,
                   'public.key_fail_upload(text,uuid,text)'::regprocedure,
                   'public.tg_audit_upload_key()'::regprocedure,
                   'public.key_list_logs(text,jsonb,text,integer)'::regprocedure,
                   'public.key_download_urls(text,uuid[],text)'::regprocedure,
                   'public.key_log_params(text,uuid[])'::regprocedure);
  perform tests_keys.record('grants', 'K41 definer functions: SECURITY DEFINER with search_path ''''', ok, d);
end $$;

-- =============================================================================
-- scope — v2.9: what each key may do
-- =============================================================================

-- K42 [scope+] keys are made with upload (the default), download or both,
-- upload first and each once; the v2.6 page's two-argument call still makes
-- an upload key
do $$
declare ok bool; r1 jsonb; r2 jsonb; r3 jsonb; r4 jsonb; d text;
begin
  r1 := tests_keys.new_scoped_key('dl_oper', 'oper', '{download}');
  r2 := tests_keys.new_scoped_key('both', 'oper', '{download,upload,download}');
  r3 := tests_keys.new_key('up_oper', 'oper');                   -- create_upload_key(name)
  perform tests_keys.impersonate(tests_keys.fid('oper'));
  r4 := public.create_upload_key('kt two-arg', now() + interval '1 day');  -- the v2.6 profile page
  perform tests_keys.unimpersonate();
  ok := r1 -> 'scopes' = '["download"]' and r2 -> 'scopes' = '["upload", "download"]'
        and r3 -> 'scopes' = '["upload"]' and r4 -> 'scopes' = '["upload"]'
        and (select scopes from public.upload_keys where id = tests_keys.kid('dl_oper')) = '{download}'
        and (select scopes from public.upload_keys where id = tests_keys.kid('both')) = '{upload,download}'
        and (select scopes from public.upload_keys where id = (r4 ->> 'id')::uuid) = '{upload}';
  d := concat_ws(' ', r1 -> 'scopes', r2 -> 'scopes', r3 -> 'scopes', r4 -> 'scopes');
  perform tests_keys.new_scoped_key('dl_julius', 'julius', '{download}');
  perform tests_keys.new_scoped_key('dl_thomas', 'thomas', '{download}');
  perform tests_keys.record('scope', 'K42+ scopes: {upload} by default, {download}, both (upload first, once); the two-argument call still works', ok, d);
end $$;

-- K43 [scope-] no scopes, unknown ones, a null among them, or another case:
-- refused, nothing stored
do $$
declare ok bool := true; d text := ''; r jsonb; n0 int; v text;
begin
  n0 := (select count(*) from public.upload_keys);
  foreach v in array array['{}', '{admin}', '{upload,admin}', '{upload,NULL}', '{Upload}', 'NULL'] loop
    r := tests_keys.new_scoped_key('bad', 'oper', case when v = 'NULL' then null else v::text[] end);
    ok := ok and r ->> 'sqlstate' = '22023';
    d := d || v || '=' || coalesce(r ->> 'sqlstate', 'ACCEPTED') || ' ';
  end loop;
  ok := ok and (select count(*) from public.upload_keys) = n0;
  perform tests_keys.record('scope', 'K43- empty, unknown, null or miscased scopes refused (22023), nothing stored', ok, d);
end $$;

-- K44 [scope] every key from before v2.9 (all the v2.6 tests' keys) is
-- {upload}, and the table itself refuses anything but a non-empty subset of
-- {upload, download}, even from its owner
do $$
declare ok bool; d text := ''; s text;
begin
  ok := (select bool_and(scopes = '{upload}') from public.upload_keys
          where name like 'kt %' and id not in (tests_keys.kid('dl_oper'), tests_keys.kid('both'),
                                                tests_keys.kid('dl_julius'), tests_keys.kid('dl_thomas')));
  foreach s in array array['{}', '{upload,admin}', '{download,NULL}', '{upload,download,upload}'] loop
    begin
      update public.upload_keys set scopes = s::text[] where id = tests_keys.kid('up_oper');
      ok := false; d := d || s || ' STORED; ';
    exception when check_violation then d := d || s || ' 23514; ';
    end;
  end loop;
  ok := ok and (select scopes from public.upload_keys where id = tests_keys.kid('up_oper')) = '{upload}';
  perform tests_keys.record('scope', 'K44 old keys are {upload}; the check constraint refuses empty/unknown/null/too many scopes', ok, d);
end $$;

-- K45 [scope+] key_whoami takes a key of any scope and says which
do $$
declare ok bool; a jsonb; b jsonb; c jsonb;
begin
  a := tests_keys.whoami(tests_keys.key('up_oper'));
  b := tests_keys.whoami(tests_keys.key('dl_oper'));
  c := tests_keys.whoami(tests_keys.key('both'));
  ok := a -> 'key' -> 'scopes' = '["upload"]' and b -> 'key' -> 'scopes' = '["download"]'
        and c -> 'key' -> 'scopes' = '["upload", "download"]'
        and (b -> 'owner' ->> 'id')::uuid = tests_keys.fid('oper')
        and a -> 'aircraft' = b -> 'aircraft' and b -> 'aircraft' = c -> 'aircraft';
  perform tests_keys.record('scope', 'K45+ key_whoami for upload, download and both keys, with their scopes', ok,
    concat_ws(' | ', a -> 'key', b -> 'key', c -> 'key'));
end $$;

-- K46 [scope-] an upload-only key can't download: list, URLs and params are
-- refused like a bad key (28000, same words) with a hint naming download;
-- nothing is granted and the refusal doesn't count as use
do $$
declare ok bool := true; d text := ''; r jsonb; n0 int; t0 timestamptz := now() - interval '2 hours';
begin
  n0 := (select count(*) from public.key_download_grants);
  update public.upload_keys set last_used_at = t0 where id = tests_keys.kid('up_oper');
  foreach r in array array[
      tests_keys.list_logs(tests_keys.key('up_oper')),
      tests_keys.urls(tests_keys.key('up_oper'), array[tests_keys.fid('ld2')], 'sanitized'),
      tests_keys.urls(tests_keys.key('up_oper'), array[tests_keys.fid('ld2')], 'raw'),
      tests_keys.params(tests_keys.key('up_oper'), array[tests_keys.fid('ld2')])] loop
    ok := ok and r ->> 'sqlstate' = '28000' and r ->> 'message' = 'upload key not accepted'
             and r ->> 'hint' like 'This key can''t download logs (its scopes: upload)%';
    d := d || coalesce(r ->> 'sqlstate', 'ACCEPTED') || ' ';
  end loop;
  ok := ok and (select count(*) from public.key_download_grants) = n0
           and (select last_used_at from public.upload_keys where id = tests_keys.kid('up_oper')) = t0;
  perform tests_keys.record('scope', 'K46- upload-only key: list/urls/params refused 28000 with a download hint; nothing granted, not counted as use', ok,
    d || coalesce(r ->> 'hint', ''));
end $$;

-- K47 [scope-] a download-only key can't upload: every upload step is refused
-- the same way, with a hint naming upload, and nothing is created
do $$
declare ok bool := true; d text := ''; r jsonb; v_log uuid;
begin
  -- an unfinished upload started with oper's upload key, for finish and fail
  r := tests_keys.begin_upload(tests_keys.key('up_oper'), tests_keys.fid('ac5'), 'k47.bin', tests_keys.sum('k47'), 10);
  v_log := (r ->> 'log_id')::uuid;
  foreach r in array array[
      tests_keys.known(tests_keys.key('dl_oper'), array[tests_keys.sum('k47b')]),
      tests_keys.begin_upload(tests_keys.key('dl_oper'), tests_keys.fid('ac1'), 'k47b.bin', tests_keys.sum('k47b'), 10),
      tests_keys.finish(tests_keys.key('dl_oper'), v_log),
      tests_keys.fail(tests_keys.key('dl_oper'), v_log, 'x')] loop
    ok := ok and r ->> 'sqlstate' = '28000' and r ->> 'message' = 'upload key not accepted'
             and r ->> 'hint' like 'This key can''t upload logs (its scopes: download)%';
    d := d || coalesce(r ->> 'sqlstate', 'ACCEPTED') || ' ';
  end loop;
  ok := ok and v_log is not null
           and not exists (select 1 from public.flight_logs where checksum = tests_keys.sum('k47b'))
           and (select status::text from public.flight_logs where id = v_log) = 'uploading';
  perform tests_keys.record('scope', 'K47- download-only key: known/begin/finish/fail refused 28000 with an upload hint; nothing created', ok,
    d || coalesce(r ->> 'hint', ''));
end $$;

-- K48 [scope+] a key with both scopes uploads and downloads
do $$
declare ok bool; r1 jsonb; r2 jsonb;
begin
  r1 := tests_keys.begin_upload(tests_keys.key('both'), tests_keys.fid('ac5'), 'k48.bin', tests_keys.sum('k48'), 10);
  r2 := tests_keys.list_logs(tests_keys.key('both'), '{"flights": ["00000000-0000-4000-8000-000000000000"]}');
  ok := r1 ? 'log_id' and r2 -> 'logs' = '[]'::jsonb;
  perform tests_keys.record('scope', 'K48+ a key with upload and download does both', ok,
    coalesce(r1 ->> 'sqlstate', 'begin ok') || ' ' || coalesce(r2 ->> 'sqlstate', 'list ok'));
end $$;

-- K49 [check+] the caller is back after every download function, done or
-- refused, and a call batched after one runs as the caller (as K12/K12b)
do $$
declare ok bool := true; d text := ''; u uuid; batched jsonb;
begin
  perform tests_keys.impersonate(tests_keys.fid('julius'));
  perform public.key_list_logs(tests_keys.key('dl_oper'), '{}');
  u := auth.uid(); ok := ok and u = tests_keys.fid('julius'); d := d || 'list->' || coalesce(u::text, 'NULL');
  perform public.key_download_urls(tests_keys.key('dl_oper'), array[gen_random_uuid()], 'raw');
  u := auth.uid(); ok := ok and u = tests_keys.fid('julius'); d := d || ' urls->' || coalesce(u::text, 'NULL');
  perform public.key_log_params(tests_keys.key('dl_oper'), array[gen_random_uuid()]);
  u := auth.uid(); ok := ok and u = tests_keys.fid('julius'); d := d || ' params->' || coalesce(u::text, 'NULL');
  begin
    perform public.key_download_urls(tests_keys.key('dl_oper'), array[gen_random_uuid()], 'gps');
  exception when others then null;
  end;
  u := auth.uid(); ok := ok and u = tests_keys.fid('julius'); d := d || ' refused urls->' || coalesce(u::text, 'NULL');
  begin
    perform public.key_list_logs(tests_keys.key('up_oper'), '{}');
  exception when others then null;
  end;
  u := auth.uid(); ok := ok and u = tests_keys.fid('julius'); d := d || ' refused list->' || coalesce(u::text, 'NULL');
  perform public.key_list_logs(tests_keys.key('dl_oper'), '{}');
  batched := public.create_upload_key('kt batched2', null, '{download}');
  perform tests_keys.unimpersonate();
  ok := ok and (select user_id from public.upload_keys where id = (batched ->> 'id')::uuid) = tests_keys.fid('julius');
  perform tests_keys.impersonate_anon();
  perform public.key_list_logs(tests_keys.key('dl_oper'), '{}');
  u := auth.uid(); ok := ok and u is null; d := d || ' anon->' || coalesce(u::text, 'NULL');
  perform tests_keys.unimpersonate();
  perform tests_keys.record('check', 'K49+ caller back after key_list_logs / key_download_urls / key_log_params, done or refused; batched call is the caller''s', ok, d);
end $$;

-- =============================================================================
-- Download fixtures (as postgres): nine logs on two aircraft, each a case of
-- who may read what
--   log flight aircraft  made by  pilot  private uploaded by  status   raw  GPS-stripped
--   ld1 fd1    acd1      thomas   -      yes     thomas       parsed   yes  yes
--   ld2 fd2    acd1      thomas   -      no      thomas       parsed   yes  yes
--   ld3 fd3    acd1      oper     -      yes     oper         parsed   yes  yes
--   ld4 fd4    acd2      thomas   oper   yes     thomas       parsed   yes  yes
--   ld5 fd5    acd2      thomas   -      yes     oper         parsed   yes  yes
--   ld6 fd5    acd2      thomas   -      yes     julius       parsed   yes  yes
--   ld7 fd6    acd2      julius   -      yes     julius       parsing  yes  no
--   ld8 fd7    acd1      thomas   -      no      thomas       parsed   yes  no (path null)
--   ld9 fd8    acd1      oper     -      yes     oper         error    no   no
-- fd7 has no start time (it sorts by when it was made: now, the newest).
-- ld6 is the narrow case: oper uploaded ld5 on the same private flight, so
-- app.can_view_raw_gps(fd5) is true for oper, but storage lets oper read
-- only the raw log oper uploaded.
-- =============================================================================
insert into public.sites (id, name, created_by)
values (tests_keys.fid('site'), 'Key matrix site', tests_keys.fid('thomas'));

insert into public.aircraft (id, serial, name, type_id, status, created_by)
values
  (tests_keys.fid('acd1'), 'KEY-ACD1', 'Download test 1', tests_keys.fid('quiver'), 'active', tests_keys.fid('thomas')),
  (tests_keys.fid('acd2'), 'KEY-ACD2', null, (select id from public.aircraft_types where name = 'Caribou'),
   'maintenance', tests_keys.fid('thomas'));

insert into public.flights (id, aircraft_id, title, notes, created_by, pilot_id, site_id, gps_private, started_at)
select tests_keys.fid(fl), tests_keys.fid(ac), 'dl ' || right(fl, 1), notes, tests_keys.fid(made),
       tests_keys.fid(pilot), case when site then tests_keys.fid('site') end, priv, started::timestamptz
  from (values
    ('fd1', 'acd1', null,    'thomas', null,   false, true,  '2026-12-01 10:00Z'),
    ('fd2', 'acd1', 'gusty', 'thomas', null,   true,  false, '2026-12-02 10:00Z'),
    ('fd3', 'acd1', null,    'oper',   null,   false, true,  '2026-12-03 10:00Z'),
    ('fd4', 'acd2', null,    'thomas', 'oper', false, true,  '2026-12-04 10:00Z'),
    ('fd5', 'acd2', null,    'thomas', null,   false, true,  '2026-12-05 10:00Z'),
    ('fd6', 'acd2', null,    'julius', null,   false, true,  '2026-12-06 10:00Z'),
    ('fd7', 'acd1', null,    'thomas', null,   false, false, null),
    ('fd8', 'acd1', null,    'oper',   null,   false, true,  '2026-11-20 10:00Z')
  ) v(fl, ac, notes, made, pilot, site, priv, started);

insert into public.flight_logs (id, flight_id, object_path, sanitized_path, checksum, size_bytes,
                                uploaded_by, uploaded_at, status, fc_uid, fc_board)
select tests_keys.fid('ld' || n), tests_keys.fid(fl),
       tests_keys.fid(fl) || '/' || left(tests_keys.sum('dl' || n), 12) || '_0000000' || n || '.BIN',
       case when san then tests_keys.fid(fl) || '/' || left(tests_keys.sum('dl' || n), 12) || '_0000000' || n || '.BIN' end,
       tests_keys.sum('dl' || n), 1000 * n, tests_keys.fid(up), up_at::timestamptz,
       st::public.flight_log_status, fc, case when fc is not null then 'Pixhawk6C' end
  from (values
    (1, 'fd1', true,  'thomas', '2026-12-01 12:00Z', 'parsed',  'DDDD0001 DDDD0001 DDDD0001'),
    (2, 'fd2', true,  'thomas', '2026-12-02 12:00Z', 'parsed',  'DDDD0001 DDDD0001 DDDD0001'),
    (3, 'fd3', true,  'oper',   '2026-12-03 12:00Z', 'parsed',  'DDDD0001 DDDD0001 DDDD0001'),
    (4, 'fd4', true,  'thomas', '2026-12-04 12:00Z', 'parsed',  'DDDD0002 DDDD0002 DDDD0002'),
    (5, 'fd5', true,  'oper',   '2026-12-05 12:00Z', 'parsed',  'DDDD0002 DDDD0002 DDDD0002'),
    (6, 'fd5', true,  'julius', '2026-12-05 12:30Z', 'parsed',  'DDDD0002 DDDD0002 DDDD0002'),
    (7, 'fd6', false, 'julius', '2026-12-06 12:00Z', 'parsing', null),
    (8, 'fd7', false, 'thomas', '2026-12-08 12:00Z', 'parsed',  'DDDD0001 DDDD0001 DDDD0001'),
    (9, 'fd8', false, 'oper',   '2026-11-20 12:00Z', 'error',   null)
  ) v(n, fl, san, up, up_at, st, fc);

-- raw objects (a byte more than size_bytes, so a size from storage shows),
-- GPS-stripped copies
select tests_keys.put_obj('flight-logs', fl.object_path, fl.size_bytes + 1)
  from public.flight_logs fl where fl.id in (select id from tests_keys.f where k in ('ld1','ld2','ld3','ld4','ld5','ld6','ld7','ld8'));
select tests_keys.put_obj('flight-logs-sanitized', fl.sanitized_path, fl.size_bytes * 9 / 10)
  from public.flight_logs fl where fl.id in (select id from tests_keys.f where k like 'ld%') and fl.sanitized_path is not null;

insert into public.flight_log_summary (log_id, duration_s, battery, health)
values (tests_keys.fid('ld2'), 61.5, '{"mah_used": 1200.5, "volt_min": 22.1, "sag_v": 1.2, "cells": 6, "volt_start": 25.1}',
        '{"score": 88, "grade": "B", "checks": []}');
insert into public.param_snapshots (log_id, params)
values (tests_keys.fid('ld2'), '{"ATC_RAT_RLL_P": 0.135, "INS_GYRO_FILTER": 20}'),
       (tests_keys.fid('ld4'), '{"ATC_RAT_RLL_P": 0.12}');

-- =============================================================================
-- list — key_list_logs
-- =============================================================================

-- K50 [list+] parsed logs by default, newest flight first (no start time:
-- when the flight was made)
do $$
declare ok bool; r jsonb;
begin
  r := tests_keys.list_logs(tests_keys.key('dl_oper'), '{"aircraft": ["KEY-ACD1", "KEY-ACD2"]}');
  ok := tests_keys.labels(r) = 'ld8,ld6,ld5,ld4,ld3,ld2,ld1' and jsonb_typeof(r -> 'next_cursor') = 'null';
  perform tests_keys.record('list', 'K50+ default: parsed logs only, newest flight first, no next page', ok,
    tests_keys.labels(r) || ' ' || coalesce(r ->> 'sqlstate', '') || coalesce(r ->> 'message', ''));
end $$;

-- K51 [list+] what each log says, and nothing else (no object paths, no tokens)
do $$
declare ok bool; r jsonb; e jsonb; e4 jsonb; keys text[];
begin
  r := tests_keys.list_logs(tests_keys.key('dl_oper'), '{"aircraft": ["KEY-ACD1", "KEY-ACD2"]}');
  e := (select x from jsonb_array_elements(r -> 'logs') x where x ->> 'log_id' = tests_keys.fid('ld2')::text);
  e4 := (select x from jsonb_array_elements(r -> 'logs') x where x ->> 'log_id' = tests_keys.fid('ld4')::text);
  keys := array(select k from jsonb_object_keys(e) k order by k);
  ok := e -> 'aircraft' = jsonb_build_object('id', tests_keys.fid('acd1'), 'serial', 'KEY-ACD1',
                                            'name', 'Download test 1', 'type', 'Quiver', 'status', 'active')
        and e4 -> 'aircraft' ->> 'type' = 'Caribou' and e4 -> 'aircraft' ->> 'status' = 'maintenance'
        and e ->> 'flight_id' = tests_keys.fid('fd2')::text
        and (e ->> 'started_at')::timestamptz = '2026-12-02 10:00Z'
        and (e ->> 'uploaded_at')::timestamptz = '2026-12-02 12:00Z'
        and e ->> 'title' = 'dl 2' and e ->> 'notes' = 'gusty'
        and jsonb_typeof(e -> 'pilot') = 'null' and e4 ->> 'pilot' = 'Operator Test'
        and e ->> 'site' = 'Key matrix site'
        and (e ->> 'duration_s')::numeric = 61.5
        and e -> 'battery' = '{"mah_used": 1200.5, "volt_min": 22.1, "sag_v": 1.2}'
        and (e ->> 'health_score')::numeric = 88
        and jsonb_typeof(e4 -> 'battery') = 'null' and jsonb_typeof(e4 -> 'health_score') = 'null'
        and e ->> 'fc_uid' = 'DDDD0001 DDDD0001 DDDD0001' and e ->> 'fc_board' = 'Pixhawk6C'
        and e ->> 'file_name' = '00000002.BIN' and e ->> 'status' = 'parsed'
        and (e ->> 'gps_private')::bool = false
        and (e ->> 'raw_size')::bigint = 2001 and e ->> 'raw_sha256' = tests_keys.sum('dl2')
        and (e ->> 'sanitized')::bool and (e ->> 'sanitized_size')::bigint = 1800
        and (e ->> 'can_raw')::bool
        and e -> 'tags' = '[]'::jsonb
        and keys = '{aircraft,battery,can_raw,duration_s,fc_board,fc_uid,file_name,flight_id,gps_private,health_score,log_id,notes,pilot,raw_sha256,raw_size,sanitized,sanitized_size,site,started_at,status,tags,title,uploaded_at}'
        and r::text !~ '(token|object_path|sanitized_path|/storage/)';
  perform tests_keys.record('list', 'K51+ per log: flight, aircraft, pilot, site, tags, summary basics, FC, file, sizes, sha256, can_raw; no paths', ok,
    coalesce(e::text, r::text));
end $$;

-- K52 [list+] every filter, alone and together
do $$
declare ok bool := true; d text := ''; f jsonb; want text; got text;
begin
  for f, want in
    select x.f::jsonb, x.want from (values
      ('{"aircraft": "ae000000-0000-4000-8000-0000000000d1"}', 'ld8,ld3,ld2,ld1'),
      ('{"aircraft": ["key-acd2"]}', 'ld6,ld5,ld4'),
      ('{"aircraft": ["KEY-ACD1", "KEY-ACD2"], "types": "caribou"}', 'ld6,ld5,ld4'),
      ('{"aircraft": ["KEY-ACD1", "KEY-ACD2"], "started_from": "2026-12-03T00:00:00Z", "started_to": "2026-12-05T00:00:00Z"}', 'ld4,ld3'),
      ('{"aircraft": ["KEY-ACD1", "KEY-ACD2"], "started_from": "2026-12-04T04:00:00-06:00"}', 'ld6,ld5,ld4'),
      ('{"aircraft": ["KEY-ACD1", "KEY-ACD2"], "uploaded_since": "2026-12-05T12:15:00Z"}', 'ld8,ld6'),
      ('{"fc_uid": " dddd0002  DDDD0002 dddd0002 "}', 'ld6,ld5,ld4'),
      ('{"fc_uid": ["DDDD0001 DDDD0001 DDDD0001"], "started_to": "2026-12-02T23:00:00Z"}', 'ld2,ld1'),
      ('{"flights": ["fd000000-0000-4000-8000-000000000005"]}', 'ld6,ld5'),
      ('{"aircraft": ["KEY-ACD1", "KEY-ACD2"], "status": "any"}', 'ld8,ld7,ld6,ld5,ld4,ld3,ld2,ld1,ld9'),
      ('{"aircraft": ["KEY-ACD1", "KEY-ACD2"], "status": ["parsing", "error"]}', 'ld7,ld9'),
      ('{"aircraft": "KEY-ACD1", "types": "Caribou"}', '')
    ) x(f, want)
  loop
    got := tests_keys.labels(tests_keys.list_logs(tests_keys.key('dl_oper'), f, null, 500));
    if got is distinct from want then
      ok := false; d := d || f::text || ' -> ' || got || ' (want ' || want || '); ';
    end if;
  end loop;
  perform tests_keys.record('list', 'K52+ filters: aircraft (id, serial any case), types, start window, uploaded_since, fc_uid (normalized), flights, status', ok, d);
end $$;

-- K53 [list+] keyset paging: every log once, in order, then no cursor
do $$
declare ok bool; r jsonb; c text; pages text := ''; i int := 0; r6 jsonb; r7 jsonb;
begin
  loop
    r := tests_keys.list_logs(tests_keys.key('dl_oper'), '{"aircraft": ["KEY-ACD1", "KEY-ACD2"]}', c, 2);
    pages := pages || '|' || tests_keys.labels(r);
    c := r ->> 'next_cursor';
    i := i + 1;
    exit when c is null or i > 10;
  end loop;
  r6 := tests_keys.list_logs(tests_keys.key('dl_oper'), '{"aircraft": ["KEY-ACD1", "KEY-ACD2"]}', null, 6);
  r7 := tests_keys.list_logs(tests_keys.key('dl_oper'), '{"aircraft": ["KEY-ACD1", "KEY-ACD2"]}', null, 7);
  ok := pages = '|ld8,ld6|ld5,ld4|ld3,ld2|ld1'
        and jsonb_typeof(r6 -> 'next_cursor') = 'string' and jsonb_typeof(r7 -> 'next_cursor') = 'null'
        and tests_keys.labels(tests_keys.list_logs(tests_keys.key('dl_oper'), '{"aircraft": ["KEY-ACD1", "KEY-ACD2"]}',
                                                   r6 ->> 'next_cursor', 6)) = 'ld1';
  perform tests_keys.record('list', 'K53+ cursor paging (2 a page; 6 leaves a cursor, 7 of 7 none)', ok, pages);
end $$;

-- K54 [list-] malformed requests are refused (22023), never an empty page
do $$
declare ok bool := true; d text := ''; f jsonb; lim int; cur text; r jsonb;
begin
  for f, cur, lim in
    select x.f::jsonb, x.cur, x.lim from (values
      ('{"aircraf": "KEY-ACD1"}', null, 100),
      ('{"aircraft": "NOPE-1"}', null, 100),
      ('{"aircraft": ["KEY-ACD1", "NOPE-2"]}', null, 100),
      ('{"types": "Zeppelin"}', null, 100),
      ('{"started_from": "last tuesday"}', null, 100),
      ('{"uploaded_since": 5}', null, 100),
      ('{"fc_uid": "003D004A"}', null, 100),
      ('{"flights": ["fd5"]}', null, 100),
      ('{"status": "done"}', null, 100),
      ('{"aircraft": []}', null, 100),
      ('{"aircraft": [1]}', null, 100),
      ('[]', null, 100),
      ('"x"', null, 100),
      ('{}', null, 0),
      ('{}', null, 501),
      ('{}', 'garbage', 100),
      ('{}', 'bm90LWEtY3Vyc29y', 100)
    ) x(f, cur, lim)
  loop
    r := tests_keys.list_logs(tests_keys.key('dl_oper'), f, cur, lim);
    if r ->> 'sqlstate' is distinct from '22023' then
      ok := false; d := d || f::text || '/' || coalesce(cur, '') || '/' || lim || ' -> ' || left(r::text, 80) || '; ';
    end if;
  end loop;
  r := tests_keys.list_logs(tests_keys.key('dl_oper'), '{"aircraft": "NOPE-1"}');
  ok := ok and r ->> 'message' = 'no aircraft NOPE-1';
  r := tests_keys.list_logs(tests_keys.key('dl_oper'), '{"aircraf": "x"}');
  ok := ok and r ->> 'message' like 'no filter called aircraf:%';
  r := tests_keys.list_logs(tests_keys.key('dl_oper'), null, null, null);
  ok := ok and r ? 'logs';
  perform tests_keys.record('list', 'K54- unknown filter/aircraft/type, bad time/FC/id/status/list/limit/cursor: 22023 (null filter = none)', ok, d);
end $$;

-- K55 [list] a key lists what its owner sees signed in, and says can_raw
-- exactly where storage would let its owner read the raw object
do $$
declare ok bool := true; d text := ''; who text; r jsonb; k_ids text; k_raw text; s_ids text; s_raw text;
begin
  foreach who in array array['oper', 'julius', 'thomas'] loop
    r := tests_keys.list_logs(tests_keys.key('dl_' || who), '{"aircraft": ["KEY-ACD1", "KEY-ACD2"], "status": "any"}', null, 500);
    select string_agg(x ->> 'log_id', ',' order by x ->> 'log_id'),
           string_agg(x ->> 'log_id', ',' order by x ->> 'log_id')
             filter (where (x ->> 'can_raw')::bool and x ->> 'raw_size' is not null)
      into k_ids, k_raw
      from jsonb_array_elements(r -> 'logs') x;
    perform tests_keys.impersonate(tests_keys.fid(who));
    select string_agg(fl.id::text, ',' order by fl.id::text) into s_ids
      from public.flight_logs fl join public.flights f on f.id = fl.flight_id
     where f.aircraft_id in (tests_keys.fid('acd1'), tests_keys.fid('acd2'));
    select string_agg(fl.id::text, ',' order by fl.id::text) into s_raw
      from public.flight_logs fl
      join storage.objects o on o.bucket_id = 'flight-logs' and o.name = fl.object_path
      join public.flights f on f.id = fl.flight_id
     where f.aircraft_id in (tests_keys.fid('acd1'), tests_keys.fid('acd2'));
    perform tests_keys.unimpersonate();
    if k_ids is distinct from s_ids or k_raw is distinct from s_raw then
      ok := false;
    end if;
    d := d || who || ': ' || (select count(*) from unnest(string_to_array(k_ids, ','))) || ' logs, raw '
           || coalesce((select string_agg(f.k, ',' order by f.k) from tests_keys.f f
                         where f.id::text = any (string_to_array(k_raw, ','))), '-')
           || case when k_raw is distinct from s_raw then ' (storage: ' || coalesce(s_raw, '-') || ')' else '' end || '; ';
  end loop;
  ok := ok and d like 'oper: 9 logs, raw ld2,ld3,ld4,ld5,ld8;%'
           and d like '%julius: 9 logs, raw ld2,ld6,ld7,ld8;%'
           and d like '%thomas: 9 logs, raw ld1,ld2,ld3,ld4,ld5,ld6,ld7,ld8;%';
  perform tests_keys.record('list', 'K55 the list = what RLS shows the owner; can_raw = the raw objects storage lets the owner read', ok, d);
end $$;

-- =============================================================================
-- urls — key_download_urls
-- =============================================================================

-- K56 [urls+] a member's key gets the GPS-stripped copy of everyone's parsed
-- logs, and says why for the rest
do $$
declare ok bool; r jsonb; e jsonb; v_ids uuid[];
begin
  v_ids := array(select tests_keys.fid('ld' || i) from generate_series(1, 9) i);
  r := tests_keys.urls(tests_keys.key('dl_oper'), v_ids, 'sanitized');
  e := (select x from jsonb_array_elements(r -> 'logs') x where x ->> 'log_id' = tests_keys.fid('ld1')::text);
  ok := tests_keys.outcomes(r) = 'ld1=ok,ld2=ok,ld3=ok,ld4=ok,ld5=ok,ld6=ok,ld7=not_parsed,ld8=no_sanitized_copy,ld9=not_parsed'
        and r ->> 'variant' = 'sanitized'
        and e ->> 'path' like '/storage/v1/object/sign/flight-logs-sanitized/' || tests_keys.fid('fd1') || '/'
                              || left(tests_keys.sum('dl1'), 12) || '_00000001.BIN?token=eyJ%'
        and (e ->> 'size')::bigint = 900 and jsonb_typeof(e -> 'sha256') = 'null'
        and (e ->> 'expires_in')::int = 600
        and (e ->> 'expires_at')::timestamptz between now() + interval '599 seconds' and now() + interval '601 seconds'
        and e ->> 'file_name' = '00000001.BIN' and e ->> 'flight_id' = tests_keys.fid('fd1')::text
        and e ->> 'variant' = 'sanitized'
        and (select x ->> 'message' from jsonb_array_elements(r -> 'logs') x
              where x ->> 'log_id' = tests_keys.fid('ld7')::text) = 'no GPS-stripped copy yet: the log is parsing, not parsed';
  perform tests_keys.record('urls', 'K56+ member key, GPS-stripped: everyone''s parsed logs; not_parsed / no_sanitized_copy for the rest', ok,
    tests_keys.outcomes(r) || ' ' || coalesce(e::text, r::text));
end $$;

-- K57 [urls+] raw: a member's key only where the member may read raw (flight
-- not private, or theirs: made, piloted, or this log uploaded by them); an
-- admin's everywhere; with the sha256 to check the bytes against
do $$
declare ok bool; ro jsonb; rj jsonb; rt jsonb; e jsonb; v_ids uuid[];
begin
  v_ids := array(select tests_keys.fid('ld' || i) from generate_series(1, 9) i);
  ro := tests_keys.urls(tests_keys.key('dl_oper'), v_ids, 'raw');
  rj := tests_keys.urls(tests_keys.key('dl_julius'), v_ids, 'raw');
  rt := tests_keys.urls(tests_keys.key('dl_thomas'), v_ids, 'raw');
  e := (select x from jsonb_array_elements(ro -> 'logs') x where x ->> 'log_id' = tests_keys.fid('ld3')::text);
  ok := tests_keys.outcomes(ro) = 'ld1=no_raw_access,ld2=ok,ld3=ok,ld4=ok,ld5=ok,ld6=no_raw_access,ld7=no_raw_access,ld8=ok,ld9=not_in_storage'
        and tests_keys.outcomes(rj) = 'ld1=no_raw_access,ld2=ok,ld3=no_raw_access,ld4=no_raw_access,ld5=no_raw_access,ld6=ok,ld7=ok,ld8=ok,ld9=no_raw_access'
        and tests_keys.outcomes(rt) = 'ld1=ok,ld2=ok,ld3=ok,ld4=ok,ld5=ok,ld6=ok,ld7=ok,ld8=ok,ld9=not_in_storage'
        and e ->> 'path' like '/storage/v1/object/sign/flight-logs/' || tests_keys.fid('fd3') || '/'
                              || left(tests_keys.sum('dl3'), 12) || '_00000003.BIN?token=eyJ%'
        and e ->> 'sha256' = tests_keys.sum('dl3') and (e ->> 'size')::bigint = 3001 and e ->> 'variant' = 'raw';
  perform tests_keys.record('urls', 'K57+ raw: member only non-private and own (made/piloted/uploaded this log), admin everywhere, sha256 given', ok,
    'oper ' || tests_keys.outcomes(ro) || ' | julius ' || tests_keys.outcomes(rj) || ' | thomas ' || tests_keys.outcomes(rt));
end $$;

-- K58 [urls] every URL given is recorded: key, owner, log, flight, variant,
-- when, and when it expires; nothing for the refusals
do $$
declare ok bool; d text;
begin
  select string_agg(format('%s:%s:%s', u.slot, g.variant, f.k), ',' order by u.slot, g.variant, f.k)
    into d
    from public.key_download_grants g
    join tests_keys.k u on u.id = g.key_id
    join tests_keys.f f on f.id = g.log_id
   where u.slot in ('dl_oper', 'dl_julius', 'dl_thomas');
  ok := d = 'dl_julius:raw:ld2,dl_julius:raw:ld6,dl_julius:raw:ld7,dl_julius:raw:ld8,'
          || 'dl_oper:raw:ld2,dl_oper:raw:ld3,dl_oper:raw:ld4,dl_oper:raw:ld5,dl_oper:raw:ld8,'
          || 'dl_oper:sanitized:ld1,dl_oper:sanitized:ld2,dl_oper:sanitized:ld3,dl_oper:sanitized:ld4,'
          || 'dl_oper:sanitized:ld5,dl_oper:sanitized:ld6,'
          || 'dl_thomas:raw:ld1,dl_thomas:raw:ld2,dl_thomas:raw:ld3,dl_thomas:raw:ld4,dl_thomas:raw:ld5,'
          || 'dl_thomas:raw:ld6,dl_thomas:raw:ld7,dl_thomas:raw:ld8'
        and not exists (
          select 1 from public.key_download_grants g join tests_keys.k u on u.id = g.key_id
            join public.upload_keys uk on uk.id = g.key_id
            join public.flight_logs fl on fl.id = g.log_id
           where u.slot in ('dl_oper', 'dl_julius', 'dl_thomas')
             and (g.user_id <> uk.user_id or g.flight_id <> fl.flight_id
                  -- the token's exp: whole seconds, 600 after its iat
                  or extract(epoch from g.expires_at - g.granted_at) not between 599 and 600
                  or g.granted_at < now() - interval '10 minutes'));
  perform tests_keys.record('urls', 'K58 one grant per URL given (key, owner, log, flight, variant, 10 min), none for refusals', ok, d);
end $$;

-- K59 [urls] the token: HS256 with the project secret over exactly
-- {url: '<bucket>/<path>', scope: 'download', iat, exp}, 10 minutes; no user
-- in it. Paths are percent-encoded in the URL, and the token keeps the name
do $$
declare ok bool; r jsonb; e jsonb; tok text; claims jsonb; v_path text;
begin
  r := tests_keys.urls(tests_keys.key('dl_oper'), array[tests_keys.fid('ld2')], 'raw');
  e := r -> 'logs' -> 0;
  tok := split_part(e ->> 'path', '?token=', 2);
  claims := tests_keys.jwt_part(tok, 2);
  v_path := (select object_path from public.flight_logs where id = tests_keys.fid('ld2'));
  ok := tests_keys.jwt_signed(tok)
        and tests_keys.jwt_part(tok, 1) = '{"alg": "HS256", "typ": "JWT"}'
        and (select array_agg(k order by k) from jsonb_object_keys(claims) k) = '{exp,iat,scope,url}'
        and claims ->> 'url' = 'flight-logs/' || v_path
        and claims ->> 'scope' = 'download'
        and (claims ->> 'exp')::bigint - (claims ->> 'iat')::bigint = 600
        and abs((claims ->> 'iat')::bigint - extract(epoch from now())) < 2
        and e ->> 'path' = '/storage/v1/object/sign/flight-logs/' || v_path || '?token=' || tok
        and app.url_path('a b/ü+%?#&=.BIN') = 'a%20b/%C3%BC%2B%25%3F%23%26%3D.BIN'
        and app.url_path('9f1c/0a1b2c3d4e5f_00000021.BIN') = '9f1c/0a1b2c3d4e5f_00000021.BIN'
        and app.url_path('') = ''
        and app.log_file_name('9f1c/0a1b2c3d4e5f_00000021.BIN') = '00000021.BIN'
        and app.log_file_name('legacy/import/flight 7.bin') = 'flight 7.bin';
  perform tests_keys.record('urls', 'K59 token = HS256 {url, scope download, iat, exp +600}; path percent-encoded; file names', ok,
    coalesce(claims::text, r::text));
end $$;

-- K60 [urls-] refusals create nothing: no download scope, a bad variant, no
-- ids, too many, a null id; unknown ids get 'unknown' and no grant; the same
-- id twice is one URL
do $$
declare ok bool := true; d text := ''; r jsonb; n0 int; v_101 uuid[];
begin
  n0 := (select count(*) from public.key_download_grants);
  v_101 := array(select tests_keys.fid('ld2') from generate_series(1, 101));
  r := tests_keys.urls(tests_keys.key('up_oper'), array[tests_keys.fid('ld2')], 'raw');
  ok := ok and r ->> 'sqlstate' = '28000'; d := d || 'upload key ' || coalesce(r ->> 'sqlstate', 'OK');
  r := tests_keys.urls(tests_keys.key('dl_oper'), array[tests_keys.fid('ld2')], 'gps');
  ok := ok and r ->> 'sqlstate' = '22023'; d := d || ', gps ' || coalesce(r ->> 'sqlstate', 'OK');
  r := tests_keys.urls(tests_keys.key('dl_oper'), array[tests_keys.fid('ld2')], null);
  ok := ok and r ->> 'sqlstate' = '22023'; d := d || ', null variant ' || coalesce(r ->> 'sqlstate', 'OK');
  r := tests_keys.urls(tests_keys.key('dl_oper'), v_101, 'raw');
  ok := ok and r ->> 'sqlstate' = '22023' and r ->> 'message' = 'ask for 1 to 100 logs at a time';
  d := d || ', 101 ' || coalesce(r ->> 'sqlstate', 'OK');
  r := tests_keys.urls(tests_keys.key('dl_oper'), '{}', 'raw');
  ok := ok and r ->> 'sqlstate' = '22023'; d := d || ', none ' || coalesce(r ->> 'sqlstate', 'OK');
  r := tests_keys.urls(tests_keys.key('dl_oper'), null, 'raw');
  ok := ok and r ->> 'sqlstate' = '22023'; d := d || ', null ' || coalesce(r ->> 'sqlstate', 'OK');
  r := tests_keys.urls(tests_keys.key('dl_oper'), array[tests_keys.fid('ld2'), null], 'raw');
  ok := ok and r ->> 'sqlstate' = '22023'; d := d || ', a null ' || coalesce(r ->> 'sqlstate', 'OK');
  r := tests_keys.urls(tests_keys.key('dl_oper'), array[gen_random_uuid(), gen_random_uuid()], 'raw');
  ok := ok and tests_keys.outcomes(r) = 'other=unknown,other=unknown'; d := d || ', unknown ' || tests_keys.outcomes(r);
  r := tests_keys.urls('aft_' || repeat('x', 43), array[tests_keys.fid('ld2')], 'raw');
  ok := ok and r ->> 'sqlstate' = '28000' and r ->> 'hint' like 'It may be mistyped%'; d := d || ', bad key ' || coalesce(r ->> 'sqlstate', 'OK');
  ok := ok and (select count(*) from public.key_download_grants) = n0;
  r := tests_keys.urls(tests_keys.key('dl_oper'), array[tests_keys.fid('ld2'), tests_keys.fid('ld2'), tests_keys.fid('ld3')], 'raw');
  ok := ok and tests_keys.outcomes(r) = 'ld2=ok,ld3=ok' and (select count(*) from public.key_download_grants) = n0 + 2;
  d := d || ', twice ' || tests_keys.outcomes(r);
  perform tests_keys.record('urls', 'K60- no scope 28000; bad variant/none/101/null ids 22023; unknown ids no grant; duplicates once', ok, d);
end $$;

-- =============================================================================
-- params — key_log_params
-- =============================================================================

-- K61 [params] parameter snapshots per log, in the order asked; the rest say why
do $$
declare ok bool; r jsonb; r101 jsonb; rup jsonb; v_unknown uuid := gen_random_uuid();
begin
  r := tests_keys.params(tests_keys.key('dl_oper'),
                         array[tests_keys.fid('ld4'), tests_keys.fid('ld7'), v_unknown, tests_keys.fid('ld2')]);
  r101 := tests_keys.params(tests_keys.key('dl_oper'), array(select tests_keys.fid('ld2') from generate_series(1, 101)));
  rup := tests_keys.params(tests_keys.key('up_oper'), array[tests_keys.fid('ld2')]);
  ok := tests_keys.outcomes(r) = 'ld4=ok,ld7=no_params,other=unknown,ld2=ok'
        and r -> 'logs' -> 0 -> 'params' = '{"ATC_RAT_RLL_P": 0.12}'
        and r -> 'logs' -> 3 -> 'params' = '{"ATC_RAT_RLL_P": 0.135, "INS_GYRO_FILTER": 20}'
        and r -> 'logs' -> 1 ->> 'message' = 'no parameters read from it (the log is parsing)'
        and r101 ->> 'sqlstate' = '22023' and rup ->> 'sqlstate' = '28000';
  perform tests_keys.record('params', 'K61 key_log_params: snapshots in order; no_params / unknown; 101 ids 22023; upload key 28000', ok,
    tests_keys.outcomes(r) || ' ' || coalesce(r101 ->> 'sqlstate', 'OK') || ' ' || coalesce(rup ->> 'sqlstate', 'OK'));
end $$;

-- =============================================================================
-- trail — key_download_grants
-- =============================================================================

-- K62 [trail] owners read their own grants, admins everyone's, anon nothing
do $$
declare ok bool; n_oper int; n_jul int; n_all int; s_oper int; s_jul int; s_thomas int; anon_state text;
begin
  select count(*) filter (where user_id = tests_keys.fid('oper')),
         count(*) filter (where user_id = tests_keys.fid('julius')), count(*)
    into n_oper, n_jul, n_all from public.key_download_grants;
  perform tests_keys.impersonate(tests_keys.fid('oper'));
  s_oper := (select count(*) from public.key_download_grants);
  perform tests_keys.unimpersonate();
  perform tests_keys.impersonate(tests_keys.fid('julius'));
  s_jul := (select count(*) from public.key_download_grants);
  perform tests_keys.unimpersonate();
  perform tests_keys.impersonate(tests_keys.fid('thomas'));
  s_thomas := (select count(*) from public.key_download_grants);
  perform tests_keys.unimpersonate();
  perform tests_keys.impersonate_anon();
  begin
    perform count(*) from public.key_download_grants;
    anon_state := 'READ';
  exception when others then anon_state := sqlstate;
  end;
  perform tests_keys.unimpersonate();
  ok := n_oper > 0 and n_jul > 0 and s_oper = n_oper and s_jul = n_jul and s_thomas = n_all
        and anon_state = '42501';
  perform tests_keys.record('trail', 'K62 key_download_grants: own rows for owners, all for admins, denied for anon', ok,
    format('oper %s/%s julius %s/%s admin %s/%s anon %s', s_oper, n_oper, s_jul, n_jul, s_thomas, n_all, anon_state));
end $$;

-- K63 [trail-] nobody writes the trail but key_download_urls, not even an
-- admin, and it stays out of the generic audit log
do $$
declare ok bool := true; d text := ''; who text; g bigint;
begin
  g := (select max(id) from public.key_download_grants);
  foreach who in array array['oper', 'thomas'] loop
    perform tests_keys.impersonate(tests_keys.fid(who));
    begin
      insert into public.key_download_grants (key_id, user_id, log_id, flight_id, variant, expires_at)
      values (gen_random_uuid(), tests_keys.fid(who), gen_random_uuid(), gen_random_uuid(), 'raw', now());
      ok := false; d := d || who || ' INSERTED; ';
    exception when others then d := d || who || ' insert ' || sqlstate || '; ';
    end;
    begin
      update public.key_download_grants set variant = 'sanitized' where id = g;
      ok := false; d := d || who || ' UPDATED; ';
    exception when others then d := d || who || ' update ' || sqlstate || '; ';
    end;
    begin
      delete from public.key_download_grants where id = g;
      ok := false; d := d || who || ' DELETED; ';
    exception when others then d := d || who || ' delete ' || sqlstate || '; ';
    end;
    perform tests_keys.unimpersonate();
  end loop;
  ok := ok and d !~ '(insert|update|delete) [^4]'
           and exists (select 1 from public.key_download_grants where id = g)
           and not exists (select 1 from public.audit_log where table_name = 'key_download_grants')
           and not exists (select 1 from pg_trigger where tgrelid = 'public.key_download_grants'::regclass
                                                     and not tgisinternal);
  perform tests_keys.record('trail', 'K63- no client insert/update/delete on key_download_grants (even admin); not in audit_log', ok, d);
end $$;

-- =============================================================================
-- Edit fixtures (as postgres): three aircraft, three people, four flights
--   ace1 active   operators oper, ktw1, ktw2   fe1 oper's, notes, site, incident, a parsed log (le1)
--                                              fe4 eleven tags: kt-t01..kt-t10 and KT-Legacy
--   ace2 active   operator julius              fe2 thomas's
--   ace3 retired  operator oper                fe3 oper's
--   ktw1 and ktw2 are both called "Key Twin"; kout ("Key Outsider") operates
--   nothing; julius is a manufacturer, thomas an admin.
-- =============================================================================
insert into auth.users (
  instance_id, id, aud, role, email, encrypted_password, email_confirmed_at,
  raw_app_meta_data, raw_user_meta_data, created_at, updated_at,
  confirmation_token, recovery_token, email_change, email_change_token_new
)
select '00000000-0000-0000-0000-000000000000', tests_keys.fid(k), 'authenticated', 'authenticated',
       email, '', now(), '{"provider":"email","providers":["email"]}', jsonb_build_object('name', name),
       now(), now(), '', '', '', ''
  from (values ('ktw1', 'key-twin-1@example.com', 'Key Twin'),
               ('ktw2', 'key-twin-2@example.com', 'key twin'),
               ('kout', 'key-outsider@example.com', 'Key Outsider')) v(k, email, name);

insert into public.aircraft (id, serial, name, type_id, status, created_by)
values
  (tests_keys.fid('ace1'), 'KEY-ACE1', 'Edit test 1', tests_keys.fid('quiver'), 'active', tests_keys.fid('thomas')),
  (tests_keys.fid('ace2'), 'KEY-ACE2', null, tests_keys.fid('quiver'), 'active', tests_keys.fid('thomas')),
  (tests_keys.fid('ace3'), 'KEY-ACE3', null, tests_keys.fid('quiver'), 'retired', tests_keys.fid('thomas'));

insert into public.aircraft_operators (aircraft_id, user_id, granted_by)
select tests_keys.fid(a), tests_keys.fid(u), tests_keys.fid('thomas')
  from (values ('ace1', 'oper'), ('ace1', 'ktw1'), ('ace1', 'ktw2'), ('ace2', 'julius'), ('ace3', 'oper')) v(a, u);

insert into public.flights (id, aircraft_id, title, notes, created_by, site_id, gps_private, started_at, ended_at,
                            session_id, incident, incident_notes)
values
  (tests_keys.fid('fe1'), tests_keys.fid('ace1'), 'fe1', E'first notes  \n', tests_keys.fid('oper'),
   tests_keys.fid('site'), true, '2026-12-10 10:00Z', '2026-12-10 10:20Z', tests_keys.fid('sess'), 'other', 'kept'),
  (tests_keys.fid('fe2'), tests_keys.fid('ace2'), 'fe2', null, tests_keys.fid('thomas'), null, false,
   '2026-12-11 10:00Z', null, null, 'none', null),
  (tests_keys.fid('fe3'), tests_keys.fid('ace3'), 'fe3', null, tests_keys.fid('oper'), null, true,
   '2026-12-12 10:00Z', null, null, 'none', null),
  (tests_keys.fid('fe4'), tests_keys.fid('ace1'), 'fe4', null, tests_keys.fid('oper'), null, true,
   '2026-12-13 10:00Z', null, null, 'none', null);

insert into public.tags (name, created_by)
select n, tests_keys.fid('thomas')
  from (select 'kt-t' || lpad(i::text, 2, '0') from generate_series(1, 10) i
        union all select 'KT-Legacy') t(n);
insert into public.flight_tags (flight_id, tag_id)
select tests_keys.fid('fe4'), id from public.tags where lower(name) like 'kt-%';

insert into public.flight_logs (id, flight_id, object_path, checksum, size_bytes, uploaded_by, status)
values (tests_keys.fid('le1'), tests_keys.fid('fe1'),
        tests_keys.fid('fe1') || '/' || left(tests_keys.sum('le1'), 12) || '_00000120.BIN',
        tests_keys.sum('le1'), 4242, tests_keys.fid('oper'), 'parsed');

-- =============================================================================
-- edit — v3.0: key_update_flight
-- =============================================================================

-- K64 [edit+] a key may have edit, alone or with the others (upload, download,
-- edit, each once); keys without it keep theirs; whoami says it; the table
-- takes any non-empty mix and nothing else
do $$
declare ok bool; r1 jsonb; r2 jsonb; r3 jsonb; d text := ''; s text;
begin
  r1 := tests_keys.new_scoped_key('ed_oper', 'oper', '{edit}');
  r2 := tests_keys.new_scoped_key('all_oper', 'oper', '{edit,download,upload,edit}');
  perform tests_keys.new_scoped_key('ed_thomas', 'thomas', '{edit}');
  perform tests_keys.new_scoped_key('ed_julius', 'julius', '{edit}');
  perform tests_keys.new_scoped_key('ed_rev', 'oper', '{edit}');
  perform tests_keys.new_scoped_key('ed_exp', 'oper', '{upload,edit}');
  r3 := tests_keys.whoami(tests_keys.key('ed_oper'));
  ok := r1 -> 'scopes' = '["edit"]' and r2 -> 'scopes' = '["upload", "download", "edit"]'
        and (select scopes from public.upload_keys where id = tests_keys.kid('all_oper')) = '{upload,download,edit}'
        and (select scopes from public.upload_keys where id = tests_keys.kid('up_oper')) = '{upload}'
        and (select scopes from public.upload_keys where id = tests_keys.kid('dl_oper')) = '{download}'
        and (select scopes from public.upload_keys where id = tests_keys.kid('both')) = '{upload,download}'
        and r3 -> 'key' -> 'scopes' = '["edit"]' and (r3 -> 'owner' ->> 'id')::uuid = tests_keys.fid('oper');
  d := concat_ws(' ', r1 -> 'scopes', r2 -> 'scopes', r3 -> 'key' -> 'scopes');
  foreach s in array array['{edit}', '{upload,edit}', '{download,edit}', '{edit,upload,download}'] loop
    begin
      update public.upload_keys set scopes = s::text[] where id = tests_keys.kid('ed_rev');
      d := d || ' ' || s || ' ok';
    exception when check_violation then ok := false; d := d || ' ' || s || ' REFUSED';
    end;
  end loop;
  foreach s in array array['{edit,edit}', '{upload,download,edit,edit}', '{edit,admin}', '{Edit}', '{edit,NULL}',
                           '{upload,upload}'] loop
    begin
      update public.upload_keys set scopes = s::text[] where id = tests_keys.kid('ed_rev');
      ok := false; d := d || ' ' || s || ' STORED';
    exception when check_violation then d := d || ' ' || s || ' 23514';
    end;
  end loop;
  update public.upload_keys set scopes = '{edit}' where id = tests_keys.kid('ed_rev');
  foreach s in array array['{edit,admin}', '{Edit}', '{edit,NULL}'] loop
    r1 := tests_keys.new_scoped_key('bad_edit', 'oper', s::text[]);
    ok := ok and r1 ->> 'sqlstate' = '22023' and r1 ->> 'message' like '%scopes are upload, download and edit';
    d := d || ' create ' || s || '=' || coalesce(r1 ->> 'sqlstate', 'ACCEPTED');
  end loop;
  perform tests_keys.record('edit', 'K64+ scope edit alone or with upload/download (that order, once); old keys keep theirs; whoami; the check', ok, d);
end $$;

-- K65 [edit-] keys without edit (upload, download, both): refused like a bad
-- key (28000, same words) with a hint naming Edit flight details; nothing
-- changes and the refusal doesn't count as use
do $$
declare ok bool := true; d text := ''; r jsonb; slot text; t0 timestamptz := now() - interval '2 hours';
        v_before jsonb := (select to_jsonb(f) from public.flights f where f.id = tests_keys.fid('fe1'));
        n0 bigint := (select count(*) from public.key_flight_edits);
begin
  foreach slot in array array['up_oper', 'dl_oper', 'both'] loop
    update public.upload_keys set last_used_at = t0 where id = tests_keys.kid(slot);
    r := tests_keys.edit(tests_keys.key(slot), tests_keys.fid('fe1'), '{"title": "nope", "add_tags": ["kt-nope"]}');
    ok := ok and r ->> 'sqlstate' = '28000' and r ->> 'message' = 'upload key not accepted'
             and r ->> 'hint' = format('This key can''t edit flight details (its scopes: %s). Make a key with "Edit flight details" ticked on your profile page.',
                                       (select array_to_string(scopes, ', ') from public.upload_keys where id = tests_keys.kid(slot)))
             and (select last_used_at from public.upload_keys where id = tests_keys.kid(slot)) = t0;
    d := d || slot || '=' || coalesce(r ->> 'sqlstate', 'ACCEPTED') || ' ';
  end loop;
  ok := ok and (select to_jsonb(f) from public.flights f where f.id = tests_keys.fid('fe1')) = v_before
           and not exists (select 1 from public.tags where name = 'kt-nope')
           and (select count(*) from public.key_flight_edits) = n0;
  perform tests_keys.record('edit', 'K65- upload, download and upload+download keys can''t edit: 28000 with an Edit flight details hint; nothing changed or used', ok,
    d || coalesce(r ->> 'hint', ''));
end $$;

-- K66 [edit+] title: trimmed, 200 characters at most, one line; "" and null
-- clear it; the reply is the flight's details and what changed
do $$
declare ok bool; d text; r jsonb; keys text[]; ed text := tests_keys.key('ed_oper'); fe uuid := tests_keys.fid('fe1');
begin
  r := tests_keys.edit(ed, fe, '{"title": "  Hover test 3 \t"}');
  keys := array(select k from jsonb_object_keys(r) k order by k);
  d := r::text;
  ok := r ->> 'title' = 'Hover test 3' and r -> 'changed' = '["title"]'
        and keys = '{aircraft,changed,flight_id,notes,pilot,started_at,tags,title,updated_at}'
        and r -> 'aircraft' = jsonb_build_object('id', tests_keys.fid('ace1'), 'serial', 'KEY-ACE1', 'name', 'Edit test 1')
        and r ->> 'flight_id' = fe::text and (r ->> 'started_at')::timestamptz = '2026-12-10 10:00Z'
        and r ->> 'notes' = E'first notes  \n' and r -> 'tags' = '[]' and jsonb_typeof(r -> 'pilot') = 'null'
        and (select title from public.flights where id = fe) = 'Hover test 3';
  r := tests_keys.edit(ed, fe, jsonb_build_object('title', repeat('t', 200)));
  ok := ok and char_length(r ->> 'title') = 200;
  r := tests_keys.edit(ed, fe, jsonb_build_object('title', repeat('t', 201)));
  ok := ok and r ->> 'sqlstate' = '22023' and r ->> 'message' = 'title is 200 characters at most, not 201';
  r := tests_keys.edit(ed, fe, jsonb_build_object('title', E'two\nlines'));
  ok := ok and r ->> 'sqlstate' = '22023' and r ->> 'message' like 'title is one line%';
  r := tests_keys.edit(ed, fe, '{"title": 42}');
  ok := ok and r ->> 'sqlstate' = '22023' and r ->> 'message' = 'title takes a string (or null to clear it), not number';
  ok := ok and (select title from public.flights where id = fe) = repeat('t', 200);
  r := tests_keys.edit(ed, fe, '{"title": "   "}');
  ok := ok and jsonb_typeof(r -> 'title') = 'null' and r -> 'changed' = '["title"]';
  perform tests_keys.edit(ed, fe, '{"title": "Back"}');
  r := tests_keys.edit(ed, fe, '{"title": null}');
  ok := ok and jsonb_typeof(r -> 'title') = 'null' and (select title from public.flights where id = fe) is null;
  perform tests_keys.edit(ed, fe, '{"title": "Hover test 3"}');
  perform tests_keys.record('edit', 'K66+ title: trimmed, at most 200, one line; "" and null clear it; the reply''s fields', ok, d);
end $$;

-- K67 [edit+] notes: replace; append after a blank line (or alone, on a
-- flight without notes); not both at once; 20,000 characters at most after
-- the change; "" and null clear them
do $$
declare ok bool; d text; r jsonb; ed text := tests_keys.key('ed_oper'); fe uuid := tests_keys.fid('fe1');
begin
  r := tests_keys.edit(ed, fe, jsonb_build_object('append_notes', E'  Wind 5 kt.\n'));
  d := coalesce(r ->> 'notes', r::text);
  ok := r ->> 'notes' = E'first notes\n\nWind 5 kt.' and r -> 'changed' = '["notes"]';
  -- the same append again (a retry after a lost answer) isn't added twice;
  -- a text that's only the end of the last paragraph is
  r := tests_keys.edit(ed, fe, '{"append_notes": "Wind 5 kt."}');
  ok := ok and r ->> 'notes' = E'first notes\n\nWind 5 kt.' and r -> 'changed' = '[]';
  r := tests_keys.edit(ed, fe, '{"append_notes": "kt."}');
  ok := ok and r ->> 'notes' = E'first notes\n\nWind 5 kt.\n\nkt.';
  r := tests_keys.edit(ed, fe, '{"notes": "Replaced."}');
  ok := ok and r ->> 'notes' = 'Replaced.';
  r := tests_keys.edit(ed, fe, '{"notes": ""}');
  ok := ok and jsonb_typeof(r -> 'notes') = 'null';
  r := tests_keys.edit(ed, fe, '{"append_notes": "Only line."}');
  ok := ok and r ->> 'notes' = 'Only line.';
  r := tests_keys.edit(ed, fe, '{"notes": "a", "append_notes": "b"}');
  ok := ok and r ->> 'sqlstate' = '22023' and r ->> 'message' like 'notes replaces the notes and append_notes adds to them%';
  r := tests_keys.edit(ed, fe, jsonb_build_object('notes', repeat('n', 20000)));
  ok := ok and char_length(r ->> 'notes') = 20000;
  r := tests_keys.edit(ed, fe, '{"append_notes": "x"}');
  ok := ok and r ->> 'sqlstate' = '22023' and r ->> 'message' = 'notes are 20,000 characters at most; these would be 20003';
  r := tests_keys.edit(ed, fe, jsonb_build_object('notes', repeat('n', 20001)));
  ok := ok and r ->> 'sqlstate' = '22023';
  r := tests_keys.edit(ed, fe, '{"append_notes": 5}');
  ok := ok and r ->> 'sqlstate' = '22023' and r ->> 'message' = 'append_notes takes a string, not number';
  ok := ok and char_length((select notes from public.flights where id = fe)) = 20000;
  r := tests_keys.edit(ed, fe, '{"notes": null}');
  ok := ok and jsonb_typeof(r -> 'notes') = 'null' and (select notes from public.flights where id = fe) is null;
  perform tests_keys.edit(ed, fe, '{"notes": "first notes"}');
  perform tests_keys.record('edit', 'K67+ notes: replace, append after a blank line (not twice: a retry), not both; 20,000 at most after the change; "" and null clear', ok, d);
end $$;

-- K68 [edit+] tags: replace, add, remove; names trimmed and lowercased like
-- Quick Log's, each once; a missing tag is made by the key's owner; 1 to 40
-- characters, no commas or control characters; at most 10 on a flight after
-- a call that adds (taking off is always allowed); names compare in any case
do $$
declare ok bool; d text := ''; r jsonb; v jsonb; ed text := tests_keys.key('ed_oper');
        fe uuid := tests_keys.fid('fe1'); f4 uuid := tests_keys.fid('fe4');
begin
  r := tests_keys.edit(ed, fe, '{"tags": ["  KT-Auto ", "kt-endurance", "KT-AUTO"]}');
  d := coalesce((r -> 'tags')::text, r::text);
  ok := r -> 'tags' = '["kt-auto", "kt-endurance"]' and r -> 'changed' = '["tags"]'
        and (select created_by from public.tags where name = 'kt-auto') = tests_keys.fid('oper')
        and (select created_by from public.tags where name = 'kt-endurance') = tests_keys.fid('oper');
  r := tests_keys.edit(ed, fe, '{"add_tags": ["kt-crash", "kt-auto"], "remove_tags": ["KT-Endurance", "kt-nothere"]}');
  ok := ok and r -> 'tags' = '["kt-auto", "kt-crash"]' and r -> 'changed' = '["tags"]'
           and (select count(*) from public.tags where name = 'kt-auto') = 1
           and not exists (select 1 from public.tags where name = 'kt-nothere');
  r := tests_keys.edit(ed, fe, '{"tags": ["kt-auto"], "add_tags": ["kt-x"]}');
  ok := ok and r ->> 'sqlstate' = '22023' and r ->> 'message' like 'tags replaces the tags%';
  r := tests_keys.edit(ed, fe, '{"add_tags": ["kt-x"], "remove_tags": ["KT-X "]}');
  ok := ok and r ->> 'sqlstate' = '22023' and r ->> 'message' = 'kt-x is in both add_tags and remove_tags';
  for v in select x from jsonb_array_elements(jsonb_build_array(
             jsonb_build_array('kt-' || repeat('a', 38)), '["kt-a,b"]'::jsonb, jsonb_build_array(E'kt-tab\there'),
             '[""]'::jsonb, '["   "]'::jsonb, '[3]'::jsonb, '"kt-auto"'::jsonb, '{"a": 1}'::jsonb,
             (select jsonb_agg('kt-many' || i) from generate_series(1, 51) i))) x loop
    r := tests_keys.edit(ed, fe, jsonb_build_object('add_tags', v));
    ok := ok and r ->> 'sqlstate' = '22023';
    d := d || ' ' || coalesce(r ->> 'sqlstate', 'ACCEPTED');
  end loop;
  ok := ok and (select count(*) from public.flight_tags where flight_id = fe) = 2
           and not exists (select 1 from public.tags where name like 'kt-many%' or name like 'kt-a%a');
  r := tests_keys.edit(ed, fe, jsonb_build_object('add_tags', jsonb_build_array('kt-' || repeat('b', 37))));
  ok := ok and r -> 'changed' = '["tags"]' and jsonb_array_length(r -> 'tags') = 3;
  r := tests_keys.edit(ed, fe, '{"tags": []}');
  ok := ok and r -> 'tags' = '[]' and not exists (select 1 from public.flight_tags where flight_id = fe);
  perform tests_keys.edit(ed, fe, '{"tags": ["kt-auto"]}');
  r := tests_keys.edit(ed, fe, '{"tags": null}');
  ok := ok and r -> 'tags' = '[]' and r -> 'changed' = '["tags"]';
  -- fe4 has 11 tags (set signed in, before the limit)
  r := tests_keys.edit(ed, f4, '{"add_tags": ["kt-new"]}');
  ok := ok and r ->> 'sqlstate' = '22023' and r ->> 'message' = 'a flight takes 10 tags at most; this would give it 12';
  r := tests_keys.edit(ed, f4, '{"remove_tags": ["kt-legacy"]}');
  ok := ok and r -> 'changed' = '["tags"]' and jsonb_array_length(r -> 'tags') = 10 and not (r -> 'tags') ? 'KT-Legacy';
  r := tests_keys.edit(ed, f4, '{"add_tags": ["kt-new"]}');
  ok := ok and r ->> 'sqlstate' = '22023';
  r := tests_keys.edit(ed, f4, '{"add_tags": ["kt-new"], "remove_tags": ["kt-t01"]}');
  ok := ok and jsonb_array_length(r -> 'tags') = 10 and (r -> 'tags') ? 'kt-new' and not (r -> 'tags') ? 'kt-t01';
  r := tests_keys.edit(ed, f4, jsonb_build_object('tags', (select jsonb_agg('kt-r' || i) from generate_series(1, 11) i)));
  ok := ok and r ->> 'sqlstate' = '22023';
  r := tests_keys.edit(ed, f4, jsonb_build_object('tags', (select jsonb_agg('kt-r' || i) from generate_series(1, 10) i)));
  ok := ok and jsonb_array_length(r -> 'tags') = 10 and (r -> 'tags') ? 'kt-r10';
  d := d || ' fe4 ' || coalesce((r -> 'tags')::text, r::text);
  perform tests_keys.record('edit', 'K68+ tags: replace/add/remove, normalized, made by the owner; names 1-40, no commas or control characters; 10 a flight', ok, d);
end $$;

-- K69 [edit+] pilot: "me", an operator of the flight's aircraft (by id), an
-- admin (by name, any case), none or null; an outsider is refused (a pilot
-- reads a GPS-private flight's raw log), even with an admin's key; an
-- ambiguous or unknown name or id is refused; no message carries an email.
-- A pilot set signed in stays when a key names them again (no change).
do $$
declare ok bool; d text := ''; r jsonb; said text := ''; ed text := tests_keys.key('ed_oper');
        fe uuid := tests_keys.fid('fe1');
begin
  r := tests_keys.edit(ed, fe, '{"pilot": "me"}');
  ok := r -> 'pilot' = jsonb_build_object('id', tests_keys.fid('oper'), 'name', 'Operator Test') and r -> 'changed' = '["pilot"]';
  r := tests_keys.edit(ed, fe, jsonb_build_object('pilot', tests_keys.fid('ktw1')::text));
  ok := ok and r -> 'pilot' ->> 'id' = tests_keys.fid('ktw1')::text;
  r := tests_keys.edit(ed, fe, '{"pilot": "THOMAS"}');
  ok := ok and r -> 'pilot' = jsonb_build_object('id', tests_keys.fid('thomas'), 'name', 'Thomas');
  r := tests_keys.edit(ed, fe, '{"pilot": " None "}');
  ok := ok and jsonb_typeof(r -> 'pilot') = 'null' and r -> 'changed' = '["pilot"]';
  perform tests_keys.edit(ed, fe, '{"pilot": "Me"}');
  r := tests_keys.edit(ed, fe, '{"pilot": null}');
  ok := ok and jsonb_typeof(r -> 'pilot') = 'null' and (select pilot_id from public.flights where id = fe) is null;
  d := 'set ok=' || ok;
  -- refused
  r := tests_keys.edit(ed, fe, '{"pilot": "julius"}');
  said := said || concat_ws(' ', r ->> 'message', r ->> 'hint');
  ok := ok and r ->> 'sqlstate' = 'P0001' and r ->> 'message' = '"Julius" can''t be made this flight''s pilot with a key'
           and r ->> 'hint' like 'With a key, the pilot is the key''s owner ("me"), an admin, an operator of the flight''s aircraft, or nobody.%';
  r := tests_keys.edit(ed, fe, jsonb_build_object('pilot', tests_keys.fid('kout')::text));
  said := said || concat_ws(' ', r ->> 'message', r ->> 'hint');
  ok := ok and r ->> 'sqlstate' = 'P0001' and r ->> 'message' like '"Key Outsider" can''t be made%';
  r := tests_keys.edit(ed, fe, '{"pilot": "Key Twin"}');
  said := said || concat_ws(' ', r ->> 'message', r ->> 'hint');
  ok := ok and r ->> 'sqlstate' = '22023' and r ->> 'message' = 'more than one person on the app is called "Key Twin"'
           and r ->> 'hint' = 'Give the pilot''s profile id instead.';
  r := tests_keys.edit(ed, fe, '{"pilot": "Nobody Here"}');
  said := said || concat_ws(' ', r ->> 'message', r ->> 'hint');
  ok := ok and r ->> 'sqlstate' = '22023' and r ->> 'message' = 'nobody on the app is called "Nobody Here"';
  r := tests_keys.edit(ed, fe, jsonb_build_object('pilot', '00000000-0000-4000-8000-00000000abcd'));
  said := said || concat_ws(' ', r ->> 'message', r ->> 'hint');
  ok := ok and r ->> 'sqlstate' = '22023' and r ->> 'message' = 'no profile has the id 00000000-0000-4000-8000-00000000abcd';
  r := tests_keys.edit(ed, fe, '{"pilot": 7}');
  ok := ok and r ->> 'sqlstate' = '22023';
  -- an email is no name, and nothing about anyone's email comes back
  r := tests_keys.edit(ed, fe, '{"pilot": "key-outsider@example.com"}');
  ok := ok and r ->> 'sqlstate' = '22023' and r ->> 'message' = 'nobody on the app is called "key-outsider@example.com"';
  ok := ok and said !~ '@' and (select pilot_id from public.flights where id = fe) is null;
  -- an admin's key names the same people, no others: an operator of ace2 yes, kout no
  r := tests_keys.edit(tests_keys.key('ed_thomas'), tests_keys.fid('fe2'), '{"pilot": "Julius"}');
  ok := ok and r -> 'pilot' ->> 'id' = tests_keys.fid('julius')::text;
  r := tests_keys.edit(tests_keys.key('ed_thomas'), tests_keys.fid('fe2'), '{"pilot": "Key Outsider"}');
  ok := ok and r ->> 'sqlstate' = 'P0001'
           and (select pilot_id from public.flights where id = tests_keys.fid('fe2')) = tests_keys.fid('julius');
  -- set signed in to someone a key couldn't name: naming them again changes nothing
  update public.flights set pilot_id = tests_keys.fid('kout') where id = fe;
  r := tests_keys.edit(ed, fe, '{"pilot": "key outsider", "title": "Hover test 3"}');
  ok := ok and r -> 'changed' = '[]' and r -> 'pilot' ->> 'id' = tests_keys.fid('kout')::text;
  r := tests_keys.edit(ed, fe, '{"pilot": "me"}');
  ok := ok and r -> 'pilot' ->> 'id' = tests_keys.fid('oper')::text;
  perform tests_keys.record('edit', 'K69+ pilot: me, an operator, an admin, none/null; outsiders refused even for an admin''s key; ambiguous/unknown refused, no emails', ok,
    d || ' ' || said);
end $$;

-- K70 [edit-] only flights the owner can edit: an operator's key on their
-- aircraft (a retired one too), not another's, and the same words for a
-- flight that doesn't exist; a manufacturer's key only where they operate;
-- an admin's anywhere; an owner who loses the aircraft loses the flights
do $$
declare ok bool; d text := ''; r jsonb; ed text := tests_keys.key('ed_oper');
begin
  r := tests_keys.edit(ed, tests_keys.fid('fe2'), '{"title": "x"}');
  d := coalesce(r ->> 'sqlstate', 'ACCEPTED') || ' ' || coalesce(r ->> 'message', '');
  ok := r ->> 'sqlstate' = 'P0001' and r ->> 'message' = 'that flight isn''t one you can edit';
  r := tests_keys.edit(ed, '00000000-0000-4000-8000-00000000fe00', '{"title": "x"}');
  ok := ok and r ->> 'sqlstate' = 'P0001' and r ->> 'message' = 'that flight isn''t one you can edit';
  r := tests_keys.edit(ed, null, '{"title": "x"}');
  ok := ok and r ->> 'sqlstate' = '22023';
  r := tests_keys.edit(ed, tests_keys.fid('fe3'), '{"title": "retired, still yours"}');
  ok := ok and r ->> 'title' = 'retired, still yours';
  r := tests_keys.edit(tests_keys.key('ed_julius'), tests_keys.fid('fe1'), '{"title": "x"}');
  ok := ok and r ->> 'sqlstate' = 'P0001';
  r := tests_keys.edit(tests_keys.key('ed_julius'), tests_keys.fid('fe2'), '{"title": "julius was here"}');
  ok := ok and r ->> 'title' = 'julius was here';
  r := tests_keys.edit(tests_keys.key('ed_thomas'), tests_keys.fid('fe1'), '{"append_notes": "admin note"}');
  ok := ok and r ->> 'notes' = E'first notes\n\nadmin note';
  r := tests_keys.edit(tests_keys.key('ed_thomas'), tests_keys.fid('fe3'), '{}');
  ok := ok and r -> 'changed' = '[]';
  delete from public.aircraft_operators where aircraft_id = tests_keys.fid('ace3') and user_id = tests_keys.fid('oper');
  r := tests_keys.edit(ed, tests_keys.fid('fe3'), '{"title": "x"}');
  ok := ok and r ->> 'sqlstate' = 'P0001';
  insert into public.aircraft_operators (aircraft_id, user_id, granted_by)
  values (tests_keys.fid('ace3'), tests_keys.fid('oper'), tests_keys.fid('thomas'));
  ok := ok and (select title from public.flights where id = tests_keys.fid('fe3')) = 'retired, still yours'
           and (select title from public.flights where id = tests_keys.fid('fe2')) = 'julius was here';
  perform tests_keys.edit(ed, tests_keys.fid('fe1'), '{"notes": "first notes"}');
  perform tests_keys.record('edit', 'K70- flights the owner can edit only (operator incl. retired aircraft, manufacturer where operating, admin anywhere); one refusal', ok, d);
end $$;

-- K71 [edit-] any detail but the seven is an error naming it (a typo never
-- silently does nothing), and so is a p_details that isn't an object
do $$
declare ok bool := true; d text := ''; r jsonb; v text;
        v_before jsonb := (select to_jsonb(f) from public.flights f where f.id = tests_keys.fid('fe1'));
begin
  foreach v in array array['{"titel": "x"}', '{"gps_private": false}', '{"site": "x", "title": "y"}',
                           '{"pilot": "me", "incident": "crash"}', '{"started_at": "2026-01-01"}',
                           '{"aircraft_id": "x"}', '[]', '"x"', 'null'] loop
    r := tests_keys.edit(tests_keys.key('ed_oper'), tests_keys.fid('fe1'), v::jsonb);
    ok := ok and r ->> 'sqlstate' = '22023'
             and (v !~ '^\{' or r ->> 'message' like 'no flight detail called %');
    d := d || coalesce(r ->> 'message', 'ACCEPTED') || ' | ';
  end loop;
  r := tests_keys.edit(tests_keys.key('ed_oper'), tests_keys.fid('fe1'), null);
  ok := ok and r ->> 'sqlstate' = '22023'
           and (select to_jsonb(f) from public.flights f where f.id = tests_keys.fid('fe1')) = v_before
           and d like '%no flight detail called titel:%' and d like '%no flight detail called incident:%'
           and d like '%no flight detail called site:%';
  perform tests_keys.record('edit', 'K71- unknown details (gps_private, site, incident, started_at, typos) and non-objects: 22023 naming them, nothing changed', ok, d);
end $$;

-- K72 [edit] a key changes title, notes, tags and pilot, nothing else: not
-- the GPS-private flag, aircraft, times, site, incident, session, who made
-- it, its logs; and never deletes a flight
do $$
declare ok bool; r jsonb; v_before jsonb; v_log jsonb; n_flights bigint;
        v_cols text[] := array['title', 'notes', 'pilot_id', 'updated_at'];
begin
  v_before := (select to_jsonb(f) from public.flights f where f.id = tests_keys.fid('fe1'));
  v_log := (select to_jsonb(fl) from public.flight_logs fl where fl.id = tests_keys.fid('le1'));
  n_flights := (select count(*) from public.flights);
  r := tests_keys.edit(tests_keys.key('all_oper'), tests_keys.fid('fe1'),
         '{"title": "Everything", "notes": "All of it", "tags": ["kt-all"], "pilot": "Key Twin "}');
  -- "Key Twin" is two people: refused whole, nothing written, no tag made
  ok := r ->> 'sqlstate' = '22023' and not exists (select 1 from public.tags where name = 'kt-all')
        and (select to_jsonb(f) from public.flights f where f.id = tests_keys.fid('fe1')) = v_before;
  r := tests_keys.edit(tests_keys.key('all_oper'), tests_keys.fid('fe1'),
         jsonb_build_object('title', 'Everything', 'notes', 'All of it', 'tags', '["kt-all"]'::jsonb,
                            'pilot', tests_keys.fid('ktw2')::text));
  ok := ok and r -> 'changed' = '["title", "notes", "tags", "pilot"]'
           and (select to_jsonb(f) from public.flights f where f.id = tests_keys.fid('fe1')) - v_cols = v_before - v_cols
           and (select to_jsonb(fl) from public.flight_logs fl where fl.id = tests_keys.fid('le1')) = v_log
           and (select count(*) from public.flights) = n_flights
           and (select gps_private from public.flights where id = tests_keys.fid('fe1'))
           and (select incident::text || '/' || incident_notes from public.flights where id = tests_keys.fid('fe1')) = 'other/kept';
  perform tests_keys.edit(tests_keys.key('ed_oper'), tests_keys.fid('fe1'),
                          '{"title": "Hover test 3", "notes": "first notes", "tags": [], "pilot": "me"}');
  perform tests_keys.record('edit', 'K72 only title/notes/tags/pilot change (one call, all four); GPS flag, aircraft, times, site, incident, logs untouched', ok,
    coalesce(r::text, ''));
end $$;

-- K73 [edit] the trail and the audit: a call that changes something leaves
-- one key_flight_edits row (key, owner, flight, the fields in order) and the
-- audit trail has each change with the owner as actor; a call that changes
-- nothing (or is refused) leaves no row, no audit and the same updated_at
do $$
declare ok bool; d text := ''; r jsonb; n0 bigint; a0 bigint; u0 timestamptz; e public.key_flight_edits;
        fe uuid := tests_keys.fid('fe1'); ed text := tests_keys.key('ed_oper');
begin
  n0 := (select count(*) from public.key_flight_edits);
  a0 := (select count(*) from public.audit_log);
  u0 := (select updated_at from public.flights where id = fe);
  r := tests_keys.edit(ed, fe, '{}');
  ok := r -> 'changed' = '[]' and (r ->> 'updated_at')::timestamptz = u0;
  r := tests_keys.edit(ed, fe, '{"title": " Hover test 3 ", "notes": "first notes", "tags": [], "pilot": "me",
                                 "append_notes": null}');
  ok := ok and r ->> 'sqlstate' = '22023';  -- notes and append_notes together
  r := tests_keys.edit(ed, fe, '{"title": " Hover test 3 ", "notes": "first notes", "tags": [], "pilot": "me"}');
  ok := ok and r -> 'changed' = '[]';
  r := tests_keys.edit(ed, fe, '{"append_notes": "   ", "add_tags": [], "remove_tags": ["kt-none"]}');
  ok := ok and r -> 'changed' = '[]';
  r := tests_keys.edit(ed, fe, jsonb_build_object('title', repeat('x', 201)));
  ok := ok and r ->> 'sqlstate' = '22023'
           and (select count(*) from public.key_flight_edits) = n0
           and (select count(*) from public.audit_log) = a0
           and (select updated_at from public.flights where id = fe) = u0;
  d := 'no-ops ok=' || ok;
  r := tests_keys.edit(ed, fe, '{"title": "Trail test", "add_tags": ["kt-trail"]}');
  select * into e from public.key_flight_edits order by id desc limit 1;
  ok := ok and (select count(*) from public.key_flight_edits) = n0 + 1
           and e.key_id = tests_keys.kid('ed_oper') and e.user_id = tests_keys.fid('oper') and e.flight_id = fe
           and e.fields = '{title,tags}' and e.edited_at = now()
           and (r ->> 'updated_at')::timestamptz > u0
           and exists (select 1 from public.audit_log al
                        where al.table_name = 'flights' and al.row_id = fe::text and al.action = 'UPDATE'
                          and al.actor = tests_keys.fid('oper') and al.diff -> 'new' ->> 'title' = 'Trail test'
                          and al.diff -> 'old' ->> 'title' = 'Hover test 3')
           and exists (select 1 from public.audit_log al
                        where al.table_name = 'tags' and al.action = 'INSERT' and al.actor = tests_keys.fid('oper')
                          and al.diff ->> 'name' = 'kt-trail')
           and exists (select 1 from public.audit_log al
                        where al.table_name = 'flight_tags' and al.action = 'INSERT' and al.actor = tests_keys.fid('oper')
                          and al.diff ->> 'flight_id' = fe::text);
  d := d || ' row ' || coalesce(to_jsonb(e)::text, 'none');
  perform tests_keys.edit(ed, fe, '{"title": "Hover test 3", "tags": []}');
  perform tests_keys.record('edit', 'K73 a change: one trail row (key, owner, flight, fields), audit as the owner; no-ops and refusals: nothing', ok, d);
end $$;

-- K74 [edit-] key_flight_edits: admins read it all; other people see none of
-- it (not even their own keys' rows), anon is refused; nobody writes it, not
-- even an admin; it isn't in the generic audit trail
do $$
declare ok bool := true; d text := ''; who text; g bigint; n_all bigint; s_oper bigint; s_thomas bigint;
        anon_state text := 'none';
begin
  n_all := (select count(*) from public.key_flight_edits);
  g := (select max(id) from public.key_flight_edits);
  perform tests_keys.impersonate(tests_keys.fid('oper'));
  s_oper := (select count(*) from public.key_flight_edits);
  perform tests_keys.impersonate(tests_keys.fid('thomas'));
  s_thomas := (select count(*) from public.key_flight_edits);
  perform tests_keys.impersonate_anon();
  begin
    perform count(*) from public.key_flight_edits;
  exception when others then anon_state := sqlstate;
  end;
  perform tests_keys.unimpersonate();
  foreach who in array array['oper', 'thomas'] loop
    perform tests_keys.impersonate(tests_keys.fid(who));
    begin
      insert into public.key_flight_edits (key_id, user_id, flight_id, fields)
      values (gen_random_uuid(), tests_keys.fid(who), tests_keys.fid('fe1'), '{title}');
      ok := false; d := d || who || ' INSERTED; ';
    exception when others then d := d || who || ' insert ' || sqlstate || '; ';
    end;
    begin
      update public.key_flight_edits set fields = '{notes}' where id = g;
      ok := false; d := d || who || ' UPDATED; ';
    exception when others then d := d || who || ' update ' || sqlstate || '; ';
    end;
    begin
      delete from public.key_flight_edits where id = g;
      ok := false; d := d || who || ' DELETED; ';
    exception when others then d := d || who || ' delete ' || sqlstate || '; ';
    end;
    perform tests_keys.unimpersonate();
  end loop;
  ok := ok and n_all > 0 and s_oper = 0 and s_thomas = n_all and anon_state = '42501'
           and d !~ '(insert|update|delete) [^4]'
           and (select count(*) from public.key_flight_edits) = n_all
           and not exists (select 1 from public.audit_log where table_name = 'key_flight_edits')
           and not exists (select 1 from pg_trigger where tgrelid = 'public.key_flight_edits'::regclass
                                                     and not tgisinternal);
  perform tests_keys.record('edit', 'K74- key_flight_edits: all for admins, none for others (own rows too), denied for anon; no client writes; not audited', ok,
    format('oper %s admin %s/%s anon %s; %s', s_oper, s_thomas, n_all, anon_state, d));
end $$;

-- K75 [check-] a revoked or expired edit key stops at once (28000, the same
-- words as any bad key) and changes nothing
do $$
declare ok bool; r1 jsonb; r2 jsonb; v_before jsonb := (select to_jsonb(f) from public.flights f where f.id = tests_keys.fid('fe1'));
begin
  perform tests_keys.revoke_as('oper', tests_keys.kid('ed_rev'));
  update public.upload_keys set expires_at = now() - interval '1 second' where id = tests_keys.kid('ed_exp');
  r1 := tests_keys.edit(tests_keys.key('ed_rev'), tests_keys.fid('fe1'), '{"title": "revoked"}');
  r2 := tests_keys.edit(tests_keys.key('ed_exp'), tests_keys.fid('fe1'), '{"title": "expired"}');
  ok := r1 ->> 'sqlstate' = '28000' and r1 ->> 'message' = 'upload key not accepted' and r1 ->> 'hint' like 'It may be mistyped, revoked or expired.%'
        and r2 ->> 'sqlstate' = '28000' and r2 ->> 'hint' like 'It may be mistyped, revoked or expired.%'
        and (select to_jsonb(f) from public.flights f where f.id = tests_keys.fid('fe1')) = v_before;
  perform tests_keys.record('check', 'K75- revoked or expired edit key: 28000, nothing changed', ok,
    concat_ws(' | ', r1::text, r2::text));
end $$;

-- K76 [check+] the caller is back after key_update_flight, done or refused,
-- and a call batched after it runs as the caller (as K12b, K49)
do $$
declare ok bool := true; d text := ''; u uuid; batched jsonb;
begin
  perform tests_keys.impersonate(tests_keys.fid('julius'));
  perform public.key_update_flight(tests_keys.key('ed_oper'), tests_keys.fid('fe1'), '{"title": "claims"}');
  u := auth.uid(); ok := ok and u = tests_keys.fid('julius'); d := d || 'done->' || coalesce(u::text, 'NULL');
  perform public.key_update_flight(tests_keys.key('ed_oper'), tests_keys.fid('fe1'), '{}');
  u := auth.uid(); ok := ok and u = tests_keys.fid('julius'); d := d || ' no-op->' || coalesce(u::text, 'NULL');
  begin
    perform public.key_update_flight(tests_keys.key('ed_oper'), tests_keys.fid('fe1'), '{"titel": "x"}');
  exception when others then null;
  end;
  u := auth.uid(); ok := ok and u = tests_keys.fid('julius'); d := d || ' refused->' || coalesce(u::text, 'NULL');
  begin
    perform public.key_update_flight(tests_keys.key('ed_oper'), tests_keys.fid('fe2'), '{"title": "x"}');
  exception when others then null;
  end;
  u := auth.uid(); ok := ok and u = tests_keys.fid('julius'); d := d || ' not-yours->' || coalesce(u::text, 'NULL');
  perform public.key_update_flight(tests_keys.key('ed_oper'), tests_keys.fid('fe1'), '{"title": "Hover test 3"}');
  batched := public.create_upload_key('kt batched3', null, '{edit}');
  perform tests_keys.unimpersonate();
  ok := ok and (select user_id from public.upload_keys where id = (batched ->> 'id')::uuid) = tests_keys.fid('julius')
           and (select title from public.flights where id = tests_keys.fid('fe1')) = 'Hover test 3';
  perform tests_keys.impersonate_anon();
  perform public.key_update_flight(tests_keys.key('ed_oper'), tests_keys.fid('fe1'), '{}');
  u := auth.uid(); ok := ok and u is null; d := d || ' anon->' || coalesce(u::text, 'NULL');
  perform tests_keys.unimpersonate();
  perform tests_keys.record('check', 'K76+ caller back after key_update_flight, done, no-op or refused; batched call is the caller''s', ok, d);
end $$;

-- K77 [grants] key_update_flight: anon and authenticated, SECURITY DEFINER
-- with search_path ''; its helpers and app.use_key: nobody but the owner;
-- key_flight_edits: RLS, select for signed-in people only, its sequence
-- nobody's; still one create_upload_key
do $$
declare ok bool := true; d text := ''; f text; r text; p text;
begin
  f := 'public.key_update_flight(text,uuid,jsonb)';
  if not (has_function_privilege('anon', f, 'execute') and has_function_privilege('authenticated', f, 'execute'))
     or has_function_privilege('service_role', f, 'execute') then
    ok := false; d := d || f || ' grants; ';
  end if;
  foreach f in array array['app.key_detail_text(jsonb,text)', 'app.key_tag_names(jsonb,text)', 'app.use_key(text,text)'] loop
    foreach r in array array['anon', 'authenticated', 'service_role'] loop
      if has_function_privilege(r, f, 'execute') then
        ok := false; d := d || r || ' can run ' || f || '; ';
      end if;
    end loop;
  end loop;
  if not (select bool_and(p2.prosecdef and p2.proconfig = array['search_path=""'])
            from pg_proc p2
           where p2.oid in ('public.key_update_flight(text,uuid,jsonb)'::regprocedure,
                            'public.create_upload_key(text,timestamptz,text[])'::regprocedure,
                            'public.key_list_logs(text,jsonb,text,integer)'::regprocedure)) then
    ok := false; d := d || 'definer/search_path; ';
  end if;
  if (select count(*) from pg_proc p2 where p2.pronamespace = 'public'::regnamespace
                                       and p2.proname in ('create_upload_key', 'key_update_flight')) <> 2 then
    ok := false; d := d || 'overloads; ';
  end if;
  if not (select relrowsecurity from pg_class where oid = 'public.key_flight_edits'::regclass) then
    ok := false; d := d || 'no RLS; ';
  end if;
  foreach p in array array['select', 'insert', 'update', 'delete', 'truncate', 'references', 'trigger'] loop
    if has_table_privilege('anon', 'public.key_flight_edits', p) then
      ok := false; d := d || 'anon ' || p || '; ';
    end if;
    if has_table_privilege('authenticated', 'public.key_flight_edits', p) <> (p = 'select') then
      ok := false; d := d || 'authenticated ' || p || '; ';
    end if;
  end loop;
  foreach r in array array['anon', 'authenticated'] loop
    foreach p in array array['usage', 'select', 'update'] loop
      if has_sequence_privilege(r, 'public.key_flight_edits_id_seq', p) then
        ok := false; d := d || r || ' sequence ' || p || '; ';
      end if;
    end loop;
  end loop;
  perform tests_keys.record('grants', 'K77 key_update_flight anon+authenticated, definer, search_path ''''; helpers nobody; key_flight_edits RLS, select only, sequence nobody''s', ok, d);
end $$;

-- K78 [list+] key_list_logs gives each log's flight tags, sorted; [] for a
-- flight without any
do $$
declare ok bool; r jsonb; e jsonb;
begin
  perform tests_keys.edit(tests_keys.key('ed_oper'), tests_keys.fid('fe1'), '{"tags": ["kt-b", "KT-A"]}');
  r := tests_keys.list_logs(tests_keys.key('dl_oper'), jsonb_build_object('flights', jsonb_build_array(tests_keys.fid('fe1'))));
  e := r -> 'logs' -> 0;
  ok := jsonb_array_length(r -> 'logs') = 1 and e ->> 'log_id' = tests_keys.fid('le1')::text
        and e -> 'tags' = '["kt-a", "kt-b"]' and e ->> 'title' = 'Hover test 3';
  perform tests_keys.edit(tests_keys.key('ed_oper'), tests_keys.fid('fe1'), '{"tags": []}');
  r := tests_keys.list_logs(tests_keys.key('dl_oper'), jsonb_build_object('flights', jsonb_build_array(tests_keys.fid('fe1'))));
  ok := ok and r -> 'logs' -> 0 -> 'tags' = '[]';
  perform tests_keys.record('list', 'K78+ key_list_logs: each log''s flight tags, sorted; [] without', ok, coalesce(e::text, r::text));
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
