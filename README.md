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

## Keys

People and their agents upload and pull logs, and set a flight's title, notes, tags and pilot,
with keys they make on their profile page:
[docs/keys.md](docs/keys.md) is the how-to for people (Mac, Linux, Windows),
[docs/agents.md](docs/agents.md) the API and CLI for scripts and AI agents (the app serves it
at `/agents.md`, and `/llms.txt` points to both; `public/agents.md` is a copy a test keeps
equal). The CLI is `tools/arrow_flights.py` (upload, pull, list, edit, whoami; one file, Python 3.9+,
standard library only); `tools/flights_upload.py` is v2.8's name for its upload, kept as a
shim that says everything the way v2.8 did. Installers: `tools/flights-upload/`.

**Security model.** A key never becomes a sign-in. GoTrue accepts any token signed with the
project's JWT secret that names a user, whatever its audience, and lets it change the account
(`PUT /auth/v1/user`), and this database is shared with the Arrow superapp. So a key is never
traded for a user token. It works only through the `key_*` database functions (SECURITY
DEFINER, callable by anon, the key in the JSON body, never in a URL or a header). Inside a
call the database acts as the owner, so defaults, triggers and permission checks see them;
the caller's claims are put back before the call returns (on an error the rollback does it),
so nothing else in the same request, such as a second call batched into one GraphQL request,
runs as the owner.

- **Scopes** (`upload_keys.scopes`, v2.9; `edit` since v3.0): any mix of `upload`, `download`
  and `edit`; keys from before v2.9 are `{upload}`, and v3.0 changed no key. Each function
  takes only keys with its scope (`app.use_key`); a key without it gets the same refusal as a
  bad key (28000) with a hint naming the scope.
- **Uploading** (v2.6, `20261211130000_v26_upload_keys.sql`): add logs, as the owner, to
  aircraft the owner can write (any but retired); the bytes go to storage with an upload
  token for one path, good for two hours. Logs are filed by flight controller; a key never
  links one.
- **Downloading** (v2.9, `20261211150000_v29_download_keys.sql`): a key reads what its owner
  reads signed in, no more. The log list, summaries and parameters are fleet-visible, and so
  is every GPS-stripped copy (`flight-logs-sanitized`). A raw log only where storage's "raw
  logs owner or admin read" policy lets the owner (`app.key_can_read_raw`: admin, flight not
  GPS-private, or made, piloted or this log uploaded by the owner; narrower than
  `app.can_view_raw_gps`, which counts the uploader for every log on the flight). The series
  (`flight_log_series`) aren't reachable. A download is a storage signed URL for one object,
  minted in SQL like storage's own: HS256 over `{url, scope: 'download', iat, exp}`, 10
  minutes. Every URL given is a row in `key_download_grants` (owners read theirs, admins all;
  no client writes; not in the generic audit trail).
- **Editing** (v3.0, `20261215220000_v30_edit_keys.sql`): `key_update_flight` sets the title,
  notes, tags and pilot of a flight the owner can edit (`app.can_write_flight`), nothing else.
  The pilot is narrower than on the flight page: only the owner, an admin or an operator of
  that flight's aircraft, since a pilot reads a GPS-private flight's raw log. Every change is
  a row in `key_flight_edits` (admins read it; no client writes) and in `audit_log` with the
  owner as actor. `key_list_logs` gives each log's tags.
- Storage before 1.60.7 also takes a download-shaped token (ours, or the app's own 1-hour
  links) on its upload route for the same path, where it can only create the object if
  nothing is there (no overwrite). 1.60.7 and later bind a token to download or upload.

Only a key's sha256 is stored, in a column no client can read; the audit trail records keys
made and revoked without it. A key stops at once when it's revoked or expires, or when its
owner is banned or deleted. Up to 20 active keys per person.

Signing needs the JWT secret. Since Dec 14 2026 it lives in Vault (name `jwt_secret`), read
only through `app.jwt_secret()` (`20261214160000_jwt_secret_in_vault.sql`), never as a
setting; a local stack copies its database-level `app.settings.jwt_secret` into Vault on
the first run.

**Tests.** `tests/keys/run.sh`: the SQL matrix (`keys_matrix.sql`: keys, scopes, every
function's refusals, what each kind of member may list, download and edit, the pilot rule,
the grant and edit trails, grants and search paths), then the HTTP end to end on the dev
stack (real GoTrue, PostgREST and Storage: uploads, signed downloads, tokens refused
elsewhere, edits). `tests/uploader/run.sh`:
the CLI's unit tests against a fake API under every python3 here (macOS's is 3.9, the oldest
supported), then the end to end on the dev stack: uploads through `flights_upload.py`, the
dev parser, then pulls (GPS-stripped, raw, parameters, a second run that fetches nothing).
CI (`.github/workflows/tools.yml`) runs the unit tests on Ubuntu, macOS and Windows with
Python 3.9 and 3.13. Against the local stack the CLI takes `--api-url http://127.0.0.1:54321
--anon-key <ANON_KEY from supabase status>` (or `FLIGHTS_API_URL` / `FLIGHTS_ANON_KEY`).

## Deployment

Openship project `flight-tracking` (Arrow org) builds `main` on push and serves it at
https://flights.arrowair.com. Build-time env (`VITE_SUPABASE_URL`,
`VITE_SUPABASE_PUBLISHABLE_KEY`) is set in the Openship project — no secrets in this repo.
