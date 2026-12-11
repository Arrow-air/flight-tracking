# Arrow Flight Tracking

Flight tracking platform for Arrow aircraft — ground-up rebuild designed to run on
Arrow's own infrastructure ([Openship](https://ship.arrowair.com) + self-hosted Supabase).

Succeeds [`project-flight-tracking`](https://github.com/Arrow-air/project-flight-tracking),
which remains the reference for the previous schema and holds the legacy data until import.

## Stack

- **Frontend:** Vue 3 + Vite + TypeScript (SPA)
- **Backend:** self-hosted Supabase at `supabase.arrowair.com` — Postgres 17, GoTrue auth,
  PostgREST, Realtime, Storage
- **Log parsing:** DataFlash/MAVLink parsing will live in a standalone service (not an edge
  function) — TBD during rebuild
- **Hosting/CD:** Openship on Arrow Prod; every push to `main` auto-deploys

## Development

```sh
cp .env.example .env   # fill in the anon key
npm install
npm run dev
```

`npm run build` produces a static bundle in `dist/`. `npm run typecheck` runs vue-tsc.

The local Supabase stack runs on the CLI's defaults: there is no
`supabase/config.toml`, so the CLI names the project after the checkout's
directory (`flight-tracking`, containers `supabase_*_flight-tracking`, API on
54321, Postgres on 54322). Run `supabase db reset` and `tests/rls/run.sh` from a
checkout with that directory name; from a worktree named anything else they
look for a stack that isn't there.

## Authentication

Email/password auth (GoTrue) is always on. **GitHub OAuth** is feature-flagged in the
frontend: the "Continue with GitHub" button on `/login` renders only when the build has
`VITE_GITHUB_AUTH_ENABLED=true`. Enable the flag only for builds that target a GoTrue
instance with the GitHub provider configured (see below) — with the flag off, nothing
GitHub-related ships in the UI.

### GoTrue server env (set on the auth container, NOT read by Vite)

| Variable | Value |
| --- | --- |
| `GOTRUE_EXTERNAL_GITHUB_ENABLED` | `true` |
| `GOTRUE_EXTERNAL_GITHUB_CLIENT_ID` | `Ov23liqSDMPkyBhht5hG` (the Arrow OAuth app) |
| `GOTRUE_EXTERNAL_GITHUB_SECRET` | from the secrets store — **never commit** |
| `GOTRUE_EXTERNAL_GITHUB_REDIRECT_URI` | `https://supabase.arrowair.com/auth/v1/callback` |

The GitHub OAuth app's authorization callback URL must match
`GOTRUE_EXTERNAL_GITHUB_REDIRECT_URI` exactly. After GoTrue completes the exchange it
redirects the browser back to the app origin (`signInWithOAuth` passes
`redirectTo: window.location.origin`), so `GOTRUE_SITE_URL` /
`GOTRUE_URI_ALLOW_LIST` must include `https://flights.arrowair.com` or GoTrue will
fall back to its configured site URL.

### Flow and provisioning

- `src/lib/auth.ts` `signInWithGitHub()` → `supabase.auth.signInWithOAuth({ provider:
  'github' })` → GitHub → GoTrue callback → redirect to the app origin with tokens in
  the URL hash. supabase-js (`detectSessionInUrl`) consumes them before the router
  guard's `initAuth()` resolves — no dedicated callback route is needed.
- A failed callback (user denies the prompt, provider error) comes back with
  `error`/`error_description` params instead; `src/lib/oauthCallback.ts` captures and
  strips them at bootstrap and `/login` shows the message.
- First login provisioning: the `on_auth_user_created` trigger
  (`supabase/migrations/20260810210200_helpers.sql`) inserts a `user_profiles` row for
  every new `auth.users` row — email or OAuth — with `roles` defaulting to
  `{operator}` and no aircraft assignments. GitHub metadata is used for the display
  name (`full_name`, then `user_name`, then the email local-part). No extra migration
  is needed for OAuth users.

### Sign in once across Arrow apps

- The session lives in app.arrowair.com's storage: `src/lib/supabase.ts` gives
  supabase-js the storage from `src/lib/sessionBridge.ts`, which reaches
  `https://app.arrowair.com/session-bridge.html` in a hidden frame. That page answers
  only https://flights.arrowair.com, so signing in or out here or on the superapp does
  both, and nothing is shared with the rest of arrowair.com (the forum and the website
  are hosted elsewhere). A copy stays here, marked `<key>-shared`, and answers while the
  bridge doesn't (no answer within 4 s; it's tried again after 30 s), so a slow or
  missing app.arrowair.com doesn't sign anyone out.
- This app keeps its own sign-in, as before the bridge, when the frame can't see
  app.arrowair.com's storage: Safari and every iPhone browser give a frame under another
  address storage of its own, gone when the browser closes, and a browser that never
  opened app.arrowair.com has nothing to share yet. The bridge tells which (`shared` in
  its hello): app.arrowair.com marks its storage whenever it opens as a page of its own.
  So sign-in once works in Chrome, Edge and Firefox, not in Safari or on iPhones.
- A sign-in this app kept itself (from before the bridge, or made while the bridge didn't
  answer) moves to the bridge when it next answers, unless app.arrowair.com has a newer
  one of the same account. If app.arrowair.com holds another account, this app keeps its
  own until someone signs out here.
- Signing in or out in a superapp tab reloads an open flights tab when the account
  changes (`initAuth` in `src/lib/auth.ts`).
- Deploy app.arrowair.com first: until it has `session-bridge.html`, the frame gets the
  superapp's own page instead, and every first load here waits 4 s for an answer.
- Sign-in links use PKCE (`flowType: 'pkce'`): a link back from GitHub or an email signs
  in only the browser that asked for it, so nobody can send a link that signs someone into
  another account. A confirmation link opened in another browser still confirms the
  address; they then sign in with their password. A reset link brings them to `/login`,
  which asks for the new password when supabase-js reports `PASSWORD_RECOVERY`.
- `VITE_SESSION_HUB` picks another bridge origin (local tests); empty turns it off.
  Unset, the bridge is used only on flights.arrowair.com, so local dev keeps its own
  sign-in.

### Manual test plan (requires the provider secret; cannot be run locally)

1. Set the four `GOTRUE_EXTERNAL_GITHUB_*` vars on the GoTrue container and restart it.
2. Deploy/serve a build with `VITE_GITHUB_AUTH_ENABLED=true`.
3. `/login` → "Continue with GitHub" → authorize on GitHub → you land back on the app
   signed in (fleet page, no `#access_token` left in the URL).
4. With a GitHub account that has never signed in: after step 3, the sidebar shows
   role `operator`, `/flights/new` shows no assignable aircraft, and
   `user_profiles` has a new row (name from GitHub, `roles = {operator}`) with zero
   `aircraft_operators` rows — identical to a fresh email signup.
5. Repeat but click **Cancel** on the GitHub authorize screen: you land on `/login`
   with a "GitHub sign-in failed: …" banner and a clean URL.
6. Sign out; confirm you return to `/login` and the button still works for an
   already-provisioned GitHub user (no duplicate profile row).

## Database

Schema migrations live in `supabase/migrations/` and are applied to the self-hosted
Supabase. Studio is available at https://supabase.arrowair.com (credentials with the team).

## Storage

Logs over 6 MB go up resumably (tus) through
`https://supabase.arrowair.com/storage/v1/upload/resumable`. Storage builds each upload's
URL from the request it sees, and behind the Openship edge and Kong that request says
`http` and Kong's port 8000, so the storage service needs (set on the storage container,
NOT read by Vite):

| Variable | Value |
| --- | --- |
| `STORAGE_PUBLIC_URL` | `https://supabase.arrowair.com` |
| `REQUEST_ALLOW_X_FORWARDED_PATH` | `true` (keeps Kong's `/storage/v1` prefix) |

Without them, upload URLs come back as `http://supabase.arrowair.com:8000/upload/resumable/…`,
which no browser can reach from an https page. The app then uses single-request uploads
(storage's `FILE_SIZE_LIMIT`, no resume). To check: start an upload of a log over 6 MB and
look at the `Location` header of the `POST …/upload/resumable` response.

## Upload keys

A card reader or a companion computer uploads logs with its owner's upload key. People
make keys on their profile page (a name, and 90 days, 1 year or never; the key is shown
once) and revoke them there; admins see and revoke everyone's on the admin page. Up to
20 active keys per person.

**What a key can do:** add logs, as its owner, to aircraft its owner can write (any but retired),
one file at a time. Each log gets a flight the way the upload page makes one (title = the
file name, no pilot, the owner's GPS-private default) and is recorded as the owner's,
with the key in `flight_logs.upload_key_id`.

**What it can't:** sign in, change the account, read anything beyond its owner's aircraft
list and whether given checksums are already uploaded, edit or delete anything, or link
a flight controller to an aircraft. A log whose flight controller is linked to another
aircraft is refused; so is one for an aircraft linked to a different flight controller,
unless the uploader asks for it (`p_allow_mismatch`).

**Why it never signs in:** GoTrue accepts any token signed with the project's JWT secret
that names a user, whatever its audience, and lets it change the account
(`PUT /auth/v1/user`), and this database is shared with the Arrow superapp. So a key is
never traded for a user token. It works only through the `key_*` database functions
(SECURITY DEFINER; each one upload step done as the owner), and the bytes go to storage
with an upload token for one file path, good for two hours. That token names no user:
GoTrue and PostgREST refuse it, and storage refuses it on any other path. Inside a call
the database acts as the owner (defaults, triggers and permission checks all see them);
the caller is put back before the call returns, so nothing else in the same request, such
as a second call batched into one GraphQL request, runs as the owner.

Only a key's sha256 is stored, in a column no client can read; the audit trail records
keys made and revoked without it. A key stops at once when it's revoked or expires, or
when its owner is banned or deleted.

For an uploader: every call is `POST /rest/v1/rpc/<function>` with the anon key as
`apikey` and the key in the JSON body (never in a URL).

| Step | Call | Gives |
| --- | --- | --- |
| Who am I | `key_whoami(p_key)` | owner, key, aircraft the owner can write, retired ones left out (with `fc_uid`) |
| What's already here | `key_known_checksums(p_key, p_checksums)`, up to 1000 sha256 | those on the app, except this key's unfinished uploads |
| Start | `key_begin_upload(p_key, p_aircraft_id, p_file_name, p_checksum, p_size_bytes, p_started_at, p_fc_uid, p_fc_board, p_session_id, p_title, p_allow_mismatch)` | `flight_id`, `log_id`, `object_path`, `token`, `token_expires_at`, `put_path`, `tus_path`, `resumed`, `object_exists` |
| Upload | `PUT <put_path>`, or tus to `<tus_path>` with header `x-signature: <token>` and 6 MB chunks | |
| Finish | `key_finish_upload(p_key, p_log_id)` | the log is queued for the parser |
| Or give up | `key_fail_upload(p_key, p_log_id, p_error)` | the log says the upload didn't finish |

Starting the same file again with the same key resumes it in the same rows with a fresh
token (`resumed: true`). Refusals come back as PostgREST errors: `28000` (HTTP 403) the
key isn't accepted, `22023` (400) a bad argument, `23505` (409) the log is already on the
app, anything else (400) in words.

Signing needs the JWT secret as `app.settings.jwt_secret`. Production's PostgREST sets it
in every request (`PGRST_APP_SETTINGS_JWT_SECRET`); a local stack from the Supabase CLI
has it at database level already. Tests: `tests/keys/run.sh` (SQL matrix, then the HTTP
end to end on the dev stack).

## Uploading with a key

`tools/flights_upload.py` is the uploader for keys: one file, Python 3.9 or newer, standard
library only (macOS's `/usr/bin/python3`, Debian's `python3`). It runs by hand, on a Mac
with a card reader (every card, as it's mounted) and on a companion computer (a timer).

1. **Make a key** on your profile page (Upload keys): a name like "Barn MacBook card
   reader" and an expiry. It's shown once.
2. **Save it** where only you can read it (a key file others can read is refused), and check
   it:

   ```sh
   (umask 077; mkdir -p ~/.config/arrow-flights; pbpaste > ~/.config/arrow-flights/key)
   python3 -I tools/flights_upload.py whoami   # owner, key, aircraft you can upload to
   ```

   (`pbpaste` is the Mac clipboard; elsewhere `cat > ~/.config/arrow-flights/key`, paste,
   Ctrl-D.) `--key-file FILE` or `FLIGHTS_UPLOAD_KEY` work too.
3. **Upload** files and folders (`*.bin`, any case, folders searched all the way down), or
   every mounted card's `APM/LOGS` with `--cards`:

   ```sh
   python3 -I tools/flights_upload.py --dry-run ~/Downloads/logs   # what it would do
   python3 -I tools/flights_upload.py ~/Downloads/logs
   python3 -I tools/flights_upload.py --cards
   ```

   Each log goes to the aircraft linked to its flight controller (the board line it
   starts with), always. A log whose flight controller isn't linked to an aircraft you can
   upload to goes to `--aircraft SERIAL` when you give one (refused if that aircraft is
   linked to another flight controller, unless `--force-aircraft`); otherwise it's left
   **unmatched** and its flight controller ID is printed: link it on the aircraft's page
   and the next run files it. Logs already on the app are skipped by checksum, logs
   changed in the last 2 minutes (`--min-age`) wait for a later run, and nothing on the card
   is changed or deleted. Each log gets a flight the way the upload page makes one (the
   file name as title, no pilot, your GPS-private default), one session per aircraft per
   run, and the parser does the rest. The bytes go up with tus in 6 MB chunks, the storage
   token in a header, never in a URL; an upload cut short is resumed by the next run.

   It prints a line per file (uploaded, already there, unmatched, too new, failed) and a
   summary; `--json` gives JSON lines, `--log FILE` appends the same lines. Exit 0 when
   nothing failed, 1 when something did, 2 for a key or config problem. It remembers each
   file's checksum in a state file in your cache folder, so a card that goes back in isn't
   read end to end again, and only one run goes at a time. The key and the storage tokens
   are never printed, not even with `--verbose`.
4. **Card watcher on a Mac**: `tools/flights-upload/macos/install.sh` copies the uploader to
   `~/Library/Application Support/arrow-flights/`, asks for the key if it isn't saved yet,
   and installs a LaunchAgent that runs `--cards --notify` every time a volume is mounted.
   Each run appends to `~/Library/Logs/arrow-flights/upload.log`; a notification says when
   logs were uploaded, failed or left unmatched. The first card makes macOS ask whether
   python3 may access files on a removable volume: someone at the Mac has to click Allow,
   once (System Settings > Privacy & Security > Files and Folders, if it was refused).
   `uninstall.sh` takes it out again. `FLIGHTS_UPLOAD_ARGS="--aircraft Q-0003"` before
   `install.sh` adds a fallback aircraft to every run.
5. **Companion computer**: a systemd timer uploads its log folder every 5 minutes;
   `tools/flights-upload/linux/README.md` has the install lines.

Against the local dev stack: `--api-url http://127.0.0.1:54321 --anon-key <ANON_KEY from
supabase status>` (or `FLIGHTS_API_URL` / `FLIGHTS_ANON_KEY`). Tests: `tests/uploader/run.sh`
(unit tests under every python3 here, then the end to end on the dev stack with the
fixture logs and the dev parser).

## Deployment

Openship project `flight-tracking` (Arrow org) builds `main` on push and serves it at
https://flights.arrowair.com. Build-time env (`VITE_SUPABASE_URL`,
`VITE_SUPABASE_PUBLISHABLE_KEY`) is set in the Openship project — no secrets in this repo.
