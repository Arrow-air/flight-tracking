-- Flight Tracking v2.9 — keys that also download logs
--
-- A key now has scopes: 'upload' (v2.6: add logs as its owner) and/or
-- 'download' (new: read logs as its owner), so a person, or an agent working
-- for them, can pull a batch of logs with filters, e.g. every flight of one
-- aircraft since Monday for tuning. Keys made before this migration keep
-- exactly what they had: {upload}.
--
-- The rule for downloads: a key never reads more than its owner could signed
-- in. Signed in, a member sees every flight, log row, summary and parameter
-- snapshot (fleet-visible in 20260810210300_rls.sql) and every GPS-stripped
-- copy (bucket flight-logs-sanitized, "sanitized logs fleet-readable"). The
-- raw .bin (bucket flight-logs) only where storage's "raw logs owner or admin
-- read" policy lets them: an admin, a flight that isn't GPS-private, or a
-- flight they created or piloted, or this log if they uploaded it. That's
-- app.can_view_raw_gps(flight), narrowed the way the storage policy narrows
-- it: the uploader clause counts for the log they uploaded, not for every
-- log on the flight. The series (flight_log_series) stay out of reach.
--
-- Same shape as v2.6 (20261211130000_v26_upload_keys.sql), for the same
-- reason: GoTrue accepts any token signed with the project's secret that
-- names a user, so a key never becomes a login. The download functions are
-- SECURITY DEFINER, callable by anon, the key in the JSON body; each acts as
-- the key's owner until it returns (app.restore_claims), no longer:
--
--   key_list_logs(p_key, p_filter, p_cursor, p_limit)   logs, newest first, 500 a page
--   key_download_urls(p_key, p_log_ids, p_variant)      signed GET URLs, 100 a call
--   key_log_params(p_key, p_log_ids)                    parameter snapshots, 100 a call
--
-- A download is a storage signed URL for one object, minted here the way
-- storage's own createSignedUrl mints it: HS256 over {url: '<bucket>/<object
-- path>', scope: 'download', iat, exp}, used as GET
-- /storage/v1/object/sign/<bucket>/<path>?token=<jwt>. It names no user, so
-- GoTrue and PostgREST refuse it; storage refuses it on any other path and
-- once it expires, after 10 minutes (it sits in a URL, and URLs end up in
-- logs). The app's own download links are the same kind of token, good for
-- an hour. Every URL handed out is recorded in
-- key_download_grants, which admins read in full and owners for their own
-- keys.
--
-- So a stolen download key reads what its owner reads in the app, no more:
-- the log list with summaries, parameters, the GPS-stripped copies, and raw
-- logs only where the owner may see raw, each URL recorded. It can't sign
-- in, change anything, upload (unless it also has 'upload'), or read series.
--
-- Production has no supabase_migrations table; apply by hand, once, before
-- the app that sends p_scopes is deployed:
--   psql --single-transaction -v ON_ERROR_STOP=1 -f 20261211150000_v29_download_keys.sql

-- ---------------------------------------------------------------------------
-- Scopes
-- ---------------------------------------------------------------------------
alter table public.upload_keys
  add column scopes text[] not null default '{upload}'
    constraint upload_keys_scopes_valid
      check (cardinality(scopes) between 1 and 2 and scopes <@ '{upload,download}'::text[]);

comment on column public.upload_keys.scopes is
  'What the key may do: upload (add logs as its owner), download (read logs as '
  'its owner), or both. Keys from before v2.9 have {upload}.';

-- Signed-in people read every column but the hash (v2.6); scopes too.
grant select (scopes) on public.upload_keys to authenticated;

-- Old two-argument calls (the v2.6 profile page) still make upload keys. Not
-- an overload next to the old function: PostgREST picks among overloads by
-- argument names, and one function with a default is the plain way.
drop function public.create_upload_key(text, timestamptz);

create function public.create_upload_key(
  p_name       text,
  p_expires_at timestamptz default now() + interval '1 year',
  p_scopes     text[] default '{upload}'
)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_uid    uuid := auth.uid();
  v_name   text := btrim(coalesce(p_name, ''));
  v_scopes text[];
  v_key    text;
  k        public.upload_keys;
begin
  if v_uid is null then
    raise exception 'sign in to make an upload key' using errcode = '42501';
  end if;
  if char_length(v_name) not between 1 and 60 then
    raise exception 'give the key a name of 1 to 60 characters' using errcode = '22023';
  end if;
  if p_expires_at is not null and p_expires_at <= now() then
    raise exception 'the expiry has to be in the future' using errcode = '22023';
  end if;
  -- upload first, each once
  v_scopes := array(select s from unnest(coalesce(p_scopes, '{}'::text[])) s
                     group by s order by array_position('{upload,download}'::text[], s));
  if cardinality(v_scopes) = 0
     or exists (select 1 from unnest(v_scopes) s
                 where s is null or s not in ('upload', 'download')) then
    raise exception 'a key may upload, download, or both: scopes are upload and download'
      using errcode = '22023';
  end if;

  -- One at a time per person, so two quick clicks can't both slip under the
  -- limit.
  perform 1 from public.user_profiles up where up.id = v_uid for update;
  if not found then
    raise exception 'this account has no profile yet' using errcode = '42501';
  end if;
  if (select count(*) from public.upload_keys uk
       where uk.user_id = v_uid
         and uk.revoked_at is null
         and (uk.expires_at is null or uk.expires_at > now())) >= 20 then
    raise exception 'you already have 20 active upload keys; revoke one first';
  end if;

  v_key := 'aft_' || translate(rtrim(encode(extensions.gen_random_bytes(32), 'base64'), '='), '+/', '-_');
  insert into public.upload_keys (user_id, name, prefix, secret_hash, expires_at, scopes)
  values (v_uid, v_name, left(v_key, 12),
          encode(extensions.digest(v_key, 'sha256'), 'hex'), p_expires_at, v_scopes)
  returning * into k;

  return jsonb_build_object(
    'id', k.id,
    'key', v_key,
    'name', k.name,
    'prefix', k.prefix,
    'scopes', k.scopes,
    'created_at', k.created_at,
    'expires_at', k.expires_at
  );
end;
$$;

-- ---------------------------------------------------------------------------
-- Every URL a key was given
-- ---------------------------------------------------------------------------
-- No foreign keys: the record outlives the key (a deleted account takes its
-- keys with it), the log and the flight. No client writes: only
-- key_download_urls (running as the table owner) inserts. Not in the
-- generic audit trail either: this table is a trail itself, and copying
-- every grant into audit_log would only double it.
create table public.key_download_grants (
  id         bigint generated always as identity primary key,
  key_id     uuid not null,
  user_id    uuid not null,
  log_id     uuid not null,
  flight_id  uuid not null,
  variant    text not null
               constraint key_download_grants_variant check (variant in ('sanitized', 'raw')),
  granted_at timestamptz not null default now(),
  expires_at timestamptz not null
);

create index key_download_grants_user_idx on public.key_download_grants (user_id, granted_at desc);
create index key_download_grants_key_idx on public.key_download_grants (key_id, granted_at desc);
create index key_download_grants_log_idx on public.key_download_grants (log_id);

comment on table public.key_download_grants is
  'One row per signed download URL a key was given (key_download_urls): which '
  'key, whose, which log, sanitized or raw, when. Admins read all, owners their own.';

alter table public.key_download_grants enable row level security;

create policy "own download grants or admin" on public.key_download_grants
  for select to authenticated
  using (user_id = auth.uid() or app.is_admin());

revoke all on public.key_download_grants from public, anon, authenticated;
grant select on public.key_download_grants to authenticated;

-- ---------------------------------------------------------------------------
-- Helpers (schema app; nobody but the owner may execute them)
-- ---------------------------------------------------------------------------

-- app.use_upload_key (v2.6) with a scope: the key must have it. A key without
-- it is refused like any other key (28000, the same words), with a hint that
-- names what's missing: whoever holds a working key can learn its scopes from
-- key_whoami anyway. p_scope null: any accepted key (key_whoami).
create or replace function app.use_key(p_key text, p_scope text)
returns public.upload_keys
language plpgsql
volatile
set search_path = ''
as $$
declare
  k public.upload_keys;
begin
  if p_key ~ '^aft_[A-Za-z0-9_-]{43}$' then
    select uk.* into k
      from public.upload_keys uk
     where uk.secret_hash = encode(extensions.digest(p_key, 'sha256'), 'hex')
       and uk.revoked_at is null
       and (uk.expires_at is null or uk.expires_at > now())
       and exists (
         select 1 from auth.users u
          where u.id = uk.user_id
            and u.deleted_at is null
            and (u.banned_until is null or u.banned_until <= now())
       );
  end if;
  if k.id is null then
    raise exception 'upload key not accepted' using errcode = '28000',
      hint = 'It may be mistyped, revoked or expired. Make a new one on your profile page.';
  end if;
  if p_scope is not null and not (p_scope = any (k.scopes)) then
    raise exception 'upload key not accepted' using errcode = '28000',
      hint = format('This key can''t %s logs (its scopes: %s). Make a key with "%s logs" ticked on your profile page.',
                    p_scope, array_to_string(k.scopes, ', '), initcap(p_scope));
  end if;

  if k.last_used_at is null or k.last_used_at < now() - interval '1 minute' then
    update public.upload_keys set last_used_at = now() where id = k.id;
    k.last_used_at := now();
  end if;

  perform set_config('request.jwt.claims',
    jsonb_build_object('sub', k.user_id, 'role', 'authenticated')::text, true);
  perform set_config('request.jwt.claim.sub', k.user_id::text, true);
  return k;
end;
$$;

-- The v2.6 upload functions (key_known_checksums, key_begin_upload,
-- key_finish_upload, key_fail_upload) all start with this one, so a
-- download-only key can't upload without touching them.
create or replace function app.use_upload_key(p_key text)
returns public.upload_keys
language sql
volatile
set search_path = ''
as $$
  select * from app.use_key(p_key, 'upload');
$$;

-- Can the request's user (inside a key function: the key's owner) read the
-- raw object of a log on p_flight uploaded by p_uploaded_by? Storage's "raw
-- logs owner or admin read" policy, row for row; it implies
-- app.can_view_raw_gps(flight), and both are checked so a later change to
-- either can only narrow this.
create or replace function app.key_can_read_raw(p_flight uuid, p_uploaded_by uuid)
returns boolean
language sql
stable
set search_path = ''
as $$
  select coalesce(
    app.can_view_raw_gps(p_flight)
    and (app.is_admin()
         or exists (select 1 from public.flights f
                     where f.id = p_flight
                       and (not f.gps_private
                            or f.created_by = auth.uid()
                            or f.pilot_id = auth.uid()
                            or p_uploaded_by = auth.uid()))),
    false);
$$;

-- The token storage's own createSignedUrl returns, for one object, used as
-- /storage/v1/object/sign/<url>?token=<jwt>: {url, scope: 'download', iat,
-- exp}. Storage 1.60.7 and later accept it only for reading: an upload with
-- it is refused. Older storage (prod ran 1.60.4 in Dec 2026) ignores scope
-- and would also take it, like any of its own download links, to create the
-- object at that path if nothing were there (never to overwrite: no upsert);
-- the keys only get links for objects that are there.
create or replace function app.storage_download_token(p_url text, p_iat bigint, p_exp bigint)
returns text
language plpgsql
stable
set search_path = ''
as $$
declare
  v_secret text := current_setting('app.settings.jwt_secret', true);
  v_head   text := app.base64url(convert_to('{"alg":"HS256","typ":"JWT"}', 'UTF8'));
  v_body   text;
begin
  if coalesce(v_secret, '') = '' then
    raise exception 'can''t sign the download: app.settings.jwt_secret isn''t set'
      using hint = 'PostgREST sets it from PGRST_APP_SETTINGS_JWT_SECRET; a local stack has it at database level.';
  end if;
  v_body := app.base64url(convert_to(jsonb_build_object(
    'url', p_url, 'scope', 'download', 'iat', p_iat, 'exp', p_exp)::text, 'UTF8'));
  return v_head || '.' || v_body || '.' || app.base64url(extensions.hmac(
    convert_to(v_head || '.' || v_body, 'UTF8'), convert_to(v_secret, 'UTF8'), 'sha256'));
end;
$$;

-- An object path as it goes in a URL: every byte but A-Z a-z 0-9 - . _ ~ /
-- percent-encoded (storage decodes the path before it compares it with the
-- token's url). Today's paths need none of it; imported ones might.
create or replace function app.url_path(p_path text)
returns text
language sql
immutable
strict
set search_path = ''
as $$
  select coalesce(string_agg(
           case when b between 48 and 57 or b between 65 and 90 or b between 97 and 122
                     or b in (45, 46, 47, 95, 126)
                then chr(b)
                else '%' || upper(lpad(to_hex(b), 2, '0')) end, '' order by i), '')
    from (select i, get_byte(convert_to(p_path, 'UTF8'), i) as b
            from generate_series(0, octet_length(convert_to(p_path, 'UTF8')) - 1) i) bytes;
$$;

-- The file name a log was uploaded as: the object path without its folder
-- and the 12-character checksum prefix (src/lib/logs.ts, key_begin_upload).
create or replace function app.log_file_name(p_object_path text)
returns text
language sql
immutable
strict
set search_path = ''
as $$
  select regexp_replace(regexp_replace(p_object_path, '^.*/', ''), '^[0-9a-f]{12}_', '');
$$;

-- A filter value that may be one string or a list of strings; null when the
-- filter isn't given.
create or replace function app.key_filter_list(p_filter jsonb, p_name text)
returns text[]
language plpgsql
immutable
set search_path = ''
as $$
declare
  v jsonb := p_filter -> p_name;
begin
  if v is null or jsonb_typeof(v) = 'null' then
    return null;
  end if;
  if jsonb_typeof(v) = 'string' then
    v := jsonb_build_array(v);
  end if;
  if jsonb_typeof(v) <> 'array' or jsonb_array_length(v) not between 1 and 500
     or exists (select 1 from jsonb_array_elements(v) e where jsonb_typeof(e) <> 'string') then
    raise exception 'filter % takes a string or a list of 1 to 500 strings', p_name using errcode = '22023';
  end if;
  return array(select btrim(e) from jsonb_array_elements_text(v) e);
end;
$$;

-- A filter value that's a point in time (ISO 8601; without an offset, UTC).
create or replace function app.key_filter_time(p_filter jsonb, p_name text)
returns timestamptz
language plpgsql
stable
set search_path = ''
as $$
declare
  v jsonb := p_filter -> p_name;
begin
  if v is null or jsonb_typeof(v) = 'null' then
    return null;
  end if;
  if jsonb_typeof(v) <> 'string' then
    raise exception 'filter % takes a time like 2026-12-01T00:00:00-06:00', p_name using errcode = '22023';
  end if;
  begin
    return (v #>> '{}')::timestamptz;
  exception when others then
    raise exception 'filter % takes a time like 2026-12-01T00:00:00-06:00, not %', p_name, v #>> '{}'
      using errcode = '22023';
  end;
end;
$$;

-- Log ids for the per-log calls: 1 to p_max, no nulls; each once, in the
-- order first asked.
create or replace function app.key_log_ids(p_ids uuid[], p_max integer)
returns uuid[]
language plpgsql
immutable
set search_path = ''
as $$
begin
  if p_ids is null or cardinality(p_ids) not between 1 and p_max then
    raise exception 'ask for 1 to % logs at a time', p_max using errcode = '22023';
  end if;
  if array_position(p_ids, null) is not null then
    raise exception 'log ids can''t be null' using errcode = '22023';
  end if;
  return array(select u.id from unnest(p_ids) with ordinality u(id, n)
                group by u.id order by min(u.n));
end;
$$;

-- ---------------------------------------------------------------------------
-- The key functions. key_whoami for any key; the three below need
-- 'download'; the v2.6 upload functions need 'upload' (app.use_upload_key).
-- Refusals as in v2.6: 28000 (HTTP 403) the key isn't accepted, or lacks the
-- scope (the hint says which); 22023 (400) a malformed argument; anything
-- else (400) in words.
-- ---------------------------------------------------------------------------

-- v2.6's key_whoami, for keys of either scope, with the scopes. The aircraft
-- are still the ones the owner can upload to.
create or replace function public.key_whoami(p_key text)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_caller text := current_setting('request.jwt.claims', true);
  v_sub    text := current_setting('request.jwt.claim.sub', true);
  k        public.upload_keys;
  v_uid    uuid;
  r        jsonb;
begin
  select * into k from app.use_key(p_key, null);
  v_uid := auth.uid();
  r := jsonb_build_object(
    'owner', jsonb_build_object(
      'id', v_uid,
      'name', (select up.name from public.user_profiles up where up.id = v_uid)),
    'key', jsonb_build_object(
      'id', k.id, 'name', k.name, 'prefix', k.prefix, 'expires_at', k.expires_at,
      'scopes', k.scopes),
    'aircraft', coalesce((
      select jsonb_agg(jsonb_build_object(
               'id', a.id, 'serial', a.serial, 'name', a.name,
               'fc_uid', a.fc_uid, 'type', t.name) order by a.serial)
        from public.aircraft a
        join public.aircraft_types t on t.id = a.type_id
       where a.status <> 'retired'
         and app.can_write_aircraft_data(a.id)), '[]'::jsonb)
  );
  perform app.restore_claims(v_caller, v_sub);
  return r;
end;
$$;

-- The logs the owner can see, newest flight first (its start time, or when
-- it was made when it has none), p_limit at a time (1 to 500, default 100).
-- Pass the answer's next_cursor as p_cursor for the next page; it's null on
-- the last one.
--
-- p_filter (all optional, combined with and; a list matches any of its items):
--   aircraft        serials (any case) or ids
--   types           aircraft type names (any case)
--   started_from    flight start at or after this time
--   started_to      flight start before this time
--   uploaded_since  log uploaded at or after this time
--   fc_uid          flight controller IDs, as the log's board line has them
--   flights         flight ids
--   status          log status: uploading, uploaded, parsing, parsed, error,
--                   or any (default parsed: the ones with a GPS-stripped copy)
-- An aircraft or type that doesn't exist is an error, not an empty page.
create or replace function public.key_list_logs(
  p_key    text,
  p_filter jsonb default '{}'::jsonb,
  p_cursor text default null,
  p_limit  integer default 100
)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_caller   text := current_setting('request.jwt.claims', true);
  v_sub      text := current_setting('request.jwt.claim.sub', true);
  k          public.upload_keys;
  v_filter   jsonb := coalesce(p_filter, '{}'::jsonb);
  v_list     text[];
  v_bad      text;
  v_aircraft uuid[];
  v_types    uuid[];
  v_fc       text[];
  v_flights  uuid[];
  v_status   public.flight_log_status[] := '{parsed}';
  v_from     timestamptz;
  v_to       timestamptz;
  v_uploaded timestamptz;
  v_after_at timestamptz;
  v_after_id uuid;
  v_limit    integer := coalesce(p_limit, 100);
  v_logs     jsonb;
  v_count    integer;
  v_next     text;
begin
  select * into k from app.use_key(p_key, 'download');

  if jsonb_typeof(v_filter) <> 'object' then
    raise exception 'p_filter is a JSON object, like {"aircraft": ["223040001"]}' using errcode = '22023';
  end if;
  select string_agg(f, ', ' order by f) into v_bad
    from jsonb_object_keys(v_filter) f
   where f not in ('aircraft', 'types', 'started_from', 'started_to', 'uploaded_since',
                   'fc_uid', 'flights', 'status');
  if v_bad is not null then
    raise exception 'no filter called %: aircraft, types, started_from, started_to, uploaded_since, fc_uid, flights, status', v_bad
      using errcode = '22023';
  end if;
  if v_limit not between 1 and 500 then
    raise exception 'p_limit is 1 to 500, not %', v_limit using errcode = '22023';
  end if;

  v_list := app.key_filter_list(v_filter, 'aircraft');
  if v_list is not null then
    select string_agg(x, ', ') into v_bad from unnest(v_list) x
     where not exists (select 1 from public.aircraft a
                        where a.id::text = lower(x) or lower(a.serial) = lower(x));
    if v_bad is not null then
      raise exception 'no aircraft %', v_bad using errcode = '22023';
    end if;
    v_aircraft := array(select a.id from public.aircraft a
                         where a.id::text = any (select lower(x) from unnest(v_list) x)
                            or lower(a.serial) = any (select lower(x) from unnest(v_list) x));
  end if;

  v_list := app.key_filter_list(v_filter, 'types');
  if v_list is not null then
    select string_agg(x, ', ') into v_bad from unnest(v_list) x
     where not exists (select 1 from public.aircraft_types t where lower(t.name) = lower(x));
    if v_bad is not null then
      raise exception 'no aircraft type % (there are: %)', v_bad,
        (select string_agg(t.name, ', ' order by t.name) from public.aircraft_types t)
        using errcode = '22023';
    end if;
    v_types := array(select t.id from public.aircraft_types t
                      where lower(t.name) = any (select lower(x) from unnest(v_list) x));
  end if;

  v_list := app.key_filter_list(v_filter, 'fc_uid');
  if v_list is not null then
    v_fc := array(select upper(regexp_replace(x, '\s+', ' ', 'g')) from unnest(v_list) x);
    if exists (select 1 from unnest(v_fc) x where x !~ '^[0-9A-F]{8} [0-9A-F]{8} [0-9A-F]{8}$') then
      raise exception 'flight controller IDs are three hex words, like 003D004A 33335101 31313837'
        using errcode = '22023';
    end if;
  end if;

  v_list := app.key_filter_list(v_filter, 'flights');
  if v_list is not null then
    if exists (select 1 from unnest(v_list) x
                where x !~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$') then
      raise exception 'flights takes flight ids (uuids)' using errcode = '22023';
    end if;
    v_flights := v_list::uuid[];
  end if;

  v_list := app.key_filter_list(v_filter, 'status');
  if v_list is not null then
    if 'any' = any (v_list) then
      v_status := null;
    elsif exists (select 1 from unnest(v_list) x
                   where x not in ('uploading', 'uploaded', 'parsing', 'parsed', 'error')) then
      raise exception 'status is uploading, uploaded, parsing, parsed, error or any' using errcode = '22023';
    else
      v_status := v_list::public.flight_log_status[];
    end if;
  end if;

  v_from := app.key_filter_time(v_filter, 'started_from');
  v_to := app.key_filter_time(v_filter, 'started_to');
  v_uploaded := app.key_filter_time(v_filter, 'uploaded_since');

  -- The cursor: base64url of '<sort time>|<log id>' from the last page
  if p_cursor is not null then
    begin
      v_list := string_to_array(convert_from(decode(
        rpad(translate(p_cursor, '-_', '+/'), ((char_length(p_cursor) + 3) / 4) * 4, '='),
        'base64'), 'UTF8'), '|');
      v_after_at := v_list[1]::timestamptz;
      v_after_id := v_list[2]::uuid;
    exception when others then
      v_after_at := null;
    end;
    if v_after_at is null or v_after_id is null or cardinality(v_list) <> 2 then
      raise exception 'that cursor isn''t one key_list_logs gave out' using errcode = '22023';
    end if;
  end if;

  -- Every log row is fleet-visible signed in ("logs fleet-visible"), and so
  -- are flights, aircraft, types, sites, profiles and summaries; what a key
  -- may not read (raw objects) is only described here: can_raw.
  with page as (
    select fl.*, coalesce(f.started_at, f.created_at) as sort_at
      from public.flight_logs fl
      join public.flights f on f.id = fl.flight_id
      join public.aircraft a on a.id = f.aircraft_id
     where (v_aircraft is null or f.aircraft_id = any (v_aircraft))
       and (v_types is null or a.type_id = any (v_types))
       and (v_from is null or f.started_at >= v_from)
       and (v_to is null or f.started_at < v_to)
       and (v_uploaded is null or fl.uploaded_at >= v_uploaded)
       and (v_fc is null or fl.fc_uid = any (v_fc))
       and (v_flights is null or fl.flight_id = any (v_flights))
       and (v_status is null or fl.status = any (v_status))
       and (v_after_at is null
            or (coalesce(f.started_at, f.created_at), fl.id) < (v_after_at, v_after_id))
     order by coalesce(f.started_at, f.created_at) desc, fl.id desc
     limit v_limit + 1
  ),
  items as (
    select row_number() over (order by p.sort_at desc, p.id desc) as n,
           p.sort_at, p.id,
           jsonb_build_object(
             'log_id', p.id,
             'flight_id', f.id,
             'aircraft', jsonb_build_object('id', a.id, 'serial', a.serial, 'name', a.name,
                                            'type', t.name, 'status', a.status),
             'started_at', f.started_at,
             'title', f.title,
             'notes', f.notes,
             'pilot', pilot.name,
             'site', s.name,
             'duration_s', sm.duration_s,
             'battery', case when jsonb_typeof(sm.battery) = 'object' then jsonb_build_object(
                          'mah_used', sm.battery -> 'mah_used',
                          'volt_min', sm.battery -> 'volt_min',
                          'sag_v', sm.battery -> 'sag_v') end,
             'health_score', case when jsonb_typeof(sm.health) = 'object' then sm.health -> 'score' end,
             'fc_uid', p.fc_uid,
             'fc_board', p.fc_board,
             'file_name', app.log_file_name(p.object_path),
             'status', p.status,
             'uploaded_at', p.uploaded_at,
             'gps_private', f.gps_private,
             'raw_size', (ro.metadata ->> 'size')::bigint,
             'raw_sha256', p.checksum,
             'sanitized', so.id is not null,
             'sanitized_size', (so.metadata ->> 'size')::bigint,
             'can_raw', app.key_can_read_raw(p.flight_id, p.uploaded_by)
           ) as item
      from page p
      join public.flights f on f.id = p.flight_id
      join public.aircraft a on a.id = f.aircraft_id
      join public.aircraft_types t on t.id = a.type_id
      left join public.user_profiles pilot on pilot.id = f.pilot_id
      left join public.sites s on s.id = f.site_id
      left join public.flight_log_summary sm on sm.log_id = p.id
      left join storage.objects ro on ro.bucket_id = 'flight-logs' and ro.name = p.object_path
      left join storage.objects so on so.bucket_id = 'flight-logs-sanitized' and so.name = p.sanitized_path
  )
  select coalesce(jsonb_agg(r.item order by r.n) filter (where r.n <= v_limit), '[]'::jsonb),
         count(*),
         max(app.base64url(convert_to(
               to_char(r.sort_at at time zone 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"') || '|' || r.id,
               'UTF8'))) filter (where r.n = v_limit)
    into v_logs, v_count, v_next
    from items r;

  perform app.restore_claims(v_caller, v_sub);
  return jsonb_build_object(
    'logs', v_logs,
    'next_cursor', case when v_count > v_limit then v_next end
  );
end;
$$;

-- Signed download URLs for up to 100 logs: GET <API URL><path> within
-- expires_in seconds (600). p_variant 'sanitized' (default) is the parser's
-- GPS-stripped copy, which every member may read; 'raw' is the .bin as
-- uploaded, only where the owner may read it (app.key_can_read_raw), with its
-- sha256 to check the bytes against. A log that can't be had comes back with
-- an error instead of a path:
--   unknown           no log with that id
--   not_parsed        no GPS-stripped copy yet: the parser hasn't finished it
--   no_sanitized_copy parsed, but there's no GPS-stripped copy
--   no_raw_access     the owner may not read this raw log (GPS-private)
--   not_in_storage    the raw file isn't in storage (its upload didn't finish)
-- Every URL given is recorded in key_download_grants.
create or replace function public.key_download_urls(
  p_key     text,
  p_log_ids uuid[],
  p_variant text default 'sanitized'
)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_caller text := current_setting('request.jwt.claims', true);
  v_sub    text := current_setting('request.jwt.claim.sub', true);
  k        public.upload_keys;
  v_ids    uuid[];
  v_id     uuid;
  v_log    public.flight_logs;
  v_bucket text;
  v_path   text;
  v_size   bigint;
  v_err    text;
  v_msg    text;
  v_iat    bigint := floor(extract(epoch from now()))::bigint;
  v_ttl    integer := 600;
  v_items  jsonb := '[]'::jsonb;
begin
  select * into k from app.use_key(p_key, 'download');
  if p_variant is null or p_variant not in ('sanitized', 'raw') then
    raise exception 'p_variant is sanitized (GPS-stripped, the default) or raw' using errcode = '22023';
  end if;
  v_ids := app.key_log_ids(p_log_ids, 100);
  if coalesce(current_setting('app.settings.jwt_secret', true), '') = '' then
    raise exception 'can''t sign the download: app.settings.jwt_secret isn''t set'
      using hint = 'PostgREST sets it from PGRST_APP_SETTINGS_JWT_SECRET; a local stack has it at database level.';
  end if;

  foreach v_id in array v_ids loop
    v_err := null;
    v_size := null;
    select fl.* into v_log from public.flight_logs fl where fl.id = v_id;
    if v_log.id is null then
      v_err := 'unknown'; v_msg := 'no log with that id';
    elsif p_variant = 'sanitized' then
      v_bucket := 'flight-logs-sanitized';
      v_path := v_log.sanitized_path;
      if v_path is not null then
        select (o.metadata ->> 'size')::bigint into v_size
          from storage.objects o where o.bucket_id = v_bucket and o.name = v_path;
      end if;
      if v_size is null and v_log.status <> 'parsed' then
        v_err := 'not_parsed';
        v_msg := format('no GPS-stripped copy yet: the log is %s, not parsed', v_log.status);
      elsif v_size is null then
        v_err := 'no_sanitized_copy'; v_msg := 'the log is parsed but has no GPS-stripped copy';
      end if;
    elsif not app.key_can_read_raw(v_log.flight_id, v_log.uploaded_by) then
      v_err := 'no_raw_access';
      v_msg := 'the flight is GPS-private: its raw log is for admins and the flight''s owners; the GPS-stripped copy is for everyone';
    else
      v_bucket := 'flight-logs';
      v_path := v_log.object_path;
      select (o.metadata ->> 'size')::bigint into v_size
        from storage.objects o where o.bucket_id = v_bucket and o.name = v_path;
      if v_size is null then
        v_err := 'not_in_storage'; v_msg := format('the raw file isn''t in storage (the log is %s)', v_log.status);
      end if;
    end if;

    if v_err is not null then
      v_items := v_items || jsonb_build_object('log_id', v_id, 'error', v_err, 'message', v_msg);
      continue;
    end if;

    insert into public.key_download_grants (key_id, user_id, log_id, flight_id, variant, expires_at)
    values (k.id, k.user_id, v_log.id, v_log.flight_id, p_variant, to_timestamp(v_iat + v_ttl));
    v_items := v_items || jsonb_build_object(
      'log_id', v_log.id,
      'flight_id', v_log.flight_id,
      'variant', p_variant,
      'file_name', app.log_file_name(v_log.object_path),
      'size', v_size,
      'sha256', case when p_variant = 'raw' then v_log.checksum end,
      'path', '/storage/v1/object/sign/' || v_bucket || '/' || app.url_path(v_path) || '?token='
              || app.storage_download_token(v_bucket || '/' || v_path, v_iat, v_iat + v_ttl),
      'expires_at', to_timestamp(v_iat + v_ttl),
      'expires_in', v_ttl);
  end loop;

  perform app.restore_claims(v_caller, v_sub);
  return jsonb_build_object('variant', p_variant, 'logs', v_items);
end;
$$;

-- Parameter snapshots (what the parser read from the log's PARM messages,
-- name -> value) for up to 100 logs. A log without one comes back with
-- error 'unknown' (no such log) or 'no_params' (not parsed, or none in it).
create or replace function public.key_log_params(p_key text, p_log_ids uuid[])
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_caller text := current_setting('request.jwt.claims', true);
  v_sub    text := current_setting('request.jwt.claim.sub', true);
  k        public.upload_keys;
  v_ids    uuid[];
  r        jsonb;
begin
  select * into k from app.use_key(p_key, 'download');
  v_ids := app.key_log_ids(p_log_ids, 100);
  select coalesce(jsonb_agg(
           case when ps.log_id is not null
                then jsonb_build_object('log_id', u.id, 'params', ps.params)
                when fl.id is null
                then jsonb_build_object('log_id', u.id, 'error', 'unknown', 'message', 'no log with that id')
                else jsonb_build_object('log_id', u.id, 'error', 'no_params',
                       'message', format('no parameters read from it (the log is %s)', fl.status))
           end order by u.n), '[]'::jsonb)
    into r
    from unnest(v_ids) with ordinality u(id, n)
    left join public.flight_logs fl on fl.id = u.id
    left join public.param_snapshots ps on ps.log_id = u.id;
  perform app.restore_claims(v_caller, v_sub);
  return jsonb_build_object('logs', r);
end;
$$;

-- ---------------------------------------------------------------------------
-- Who may call what (new functions are executable by PUBLIC unless revoked)
-- ---------------------------------------------------------------------------
revoke all on function app.use_key(text, text) from public, anon, authenticated, service_role;
revoke all on function app.use_upload_key(text) from public, anon, authenticated, service_role;
revoke all on function app.key_can_read_raw(uuid, uuid) from public, anon, authenticated, service_role;
revoke all on function app.storage_download_token(text, bigint, bigint) from public, anon, authenticated, service_role;
revoke all on function app.url_path(text) from public, anon, authenticated, service_role;
revoke all on function app.log_file_name(text) from public, anon, authenticated, service_role;
revoke all on function app.key_filter_list(jsonb, text) from public, anon, authenticated, service_role;
revoke all on function app.key_filter_time(jsonb, text) from public, anon, authenticated, service_role;
revoke all on function app.key_log_ids(uuid[], integer) from public, anon, authenticated, service_role;

revoke all on function public.create_upload_key(text, timestamptz, text[]) from public, anon, authenticated, service_role;
grant execute on function public.create_upload_key(text, timestamptz, text[]) to authenticated;

revoke all on function public.key_whoami(text) from public, anon, authenticated, service_role;
revoke all on function public.key_list_logs(text, jsonb, text, integer) from public, anon, authenticated, service_role;
revoke all on function public.key_download_urls(text, uuid[], text) from public, anon, authenticated, service_role;
revoke all on function public.key_log_params(text, uuid[]) from public, anon, authenticated, service_role;
grant execute on function public.key_whoami(text) to anon, authenticated;
grant execute on function public.key_list_logs(text, jsonb, text, integer) to anon, authenticated;
grant execute on function public.key_download_urls(text, uuid[], text) to anon, authenticated;
grant execute on function public.key_log_params(text, uuid[]) to anon, authenticated;

-- PostgREST caches the schema: without this the API can't see the new
-- functions and table until it restarts. Delivered when the transaction
-- commits.
notify pgrst, 'reload schema';
