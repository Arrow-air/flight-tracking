-- The storage link signers read the Supabase JWT secret from Vault (name 'jwt_secret'),
-- through app.jwt_secret(), which only postgres-owned code can call. Production runs this
-- way since Dec 14 2026: PostgREST no longer passes the secret as a setting
-- (PGRST_APP_SETTINGS_JWT_SECRET is blank) and the database has no app.settings.jwt_secret.
-- Keep it that way: never read the secret with current_setting().
--
-- A local stack still sets app.settings.jwt_secret at database level, so the first run
-- copies it into Vault when Vault has none. Safe to run twice.

do $$
begin
  if not exists (select 1 from vault.secrets where name = 'jwt_secret')
     and coalesce(current_setting('app.settings.jwt_secret', true), '') <> '' then
    perform vault.create_secret(current_setting('app.settings.jwt_secret'), 'jwt_secret',
      'Supabase JWT signing secret. Read only through app.jwt_secret().');
  end if;
end $$;

create or replace function app.jwt_secret() returns text
language sql stable security definer set search_path = '' as
$$ select decrypted_secret from vault.decrypted_secrets where name = 'jwt_secret' limit 1 $$;
alter function app.jwt_secret() owner to postgres;
revoke all on function app.jwt_secret() from public, anon, authenticated, service_role;

-- The four signers: read Vault instead of the setting (skips any already converted).
do $do$
declare r record; d text;
begin
  for r in select p.oid from pg_proc p join pg_namespace s on s.oid = p.pronamespace
            where (s.nspname, p.proname) in (('app', 'storage_download_token'), ('app', 'storage_upload_token'),
                                             ('public', 'key_download_urls'), ('public', 'key_begin_upload'))
  loop
    d := pg_get_functiondef(r.oid);
    continue when position($q$current_setting('app.settings.jwt_secret', true)$q$ in d) = 0;
    d := replace(d, $q$current_setting('app.settings.jwt_secret', true)$q$, 'app.jwt_secret()');
    d := replace(d, $q$app.settings.jwt_secret isn''t set$q$, $q$the jwt_secret in Vault isn''t set$q$);
    d := replace(d, $q$PostgREST sets it from PGRST_APP_SETTINGS_JWT_SECRET; a local stack has it at database level.$q$,
                    $q$Since Dec 14 2026 it lives in Vault (name jwt_secret), never in a GUC.$q$);
    execute d;
  end loop;
end $do$;
