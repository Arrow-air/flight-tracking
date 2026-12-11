#!/usr/bin/env python3
"""Upload keys end to end on the local dev stack: real GoTrue, PostgREST and
Storage, called the way an uploader would (stdlib only, like the uploader).

What it proves:
  * a person signs in and makes a key; the key's hash isn't readable;
  * with nothing but the key (and the anon key every client has): whoami,
    known checksums, begin, a single PUT for a small log, a resumable (tus)
    upload for a log over 6 MB that's interrupted, failed, and resumed with a
    fresh token, then finish: 'uploaded', and 'parsed' when the dev parser
    is running (--expect-parsed waits for it);
  * the storage upload token is good for its one path and nothing else:
    GoTrue and PostgREST refuse it, storage refuses it on another path;
  * the key isn't a bearer token anywhere, and a revoked key stops at once.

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

    # --- revoke -------------------------------------------------------------
    code, rv = api.rpc("revoke_upload_key", {"p_id": made["id"]}, bearer=user_token)
    check("the owner revokes the key", code == 200 and rv.get("revoked_at"), f"{code} {rv}")
    code, body = api.rpc("key_whoami", {"p_key": key})
    check("a revoked key stops at once (403, 28000)", code == 403 and body.get("code") == "28000", f"{code} {body}")


if __name__ == "__main__":
    sys.exit(main())
