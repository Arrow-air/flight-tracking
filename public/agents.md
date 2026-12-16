# Arrow flight logs for agents and scripts

How a script or an AI agent uploads and pulls flight logs on
[flights.arrowair.com](https://flights.arrowair.com) with a key, and sets a
flight's title, notes, tags and pilot. People's
how-to: [docs/keys.md](https://github.com/Arrow-air/flight-tracking/blob/main/docs/keys.md).
This page is also at https://flights.arrowair.com/agents.md.

## Ground rules

- **A person makes the key and scopes it**, on their profile page: Upload logs,
  Download logs, Edit flight details, in any mix, and an expiry. An agent
  reviewing logs needs only Download logs; one that logs a person's flights
  wants Upload logs and Edit flight details. An agent never makes, widens or
  shares keys.
- **The key is a secret.** Read it from its file (`~/.config/arrow-flights/key`,
  mode 600; `%APPDATA%\arrow-flights\key` on Windows) or the `FLIGHTS_KEY`
  environment variable. Keep it out of URLs, prompts, chat, logs, issues and
  repositories; don't print it to check it (`whoami` shows its name and
  prefix). If it leaked, ask its owner to revoke it.
- **It only goes in the JSON body of the `key_*` functions.** It's not a login
  or a bearer token: never send it in an `Authorization` header, to
  `/auth/v1`, or anywhere else.
- **A key reads what its owner reads signed in, no more.** Every member gets
  every flight, summary and parameter set, and the **GPS-stripped** copy of
  every parsed log. The **raw** log only where the owner may read it: an admin,
  a flight that isn't GPS-private, or the owner's own (made, piloted, or this
  log uploaded by them). A refused raw log is the answer, not an obstacle: use
  the GPS-stripped copy.
- **Download links are secrets for 10 minutes.** Ask for them right before
  downloading, use them once, don't log or pass them on.
- **Change only what your person asked.** With Edit flight details, set the
  title, notes, tags and pilot your person gave you, on the flights they meant.
  Other people write notes too: add yours with `append_notes` rather than
  replacing theirs, unless your person asked for that. Name the pilot `"me"`
  (the key's owner) only when your person flew it; never guess a pilot.
- Be gentle: a few downloads at a time (the CLI's `--jobs` is 3 by default, 8
  at most), and page with the cursor instead of asking for everything again.

## The easy way: the CLI

`tools/arrow_flights.py`: one file, Python 3.9+, standard library only.

```sh
curl -fsSL -o arrow_flights.py \
  https://raw.githubusercontent.com/Arrow-air/flight-tracking/main/tools/arrow_flights.py

python3 -I arrow_flights.py whoami --json
python3 -I arrow_flights.py list --aircraft 223040001 --since 2026-12-01 --json
python3 -I arrow_flights.py pull --aircraft 223040001 --since 2026-12-01 --params --json --out ./logs
python3 -I arrow_flights.py pull --flight <flight id> --raw --json --out ./logs
python3 -I arrow_flights.py upload --json path/to/logs
python3 -I arrow_flights.py upload --json --title "Endurance run 3" --tag auto --tag endurance --pilot me path/to/00000120.BIN
python3 -I arrow_flights.py edit --json --flight <flight id> --append-notes-file notes.md --add-tag crash
```

Filters for `list` and `pull` (each one given must match; a repeated one matches
any of its values): `--aircraft SERIAL`, `--type NAME`, `--since WHEN`,
`--until WHEN`, `--uploaded-since WHEN`, `--fc ID`, `--flight ID`,
`--status parsed|uploading|uploaded|parsing|error|any` (default parsed),
`--limit N` (newest first; `list` stops at 100 unless told). `WHEN` is a date
(`2026-12-01`, the computer's local midnight; `--until` takes the whole day), a
time (`2026-12-01T14:00-06:00`), or a span back from now (`7d`, `12h`). `pull`
without any filter needs `--all`.

`pull` writes `<out>/<serial>/<YYYY-MM-DD>/<file>.bin` (the GPS-stripped copy),
`<file>.raw.bin` with `--raw`, `<file>.params.json` with `--params`, and
`<out>/manifest.jsonl`: one line per log and variant with the log's
metadata (as `key_list_logs` gives it) plus `variant`, `path` (relative to
`<out>`), `bytes`, `sha256` (of the file here), `params` and `pulled_at`. A
second run fetches only what's missing or changed, and raw files are checked
against the app's sha256 after every download. Files arrive as `.part` and are
renamed when complete.

`edit --flight ID` (the flight's id, or its address in the app) sets what its
flags give: `--title TEXT`, `--notes TEXT` or `--notes-file FILE` (replace),
`--append-notes TEXT` or `--append-notes-file FILE` (add after a blank line;
`-` reads stdin), `--tag NAME` (the tags become these; repeat it or separate
with commas), `--add-tag NAME`, `--remove-tag NAME`, `--no-tags`, `--pilot
me|NAME|ID|none`. Without flags it shows the flight's details. With `--json`
it prints `key_update_flight`'s answer (below) plus `"outcome": "edited"` or
`"unchanged"`. `upload` takes the same flags for each flight it makes:
`--title` goes with the upload (any upload key), the rest go to
`key_update_flight` once the log is in, and need Edit flight details: without
it the run stops before uploading anything (exit 2). A log that was on the app
already keeps its flight's details; its line says so. `upload --json` lines
then carry `details` (the answer) and `details_error`; a flight whose details
couldn't be set makes the run exit 1, its log uploaded all the same.

With `--json`, every command prints JSON lines: one object per item, then a
summary. `pull`'s items:

```json
{"log_id": "…", "flight_id": "…", "aircraft": "223040001", "started_at": "2026-12-03T15:02:11+00:00",
 "variant": "sanitized", "outcome": "pulled", "file": "223040001/2026-12-03/00000209.bin",
 "path": "/abs/logs/223040001/2026-12-03/00000209.bin", "size": 2483710, "sha256": "…",
 "params": "/abs/logs/223040001/2026-12-03/00000209.params.json", "message": null, "dry_run": false}
```

`outcome` is `pulled`, `already there`, `no raw access`, `not available` (no
GPS-stripped copy yet, or no raw file), `failed`, or `would pull` with
`--dry-run`. The summary:
`{"summary": {"pulled": 12, "already_there": 3, "no_raw_access": 1, "not_available": 0, "failed": 0}, "bytes": 31544210, "variant": "sanitized", "out": "/abs/logs", "manifest": "/abs/logs/manifest.jsonl", "dry_run": false, "exit": 0}`.
A run that stops early prints `{"error": "…", "exit": 2}`.

Exit codes: **0** nothing failed (refused raw logs aren't failures), **1**
something failed (the line says what; running again picks up), **2** the key
or the setup (not accepted, missing scope, bad flag, unreadable key file).
The key, the storage tokens and the links never appear in the output, `-v`
included.

## The API

Everything is `POST https://supabase.arrowair.com/rest/v1/rpc/<function>` with
the public anon key as `apikey` and bearer (it's in the web app, and in
`tools/arrow_flights.py` as `DEFAULT_ANON_KEY`), JSON in, JSON out, the key as
`p_key` in the body. A small shell helper that reads the key from its file, so
it's never on a command line:

```sh
API=https://supabase.arrowair.com
ANON=eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJyb2xlIjoiYW5vbiIsImlzcyI6InN1cGFiYXNlIiwiaWF0IjoxNzk3MjY1MDg5LCJleHAiOjIxMTI2MjUwODl9.t1DhKeAe7kjp3s0TlfjFf3DP3XonzMu45y76BX0AYxU
rpc() {  # rpc FUNCTION < args.json   (needs jq 1.6+)
  jq -c --rawfile k ~/.config/arrow-flights/key '. + {p_key: ($k | rtrimstr("\n"))}' |
    curl -sS "$API/rest/v1/rpc/$1" -H "apikey: $ANON" -H "Authorization: Bearer $ANON" \
      -H "Content-Type: application/json" --data @-
}
```

### key_whoami

```sh
echo '{}' | rpc key_whoami
```
```json
{"owner": {"id": "…", "name": "Zeynep"},
 "key": {"id": "…", "name": "Zeynep's tuning agent", "prefix": "aft_Ab3dE5gH", "expires_at": null,
         "scopes": ["download"]},
 "aircraft": [{"id": "…", "serial": "223040001", "name": null, "type": "Quiver",
               "fc_uid": "003D004A 33335101 31313837"}]}
```

Any key. `scopes`: `upload`, `download`, `edit`, as the person ticked them.
`aircraft`: the ones the owner can upload to (not retired), with their flight
controller IDs.

### key_list_logs (download)

```sh
echo '{"p_filter": {"aircraft": ["223040001"], "started_from": "2026-12-01T00:00:00-06:00"}, "p_limit": 100}' |
  rpc key_list_logs
```

Arguments: `p_filter` (object, optional), `p_cursor` (from the last page),
`p_limit` (1 to 500, default 100). Filters, all optional, combined with and; a
list matches any of its items:

| Filter | Value |
| --- | --- |
| `aircraft` | serials (any case) or aircraft ids |
| `types` | aircraft type names (any case), like `"Quiver"` |
| `started_from`, `started_to` | flight start at/after, before (ISO 8601; without an offset, UTC) |
| `uploaded_since` | log uploaded at/after |
| `fc_uid` | flight controller IDs, `"003D004A 33335101 31313837"` |
| `flights` | flight ids |
| `status` | `uploading`, `uploaded`, `parsing`, `parsed` (default), `error`, or `any` |

An unknown filter, aircraft or type is an error (22023), never an empty page.
Reply, newest flight first (by its start, or when it was made if it has none):

```json
{"logs": [{
   "log_id": "…", "flight_id": "…",
   "aircraft": {"id": "…", "serial": "223040001", "name": null, "type": "Quiver", "status": "active"},
   "started_at": "2026-12-03T15:02:11+00:00", "title": "00000209.BIN", "notes": null,
   "pilot": "Erick", "site": "Fort Davis ranch", "tags": ["auto", "endurance"], "duration_s": 742.5,
   "battery": {"mah_used": 4210.3, "volt_min": 44.12, "sag_v": 3.1}, "health_score": 92,
   "fc_uid": "003D004A 33335101 31313837", "fc_board": "Pixhawk6C", "file_name": "00000209.BIN",
   "status": "parsed", "uploaded_at": "2026-12-03T16:10:44+00:00", "gps_private": true,
   "raw_size": 27311104, "raw_sha256": "…", "sanitized": true, "sanitized_size": 25120768,
   "can_raw": false}],
 "next_cursor": "…"}
```

`next_cursor` is null on the last page; pass it back as `p_cursor` (with the
same filter) for the next. `can_raw` says whether the owner may have this log
raw; `sanitized` whether its GPS-stripped copy exists; `tags` are the flight's,
sorted.

### key_download_urls (download)

```sh
echo '{"p_log_ids": ["<log id>", "<log id>"], "p_variant": "sanitized"}' | rpc key_download_urls
```

Up to 100 log ids; `p_variant` is `sanitized` (default, the GPS-stripped copy)
or `raw`. Per log, a link or the reason there's none:

```json
{"variant": "raw", "logs": [
  {"log_id": "…", "flight_id": "…", "variant": "raw", "file_name": "00000209.BIN",
   "size": 27311104, "sha256": "…", "path": "/storage/v1/object/sign/flight-logs/…?token=…",
   "expires_at": "2026-12-11T20:41:07+00:00", "expires_in": 600},
  {"log_id": "…", "error": "no_raw_access", "message": "the flight is GPS-private: …"}]}
```

Then `GET $API<path>`: nothing else needed, no headers.

```sh
curl -fsS -o 00000209.raw.bin "$API$path" && shasum -a 256 00000209.raw.bin   # compare with sha256
```

The link works for that one object, for 600 seconds; after that, or on any
other path, storage answers 400 (`InvalidJWT`, `InvalidSignature`): ask for a
new one. It isn't a login either: GoTrue and PostgREST refuse it. `sha256` is
given for raw logs (check it); GPS-stripped copies have `size`. Per-log
errors: `unknown` (no such log), `not_parsed` (no GPS-stripped copy yet),
`no_sanitized_copy`, `no_raw_access`, `not_in_storage` (the raw upload never
finished). Every link given is recorded with the key, the owner and the log
(`key_download_grants`, which the owner and admins can read).

### key_log_params (download)

```sh
echo '{"p_log_ids": ["<log id>"]}' | rpc key_log_params
```
```json
{"logs": [{"log_id": "…", "params": {"ATC_RAT_RLL_P": 0.135, "INS_GYRO_FILTER": 20}},
          {"log_id": "…", "error": "no_params", "message": "no parameters read from it (the log is parsing)"}]}
```

Up to 100 ids. The parameters the parser read from the log, name to value.

### key_update_flight (edit)

```sh
echo '{"p_flight_id": "<flight id>", "p_details": {"title": "Endurance run 3", "append_notes": "Auto mission, 14 min.",
       "add_tags": ["auto", "endurance"], "pilot": "me"}}' | rpc key_update_flight
```
```json
{"flight_id": "…", "aircraft": {"id": "…", "serial": "223040002", "name": null},
 "started_at": "2026-12-15T23:02:11+00:00", "title": "Endurance run 3", "notes": "Auto mission, 14 min.",
 "tags": ["auto", "endurance"], "pilot": {"id": "…", "name": "Erick"},
 "updated_at": "2026-12-15T23:20:05.120+00:00", "changed": ["title", "notes", "tags", "pilot"]}
```

Sets some of a flight's details; a detail left out stays as it is:

| Detail | Value |
| --- | --- |
| `title` | string, trimmed, 200 characters at most, one line; `""` or null clears it |
| `notes` | string, replaces the notes; `""` or null clears them |
| `append_notes` | string, added after a blank line (not with `notes`); not added again when it's already the last paragraph, so a retried call is safe |
| `tags` | list of names: the flight's tags become these; `[]` clears them |
| `add_tags`, `remove_tags` | lists of names to add and to take off (not with `tags`) |
| `pilot` | `"me"` (the key's owner), a profile id, a profile name (exact, any case, one person), or null / `"none"` |

Tag names are trimmed and lowercased (as the app's forms do), 1 to 40
characters, no commas or control characters; a tag nobody has used yet is
made. A flight takes 10 tags at most (taking tags off is always fine), notes
20,000 characters. The flight has to be one the owner can edit signed in: on
an aircraft they operate, or any if they're an admin. The pilot, through a
key, can be only the owner, an admin, or an operator of the flight's aircraft,
or nobody: a pilot can open the flight's raw log even when it's GPS-private.
Nothing else changes: not GPS-private, the aircraft, times, site, incident or
logs, and nothing is deleted. Any other detail is an error, not ignored.

The answer is the flight's details after the call; `changed` lists what
changed, `[]` when nothing did (then nothing was written, `updated_at` is as
it was). Every call that changes something is recorded with the key, its
owner and the fields (`key_flight_edits`, for admins), and the app's audit
trail has the old and new values. Refusals: `22023` for a malformed or
unknown detail, a name that's no one or more than one person, a bad id, a
limit; `P0001` for "that flight isn't one you can edit" and a pilot a key
can't name (the `hint` says who can); `28000` for a key without Edit flight
details.

### Uploading (upload)

The CLI's `upload` does all of this, resumes, and files each log by its
flight controller; use it unless you have a reason not to. The steps:

1. `key_known_checksums` `{"p_checksums": ["<sha256>", …]}` (up to 1000): the
   ones already on the app.
2. `key_begin_upload` `{"p_aircraft_id", "p_file_name", "p_checksum", "p_size_bytes",
   "p_started_at", "p_fc_uid", "p_fc_board", "p_session_id", "p_title",
   "p_allow_mismatch"}`: makes the flight (titled `p_title`, else the file
   name) and the log, and returns `flight_id`, `log_id`, `object_path`, `token`
   (good for 2 hours, for that one file), `put_path`, `tus_path`.
3. Send the bytes: tus to `tus_path` in 6 MB chunks with header
   `x-signature: <token>` (metadata `bucketName flight-logs`, `objectName
   <object_path>`), or one `PUT <put_path>` for a small file.
4. `key_finish_upload` `{"p_log_id"}` queues it for the parser, or
   `key_fail_upload` `{"p_log_id", "p_error"}` says it didn't finish (beginning
   the same file again resumes it).
5. With Edit flight details, `key_update_flight` on `flight_id` for the notes,
   tags and pilot.

Only `.bin` logs, 400 MB at most.

## Errors

Refusals come back as PostgREST errors, `{"code", "message", "hint"}`:

| HTTP | code | Means |
| --- | --- | --- |
| 403 | `28000` | the key isn't accepted: mistyped, revoked, expired, or its owner is gone; or it lacks the scope, and the `hint` says which ("This key can't download logs (its scopes: upload)…", "This key can't edit flight details…"). Stop and tell its owner. |
| 400 | `22023` | a malformed argument: an unknown filter, aircraft, type or flight detail, a bad time, too many ids, a bad cursor, a detail over its limit, a pilot name that's no one or several people |
| 409 | `23505` | (upload) the log is already on the app |
| 400 | `P0001` | other refusals, in words: an aircraft or flight the owner can't write, a pilot a key can't name (see `hint`) |
| 500 | `P0002` | (upload) `key_finish_upload` or `key_fail_upload` for an upload this key didn't start: don't retry it |
| 404 | `PGRST202` | no such function: the server is older than v2.9 (`key_update_flight`: v3.0) |
| 429, 5xx | | try again after a pause |

## Limits

- 500 logs per `key_list_logs` page; 100 ids per `key_download_urls` or
  `key_log_params` call.
- Download links last 600 seconds; upload tokens 2 hours.
- 400 MB per log.
- Flight details: a title of 200 characters, notes of 20,000, 10 tags of 1 to
  40 characters per flight.
- 20 active keys per person.
