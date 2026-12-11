-- Flight Tracking v2.6 — upload keys
--
-- A person makes a key on their profile page so a card reader or a companion
-- computer can upload logs as them without signing in. The rule this file is
-- built around: a key never turns into a sign-in token.
--
-- Why: GoTrue (v2.195.0, on the dev stack and on prod) accepts any HS256 token
-- signed with the project's JWT secret that names a user, whatever its aud and
-- with no session behind it, and lets it PUT /auth/v1/user (Dec 11 probe on
-- the dev stack). The database is shared with the Arrow superapp (DAO votes,
-- wallet links). A key that could be swapped for a user token could change
-- the account and reach everything the person can reach. So instead:
--
--   * A key works only through the key_* functions below. They're SECURITY
--     DEFINER, callable by anon, and each one is a single upload step for the
--     key's owner: who am I and where can I upload (key_whoami), which of
--     these files are already here (key_known_checksums), start an upload
--     (key_begin_upload), finish it (key_finish_upload), give up on it
--     (key_fail_upload). Each checks the owner's write access itself, since
--     a definer function doesn't go through RLS.
--   * The bytes go to storage with a storage upload token that
--     key_begin_upload signs: HS256 over {owner, url: 'flight-logs/<path>',
--     upsert: false, iat, exp}, the token storage itself hands out from
--     createSignedUploadUrl. It's good for one object path for two hours, as a
--     single PUT or a resumable (tus) upload, and nothing else: it has no sub,
--     so GoTrue refuses it, PostgREST refuses it, and storage refuses it on
--     any other path.
--
-- So a stolen key can add logs, as its owner, to aircraft its owner can write.
-- It can't sign in, change the account, read anything beyond the owner's
-- aircraft list and whether given checksums are already uploaded, or delete
-- anything. Revoking it stops it at once (a token it already got stays good
-- for its one file until it expires, but that log can't be finished).
--
-- Key secrets: 'aft_' + 43 base64url characters (32 random bytes), shown once
-- by create_upload_key. Only the sha256 is stored, in a column no client role
-- can read, and the audit trail for keys leaves it out.
--
-- Signing needs the JWT secret: current_setting('app.settings.jwt_secret'),
-- which prod's PostgREST sets in every request (PGRST_APP_SETTINGS_JWT_SECRET).
-- Local stacks from the Supabase CLI have it at database level already. Don't
-- add an "alter database ... set app.settings.jwt_secret" on prod: that's one
-- more place the secret lives, and it goes stale when the secret rotates.
--
-- Production has no supabase_migrations table; apply by hand, once:
--   psql --single-transaction -v ON_ERROR_STOP=1 -f 20261211130000_v26_upload_keys.sql

-- ---------------------------------------------------------------------------
-- Keys
-- ---------------------------------------------------------------------------
create table public.upload_keys (
  id           uuid primary key default gen_random_uuid(),
  user_id      uuid not null default auth.uid()
                 references public.user_profiles (id) on delete cascade,
  name         text not null
                 constraint upload_keys_name_length check (char_length(name) between 1 and 60),
  -- the first 12 characters of the key, so people can tell keys apart
  prefix       text not null
                 constraint upload_keys_prefix_format check (prefix ~ '^aft_[A-Za-z0-9_-]{8}$'),
  secret_hash  text not null
                 constraint upload_keys_secret_hash_key unique
                 constraint upload_keys_secret_hash_format check (secret_hash ~ '^[0-9a-f]{64}$'),
  created_at   timestamptz not null default now(),
  last_used_at timestamptz,
  expires_at   timestamptz,
  revoked_at   timestamptz
);

create index upload_keys_user_id_idx on public.upload_keys (user_id);

comment on table public.upload_keys is
  'Upload keys: what a card reader or companion computer uploads logs with. '
  'Made and revoked through create_upload_key / revoke_upload_key, used only '
  'through the key_* functions; never a sign-in.';
comment on column public.upload_keys.secret_hash is
  'sha256 (hex) of the key. No client role can read this column.';
comment on column public.upload_keys.expires_at is 'Null: never expires.';

-- Owners see their keys, admins see everyone's. There are no insert, update
-- or delete policies: keys are made and revoked by the functions below.
alter table public.upload_keys enable row level security;

create policy "own upload keys or admin" on public.upload_keys
  for select to authenticated
  using (user_id = auth.uid() or app.is_admin());

-- The default privileges hand new tables to anon and authenticated; take that
-- back and give signed-in people every column but the hash. A select of '*'
-- fails, so the app lists its columns.
revoke all on public.upload_keys from public, anon, authenticated;
grant select (id, user_id, name, prefix, created_at, last_used_at, expires_at, revoked_at)
  on public.upload_keys to authenticated;

-- The generic tg_audit copies whole rows, hash included, into a table admins
-- read; keys get their own trail without it. last_used_at moves with use (at
-- most once a minute) and isn't worth a row each time.
create or replace function public.tg_audit_upload_key()
returns trigger
language plpgsql
security definer
set search_path = ''
as $$
declare
  v_old jsonb;
  v_new jsonb;
begin
  if tg_op <> 'INSERT' then
    v_old := to_jsonb(old) - 'secret_hash';
  end if;
  if tg_op <> 'DELETE' then
    v_new := to_jsonb(new) - 'secret_hash';
  end if;
  if tg_op = 'UPDATE' and (v_old - 'last_used_at') = (v_new - 'last_used_at') then
    return null;
  end if;

  insert into public.audit_log (table_name, row_id, action, actor, diff)
  values (
    tg_table_name,
    coalesce(v_new, v_old) ->> 'id',
    tg_op::public.audit_action,
    auth.uid(),
    case when tg_op = 'UPDATE' then jsonb_build_object('old', v_old, 'new', v_new)
         else coalesce(v_new, v_old) end
  );
  return null;
end;
$$;

create trigger audit_upload_key
  after insert or update or delete on public.upload_keys
  for each row execute function public.tg_audit_upload_key();

-- ---------------------------------------------------------------------------
-- Which key uploaded a log
-- ---------------------------------------------------------------------------
alter table public.flight_logs
  add column upload_key_id uuid references public.upload_keys (id) on delete set null;

create index flight_logs_upload_key_id_idx on public.flight_logs (upload_key_id)
  where upload_key_id is not null;

comment on column public.flight_logs.upload_key_id is
  'The upload key this log came in with; null for the upload page and imports. '
  'Set by key_begin_upload only.';

-- Only the key functions (running as the table owner) set it: finishing or
-- failing an upload trusts it, and it's the record of which device sent the
-- log. The "update logs" policy would otherwise let anyone who can write the
-- flight change it.
create or replace function public.tg_flight_log_upload_key_guard()
returns trigger
language plpgsql
set search_path = ''
as $$
declare
  v_changed boolean;
begin
  if tg_op = 'INSERT' then
    v_changed := new.upload_key_id is not null;
  else
    v_changed := new.upload_key_id is distinct from old.upload_key_id;
  end if;
  if v_changed and current_user in ('anon', 'authenticated') then
    raise exception 'flight_logs.upload_key_id is set by key_begin_upload only'
      using errcode = '42501';
  end if;
  return new;
end;
$$;

create trigger guard_upload_key_id
  before insert or update of upload_key_id on public.flight_logs
  for each row execute function public.tg_flight_log_upload_key_guard();

-- ---------------------------------------------------------------------------
-- Making and revoking keys (signed-in people)
-- ---------------------------------------------------------------------------

-- Returns the key itself, once; only its hash is kept. Expiry defaults to a
-- year; pass null for a key that never expires.
create or replace function public.create_upload_key(
  p_name       text,
  p_expires_at timestamptz default now() + interval '1 year'
)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_uid  uuid := auth.uid();
  v_name text := btrim(coalesce(p_name, ''));
  v_key  text;
  k      public.upload_keys;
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
  insert into public.upload_keys (user_id, name, prefix, secret_hash, expires_at)
  values (v_uid, v_name, left(v_key, 12),
          encode(extensions.digest(v_key, 'sha256'), 'hex'), p_expires_at)
  returning * into k;

  return jsonb_build_object(
    'id', k.id,
    'key', v_key,
    'name', k.name,
    'prefix', k.prefix,
    'created_at', k.created_at,
    'expires_at', k.expires_at
  );
end;
$$;

-- The owner or an admin. Revoking twice keeps the first time.
create or replace function public.revoke_upload_key(p_id uuid)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  k public.upload_keys;
begin
  if auth.uid() is null then
    raise exception 'sign in to revoke an upload key' using errcode = '42501';
  end if;
  update public.upload_keys uk
     set revoked_at = coalesce(uk.revoked_at, now())
   where uk.id = p_id
     and (uk.user_id = auth.uid() or app.is_admin())
  returning * into k;
  if k.id is null then
    raise exception 'no upload key with that id is yours to revoke' using errcode = 'P0002';
  end if;
  return jsonb_build_object(
    'id', k.id,
    'user_id', k.user_id,
    'name', k.name,
    'prefix', k.prefix,
    'revoked_at', k.revoked_at
  );
end;
$$;

-- ---------------------------------------------------------------------------
-- Helpers for the key functions (schema app: not reachable through the API,
-- and nobody but the owner may execute them)
-- ---------------------------------------------------------------------------

-- The check every key function starts with. Refuses unknown, revoked and
-- expired keys, and keys of deleted or banned accounts, all with the same
-- message so a caller learns nothing about which. Then the request acts as
-- the key's owner: auth.uid() returns them, so column defaults, the
-- gps_private trigger, the audit actor and app.can_write_aircraft_data() all
-- see the owner. (auth.uid() reads request.jwt.claim.sub before
-- request.jwt.claims, so both are set.)
--
-- Only until the key function that called this returns: each one keeps the
-- caller's claims when it starts and puts them back (app.restore_claims)
-- before it returns. On an error the rollback undoes them anyway. Without
-- that, anything else in the same transaction would run as the owner too: a
-- GraphQL request (pg_graphql) can batch key_whoami with create_upload_key
-- and mint the owner a new key. (A function SET clause would do this by
-- itself, but only a superuser may attach a custom setting to a function.)
create or replace function app.use_upload_key(p_key text)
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

create or replace function app.restore_claims(p_claims text, p_sub text)
returns void
language plpgsql
volatile
set search_path = ''
as $$
begin
  perform set_config('request.jwt.claims', coalesce(p_claims, ''), true);
  perform set_config('request.jwt.claim.sub', coalesce(p_sub, ''), true);
end;
$$;

-- An upload this key started whose bytes never made it: still 'uploading',
-- or 'error' from the upload itself (key_fail_upload's message, or nothing in
-- storage). A log the parser failed on is finished; going over it again
-- would only re-queue the same failure every time a card goes in. Never
-- null: a log from the upload page (no key) is simply not this key's.
create or replace function app.key_upload_unfinished(p_log public.flight_logs, p_key public.upload_keys)
returns boolean
language sql
stable
set search_path = ''
as $$
  select coalesce(
    p_log.upload_key_id = p_key.id
    and p_log.uploaded_by = p_key.user_id
    and (
      p_log.status = 'uploading'
      or (p_log.status = 'error'
          and (coalesce(p_log.error, '') like 'upload didn''t finish%'
               or not exists (select 1 from storage.objects o
                               where o.bucket_id = 'flight-logs'
                                 and o.name = p_log.object_path)))
    ),
    false);
$$;

create or replace function app.base64url(p_bytes bytea)
returns text
language sql
immutable
strict
set search_path = ''
as $$
  -- encode() breaks base64 into 76-character lines
  select translate(rtrim(replace(encode(p_bytes, 'base64'), E'\n', ''), '='), '+/', '-_');
$$;

-- The token storage's own createSignedUploadUrl returns, for one object.
create or replace function app.storage_upload_token(p_owner uuid, p_url text, p_iat bigint, p_exp bigint)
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
    raise exception 'can''t sign the storage upload: app.settings.jwt_secret isn''t set'
      using hint = 'PostgREST sets it from PGRST_APP_SETTINGS_JWT_SECRET; a local stack has it at database level.';
  end if;
  v_body := app.base64url(convert_to(jsonb_build_object(
    'owner', p_owner, 'url', p_url, 'upsert', false, 'iat', p_iat, 'exp', p_exp)::text, 'UTF8'));
  return v_head || '.' || v_body || '.' || app.base64url(extensions.hmac(
    convert_to(v_head || '.' || v_body, 'UTF8'), convert_to(v_secret, 'UTF8'), 'sha256'));
end;
$$;

-- ---------------------------------------------------------------------------
-- The key functions. Each one acts as the key's owner from app.use_upload_key
-- until it returns, no longer (app.restore_claims). Call them with POST (they
-- write, so PostgREST's read-only GET can't run them), the key in the JSON
-- body. Refusals:
--   28000 (HTTP 403)  the key isn't accepted
--   22023 (HTTP 400)  a malformed argument
--   23505 (HTTP 409)  the log is already on the app
--   P0001/P0002 (400) anything else, in words
-- ---------------------------------------------------------------------------

-- Who the key belongs to and the aircraft it can upload to: active ones the
-- owner can write, with their flight controller IDs so an uploader can file
-- each log by its board line.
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
  select * into k from app.use_upload_key(p_key);
  v_uid := auth.uid();
  r := jsonb_build_object(
    'owner', jsonb_build_object(
      'id', v_uid,
      'name', (select up.name from public.user_profiles up where up.id = v_uid)),
    'key', jsonb_build_object(
      'id', k.id, 'name', k.name, 'prefix', k.prefix, 'expires_at', k.expires_at),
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

-- Which of these checksums (sha256, lowercase hex, up to 1000) are already on
-- the app, so an uploader skips them without reading the files again. This
-- key's own unfinished uploads are left out: key_begin_upload resumes those.
create or replace function public.key_known_checksums(p_key text, p_checksums text[])
returns text[]
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_caller text := current_setting('request.jwt.claims', true);
  v_sub    text := current_setting('request.jwt.claim.sub', true);
  k        public.upload_keys;
  r        text[];
begin
  select * into k from app.use_upload_key(p_key);
  if p_checksums is null or cardinality(p_checksums) > 1000 then
    raise exception 'send up to 1000 checksums at a time' using errcode = '22023';
  end if;
  if exists (select 1 from unnest(p_checksums) c where c is null or c !~ '^[0-9a-f]{64}$') then
    raise exception 'checksums are sha256 in 64 lowercase hex characters' using errcode = '22023';
  end if;
  r := coalesce((
    select array_agg(fl.checksum order by fl.checksum)
      from public.flight_logs fl
     where fl.checksum = any (p_checksums)
       and not app.key_upload_unfinished(fl, k)
  ), '{}');
  perform app.restore_claims(v_caller, v_sub);
  return r;
end;
$$;

-- Start (or resume) one log's upload: the flight the way the upload page
-- makes one, its flight_logs row as 'uploading', and a storage upload token
-- for the object. PUT the file to put_path, or send it with tus to tus_path
-- (header x-signature: token, metadata bucketName/objectName), then call
-- key_finish_upload.
--
-- p_fc_uid is the log's flight controller ID when the uploader read one. It's
-- only checked here; the parser writes flight_logs.fc_uid/fc_board from the
-- log itself. p_fc_board only labels messages.
create or replace function public.key_begin_upload(
  p_key            text,
  p_aircraft_id    uuid,
  p_file_name      text,
  p_checksum       text,
  p_size_bytes     bigint,
  p_started_at     timestamptz default null,
  p_fc_uid         text default null,
  p_fc_board       text default null,
  p_session_id     uuid default null,
  p_title          text default null,
  p_allow_mismatch boolean default false
)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_caller  text := current_setting('request.jwt.claims', true);
  v_sub     text := current_setting('request.jwt.claim.sub', true);
  k         public.upload_keys;
  v_ac      public.aircraft;
  v_other   public.aircraft;
  v_log     public.flight_logs;
  v_label   text;
  v_title   text := nullif(btrim(coalesce(p_title, '')), '');
  v_flight  uuid;
  v_where   text;
  v_resumed boolean := false;
  v_iat     bigint := floor(extract(epoch from now()))::bigint;
  v_ttl     integer := 7200;
  v_token   text;
begin
  select * into k from app.use_upload_key(p_key);

  if coalesce(current_setting('app.settings.jwt_secret', true), '') = '' then
    raise exception 'can''t sign the storage upload: app.settings.jwt_secret isn''t set'
      using hint = 'PostgREST sets it from PGRST_APP_SETTINGS_JWT_SECRET; a local stack has it at database level.';
  end if;

  -- The file
  if p_checksum is null or p_checksum !~ '^[0-9a-f]{64}$' then
    raise exception 'checksum must be the file''s sha256 in 64 lowercase hex characters'
      using errcode = '22023';
  end if;
  -- storage's FILE_SIZE_LIMIT on prod is 400 MB
  if p_size_bytes is null or p_size_bytes < 1 or p_size_bytes > 400 * 1024 * 1024 then
    raise exception 'size must be 1 byte to 400 MB, not %', coalesce(p_size_bytes::text, 'empty')
      using errcode = '22023';
  end if;
  if p_file_name is null or p_file_name !~* '\.bin$' or char_length(p_file_name) > 255 then
    raise exception 'only .bin logs upload with a key, not %', coalesce(p_file_name, 'an unnamed file')
      using errcode = '22023';
  end if;
  if p_fc_uid is not null and p_fc_uid !~ '^[0-9A-F]{8} [0-9A-F]{8} [0-9A-F]{8}$' then
    raise exception 'flight controller ID must be three uppercase hex words, like 003D004A 33335101 31313837'
      using errcode = '22023';
  end if;
  if char_length(p_fc_board) > 64 or char_length(v_title) > 200 then
    raise exception 'board name is 64 characters at most, title 200' using errcode = '22023';
  end if;

  -- The aircraft: active, and the owner may write its flights
  select a.* into v_ac from public.aircraft a where a.id = p_aircraft_id;
  if v_ac.id is null or not app.can_write_aircraft_data(v_ac.id) then
    raise exception 'that aircraft isn''t one you can upload to';
  end if;
  v_label := coalesce(v_ac.name || ' (' || v_ac.serial || ')', v_ac.serial);
  -- Maintenance still takes logs (a check flight after a repair); only a
  -- retired airframe is closed.
  if v_ac.status = 'retired' then
    raise exception '% is retired, and retired aircraft take no new logs', v_label;
  end if;

  -- The flight controller: never filed under another aircraft than the one
  -- it's linked to, and an aircraft linked to a different one takes the log
  -- only when the uploader says so. Nothing gets linked here.
  if p_fc_uid is not null then
    select a.* into v_other from public.aircraft a
     where a.fc_uid = p_fc_uid and a.id <> v_ac.id;
    if v_other.id is not null then
      raise exception 'flight controller % is linked to %, so its logs go there',
        concat_ws(' ', p_fc_board, p_fc_uid),
        coalesce(v_other.name || ' (' || v_other.serial || ')', v_other.serial);
    end if;
    if v_ac.fc_uid is not null and v_ac.fc_uid <> p_fc_uid and not coalesce(p_allow_mismatch, false) then
      raise exception '% is linked to flight controller %, but this log is from %',
        v_label, v_ac.fc_uid, concat_ws(' ', p_fc_board, p_fc_uid)
        using hint = 'Pass p_allow_mismatch to file it there anyway.';
    end if;
  end if;

  -- Already here? Only this key's own unfinished upload of the same file
  -- goes on, in the same rows.
  select fl.* into v_log from public.flight_logs fl where fl.checksum = p_checksum for update;
  if v_log.id is not null then
    if not app.key_upload_unfinished(v_log, k) then
      select concat_ws(', ', coalesce(a.name || ' (' || a.serial || ')', a.serial), f.title)
        into v_where
        from public.flights f join public.aircraft a on a.id = f.aircraft_id
       where f.id = v_log.flight_id;
      raise exception 'this log is already on the app: flight % (%)', v_log.flight_id, v_where
        using errcode = '23505';
    end if;
    if not exists (select 1 from public.flights f
                    where f.id = v_log.flight_id and f.aircraft_id = v_ac.id) then
      raise exception 'this file''s unfinished upload is on flight % under another aircraft; begin it with that aircraft, or delete that flight first',
        v_log.flight_id;
    end if;
    if v_log.size_bytes is distinct from p_size_bytes then
      raise exception 'this file''s unfinished upload is % bytes, not %', v_log.size_bytes, p_size_bytes
        using errcode = '22023';
    end if;
    update public.flight_logs set status = 'uploading', error = null
     where id = v_log.id
    returning * into v_log;
    v_resumed := true;
  else
    -- As the upload page makes them: no pilot or site, gps_private left to
    -- the owner's default (tg_flight_gps_default).
    insert into public.flights (aircraft_id, started_at, title, session_id, created_by)
    values (v_ac.id, p_started_at, coalesce(v_title, p_file_name), p_session_id, k.user_id)
    returning id into v_flight;
    begin
      insert into public.flight_logs
        (flight_id, object_path, checksum, size_bytes, uploaded_by, status, upload_key_id)
      values (
        v_flight,
        -- src/lib/logs.ts: <flightId>/<sha12>_<safeName>
        v_flight::text || '/' || left(p_checksum, 12) || '_'
          || regexp_replace(p_file_name, '[^A-Za-z0-9._-]+', '_', 'g'),
        p_checksum, p_size_bytes, k.user_id, 'uploading', k.id)
      returning * into v_log;
    exception when unique_violation then
      raise exception 'this log is already on the app (it was uploaded a moment ago)'
        using errcode = '23505';
    end;
  end if;

  v_token := app.storage_upload_token(k.user_id, 'flight-logs/' || v_log.object_path, v_iat, v_iat + v_ttl);
  perform app.restore_claims(v_caller, v_sub);
  return jsonb_build_object(
    'flight_id', v_log.flight_id,
    'log_id', v_log.id,
    'bucket', 'flight-logs',
    'object_path', v_log.object_path,
    'token', v_token,
    'token_expires_at', to_timestamp(v_iat + v_ttl),
    'token_expires_in', v_ttl,
    'put_path', '/storage/v1/object/upload/sign/flight-logs/' || v_log.object_path || '?token=' || v_token,
    'tus_path', '/storage/v1/upload/resumable/sign',
    'resumed', v_resumed,
    -- a resumed upload whose bytes landed last time: go straight to finish
    'object_exists', exists (select 1 from storage.objects o
                              where o.bucket_id = 'flight-logs' and o.name = v_log.object_path)
  );
end;
$$;

-- The bytes are in storage: queue the log for the parser. Only for a log this
-- key started, with the object at its path and the size it began with. A
-- second call (a retry after a lost answer) changes nothing and says so.
create or replace function public.key_finish_upload(p_key text, p_log_id uuid)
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
  v_log    public.flight_logs;
  v_size   bigint;
begin
  select * into k from app.use_upload_key(p_key);
  select fl.* into v_log from public.flight_logs fl
   where fl.id = p_log_id and fl.upload_key_id = k.id and fl.uploaded_by = k.user_id
     for update;
  if v_log.id is null or not app.can_write_flight(v_log.flight_id) then
    raise exception 'no upload with that id was started with this key' using errcode = 'P0002';
  end if;
  if not app.key_upload_unfinished(v_log, k) then
    perform app.restore_claims(v_caller, v_sub);
    return jsonb_build_object('log_id', v_log.id, 'flight_id', v_log.flight_id,
                              'status', v_log.status, 'queued', false);
  end if;

  select (o.metadata ->> 'size')::bigint into v_size
    from storage.objects o
   where o.bucket_id = 'flight-logs' and o.name = v_log.object_path;
  if not found then
    raise exception 'the file isn''t in storage yet (nothing at %)', v_log.object_path;
  end if;
  if v_size is distinct from v_log.size_bytes then
    raise exception 'storage has % bytes at %, but this upload began as %',
      coalesce(v_size::text, 'an unknown number of'), v_log.object_path, v_log.size_bytes;
  end if;

  -- tg_notify_flight_log_uploaded wakes the parser on this change
  update public.flight_logs set status = 'uploaded', error = null
   where id = v_log.id
  returning * into v_log;
  perform app.restore_claims(v_caller, v_sub);
  return jsonb_build_object('log_id', v_log.id, 'flight_id', v_log.flight_id,
                            'status', v_log.status, 'queued', true);
end;
$$;

-- The upload failed: say so on the log, in the words the upload page uses
-- for an upload that didn't finish (so it offers "Re-attach .bin"). Running
-- the uploader again resumes it.
create or replace function public.key_fail_upload(p_key text, p_log_id uuid, p_error text)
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
  v_log    public.flight_logs;
  v_msg    text := left(btrim(coalesce(p_error, '')), 500);
begin
  select * into k from app.use_upload_key(p_key);
  if v_msg = '' then
    v_msg := 'no reason given';
  end if;
  if v_msg !~* '^upload (did ?n[o'']t finish|failed)' then
    v_msg := 'upload didn''t finish: ' || v_msg;
  end if;
  update public.flight_logs fl
     set status = 'error', error = v_msg
   where fl.id = p_log_id
     and fl.upload_key_id = k.id
     and fl.uploaded_by = k.user_id
     and fl.status = 'uploading'
     and app.can_write_flight(fl.flight_id)
  returning * into v_log;
  if v_log.id is null then
    raise exception 'no unfinished upload with that id was started with this key' using errcode = 'P0002';
  end if;
  perform app.restore_claims(v_caller, v_sub);
  return jsonb_build_object('log_id', v_log.id, 'flight_id', v_log.flight_id,
                            'status', v_log.status, 'error', v_log.error);
end;
$$;

-- ---------------------------------------------------------------------------
-- Who may call what. New functions are executable by PUBLIC unless revoked,
-- and Supabase's default privileges may add anon and authenticated.
-- ---------------------------------------------------------------------------
revoke all on function public.tg_audit_upload_key() from public, anon, authenticated, service_role;
revoke all on function public.tg_flight_log_upload_key_guard() from public, anon, authenticated, service_role;
revoke all on function app.use_upload_key(text) from public, anon, authenticated, service_role;
revoke all on function app.restore_claims(text, text) from public, anon, authenticated, service_role;
revoke all on function app.key_upload_unfinished(public.flight_logs, public.upload_keys) from public, anon, authenticated, service_role;
revoke all on function app.base64url(bytea) from public, anon, authenticated, service_role;
revoke all on function app.storage_upload_token(uuid, text, bigint, bigint) from public, anon, authenticated, service_role;

revoke all on function public.create_upload_key(text, timestamptz) from public, anon, authenticated, service_role;
revoke all on function public.revoke_upload_key(uuid) from public, anon, authenticated, service_role;
grant execute on function public.create_upload_key(text, timestamptz) to authenticated;
grant execute on function public.revoke_upload_key(uuid) to authenticated;

revoke all on function public.key_whoami(text) from public, anon, authenticated, service_role;
revoke all on function public.key_known_checksums(text, text[]) from public, anon, authenticated, service_role;
revoke all on function public.key_begin_upload(text, uuid, text, text, bigint, timestamptz, text, text, uuid, text, boolean) from public, anon, authenticated, service_role;
revoke all on function public.key_finish_upload(text, uuid) from public, anon, authenticated, service_role;
revoke all on function public.key_fail_upload(text, uuid, text) from public, anon, authenticated, service_role;
grant execute on function public.key_whoami(text) to anon, authenticated;
grant execute on function public.key_known_checksums(text, text[]) to anon, authenticated;
grant execute on function public.key_begin_upload(text, uuid, text, text, bigint, timestamptz, text, text, uuid, text, boolean) to anon, authenticated;
grant execute on function public.key_finish_upload(text, uuid) to anon, authenticated;
grant execute on function public.key_fail_upload(text, uuid, text) to anon, authenticated;

-- PostgREST caches the schema: without this the API can't see the new table
-- and functions until it restarts. Delivered when the transaction commits.
notify pgrst, 'reload schema';
