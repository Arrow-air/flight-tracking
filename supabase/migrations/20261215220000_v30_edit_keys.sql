-- Flight Tracking v3.0 — keys that edit flight details
--
-- A key may now also have the scope 'edit' ("Edit flight details" on the
-- profile page): set the title, notes, tags and pilot of a flight its owner
-- can edit, so an agent that uploads a person's logs can also write what the
-- person would have written on the flight page. Opt in per key: keys made
-- before this migration keep exactly the scopes they have (nothing here
-- touches a key row), and a key may hold any non-empty mix of upload,
-- download and edit.
--
-- Same shape as v2.6 and v2.9 (20261211130000_v26_upload_keys.sql,
-- 20261211150000_v29_download_keys.sql): a key never becomes a login, it only
-- works through the key_* SECURITY DEFINER functions, each acting as the
-- key's owner until it returns (app.restore_claims), no longer:
--
--   key_update_flight(p_key, p_flight_id, p_details)   title, notes, tags, pilot
--
-- The rule for edits: a key never does more than its owner signed in, and
-- less. Only flights app.can_write_flight allows the owner (an admin's any,
-- an operator's on their aircraft), and only title, notes, tags and pilot:
-- never the GPS-private flag, aircraft, times, site, incident, logs, who made
-- it, and never a delete. The pilot is narrower than on the flight page: the
-- pilot of a GPS-private flight reads its raw log, so a key names only its
-- owner, an admin, or an operator of that flight's aircraft (or nobody); a
-- leaked key can't open a flight to an outside account. Every call that
-- changes something leaves a row in key_flight_edits (admins read it), and
-- the generic audit trigger still records each change with the owner as actor.
--
-- Also: key_list_logs gives each log's flight tags (everything else in its
-- answer is as before), and a key without a scope gets a hint in that
-- scope's own words.
--
-- So a stolen edit key can rewrite the title, notes and tags of flights its
-- owner can edit and name its owner, an admin or an operator as pilot, each
-- change recorded twice. It can't sign in, read a raw log, upload or download
-- (unless it also has those scopes), or change anything else.
--
-- Nothing here reads the JWT secret (20261214160000_jwt_secret_in_vault.sql:
-- never with current_setting), and key_begin_upload and key_download_urls,
-- which do, are left as they are.
--
-- Production has no supabase_migrations table; apply by hand, once, before
-- the app that offers the scope is deployed:
--   psql --single-transaction -v ON_ERROR_STOP=1 -f 20261215220000_v30_edit_keys.sql

-- ---------------------------------------------------------------------------
-- Scopes: upload, download, edit, each at most once
-- ---------------------------------------------------------------------------
-- Swapping the check validates the rows and changes none. A duplicate is
-- refused as before (v2.9 refused one by counting to two).
alter table public.upload_keys drop constraint upload_keys_scopes_valid;
alter table public.upload_keys add constraint upload_keys_scopes_valid
  check (cardinality(scopes) between 1 and 3
         and scopes <@ '{upload,download,edit}'::text[]
         and cardinality(array_remove(scopes, 'upload')) >= cardinality(scopes) - 1
         and cardinality(array_remove(scopes, 'download')) >= cardinality(scopes) - 1
         and cardinality(array_remove(scopes, 'edit')) >= cardinality(scopes) - 1);

comment on column public.upload_keys.scopes is
  'What the key may do: upload (add logs as its owner), download (read logs as '
  'its owner), edit (title, notes, tags and pilot of flights its owner can edit), '
  'in any mix. Keys from before v2.9 have {upload}.';

-- The v2.9 function with edit among the scopes; same arguments, so the
-- profile page's call and its grants stay.
create or replace function public.create_upload_key(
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
  -- upload, download, edit, each once
  v_scopes := array(select s from unnest(coalesce(p_scopes, '{}'::text[])) s
                     group by s order by array_position('{upload,download,edit}'::text[], s));
  if cardinality(v_scopes) = 0
     or exists (select 1 from unnest(v_scopes) s
                 where s is null or s not in ('upload', 'download', 'edit')) then
    raise exception 'a key may upload, download and edit flight details, in any mix: scopes are upload, download and edit'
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

-- v2.9's check with the hint in each scope's words: "can't upload logs",
-- "can't download logs" as before, "can't edit flight details" for edit,
-- each naming the box to tick on the profile page.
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
      hint = case p_scope
        when 'edit' then format('This key can''t edit flight details (its scopes: %s). Make a key with "Edit flight details" ticked on your profile page.',
                                array_to_string(k.scopes, ', '))
        else format('This key can''t %s logs (its scopes: %s). Make a key with "%s logs" ticked on your profile page.',
                    p_scope, array_to_string(k.scopes, ', '), initcap(p_scope))
      end;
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

-- ---------------------------------------------------------------------------
-- Every flight a key changed
-- ---------------------------------------------------------------------------
-- Like key_download_grants: no foreign keys (the record outlives the key, the
-- account and the flight), no client writes (only key_update_flight, running
-- as the table owner, inserts), not in the generic audit trail (it is a trail;
-- what changed, old and new, is in audit_log under the flight). Admins read it.
create table public.key_flight_edits (
  id        bigint generated always as identity primary key,
  key_id    uuid not null,
  user_id   uuid not null,
  flight_id uuid not null,
  fields    text[] not null
              constraint key_flight_edits_fields
                check (cardinality(fields) between 1 and 4 and fields <@ '{title,notes,tags,pilot}'::text[]),
  edited_at timestamptz not null default now()
);

create index key_flight_edits_user_idx on public.key_flight_edits (user_id, edited_at desc);
create index key_flight_edits_key_idx on public.key_flight_edits (key_id, edited_at desc);
create index key_flight_edits_flight_idx on public.key_flight_edits (flight_id);

comment on table public.key_flight_edits is
  'One row per key_update_flight call that changed a flight: which key, whose, '
  'which flight, which of title, notes, tags and pilot, when. Admins read it; '
  'the changes themselves are in audit_log.';

alter table public.key_flight_edits enable row level security;

create policy "admins read key flight edits" on public.key_flight_edits
  for select to authenticated
  using (app.is_admin());

-- The default privileges hand new tables and sequences to anon and
-- authenticated; signed-in people get select (RLS leaves admins' rows only),
-- nothing else.
revoke all on public.key_flight_edits from public, anon, authenticated;
grant select on public.key_flight_edits to authenticated;
revoke all on sequence public.key_flight_edits_id_seq from public, anon, authenticated;

-- ---------------------------------------------------------------------------
-- Helpers (schema app; nobody but the owner may execute them)
-- ---------------------------------------------------------------------------

-- A text detail: a JSON string, trimmed of leading and trailing whitespace
-- (the flight page's Edit form trims), empty as null; null when absent or
-- null.
create or replace function app.key_detail_text(p_details jsonb, p_name text)
returns text
language plpgsql
immutable
set search_path = ''
as $$
declare
  v jsonb := p_details -> p_name;
begin
  if v is null or jsonb_typeof(v) = 'null' then
    return null;
  end if;
  if jsonb_typeof(v) <> 'string' then
    raise exception '% takes a string%, not %', p_name,
      case when p_name in ('title', 'notes') then ' (or null to clear it)' else '' end, jsonb_typeof(v)
      using errcode = '22023';
  end if;
  return nullif(regexp_replace(v #>> '{}', '^\s+|\s+$', '', 'g'), '');
end;
$$;

-- A list of tag names: a JSON array of up to 50 strings, each trimmed and
-- lowercased as Quick Log does, 1 to 40 characters, no commas (Quick Log
-- splits on them) or control characters; each once, in the order given.
-- Null when absent; an empty list for [] or null.
create or replace function app.key_tag_names(p_details jsonb, p_name text)
returns text[]
language plpgsql
immutable
set search_path = ''
as $$
declare
  v     jsonb := p_details -> p_name;
  e     jsonb;
  t     text;
  v_out text[] := '{}';
begin
  if v is null then
    return null;
  end if;
  if jsonb_typeof(v) = 'null' then
    return v_out;
  end if;
  if jsonb_typeof(v) <> 'array' or jsonb_array_length(v) > 50 then
    raise exception '% takes a list of up to 50 tag names, like ["auto", "endurance"]', p_name
      using errcode = '22023';
  end if;
  for e in select x from jsonb_array_elements(v) x loop
    if jsonb_typeof(e) <> 'string' then
      raise exception '% takes tag names as strings, not %', p_name, jsonb_typeof(e) using errcode = '22023';
    end if;
    t := lower(regexp_replace(e #>> '{}', '^\s+|\s+$', '', 'g'));
    if t ~ '[,[:cntrl:]]' then
      raise exception 'a tag name has no commas or control characters, unlike "%"',
        left(regexp_replace(t, '[[:cntrl:]]', '?', 'g'), 60) using errcode = '22023';
    end if;
    if char_length(t) not between 1 and 40 then
      raise exception 'a tag name is 1 to 40 characters, unlike "%"', left(t, 60) using errcode = '22023';
    end if;
    if not t = any (v_out) then
      v_out := v_out || t;
    end if;
  end loop;
  return v_out;
end;
$$;

-- ---------------------------------------------------------------------------
-- key_update_flight. Refusals as in v2.6 and v2.9: 28000 (HTTP 403) the key
-- isn't accepted, or lacks 'edit' (the hint says so); 22023 (400) a malformed
-- detail; P0001 (400) anything else, in words. (Not P0002: PostgREST answers
-- that one with a 500, which clients retry.)
-- ---------------------------------------------------------------------------

-- Set some of a flight's title, notes, tags and pilot. p_details names only
-- what changes; a detail left out stays as it is:
--   title         string, trimmed, 200 characters at most; "" or null clears it
--   notes         string, replaces the notes; "" or null clears them
--   append_notes  string, added after a blank line (not with notes); not again
--                 when it's already the last paragraph (a retried call)
--   tags          list of names: the flight's tags become these; [] clears them
--   add_tags      list of names to add       } not with tags
--   remove_tags   list of names to take off  }
--   pilot         "me" (the key's owner), a profile id, a profile name (exact,
--                 any case, one person), or null / "none" for no pilot
-- Notes are 20,000 characters at most after the change, a flight 10 tags.
-- Tag names are trimmed and lowercased; a missing tag is made, by the owner.
-- Through a key the pilot can be only the owner, an admin, or an operator of
-- the flight's aircraft. Any other detail is an error, not ignored.
--
-- Returns the flight's details after the call and `changed`, the details
-- that changed. A call that changes nothing changes nothing: no write, no
-- trail row, updated_at as it was.
create or replace function public.key_update_flight(p_key text, p_flight_id uuid, p_details jsonb)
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
  f          public.flights;
  v_bad      text;
  v_title    text;
  v_notes    text;
  v_append   text;
  v_pv       jsonb;
  v_pname    text;
  v_pilot    uuid;
  v_matches  uuid[];
  v_want     text[];
  v_add      text[];
  v_drop     text[];
  v_have     text[];
  v_link     text[] := '{}';
  v_unlink   text[] := '{}';
  v_tag      text;
  v_tag_id   uuid;
  v_n        integer;
  v_new_pilot boolean := false;
  v_changed  text[] := '{}';
  r          jsonb;
begin
  select * into k from app.use_key(p_key, 'edit');

  -- What's asked, checked whole before anything is looked up or changed
  if p_details is null or jsonb_typeof(p_details) <> 'object' then
    raise exception 'p_details is a JSON object, like {"title": "Hover test", "add_tags": ["auto"]}'
      using errcode = '22023';
  end if;
  select string_agg(d, ', ' order by d) into v_bad
    from jsonb_object_keys(p_details) d
   where d not in ('title', 'notes', 'append_notes', 'tags', 'add_tags', 'remove_tags', 'pilot');
  if v_bad is not null then
    raise exception 'no flight detail called %: title, notes, append_notes, tags, add_tags, remove_tags, pilot', v_bad
      using errcode = '22023';
  end if;
  if p_details ? 'notes' and p_details ? 'append_notes' then
    raise exception 'notes replaces the notes and append_notes adds to them: send one of them'
      using errcode = '22023';
  end if;
  if p_details ? 'tags' and (p_details ? 'add_tags' or p_details ? 'remove_tags') then
    raise exception 'tags replaces the tags; add_tags and remove_tags change some: send tags, or add_tags and remove_tags'
      using errcode = '22023';
  end if;
  v_title := app.key_detail_text(p_details, 'title');
  if char_length(v_title) > 200 then
    raise exception 'title is 200 characters at most, not %', char_length(v_title) using errcode = '22023';
  end if;
  if v_title ~ '[[:cntrl:]]' then
    raise exception 'title is one line, without control characters' using errcode = '22023';
  end if;
  v_notes := app.key_detail_text(p_details, 'notes');
  v_append := app.key_detail_text(p_details, 'append_notes');
  v_want := app.key_tag_names(p_details, 'tags');
  v_add := app.key_tag_names(p_details, 'add_tags');
  v_drop := app.key_tag_names(p_details, 'remove_tags');
  select string_agg(a, ', ') into v_bad from unnest(v_add) a where a = any (v_drop);
  if v_bad is not null then
    raise exception '% is in both add_tags and remove_tags', v_bad using errcode = '22023';
  end if;
  if p_details ? 'pilot' then
    v_pv := p_details -> 'pilot';
    if jsonb_typeof(v_pv) not in ('null', 'string') then
      raise exception 'pilot is "me", a profile id, a profile name, or null or "none" for no pilot'
        using errcode = '22023';
    end if;
  end if;
  if p_flight_id is null then
    raise exception 'p_flight_id is the flight''s id (the end of its address in the app)' using errcode = '22023';
  end if;

  -- The flight: one the owner may edit, held until this call is done so two
  -- calls on it go one after the other
  select fl.* into f from public.flights fl where fl.id = p_flight_id for update;
  if f.id is null or not app.can_write_flight(f.id) then
    raise exception 'that flight isn''t one you can edit'
      using hint = 'A key edits flights its owner can edit signed in: on aircraft they operate, or any if they''re an admin.';
  end if;

  -- title
  if p_details ? 'title' and v_title is distinct from f.title then
    v_changed := v_changed || 'title'::text;
  end if;

  -- notes. An append whose text is already the notes' last paragraph is a
  -- retry of a call whose answer got lost: it isn't added twice.
  if v_append is not null then
    v_notes := nullif(regexp_replace(coalesce(f.notes, ''), '\s+$', ''), '');
    v_notes := case when v_notes is null then v_append
                    when v_notes = v_append or right(v_notes, char_length(v_append) + 2) = E'\n\n' || v_append
                      then f.notes
                    else v_notes || E'\n\n' || v_append end;
  elsif not p_details ? 'notes' then
    v_notes := f.notes;
  end if;
  if v_notes is distinct from f.notes then
    if char_length(v_notes) > 20000 then
      raise exception 'notes are 20,000 characters at most; these would be %', char_length(v_notes)
        using errcode = '22023';
    end if;
    v_changed := v_changed || 'notes'::text;
  end if;

  -- pilot (before anything is written)
  if p_details ? 'pilot' then
    v_pname := regexp_replace(coalesce(v_pv #>> '{}', ''), '^\s+|\s+$', '', 'g');
    if jsonb_typeof(v_pv) = 'null' or lower(v_pname) in ('', 'none') then
      v_pilot := null;
    elsif lower(v_pname) = 'me' then
      v_pilot := k.user_id;
    elsif v_pname ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$' then
      select up.id into v_pilot from public.user_profiles up where up.id = v_pname::uuid;
      if v_pilot is null then
        raise exception 'no profile has the id %', v_pname using errcode = '22023';
      end if;
    else
      v_matches := array(select up.id from public.user_profiles up
                          where lower(btrim(up.name)) = lower(v_pname));
      if cardinality(v_matches) = 0 then
        raise exception 'nobody on the app is called "%"', left(v_pname, 100) using errcode = '22023',
          hint = 'Give the pilot''s name as their profile has it, their profile id, or "me".';
      elsif cardinality(v_matches) > 1 then
        raise exception 'more than one person on the app is called "%"', left(v_pname, 100)
          using errcode = '22023', hint = 'Give the pilot''s profile id instead.';
      end if;
      v_pilot := v_matches[1];
    end if;
    if v_pilot is distinct from f.pilot_id then
      -- A flight's pilot reads its raw log even when it's GPS-private
      if v_pilot is not null and v_pilot <> k.user_id
         and not exists (select 1 from public.user_profiles up
                          where up.id = v_pilot and 'admin'::public.user_role = any (up.roles))
         and not exists (select 1 from public.aircraft_operators ao
                          where ao.aircraft_id = f.aircraft_id and ao.user_id = v_pilot) then
        raise exception '% can''t be made this flight''s pilot with a key',
          coalesce((select '"' || up.name || '"' from public.user_profiles up
                     where up.id = v_pilot and nullif(btrim(up.name), '') is not null), 'that person')
          using hint = 'With a key, the pilot is the key''s owner ("me"), an admin, an operator of the flight''s aircraft, or nobody. Anyone else: set it on the flight page, signed in.';
      end if;
      v_new_pilot := true;
    end if;
  end if;

  -- tags: names compare in any case; a new link is to the lowercase tag
  select coalesce(array_agg(tg.name order by tg.name), '{}') into v_have
    from public.flight_tags ft join public.tags tg on tg.id = ft.tag_id
   where ft.flight_id = f.id;
  if v_want is not null then
    v_unlink := array(select h from unnest(v_have) h where not lower(h) = any (v_want));
    v_link := array(select w from unnest(v_want) with ordinality u(w, n)
                     where not w = any (select lower(h) from unnest(v_have) h) order by n);
  else
    v_unlink := array(select h from unnest(v_have) h where lower(h) = any (coalesce(v_drop, '{}')));
    v_link := array(select a from unnest(coalesce(v_add, '{}')) with ordinality u(a, n)
                     where not a = any (select lower(h) from unnest(v_have) h) order by n);
  end if;
  v_n := cardinality(v_have) - cardinality(v_unlink) + cardinality(v_link);
  if cardinality(v_link) > 0 and v_n > 10 then
    raise exception 'a flight takes 10 tags at most; this would give it %', v_n using errcode = '22023';
  end if;
  if cardinality(v_unlink) > 0 then
    delete from public.flight_tags ft
     using public.tags tg
     where ft.flight_id = f.id and tg.id = ft.tag_id and tg.name = any (v_unlink);
  end if;
  foreach v_tag in array v_link loop
    insert into public.tags (name, created_by) values (v_tag, k.user_id) on conflict (name) do nothing;
    select tg.id into v_tag_id from public.tags tg where tg.name = v_tag;
    insert into public.flight_tags (flight_id, tag_id) values (f.id, v_tag_id) on conflict do nothing;
  end loop;
  if cardinality(v_unlink) > 0 or cardinality(v_link) > 0 then
    v_changed := v_changed || 'tags'::text;
  end if;

  if v_new_pilot then
    v_changed := v_changed || 'pilot'::text;
  end if;

  -- One write for the lot (updated_at moves only when something changed), and
  -- the trail
  if cardinality(v_changed) > 0 then
    update public.flights fl
       set title    = case when 'title' = any (v_changed) then v_title else fl.title end,
           notes    = case when 'notes' = any (v_changed) then v_notes else fl.notes end,
           pilot_id = case when 'pilot' = any (v_changed) then v_pilot else fl.pilot_id end
     where fl.id = f.id
    returning * into f;
    insert into public.key_flight_edits (key_id, user_id, flight_id, fields)
    values (k.id, k.user_id, f.id, v_changed);
  end if;

  r := jsonb_build_object(
    'flight_id', f.id,
    'aircraft', (select jsonb_build_object('id', a.id, 'serial', a.serial, 'name', a.name)
                   from public.aircraft a where a.id = f.aircraft_id),
    'started_at', f.started_at,
    'title', f.title,
    'notes', f.notes,
    'tags', coalesce((select jsonb_agg(tg.name order by tg.name)
                        from public.flight_tags ft join public.tags tg on tg.id = ft.tag_id
                       where ft.flight_id = f.id), '[]'::jsonb),
    'pilot', (select jsonb_build_object('id', up.id, 'name', up.name)
                from public.user_profiles up where up.id = f.pilot_id),
    'updated_at', f.updated_at,
    'changed', to_jsonb(v_changed)
  );
  perform app.restore_claims(v_caller, v_sub);
  return r;
end;
$$;

-- ---------------------------------------------------------------------------
-- key_list_logs: v2.9's, with each log's flight tags (names, sorted). Every
-- other field and the paging are as they were.
-- ---------------------------------------------------------------------------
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
             'tags', coalesce((select jsonb_agg(tg.name order by tg.name)
                                 from public.flight_tags ft
                                 join public.tags tg on tg.id = ft.tag_id
                                where ft.flight_id = f.id), '[]'::jsonb),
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

-- ---------------------------------------------------------------------------
-- Who may call what (new functions are executable by PUBLIC unless revoked)
-- ---------------------------------------------------------------------------
revoke all on function app.key_detail_text(jsonb, text) from public, anon, authenticated, service_role;
revoke all on function app.key_tag_names(jsonb, text) from public, anon, authenticated, service_role;
revoke all on function app.use_key(text, text) from public, anon, authenticated, service_role;

revoke all on function public.create_upload_key(text, timestamptz, text[]) from public, anon, authenticated, service_role;
grant execute on function public.create_upload_key(text, timestamptz, text[]) to authenticated;

revoke all on function public.key_update_flight(text, uuid, jsonb) from public, anon, authenticated, service_role;
revoke all on function public.key_list_logs(text, jsonb, text, integer) from public, anon, authenticated, service_role;
grant execute on function public.key_update_flight(text, uuid, jsonb) to anon, authenticated;
grant execute on function public.key_list_logs(text, jsonb, text, integer) to anon, authenticated;

-- PostgREST caches the schema: without this the API can't see the new
-- function and table until it restarts. Delivered when the transaction
-- commits.
notify pgrst, 'reload schema';
