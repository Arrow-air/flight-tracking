#!/usr/bin/env python3
"""Keys end to end on the local dev stack: real GoTrue, PostgREST and
Storage, called the way an uploader or a puller would (stdlib only, like the
tool).

What it proves:
  * a person signs in and makes a key; the key's hash isn't readable;
  * with nothing but the key (and the anon key every client has): whoami,
    known checksums, begin, a single PUT for a small log, a resumable (tus)
    upload for a log over 6 MB that's interrupted, failed, and resumed with a
    fresh token, then finish: 'uploaded', and 'parsed' when the dev parser
    is running (--expect-parsed waits for it);
  * the storage upload token is good for its one path and nothing else:
    GoTrue and PostgREST refuse it, storage refuses it on another path;
  * the key isn't a bearer token anywhere, and a revoked key stops at once;
  * v2.9: a download-only key lists both logs and gets a signed link per log
    that returns the exact bytes with nothing else sent, raw and GPS-stripped;
    the link is refused on another path, once expired, by GoTrue and
    PostgREST, and for an upload (scope download); every link is in
    key_download_grants for its owner; an upload key can't pull and a
    download key can't upload; the download key isn't a bearer either;
  * v3.0: an edit key sets the title, notes, tags and pilot of the uploaded
    flight (what the flight page and key_list_logs then show), appends
    notes, names only allowed pilots, refuses unknown details and flights
    its owner can't edit, can't upload or download; the upload key can't
    edit; every change is one key_flight_edits row that the admin reads and
    the owner and anon can't; a revoked edit key stops at once.

Usage, from the main checkout with the dev stack up:
  python3 tests/keys/e2e.py [--small FILE] [--big FILE] [--expect-parsed]
Without --small/--big it uploads fixtures/nas-logs/00000021.BIN and
00000037.BIN when they're there, otherwise random bytes. It makes three
aircraft (E2E-KEY-1 and -3 assigned to operator@example.com, -2 not) through
psql in the db container and removes everything it made at the end.
"""
import argparse
import base64
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DB = "supabase_db_flight-tracking"
OPERATOR = ("operator@example.com", "password123")
ADMIN = ("thomas@arrowair.com", "password123")  # the local seed's
CHUNK = 6 * 1024 * 1024
FC3 = "EEEE0003 EEEE0003 EEEE0003"

results = []


def check(name, ok, detail=""):
    results.append(bool(ok))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + ("" if ok else f" :: {detail}"))
    return ok


def psql(sql):
    out = subprocess.run(
        ["docker", "exec", "-i", DB, "psql", "-U", "postgres", "-d", "postgres", "-X", "-q", "-At",
         "-v", "ON_ERROR_STOP=1"],
        input=sql, capture_output=True, text=True)
    if out.returncode:
        raise SystemExit(f"psql failed: {out.stderr.strip()}")
    return out.stdout.strip()


def stack():
    out = subprocess.run(["supabase", "status", "-o", "json"], cwd=REPO, capture_output=True, text=True)
    if out.returncode:
        out = subprocess.run(["/opt/homebrew/bin/supabase", "status", "-o", "json"], cwd=REPO,
                             capture_output=True, text=True)
    try:
        return json.loads(out.stdout[out.stdout.index("{"):])
    except ValueError:
        raise SystemExit("supabase status gave nothing: is the dev stack up (run from the main checkout)?")


class Api:
    def __init__(self, url, anon, service):
        self.url, self.anon, self.service = url.rstrip("/"), anon, service

    def call(self, method, path, headers=None, body=None, data=None):
        h = {"apikey": self.anon}
        h.update(headers or {})
        if body is not None:
            data = json.dumps(body).encode()
            h.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(self.url + path, method=method, headers=h, data=data)
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    def rpc(self, fn, args, bearer=None):
        st, _, raw = self.call("POST", f"/rest/v1/rpc/{fn}",
                               {"Authorization": f"Bearer {bearer or self.anon}"}, body=args)
        try:
            return st, json.loads(raw or b"null")
        except ValueError:
            return st, raw.decode(errors="replace")


def header(h, name):
    for k, v in h.items():
        if k.lower() == name.lower():
            return v
    return None


def tus_meta(d):
    return ",".join(f"{k} {base64.b64encode(v.encode()).decode()}" for k, v in d.items())


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def pick_files(args, tmp):
    small = args.small or os.path.join(REPO, "fixtures/nas-logs/00000021.BIN")
    big = args.big or os.path.join(REPO, "fixtures/nas-logs/00000037.BIN")
    if not os.path.exists(small):
        small = os.path.join(tmp, "E2ESMALL.BIN")
        with open(small, "wb") as f:
            f.write(os.urandom(300 * 1024))
    if not os.path.exists(big):
        big = os.path.join(tmp, "E2EBIG.BIN")
        with open(big, "wb") as f:
            f.write(os.urandom(7 * 1024 * 1024 + 12345))
    return small, big


def cleanup(api):
    """Everything this script makes: objects through the storage API, rows through psql."""
    paths = psql("""
      select coalesce(string_agg(x, E'\\n'), '') from (
        select 'flight-logs' || chr(9) || fl.object_path x
          from public.flight_logs fl join public.flights f on f.id = fl.flight_id
          join public.aircraft a on a.id = f.aircraft_id where a.serial like 'E2E-KEY-%'
        union all
        select 'flight-logs-sanitized' || chr(9) || fl.sanitized_path
          from public.flight_logs fl join public.flights f on f.id = fl.flight_id
          join public.aircraft a on a.id = f.aircraft_id
         where a.serial like 'E2E-KEY-%' and fl.sanitized_path is not null) s;""")
    by_bucket = {}
    for line in filter(None, paths.splitlines()):
        bucket, name = line.split("\t", 1)
        by_bucket.setdefault(bucket, []).append(name)
    for bucket, names in by_bucket.items():
        api.call("DELETE", f"/storage/v1/object/{bucket}",
                 {"apikey": api.service, "Authorization": f"Bearer {api.service}"}, body={"prefixes": names})
    psql("""
      delete from public.key_download_grants
       where key_id in (select id from public.upload_keys where name like 'e2e %')
          or flight_id in (select f.id from public.flights f join public.aircraft a on a.id = f.aircraft_id
                            where a.serial like 'E2E-KEY-%');
      delete from public.key_flight_edits
       where key_id in (select id from public.upload_keys where name like 'e2e %')
          or flight_id in (select f.id from public.flights f join public.aircraft a on a.id = f.aircraft_id
                            where a.serial like 'E2E-KEY-%');
      delete from public.tags where name like 'e2e-%';
      delete from public.flights where aircraft_id in (select id from public.aircraft where serial like 'E2E-KEY-%');
      delete from public.aircraft_operators where aircraft_id in (select id from public.aircraft where serial like 'E2E-KEY-%');
      delete from public.aircraft where serial like 'E2E-KEY-%';
      delete from public.upload_keys where name like 'e2e %';""")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--small", help="a .bin under 6 MB (single PUT)")
    ap.add_argument("--big", help="a .bin over 6 MB (tus)")
    ap.add_argument("--expect-parsed", action="store_true", help="wait for the dev parser to parse both")
    args = ap.parse_args()

    st = stack()
    api = Api(st["API_URL"], st["ANON_KEY"], st["SERVICE_ROLE_KEY"])
    tmp = tempfile.mkdtemp(prefix="keys-e2e-")
    small, big = pick_files(args, tmp)
    sizes = {p: os.path.getsize(p) for p in (small, big)}
    sums = {p: sha256(p) for p in (small, big)}
    if not (sizes[small] <= CHUNK < sizes[big]):
        raise SystemExit("--small must be at most 6 MB and --big over 6 MB")

    cleanup(api)
    psql(f"""
      insert into public.aircraft (serial, name, type_id, status, fc_uid, created_by)
      select s, n, (select id from public.aircraft_types where name = 'Quiver'), 'active', fc,
             '11111111-1111-1111-1111-111111111111'
        from (values ('E2E-KEY-1', 'Key e2e 1', null), ('E2E-KEY-2', 'Key e2e 2', null),
                     ('E2E-KEY-3', 'Key e2e 3', '{FC3}')) v(s, n, fc);
      insert into public.aircraft_operators (aircraft_id, user_id, granted_by)
      select id, '33333333-3333-3333-3333-333333333333', '11111111-1111-1111-1111-111111111111'
        from public.aircraft where serial in ('E2E-KEY-1', 'E2E-KEY-3');""")
    ac = dict(line.split("|") for line in psql(
        "select serial, id from public.aircraft where serial like 'E2E-KEY-%'").splitlines())

    try:
        run(api, ac, small, big, sizes, sums, args)
    finally:
        cleanup(api)
    total, passed = len(results), sum(results)
    print(f"TOTAL={total} PASS={passed} FAIL={total - passed}")
    return 0 if total and passed == total else 1


def run(api, ac, small, big, sizes, sums, args):
    # --- a person signs in and makes a key ---------------------------------
    code, _, raw = api.call("POST", "/auth/v1/token?grant_type=password",
                            body={"email": OPERATOR[0], "password": OPERATOR[1]})
    session = json.loads(raw)
    user_token, user_id = session.get("access_token"), (session.get("user") or {}).get("id")
    check("operator signs in (GoTrue password grant)", code == 200 and user_token, raw[:200])

    code, made = api.rpc("create_upload_key", {"p_name": "e2e uploader"}, bearer=user_token)
    key = (made or {}).get("key", "") if isinstance(made, dict) else ""
    check("create_upload_key as the operator: aft_ key, shown once", code == 200 and key.startswith("aft_")
          and len(key) == 47 and made.get("prefix") == key[:12], f"{code} {made}")
    code, body = api.rpc("create_upload_key", {"p_name": "e2e anon"})
    check("create_upload_key as anon refused (401)", code == 401, f"{code} {body}")

    cols = "id,user_id,name,prefix,created_at,last_used_at,expires_at,revoked_at"
    code, _, raw = api.call("GET", f"/rest/v1/upload_keys?select={cols}&name=eq.e2e%20uploader",
                            {"Authorization": f"Bearer {user_token}"})
    listed = json.loads(raw) if code == 200 else []
    check("the owner lists the key with its columns", code == 200 and len(listed) == 1
          and listed[0]["id"] == made["id"], f"{code} {raw[:200]}")
    for sel in ("secret_hash", "*"):
        code, _, raw = api.call("GET", f"/rest/v1/upload_keys?select={sel}",
                                {"Authorization": f"Bearer {user_token}"})
        check(f"select={sel} on upload_keys refused for the owner ({code})",
              code in (401, 403) and json.loads(raw).get("code") == "42501", f"{code} {raw[:200]}")

    # --- the uploader: the key and the anon key, nothing else ---------------
    code, me = api.rpc("key_whoami", {"p_key": key})
    serials = {a["serial"]: a for a in (me or {}).get("aircraft", [])} if code == 200 else {}
    check("key_whoami: owner is the operator (auth.uid() inside)", code == 200
          and me["owner"]["id"] == user_id and me["key"]["id"] == made["id"], f"{code} {me}")
    check("key_whoami: lists E2E-KEY-1 and -3 (with its FC), not the unassigned -2",
          "E2E-KEY-1" in serials and "E2E-KEY-3" in serials and "E2E-KEY-2" not in serials
          and serials["E2E-KEY-3"]["fc_uid"] == FC3 and serials["E2E-KEY-3"]["type"] == "Quiver",
          json.dumps(serials)[:300])

    code, known = api.rpc("key_known_checksums", {"p_key": key, "p_checksums": [sums[small], sums[big]]})
    check("key_known_checksums: neither file is on the app yet", code == 200 and known == [], f"{code} {known}")

    session_id = str(uuid.uuid4())

    def begin(path, aircraft="E2E-KEY-1", k=None):
        return api.rpc("key_begin_upload", {
            "p_key": k or key, "p_aircraft_id": ac[aircraft], "p_file_name": os.path.basename(path),
            "p_checksum": sums[path], "p_size_bytes": sizes[path],
            "p_started_at": "2026-12-11T15:00:00Z", "p_session_id": session_id})

    # --- small log: one PUT -------------------------------------------------
    code, b1 = begin(small)
    ok = check("key_begin_upload (small): rows made, token, not resumed", code == 200
               and b1.get("resumed") is False and b1.get("object_exists") is False
               and b1["put_path"].endswith("?token=" + b1["token"]), f"{code} {b1}")
    if not ok:
        return
    token = b1["token"]
    with open(small, "rb") as f:
        data = f.read()
    other = b1["object_path"].rsplit("/", 1)[0] + "/elsewhere.BIN"
    code, _, raw = api.call("PUT", f"/storage/v1/object/upload/sign/flight-logs/{other}?token={token}",
                            {"Content-Type": "application/octet-stream"}, data=data)
    check("the token on another path: storage refuses it", code >= 400 and b"nvalid" in raw, f"{code} {raw[:200]}")
    code, _, raw = api.call("PUT", b1["put_path"], {"Content-Type": "application/octet-stream"}, data=data)
    check("single PUT with only the token (no Authorization)", code == 200, f"{code} {raw[:200]}")
    code, _, raw = api.call("PUT", b1["put_path"], {"Content-Type": "application/octet-stream"}, data=data)
    check("the same PUT again: refused (upsert false)", code >= 400, f"{code} {raw[:200]}")

    # the token anywhere else
    bearer = {"Authorization": f"Bearer {token}"}
    code, _, raw = api.call("GET", "/auth/v1/user", bearer)
    check("GoTrue GET /user with the storage token refused", code in (401, 403), f"{code} {raw[:200]}")
    code, _, raw = api.call("PUT", "/auth/v1/user", bearer, body={"data": {"e2e": "x"}})
    check("GoTrue PUT /user with the storage token refused", code in (401, 403), f"{code} {raw[:200]}")
    code, _, raw = api.call("GET", "/rest/v1/flight_logs?select=id&limit=1", bearer)
    check("PostgREST with the storage token: nothing (anon at most)",
          code in (401, 403) or (code == 200 and json.loads(raw) == []), f"{code} {raw[:200]}")
    code, _, raw = api.call("POST", f"/storage/v1/object/flight-logs/{other}",
                            {**bearer, "Content-Type": "application/octet-stream"}, data=b"x")
    check("storage's signed-in upload with the storage token refused", code >= 400, f"{code} {raw[:200]}")

    # the key isn't a bearer token
    kb = {"Authorization": f"Bearer {key}"}
    code, _, raw = api.call("GET", "/auth/v1/user", kb)
    check("GoTrue with the key as bearer refused", code in (401, 403), f"{code} {raw[:200]}")
    code, _, raw = api.call("GET", "/rest/v1/aircraft?select=id&limit=1", kb)
    check("PostgREST with the key as bearer refused", code in (401, 403), f"{code} {raw[:200]}")

    # storage fills owner_id (text) from the token's owner; older versions also the owner uuid
    owner_size = psql(f"select coalesce(owner_id, owner::text, '') || '|' || coalesce(metadata->>'size', '') "
                      f"from storage.objects where bucket_id = 'flight-logs' and name = '{b1['object_path']}'")
    check("the stored object belongs to the key's owner, at its size",
          owner_size == f"{user_id}|{sizes[small]}", owner_size)
    code, f1 = api.rpc("key_finish_upload", {"p_key": key, "p_log_id": b1["log_id"]})
    check("key_finish_upload (small): queued for the parser", code == 200 and f1.get("queued") is True
          and f1.get("status") == "uploaded", f"{code} {f1}")

    # --- big log: tus, interrupted, failed, resumed with a fresh token -------
    code, b2 = begin(big)
    ok = check("key_begin_upload (big)", code == 200 and b2.get("resumed") is False, f"{code} {b2}")
    if not ok:
        return
    with open(big, "rb") as f:
        blob = f.read()
    meta = tus_meta({"bucketName": "flight-logs", "objectName": b2["object_path"],
                     "contentType": "application/octet-stream"})
    tus = {"Tus-Resumable": "1.0.0"}
    code, h, raw = api.call("POST", b2["tus_path"], {**tus, "x-signature": b2["token"],
                            "Upload-Length": str(len(blob)), "Upload-Metadata": meta})
    loc = header(h, "Location") or ""
    ok = check("tus create at /upload/resumable/sign with x-signature", code == 201 and loc, f"{code} {raw[:200]}")
    if not ok:
        return
    upath = "/storage/v1" + loc.split("/storage/v1", 1)[1]
    code, h, raw = api.call("PATCH", upath, {**tus, "x-signature": b2["token"], "Upload-Offset": "0",
                            "Content-Type": "application/offset+octet-stream"}, data=blob[:CHUNK])
    check("tus first 6 MB chunk", code == 204 and header(h, "Upload-Offset") == str(CHUNK), f"{code} {raw[:200]}")

    # the uploader loses its connection and says so
    code, fl = api.rpc("key_fail_upload", {"p_key": key, "p_log_id": b2["log_id"], "p_error": " connection dropped "})
    check("key_fail_upload: 'upload didn't finish: connection dropped'", code == 200
          and fl.get("error") == "upload didn't finish: connection dropped", f"{code} {fl}")
    code, known = api.rpc("key_known_checksums", {"p_key": key, "p_checksums": [sums[small], sums[big]]})
    check("known checksums: the small one, not this key's unfinished big one",
          code == 200 and known == [sums[small]], f"{code} {known}")

    time.sleep(1.1)  # a later iat, so the fresh token differs
    code, b3 = begin(big)
    check("key_begin_upload again: resumed, same rows, fresh token", code == 200 and b3.get("resumed") is True
          and b3["log_id"] == b2["log_id"] and b3["flight_id"] == b2["flight_id"]
          and b3["token"] != b2["token"], f"{code} {b3}")
    code, h, raw = api.call("HEAD", upath, {**tus, "x-signature": b3["token"]})
    offset = int(header(h, "Upload-Offset") or -1)
    check("tus HEAD with the fresh token: resumes at 6 MB", code == 200 and offset == CHUNK, f"{code} {h}")
    while 0 <= offset < len(blob):
        code, h, raw = api.call("PATCH", upath, {**tus, "x-signature": b3["token"], "Upload-Offset": str(offset),
                                "Content-Type": "application/offset+octet-stream"},
                                data=blob[offset:offset + CHUNK])
        if code != 204:
            break
        offset = int(header(h, "Upload-Offset"))
    check("tus rest of the file with the fresh token", offset == len(blob), f"{code} {raw[:200]} offset={offset}")
    code, f2 = api.rpc("key_finish_upload", {"p_key": key, "p_log_id": b2["log_id"]})
    check("key_finish_upload (big, tus): queued", code == 200 and f2.get("queued") is True, f"{code} {f2}")
    code, f2b = api.rpc("key_finish_upload", {"p_key": key, "p_log_id": b2["log_id"]})
    check("key_finish_upload again: no-op", code == 200 and f2b.get("queued") is False, f"{code} {f2b}")

    # --- what the app shows -------------------------------------------------
    ids = f"{b1['log_id']},{b2['log_id']}"
    code, _, raw = api.call("GET", f"/rest/v1/flight_logs?id=in.({ids})&select=id,status,uploaded_by,upload_key_id,"
                            "flight_id,flights(title,created_by,pilot_id,session_id,gps_private)",
                            {"Authorization": f"Bearer {user_token}"})
    rows = json.loads(raw) if code == 200 else []
    check("both logs: uploaded/parsing/parsed, by the owner with this key, flights as the upload page makes them",
          len(rows) == 2 and all(r["status"] in ("uploaded", "parsing", "parsed") and r["uploaded_by"] == user_id
                                 and r["upload_key_id"] == made["id"] and r["flights"]["created_by"] == user_id
                                 and r["flights"]["pilot_id"] is None and r["flights"]["session_id"] == session_id
                                 and r["flights"]["gps_private"] is True for r in rows), f"{code} {raw[:400]}")

    code, dup = begin(small)
    check("the small log again: 409 naming its flight", code == 409 and b1["flight_id"] in str(dup), f"{code} {dup}")

    if args.expect_parsed:
        deadline, states = time.time() + 180, {}
        while time.time() < deadline:
            states = dict(line.split("|", 1) for line in psql(
                f"select id, status || '|' || coalesce(fc_uid, '') from public.flight_logs "
                f"where id in ('{b1['log_id']}', '{b2['log_id']}')").splitlines())
            if all(s.startswith(("parsed", "error")) for s in states.values()):
                break
            time.sleep(2)
        check("the dev parser parsed both (fc_uid read from the log)",
              all(s.startswith("parsed|") and len(s) > len("parsed|") for s in states.values()), json.dumps(states))
    else:
        print("(parse not checked: pass --expect-parsed with the dev parser running)")

    run_downloads(api, ac, small, sizes, sums, b1, b2, key, user_token, args)
    run_edits(api, ac, b1, key, user_token, user_id)

    # --- revoke -------------------------------------------------------------
    code, rv = api.rpc("revoke_upload_key", {"p_id": made["id"]}, bearer=user_token)
    check("the owner revokes the key", code == 200 and rv.get("revoked_at"), f"{code} {rv}")
    code, body = api.rpc("key_whoami", {"p_key": key})
    check("a revoked key stops at once (403, 28000)", code == 403 and body.get("code") == "28000", f"{code} {body}")


def get(api, path, headers=None):
    """A GET with only the given headers (no apikey): what a signed link needs."""
    req = urllib.request.Request(api.url + path, method="GET", headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def run_downloads(api, ac, small, sizes, sums, b1, b2, up_key, user_token, args):
    """v2.9: a download key, the three download functions, and the links."""
    big_path = [p for p in sizes if p != small][0]
    code, made = api.rpc("create_upload_key", {"p_name": "e2e downloader", "p_scopes": ["download"]},
                         bearer=user_token)
    dkey = made.get("key", "") if isinstance(made, dict) else ""
    check("create_upload_key with p_scopes [download]: a download-only key", code == 200
          and dkey.startswith("aft_") and made.get("scopes") == ["download"], f"{code} {made}")
    code, me = api.rpc("key_whoami", {"p_key": dkey})
    check("key_whoami takes it and says its scopes", code == 200 and me["key"]["scopes"] == ["download"],
          f"{code} {me}")
    code, me = api.rpc("key_whoami", {"p_key": up_key})
    check("the v2.6 key says it's upload-only", code == 200 and me["key"]["scopes"] == ["upload"], f"{code} {me}")

    code, body = api.rpc("key_list_logs", {"p_key": up_key, "p_filter": {}})
    check("the upload key can't list logs (403, 28000; the hint names download)", code == 403
          and body.get("code") == "28000" and "can't download" in (body.get("hint") or ""), f"{code} {body}")
    code, body = api.rpc("key_begin_upload", {
        "p_key": dkey, "p_aircraft_id": ac["E2E-KEY-1"], "p_file_name": "never.BIN", "p_checksum": "0" * 64,
        "p_size_bytes": 10})
    check("the download key can't begin an upload (403, 28000; the hint names upload)", code == 403
          and body.get("code") == "28000" and "can't upload" in (body.get("hint") or ""), f"{code} {body}")

    code, listed = api.rpc("key_list_logs", {"p_key": dkey, "p_filter": {"aircraft": ["e2e-key-1"], "status": "any"}})
    logs = {x["log_id"]: x for x in listed.get("logs", [])} if code == 200 else {}
    one, two = logs.get(b1["log_id"], {}), logs.get(b2["log_id"], {})
    check("key_list_logs: both logs, raw size and sha256, raw readable (the operator uploaded them)",
          code == 200 and set(logs) == {b1["log_id"], b2["log_id"]} and listed.get("next_cursor") is None
          and one.get("raw_sha256") == sums[small] and one.get("raw_size") == sizes[small]
          and two.get("raw_sha256") == sums[big_path] and one.get("can_raw") is True and two.get("can_raw") is True
          and one.get("aircraft", {}).get("serial") == "E2E-KEY-1"
          and one.get("file_name") == os.path.basename(small), f"{code} {json.dumps(listed)[:600]}")

    code, urls = api.rpc("key_download_urls", {"p_key": dkey, "p_log_ids": [b1["log_id"], b2["log_id"]],
                                              "p_variant": "raw"})
    items = {x["log_id"]: x for x in urls.get("logs", [])} if code == 200 else {}
    ok = check("key_download_urls (raw): a signed path per log, 600 s, with size and sha256", code == 200
               and len(items) == 2 and all(
                   x.get("path", "").startswith("/storage/v1/object/sign/flight-logs/") and x.get("expires_in") == 600
                   and "?token=eyJ" in x.get("path", "") for x in items.values())
               and items[b1["log_id"]].get("sha256") == sums[small]
               and items[b1["log_id"]].get("size") == sizes[small], f"{code} {str(urls)[:400]}")
    if not ok:
        return
    got = {}
    for log_id, path in ((b1["log_id"], small), (b2["log_id"], big_path)):
        code, data = get(api, items[log_id]["path"])
        got[path] = (code, hashlib.sha256(data).hexdigest(), len(data))
    check("a signed GET with nothing but the link: each log's exact bytes", all(
        got[p] == (200, sums[p], sizes[p]) for p in got), json.dumps(got))

    token = items[b1["log_id"]]["path"].split("?token=", 1)[1]
    other = b1["object_path"].rsplit("/", 1)[0] + "/elsewhere.BIN"
    code, body = get(api, f"/storage/v1/object/sign/flight-logs/{other}?token={token}")
    check("the link's token on another path: storage refuses it", code == 400 and b"nvalid" in body,
          f"{code} {body[:200]}")
    code, body = get(api, f"/storage/v1/object/sign/flight-logs-sanitized/{b1['object_path']}?token={token}")
    check("the raw link's token in the other bucket: refused", code == 400, f"{code} {body[:200]}")
    code, _, raw = api.call("GET", "/auth/v1/user", {"Authorization": f"Bearer {token}"})
    check("GoTrue with a download token refused", code in (401, 403), f"{code} {raw[:200]}")
    code, _, raw = api.call("GET", "/rest/v1/flight_logs?select=id&limit=1", {"Authorization": f"Bearer {token}"})
    check("PostgREST with a download token: nothing", code in (401, 403) or (code == 200 and json.loads(raw) == []),
          f"{code} {raw[:200]}")

    # tokens minted here, signed the way key_download_urls signs them: for an
    # empty path (may it upload?) and an expired one
    probe = b1["object_path"].rsplit("/", 1)[0] + "/e2e-scope-probe.BIN"
    minted = psql(f"""
      select app.storage_download_token('flight-logs/{probe}', extract(epoch from now())::bigint,
                                        extract(epoch from now())::bigint + 600)
             || ' ' ||
             app.storage_download_token('flight-logs/{b1['object_path']}', extract(epoch from now())::bigint - 1200,
                                        extract(epoch from now())::bigint - 600);""").split()
    code, _, raw = api.call("PUT", f"/storage/v1/object/upload/sign/flight-logs/{probe}?token={minted[0]}",
                            {"Content-Type": "application/octet-stream"}, data=b"not a log")
    landed = psql(f"select count(*) from storage.objects where bucket_id = 'flight-logs' and name = '{probe}'")
    check("a download token can't upload, even where nothing is (scope download; storage 1.60.7+)",
          code >= 400 and landed == "0", f"{code} {raw[:200]} objects={landed}")
    if landed != "0":
        api.call("DELETE", "/storage/v1/object/flight-logs",
                 {"apikey": api.service, "Authorization": f"Bearer {api.service}"}, body={"prefixes": [probe]})
    code, body = get(api, f"/storage/v1/object/sign/flight-logs/{b1['object_path']}?token={minted[1]}")
    check("an expired link: storage refuses it", code == 400 and b"exp" in body, f"{code} {body[:200]}")

    # the GPS-stripped copy: the parser's, or (no parser here) a stand-in where the parser puts it
    stand_in = None
    if not args.expect_parsed:
        stand_in = b"GPS-stripped stand-in " + os.urandom(1000)
        code, _, raw = api.call("POST", f"/storage/v1/object/flight-logs-sanitized/{b1['object_path']}",
                                {"apikey": api.service, "Authorization": f"Bearer {api.service}",
                                 "Content-Type": "application/octet-stream"}, data=stand_in)
        psql(f"update public.flight_logs set status = 'parsed', sanitized_path = object_path "
             f"where id = '{b1['log_id']}';")
    code, urls = api.rpc("key_download_urls", {"p_key": dkey, "p_log_ids": [b1["log_id"]]})
    item = (urls.get("logs") or [{}])[0] if code == 200 else {}
    code2, data = get(api, item.get("path", "/x"))
    want = stand_in if stand_in is not None else data
    check("key_download_urls (default: GPS-stripped): its link returns the sanitized copy",
          code == 200 and item.get("variant") == "sanitized"
          and item.get("path", "").startswith("/storage/v1/object/sign/flight-logs-sanitized/")
          and code2 == 200 and data == want and len(data) == item.get("size") and item.get("sha256") is None,
          f"{code} {code2} {str(urls)[:300]}")

    code, params = api.rpc("key_log_params", {"p_key": dkey, "p_log_ids": [b1["log_id"]]})
    entry = (params.get("logs") or [{}])[0] if code == 200 else {}
    if args.expect_parsed:
        check("key_log_params: the parameters the parser read", code == 200 and isinstance(entry.get("params"), dict)
              and len(entry["params"]) > 100, f"{code} {str(params)[:300]}")
    else:
        check("key_log_params: no parameters without the parser (no_params)", code == 200
              and entry.get("error") == "no_params", f"{code} {params}")

    code, _, raw = api.call("GET", f"/rest/v1/key_download_grants?select=log_id,variant,user_id&key_id=eq.{made['id']}"
                                   "&order=id", {"Authorization": f"Bearer {user_token}"})
    rows = json.loads(raw) if code == 200 else []
    check("the owner reads the grants: two raw links and one GPS-stripped, theirs",
          code == 200 and [(r["log_id"], r["variant"]) for r in rows] == [
              (b1["log_id"], "raw"), (b2["log_id"], "raw"), (b1["log_id"], "sanitized")]
          and all(r["user_id"] == me["owner"]["id"] for r in rows), f"{code} {raw[:400]}")
    code, _, raw = api.call("GET", "/rest/v1/key_download_grants?select=id", {"Authorization": f"Bearer {api.anon}"})
    check("anon can't read the grants", code in (401, 403), f"{code} {raw[:200]}")
    code, _, raw = api.call("POST", "/rest/v1/key_download_grants", {"Authorization": f"Bearer {user_token}"},
                            body={"key_id": made["id"], "user_id": me["owner"]["id"], "log_id": b1["log_id"],
                                  "flight_id": b1["flight_id"], "variant": "raw", "expires_at": "2030-01-01T00:00:00Z"})
    check("the owner can't write a grant", code in (401, 403), f"{code} {raw[:200]}")

    kb = {"Authorization": f"Bearer {dkey}"}
    code, _, raw = api.call("GET", "/auth/v1/user", kb)
    check("GoTrue with the download key as bearer refused", code in (401, 403), f"{code} {raw[:200]}")
    code, _, raw = api.call("GET", "/rest/v1/flight_logs?select=id&limit=1", kb)
    check("PostgREST with the download key as bearer refused", code in (401, 403), f"{code} {raw[:200]}")

    code, rv = api.rpc("revoke_upload_key", {"p_id": made["id"]}, bearer=user_token)
    code, body = api.rpc("key_list_logs", {"p_key": dkey, "p_filter": {}})
    check("a revoked download key stops at once (403, 28000)", code == 403 and body.get("code") == "28000",
          f"{code} {body}")


def sign_in(api, who):
    code, _, raw = api.call("POST", "/auth/v1/token?grant_type=password", body={"email": who[0], "password": who[1]})
    return json.loads(raw).get("access_token") if code == 200 else None


def run_edits(api, ac, b1, up_key, user_token, user_id):
    """v3.0: an edit key sets a flight's title, notes, tags and pilot."""
    flight = b1["flight_id"]
    code, made = api.rpc("create_upload_key", {"p_name": "e2e editor", "p_scopes": ["edit"]}, bearer=user_token)
    ekey = made.get("key", "") if isinstance(made, dict) else ""
    check("create_upload_key with p_scopes [edit]: an edit-only key", code == 200 and ekey.startswith("aft_")
          and made.get("scopes") == ["edit"], f"{code} {made}")
    code, me = api.rpc("key_whoami", {"p_key": ekey})
    check("key_whoami says its scope is edit", code == 200 and me["key"]["scopes"] == ["edit"], f"{code} {me}")

    code, body = api.rpc("key_update_flight", {"p_key": up_key, "p_flight_id": flight, "p_details": {"title": "x"}})
    check("the upload key can't edit (403, 28000; the hint names Edit flight details)", code == 403
          and body.get("code") == "28000" and "can't edit flight details" in (body.get("hint") or ""), f"{code} {body}")
    code, body = api.rpc("key_begin_upload", {
        "p_key": ekey, "p_aircraft_id": ac["E2E-KEY-1"], "p_file_name": "never.BIN", "p_checksum": "0" * 64,
        "p_size_bytes": 10})
    code2, body2 = api.rpc("key_list_logs", {"p_key": ekey, "p_filter": {}})
    check("the edit key can't upload or list logs (403, 28000)", code == 403 and code2 == 403
          and "can't upload" in (body.get("hint") or "") and "can't download" in (body2.get("hint") or ""),
          f"{code} {body} {code2} {body2}")

    details = {"title": "  E2E hover test  ", "notes": "Calm, 5 kt.", "tags": ["E2E-Auto", "e2e-endurance", "e2e-auto"],
               "pilot": "me"}
    code, got = api.rpc("key_update_flight", {"p_key": ekey, "p_flight_id": flight, "p_details": details})
    check("key_update_flight: title, notes, tags (lowercased, once) and pilot me, in one call", code == 200
          and got.get("changed") == ["title", "notes", "tags", "pilot"] and got.get("title") == "E2E hover test"
          and got.get("notes") == "Calm, 5 kt." and got.get("tags") == ["e2e-auto", "e2e-endurance"]
          and got.get("pilot") == {"id": user_id, "name": "Operator Test"} and got.get("flight_id") == flight
          and got.get("aircraft", {}).get("serial") == "E2E-KEY-1", f"{code} {got}")
    code, again = api.rpc("key_update_flight", {"p_key": ekey, "p_flight_id": flight, "p_details": details})
    check("the same call again changes nothing (changed [], same updated_at)", code == 200
          and again.get("changed") == [] and again.get("updated_at") == got.get("updated_at"), f"{code} {again}")
    code, got = api.rpc("key_update_flight", {"p_key": ekey, "p_flight_id": flight,
                                              "p_details": {"append_notes": "Landed on the pad.", "remove_tags": ["E2E-ENDURANCE"]}})
    check("append_notes after a blank line; remove_tags in any case", code == 200
          and got.get("notes") == "Calm, 5 kt.\n\nLanded on the pad." and got.get("tags") == ["e2e-auto"], f"{code} {got}")

    code, _, raw = api.call("GET", f"/rest/v1/flights?id=eq.{flight}&select=title,notes,pilot_id,gps_private,"
                                   "flight_tags(tags(name))", {"Authorization": f"Bearer {user_token}"})
    row = (json.loads(raw) or [{}])[0] if code == 200 else {}
    check("the flight page reads it: title, notes, pilot, tags; GPS-private flag as it was", code == 200
          and row.get("title") == "E2E hover test" and row.get("pilot_id") == user_id
          and [t["tags"]["name"] for t in row.get("flight_tags", [])] == ["e2e-auto"] and row.get("gps_private") is True,
          f"{code} {raw[:300]}")

    code, made2 = api.rpc("create_upload_key", {"p_name": "e2e tag reader", "p_scopes": ["download"]}, bearer=user_token)
    code, listed = api.rpc("key_list_logs", {"p_key": made2.get("key"), "p_filter": {"flights": [flight], "status": "any"}})
    entry = (listed.get("logs") or [{}])[0] if code == 200 else {}
    check("key_list_logs gives the log's flight tags and the new title", code == 200
          and entry.get("tags") == ["e2e-auto"] and entry.get("title") == "E2E hover test"
          and entry.get("pilot") == "Operator Test", f"{code} {str(listed)[:300]}")

    code, body = api.rpc("key_update_flight", {"p_key": ekey, "p_flight_id": flight, "p_details": {"pilot": "Julius"}})
    check("a pilot outside the aircraft's operators refused (400 P0001), no email in the answer", code == 400
          and body.get("code") == "P0001" and "Julius" in body.get("message", "") and "@" not in json.dumps(body),
          f"{code} {body}")
    code, body = api.rpc("key_update_flight", {"p_key": ekey, "p_flight_id": flight,
                                               "p_details": {"title": "x", "gps_private": False}})
    check("an unknown detail (gps_private) refused (400 22023) by name, nothing changed", code == 400
          and body.get("code") == "22023" and "gps_private" in body.get("message", ""), f"{code} {body}")
    other = psql(f"""
      insert into public.flights (aircraft_id, title, created_by, gps_private)
      values ('{ac["E2E-KEY-2"]}', 'not yours', '11111111-1111-1111-1111-111111111111', true) returning id;""")
    code, body = api.rpc("key_update_flight", {"p_key": ekey, "p_flight_id": other.splitlines()[0],
                                               "p_details": {"title": "mine now"}})
    check("a flight on an aircraft the owner doesn't operate: 400 P0001, 'that flight isn't one you can edit'",
          code == 400 and body.get("code") == "P0001" and body.get("message") == "that flight isn't one you can edit",
          f"{code} {body}")
    state = psql(f"select title from public.flights where id = '{flight}'")
    check("after the refusals the flight is as the edit key left it", state == "E2E hover test", state)

    code, _, raw = api.call("GET", f"/rest/v1/key_flight_edits?select=fields,user_id&key_id=eq.{made['id']}&order=id",
                            {"Authorization": f"Bearer {user_token}"})
    check("the owner (not an admin) reads none of the trail", code == 200 and json.loads(raw) == [], f"{code} {raw[:200]}")
    admin_token = sign_in(api, ADMIN)
    code, _, raw = api.call("GET", f"/rest/v1/key_flight_edits?select=fields,user_id,flight_id&key_id=eq.{made['id']}"
                                   "&order=id", {"Authorization": f"Bearer {admin_token}"})
    rows = json.loads(raw) if code == 200 else []
    check("the admin reads the trail: two calls that changed something, by the owner, on that flight",
          code == 200 and [r["fields"] for r in rows] == [["title", "notes", "tags", "pilot"], ["notes", "tags"]]
          and all(r["user_id"] == user_id and r["flight_id"] == flight for r in rows), f"{code} {raw[:300]}")
    code, _, raw = api.call("GET", "/rest/v1/key_flight_edits?select=id", {"Authorization": f"Bearer {api.anon}"})
    check("anon can't read the trail", code in (401, 403), f"{code} {raw[:200]}")
    code, _, raw = api.call("POST", "/rest/v1/key_flight_edits", {"Authorization": f"Bearer {admin_token}"},
                            body={"key_id": made["id"], "user_id": user_id, "flight_id": flight, "fields": ["title"]})
    check("not even the admin writes the trail", code in (401, 403), f"{code} {raw[:200]}")

    code, _, raw = api.call("GET", "/rest/v1/flights?select=id&limit=1", {"Authorization": f"Bearer {ekey}"})
    check("PostgREST with the edit key as bearer refused", code in (401, 403), f"{code} {raw[:200]}")
    api.rpc("revoke_upload_key", {"p_id": made2["id"]}, bearer=user_token)
    code, rv = api.rpc("revoke_upload_key", {"p_id": made["id"]}, bearer=user_token)
    code, body = api.rpc("key_update_flight", {"p_key": ekey, "p_flight_id": flight, "p_details": {"title": "revoked"}})
    check("a revoked edit key stops at once (403, 28000)", code == 403 and body.get("code") == "28000", f"{code} {body}")


if __name__ == "__main__":
    sys.exit(main())
