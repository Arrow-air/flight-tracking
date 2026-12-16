#!/usr/bin/env python3
"""tools/arrow_flights.py end to end on the local dev stack: uploads run the
way a card reader runs them (flights_upload.py, the v2.8 name, --cards on a
card folder, macOS's system python3 when there is one), against the real key
functions, PostgREST and Storage, then the dev parser; then pulls with a
download key.

What it proves:
  * a key a dev user made (in SQL, the way the profile page makes one)
    uploads the fixture logs to the aircraft linked to their flight
    controller, 003D004A 33335101 31313837: by tus, as the owner, with the
    key, one session, the logs' GPS start times; a second run finds them
    'already there' without reading them again;
  * a log from a flight controller nobody linked is 'unmatched' with its ID
    printed and goes to --aircraft when given; a fallback aircraft linked to
    another flight controller takes it only with --force-aircraft;
  * an upload an earlier run left half done is resumed, and one whose bytes
    all landed goes straight to finish;
  * --dry-run changes nothing; a revoked key stops the run with exit 2;
  * the dev parser turns every uploaded log 'parsed' and reads its flight
    controller (--no-parse skips this);
  * neither the key nor any token appears in anything the CLI printed or
    logged;
  * v2.9: a download key pulls every parsed log GPS-stripped (the bytes
    storage has) with its parameters, and raw (the card's bytes, sha256
    checked) except a GPS-private log of someone else's, which is reported,
    not swapped; manifest.jsonl lists them; a second run fetches nothing and
    gets no link; --dry-run gets no link either;
  * v3.0: an upload key without Edit flight details is refused --tag before
    anything is uploaded; with it, upload --title/--append-notes/--tag/--pilot
    gives the new flight its details, a second run leaves them and says to
    use edit, edit changes them (notes from stdin) and refuses a pilot a key
    can't name; list shows the tags; each change is in key_flight_edits.

Usage, from the main checkout with the dev stack up:
  python3 tests/uploader/e2e.py [--no-parse] [--python PATH] [--cli FILE]
--cli runs the uploads with another copy of the uploader, e.g. the v2.8
flights_upload.py a device has installed, to show it still works here.
It needs fixtures/nas-logs (gitignored) and makes aircraft E2E-UPL-1..3 for
operator@example.com through psql in the db container. If another aircraft
holds the fixtures' flight controller, it's unlinked for the run and linked
again after. Everything the run makes is removed at the end.
"""
import argparse
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
CLI = os.path.join(REPO, "tools", "flights_upload.py")  # the v2.8 name: a shim for arrow_flights.py upload
TOOL = os.path.join(REPO, "tools", "arrow_flights.py")
FIXTURES = os.path.join(REPO, "fixtures", "nas-logs")
OPERATOR = "33333333-3333-3333-3333-333333333333"
ADMIN = "11111111-1111-1111-1111-111111111111"
UID = "003D004A 33335101 31313837"
UID3 = "EEEE0003 EEEE0003 EEEE0003"
OTHER = "00470043 33335105 33313737"  # a second unit's ID, not linked anywhere here
STRAY = "11112222 33334444 55556666"
GPS_START = {"00000021.BIN": "2026-04-13 18:02:47+00", "00000037.BIN": "2026-04-22 17:34:18+00"}

# the keys end to end has the HTTP pieces (stack, psql, Api, tus helpers)
_spec = importlib.util.spec_from_file_location("keys_e2e", os.path.join(REPO, "tests", "keys", "e2e.py"))
keys_e2e = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(keys_e2e)
psql, CHUNK = keys_e2e.psql, keys_e2e.CHUNK

results = []
outputs = []


def check(name, ok, detail=""):
    results.append(bool(ok))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + ("" if ok else f" :: {str(detail)[:600]}"))
    return ok


def copy_log(src, dst, mtime=None, swap=None):
    """A fixture copy, its board line swapped for another flight controller's
    when asked (every occurrence), its mtime in the past unless given."""
    with open(os.path.join(FIXTURES, src), "rb") as f:
        data = f.read()
    if swap:
        old, new = f"Pixhawk6C {UID}".encode(), f"Pixhawk6C {swap}".encode()
        assert old in data[:2 * 1024 * 1024], src
        data = data.replace(old, new)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    with open(dst, "wb") as f:
        f.write(data)
    t = time.time() - 6 * 3600 if mtime is None else mtime
    os.utime(dst, (t, t))
    return dst


def cleanup(api, held):
    """Objects through the storage API, rows through psql, the borrowed link back."""
    paths = psql("""
      select coalesce(string_agg(x, E'\\n'), '') from (
        select 'flight-logs' || chr(9) || fl.object_path x
          from public.flight_logs fl join public.flights f on f.id = fl.flight_id
          join public.aircraft a on a.id = f.aircraft_id where a.serial like 'E2E-UPL-%'
        union all
        select 'flight-logs-sanitized' || chr(9) || fl.sanitized_path
          from public.flight_logs fl join public.flights f on f.id = fl.flight_id
          join public.aircraft a on a.id = f.aircraft_id
         where a.serial like 'E2E-UPL-%' and fl.sanitized_path is not null) s;""")
    by_bucket = {}
    for line in filter(None, paths.splitlines()):
        bucket, name = line.split("\t", 1)
        by_bucket.setdefault(bucket, []).append(name)
    for bucket, names in by_bucket.items():
        api.call("DELETE", f"/storage/v1/object/{bucket}",
                 {"apikey": api.service, "Authorization": f"Bearer {api.service}"}, body={"prefixes": names})
    psql("""
      delete from public.key_download_grants
       where key_id in (select id from public.upload_keys where name like 'e2e cli %')
          or flight_id in (select f.id from public.flights f join public.aircraft a on a.id = f.aircraft_id
                            where a.serial like 'E2E-UPL-%');
      delete from public.key_flight_edits
       where key_id in (select id from public.upload_keys where name like 'e2e cli %')
          or flight_id in (select f.id from public.flights f join public.aircraft a on a.id = f.aircraft_id
                            where a.serial like 'E2E-UPL-%');
      delete from public.flights where aircraft_id in (select id from public.aircraft where serial like 'E2E-UPL-%');
      delete from public.aircraft_operators where aircraft_id in (select id from public.aircraft where serial like 'E2E-UPL-%');
      delete from public.aircraft where serial like 'E2E-UPL-%';
      delete from public.upload_keys where name like 'e2e cli %';""")
    for serial, fc in held:
        psql(f"update public.aircraft set fc_uid = '{fc}' where serial = '{serial}' and fc_uid is null;")


def make_key(name="e2e cli uploader", scopes="{upload}"):
    """As the profile page makes one: create_upload_key as the signed-in operator."""
    out = psql(f"""
      begin;
      select set_config('request.jwt.claims', '{{"sub":"{OPERATOR}","role":"authenticated"}}', true);
      select set_config('request.jwt.claim.sub', '{OPERATOR}', true);
      set local role authenticated;
      select (public.create_upload_key('{name}', null, '{scopes}'))::text;
      commit;""")
    made = json.loads(out.splitlines()[-1])
    return made["key"], made["id"]


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--no-parse", action="store_true", help="don't run the dev parser")
    ap.add_argument("--python", default="/usr/bin/python3" if os.path.exists("/usr/bin/python3") else sys.executable,
                    help="the python that runs the CLI (default: the system one)")
    ap.add_argument("--cli", default=CLI, metavar="FILE",
                    help="the uploader that uploads (default tools/flights_upload.py, which runs arrow_flights.py)")
    args = ap.parse_args()
    if not all(os.path.exists(os.path.join(FIXTURES, n)) for n in
               ("00000021.BIN", "00000037.BIN", "00000009.BIN", "00000010.BIN", "00000011.BIN", "00000012.BIN")):
        raise SystemExit("fixtures/nas-logs isn't here (it's gitignored); this end to end needs it")

    st = keys_e2e.stack()
    api = keys_e2e.Api(st["API_URL"], st["ANON_KEY"], st["SERVICE_ROLE_KEY"])
    cleanup(api, [])
    held = [tuple(r.split("|")) for r in psql(
        f"select serial, fc_uid from public.aircraft where fc_uid in ('{UID}', '{UID3}', '{OTHER}', '{STRAY}')"
    ).splitlines() if r]
    for serial, _ in held:
        print(f"(unlinking {serial}'s flight controller for the run; it's linked again after)")
        psql(f"update public.aircraft set fc_uid = null where serial = '{serial}';")
    psql(f"""
      insert into public.aircraft (serial, name, type_id, status, fc_uid, created_by)
      select s, n, (select id from public.aircraft_types where name = 'Quiver'), 'active', fc, '{ADMIN}'
        from (values ('E2E-UPL-1', 'Uploader e2e 1', '{UID}'), ('E2E-UPL-2', null, null),
                     ('E2E-UPL-3', 'Uploader e2e 3', '{UID3}')) v(s, n, fc);
      insert into public.aircraft_operators (aircraft_id, user_id, granted_by)
      select id, '{OPERATOR}', '{ADMIN}' from public.aircraft where serial like 'E2E-UPL-%';""")
    tmp = tempfile.mkdtemp(prefix="uploader-e2e-")
    try:
        run(api, st, tmp, args)
    finally:
        cleanup(api, held)
        shutil.rmtree(tmp, ignore_errors=True)
    total, passed = len(results), sum(results)
    print(f"TOTAL={total} PASS={passed} FAIL={total - passed}")
    return 0 if total and passed == total else 1


def run(api, st, tmp, args):
    key, key_id = make_key()
    key_file = os.path.join(tmp, "key")
    with open(key_file, "w") as f:
        f.write(key + "\n")
    os.chmod(key_file, 0o600)
    state, log = os.path.join(tmp, "state", "upload-state.json"), os.path.join(tmp, "upload.log")
    mount = ["Volumes", "NO NAME"] if sys.platform == "darwin" else ["media", "pi", "NO NAME"]
    root = os.path.join(tmp, "card")
    card = os.path.join(root, *mount, "APM", "LOGS")
    copy_log("00000021.BIN", os.path.join(card, "00000021.BIN"))
    copy_log("00000037.BIN", os.path.join(card, "00000037.BIN"))
    copy_log("00000009.BIN", os.path.join(card, "00000050.BIN"), swap=OTHER)
    copy_log("00000010.BIN", os.path.join(card, "00000051.BIN"), mtime=time.time())  # being written
    open(os.path.join(card, "00000052.BIN"), "wb").close()
    os.utime(os.path.join(card, "00000052.BIN"), (time.time() - 3600,) * 2)
    env = {k: v for k, v in os.environ.items() if not k.startswith("FLIGHTS_")}
    env.update(FLIGHTS_API_URL=st["API_URL"], FLIGHTS_ANON_KEY=st["ANON_KEY"], FLIGHTS_CARDS_ROOT=root)

    def cli(*argv, use_state=True):
        os.utime(os.path.join(card, "00000051.BIN"), None)  # still being written
        cmd = [args.python, "-I", "-B", args.cli, "--key-file", key_file]
        if use_state:
            cmd += ["--state", state, "--log", log]
        p = subprocess.run(cmd + list(argv), capture_output=True, text=True, env=env, timeout=600)
        outputs.append(p.stdout + p.stderr)
        return p

    def outcomes(p):
        lines = [ln for ln in p.stdout.splitlines() if ln.strip()]
        return {os.path.basename(ln[15:].split("  ", 1)[0]): ln[:13].strip() for ln in lines[:-1]}, lines[-1:]

    def rows(where=""):
        return [r.split("|") for r in psql(f"""
          select fl.id, regexp_replace(fl.object_path, '^.*_', ''), fl.status, a.serial, fl.uploaded_by,
                 coalesce(fl.upload_key_id::text, ''), f.created_by, coalesce(f.pilot_id::text, ''), f.session_id,
                 f.gps_private, f.started_at, f.title, fl.size_bytes,
                 coalesce((select o.metadata->>'size' from storage.objects o
                            where o.bucket_id = 'flight-logs' and o.name = fl.object_path), ''),
                 coalesce(fl.fc_uid, '')
            from public.flight_logs fl join public.flights f on f.id = fl.flight_id
            join public.aircraft a on a.id = f.aircraft_id
           where a.serial like 'E2E-UPL-%' {where} order by 2""").splitlines() if r]

    py = subprocess.run([args.python, "--version"], capture_output=True, text=True).stdout.strip()
    print(f"(CLI under {args.python}: {py}; uploads with {args.cli})")

    # --- who am I ------------------------------------------------------------
    p = cli("whoami", use_state=False)
    check("whoami: the operator's key and E2E-UPL-1..3 with their flight controllers", p.returncode == 0
          and "owner     Operator Test" in p.stdout and f"Uploader e2e 1 (E2E-UPL-1)  {UID}" in p.stdout
          and "E2E-UPL-2" in p.stdout and UID3 in p.stdout and key[:12] in p.stdout, p.stdout + p.stderr)

    # --- dry run ---------------------------------------------------------------
    p = cli("--cards", "--dry-run")
    got, summary = outcomes(p)
    check("--dry-run: the plan", p.returncode == 0 and got == {
        "00000021.BIN": "would upload", "00000037.BIN": "would upload", "00000050.BIN": "unmatched",
        "00000051.BIN": "too new", "00000052.BIN": "empty"} and f"Pixhawk6C {OTHER}" in p.stdout
          and "-> Uploader e2e 1 (E2E-UPL-1) (by its flight controller)" in p.stdout, p.stdout + p.stderr)
    check("--dry-run: nothing on the app, no state written", rows() == [] and not os.path.exists(state), rows())

    # --- the card goes in ------------------------------------------------------
    p = cli("--cards")
    got, summary = outcomes(p)
    check("card run: two uploaded by flight controller, one unmatched with its ID, one too new, one empty",
          p.returncode == 0 and got == {"00000021.BIN": "uploaded", "00000037.BIN": "uploaded",
                                        "00000050.BIN": "unmatched", "00000051.BIN": "too new",
                                        "00000052.BIN": "empty"}
          and summary == ["2 uploaded, 0 already there, 1 unmatched, 1 too new, 0 failed, 1 empty"]
          and f"flight controller Pixhawk6C {OTHER} isn't linked" in p.stdout, p.stdout + p.stderr)
    r = rows()
    check("both logs: on E2E-UPL-1, queued (uploaded/parsing/parsed), by the operator with this key",
          len(r) == 2 and all(x[2] in ("uploaded", "parsing", "parsed") and x[3] == "E2E-UPL-1"
                              and x[4] == OPERATOR and x[5] == key_id and x[6] == OPERATOR for x in r), r)
    check("flights as the upload page makes them: no pilot, owner's GPS-private default, one session, "
          "file name as title", len(r) == 2 and all(x[7] == "" and x[9] == "t" and x[11] == x[1] for x in r)
          and r[0][8] == r[1][8], r)
    check("started_at is each log's GPS start time", {x[1]: x[10] for x in r} == GPS_START, r)
    check("storage has each file whole", all(x[12] == x[13] for x in r)
          and sorted(int(x[12]) for x in r) == sorted(os.path.getsize(os.path.join(card, n)) for n in GPS_START), r)
    first_ids = sorted(x[0] for x in r)

    # --- again -----------------------------------------------------------------
    p = cli("--cards", "-v")
    got, summary = outcomes(p)
    check("second run: 'already there', read from the state file, nothing begun", p.returncode == 0
          and got["00000021.BIN"] == "already there" and got["00000037.BIN"] == "already there"
          and p.stderr.count("checksum from the state file") == 3 and "key_begin_upload" not in p.stderr,
          p.stdout + p.stderr)
    check("second run: the same two logs, nothing new", sorted(x[0] for x in rows()) == first_ids, rows())

    # --- fallback ----------------------------------------------------------------
    p = cli("--cards", "--aircraft", "E2E-UPL-2")
    got, _ = outcomes(p)
    check("--aircraft E2E-UPL-2: the unmatched log goes there (by --aircraft), matched ones stay put",
          p.returncode == 0 and got["00000050.BIN"] == "uploaded" and "-> E2E-UPL-2 (by --aircraft)" in p.stdout
          and got["00000021.BIN"] == "already there", p.stdout + p.stderr)
    check("that log is on E2E-UPL-2", [x[3] for x in rows("and fl.object_path like '%00000050.BIN'")] == ["E2E-UPL-2"],
          rows())

    # --- a fallback linked to another flight controller --------------------------
    other = os.path.join(tmp, "other")
    copy_log("00000010.BIN", os.path.join(other, "00000060.BIN"), swap=STRAY)
    p = cli(other, "--aircraft", "E2E-UPL-3")
    got, _ = outcomes(p)
    check("--aircraft E2E-UPL-3 (linked to another FC): unmatched, says --force-aircraft", p.returncode == 0
          and got == {"00000060.BIN": "unmatched"} and "--force-aircraft" in p.stdout and UID3 in p.stdout,
          p.stdout + p.stderr)
    p = cli(other, "--aircraft", "E2E-UPL-3", "--force-aircraft")
    got, _ = outcomes(p)
    check("--force-aircraft: filed under E2E-UPL-3", p.returncode == 0 and got == {"00000060.BIN": "uploaded"}
          and [x[3] for x in rows("and fl.object_path like '%00000060.BIN'")] == ["E2E-UPL-3"], p.stdout + rows().__repr__())

    # --- an upload a run left half done, and one whose bytes all landed -----------
    half = copy_log("00000012.BIN", os.path.join(tmp, "half", "00000070.BIN"))
    whole = copy_log("00000011.BIN", os.path.join(tmp, "half", "00000071.BIN"))
    ac1 = psql("select id from public.aircraft where serial = 'E2E-UPL-1'")

    def begin(path):
        return api.rpc("key_begin_upload", {
            "p_key": key, "p_aircraft_id": ac1, "p_file_name": os.path.basename(path),
            "p_checksum": keys_e2e.sha256(path), "p_size_bytes": os.path.getsize(path),
            "p_fc_uid": UID, "p_session_id": str(uuid.uuid4())})

    def tus(begun, path, chunks=None):
        with open(path, "rb") as f:
            blob = f.read()
        meta = keys_e2e.tus_meta({"bucketName": "flight-logs", "objectName": begun["object_path"],
                                  "contentType": "application/octet-stream"})
        h = {"Tus-Resumable": "1.0.0", "x-signature": begun["token"]}
        code, hh, _ = api.call("POST", begun["tus_path"], {**h, "Upload-Length": str(len(blob)), "Upload-Metadata": meta})
        upath = "/storage/v1" + keys_e2e.header(hh, "Location").split("/storage/v1", 1)[1]
        offset, sent = 0, 0
        while offset < len(blob) and (chunks is None or sent < chunks):
            code, hh, _ = api.call("PATCH", upath, {**h, "Upload-Offset": str(offset),
                                   "Content-Type": "application/offset+octet-stream"}, data=blob[offset:offset + CHUNK])
            offset, sent = int(keys_e2e.header(hh, "Upload-Offset")), sent + 1
        return offset

    code, b_half = begin(half)
    sent = tus(b_half, half, chunks=1) if code == 200 else -1  # then the run "dies": no fail, no finish
    code2, b_whole = begin(whole)
    sent2 = tus(b_whole, whole) if code2 == 200 else -1  # every byte there, never finished
    check("set up: one upload left at 6 MB, one with every byte but never finished",
          sent == CHUNK and sent2 == os.path.getsize(whole), f"{code} {code2} {sent} {sent2}")
    p = cli(os.path.join(tmp, "half"), "-v")
    got, _ = outcomes(p)
    check("both finish: resumed (fresh tus upload / straight to finish)", p.returncode == 0
          and got == {"00000070.BIN": "uploaded", "00000071.BIN": "uploaded"} and p.stdout.count(", resumed") == 2
          and "00000071.BIN: already in storage, finishing" in p.stderr, p.stdout + p.stderr)
    r = {x[1]: x for x in rows("and fl.object_path ~ '0000007[01].BIN'")}
    check("same rows as the first attempt, the whole file in storage",
          r.get("00000070.BIN", [None])[0] == b_half.get("log_id") and r.get("00000071.BIN", [None])[0] == b_whole.get("log_id")
          and all(x[2] in ("uploaded", "parsing", "parsed") and x[12] == x[13] for x in r.values()), r)

    # --- the dev parser ----------------------------------------------------------
    if args.no_parse:
        print("(parse not checked: --no-parse)")
    else:
        venv = os.path.join(REPO, "parser", ".venv", "bin", "python")
        penv = dict(os.environ, SUPABASE_URL=st["API_URL"], SUPABASE_SERVICE_ROLE_KEY=st["SERVICE_ROLE_KEY"],
                    DATABASE_URL=st["DB_URL"], ONESHOT="1")
        pr = subprocess.run([venv, os.path.join(REPO, "parser", "watcher.py")], cwd=os.path.join(REPO, "parser"),
                            env=penv, capture_output=True, text=True, timeout=900)
        deadline, r = time.time() + 300, rows()
        while time.time() < deadline and not all(x[2] in ("parsed", "error") for x in r):
            time.sleep(3)
            r = rows()
        want = {"00000021.BIN": UID, "00000037.BIN": UID, "00000050.BIN": OTHER, "00000060.BIN": STRAY,
                "00000070.BIN": UID, "00000071.BIN": UID}
        check("the dev parser parsed every uploaded log and read its flight controller",
              {x[1]: (x[2], x[14]) for x in r} == {n: ("parsed", u) for n, u in want.items()},
              f"watcher exit {pr.returncode}: {pr.stderr[-400:]} {[(x[1], x[2], x[14]) for x in r]}")

    # --- pull with a download key -------------------------------------------------
    dkey = None
    if args.no_parse:
        print("(pull not checked: it needs the parser's GPS-stripped copies; --no-parse)")
    else:
        dkey = pull(api, st, tmp, args, card, env)

    # --- flight details with an edit key (v3.0) -------------------------------------
    edits(st, tmp, args, env, key_file)

    # --- revoked -----------------------------------------------------------------
    psql(f"update public.upload_keys set revoked_at = now() where id = '{key_id}';")
    p = cli("--cards")
    check("a revoked key: exit 2, 'upload key not accepted'", p.returncode == 2
          and "upload key not accepted" in p.stderr, p.stdout + p.stderr)

    # --- secrets -------------------------------------------------------------------
    with open(log) as f:
        outputs.append(f.read())
    everything = "\n".join(outputs)
    check("the key never appears in any output or the --log file", key not in everything)
    check("nor the download key", dkey is None or dkey not in everything)
    check("no token either (nothing JWT-shaped, nothing key-shaped)",
          "eyJ" not in everything and not re.search(r"aft_[A-Za-z0-9_-]{43}", everything)
          and st["ANON_KEY"] not in everything)
    check("the --log file has every run's lines", everything.count("2 uploaded, 0 already there, 1 unmatched") >= 2)


def pull(api, st, tmp, args, card, env):
    dkey, _ = make_key("e2e cli puller", "{download}")
    key_file = os.path.join(tmp, "pull-key")
    with open(key_file, "w") as f:
        f.write(dkey + "\n")
    os.chmod(key_file, 0o600)
    out_dir = os.path.join(tmp, "pulled")
    serials = ["--aircraft", "E2E-UPL-1", "--aircraft", "e2e-upl-2", "--aircraft", "E2E-UPL-3"]
    # someone else's GPS-private log: the admin's flight, the admin's upload
    psql(f"""
      update public.flights set created_by = '{ADMIN}'
       where id = (select flight_id from public.flight_logs where object_path like '%00000060.BIN');
      update public.flight_logs set uploaded_by = '{ADMIN}' where object_path like '%00000060.BIN';""")

    def tool(*argv):
        p = subprocess.run([args.python, "-I", "-B", TOOL, *argv[:1], "--key-file", key_file, *argv[1:]],
                           capture_output=True, text=True, env=env, timeout=600)
        outputs.append(p.stdout + p.stderr)
        return p

    def grants():
        return int(psql("select count(*) from public.key_download_grants g join public.upload_keys k "
                        "on k.id = g.key_id where k.name = 'e2e cli puller'"))

    rows = {r.split("|")[0]: r.split("|")[1:] for r in psql("""
      select regexp_replace(fl.object_path, '^.*_', ''), fl.id, fl.sanitized_path, fl.checksum, fl.size_bytes
        from public.flight_logs fl join public.flights f on f.id = fl.flight_id
        join public.aircraft a on a.id = f.aircraft_id
       where a.serial like 'E2E-UPL-%' and fl.status = 'parsed'""").splitlines() if r}

    p = tool("list", *serials)
    check("list: the six parsed logs", p.returncode == 0 and p.stdout.strip().splitlines()[-1] == "6 logs",
          p.stdout + p.stderr)
    p = tool("pull", *serials, "--out", out_dir, "--dry-run")
    check("pull --dry-run: six to pull, no link asked for, nothing written", p.returncode == 0
          and p.stdout.strip().splitlines()[-1].startswith("dry run: 6 to pull") and grants() == 0
          and not os.path.exists(out_dir), p.stdout + p.stderr)

    # GPS-stripped, with parameters
    p = tool("pull", *serials, "--out", out_dir, "--params", "--json")
    objs = [json.loads(ln) for ln in p.stdout.splitlines() if ln.strip()]
    pulled = [o for o in objs if o.get("outcome") == "pulled"]
    check("pull: six GPS-stripped logs and their parameters", p.returncode == 0 and len(pulled) == 6
          and objs[-1]["summary"]["pulled"] == 6 and all(o["params"] for o in pulled), p.stdout[-800:] + p.stderr)
    same = []
    for o in pulled:
        name = o["file"].rsplit("/", 1)[1].upper()
        stored = rows.get(name)
        code, _, data = api.call("GET", f"/storage/v1/object/flight-logs-sanitized/{stored[1]}",
                                 {"apikey": api.service, "Authorization": f"Bearer {api.service}"})
        with open(o["path"], "rb") as f:
            mine = f.read()
        with open(o["params"], encoding="utf-8") as f:
            params = json.load(f)
        same.append(code == 200 and mine == data and o["file"].startswith(o["aircraft"] + "/")
                    and len(params) > 100 and "ATC_RAT_RLL_P" in params)
    check("each file is the GPS-stripped copy storage has, under <serial>/<date>/, params beside it",
          len(same) == 6 and all(same), same)
    with open(os.path.join(out_dir, "manifest.jsonl"), encoding="utf-8") as f:
        manifest = [json.loads(ln) for ln in f]
    check("manifest.jsonl: a line per log, its metadata and where it is", len(manifest) == 6
          and {m["log_id"] for m in manifest} == {r[0] for r in rows.values()}
          and all(m["variant"] == "sanitized" and m["path"] and m["status"] == "parsed" and m["fc_uid"]
                  and m["aircraft"]["serial"].startswith("E2E-UPL-") for m in manifest), manifest[:1])
    n = grants()
    check("six links given, six grants recorded", n == 6, n)

    # raw: the card's bytes, except someone else's GPS-private log
    p = tool("pull", *serials, "--out", out_dir, "--raw", "--json")
    objs = [json.loads(ln) for ln in p.stdout.splitlines() if ln.strip()]
    by = {o["file"].rsplit("/", 1)[1]: o for o in objs if "file" in o}
    check("pull --raw: five pulled, the admin's GPS-private one reported as no raw access",
          p.returncode == 0 and sorted(o["outcome"] for o in by.values()) == ["no raw access"] + ["pulled"] * 5
          and by.get("00000060.raw.bin", {}).get("outcome") == "no raw access"
          and not os.path.exists(os.path.join(out_dir, by.get("00000060.raw.bin", {}).get("file", "x"))),
          p.stdout[-800:] + p.stderr)
    ok = []
    for name, o in by.items():
        if o["outcome"] != "pulled":
            continue
        stored = rows[name.replace(".raw.bin", ".BIN")]
        with open(o["path"], "rb") as f:
            data = f.read()
        ok.append(hashlib.sha256(data).hexdigest() == stored[2] == o["sha256"] and len(data) == int(stored[3]))
    card_sums = {n: keys_e2e.sha256(os.path.join(card, n)) for n in ("00000021.BIN", "00000037.BIN")}
    check("raw files are the logs as uploaded (sha256 = the app's = the card's)", len(ok) == 5 and all(ok)
          and all(card_sums[n] == rows[n][2] for n in card_sums), ok)
    n = grants()
    check("five more grants, none for the refused one", n == 11, n)

    # again: nothing to fetch, no links
    p1 = tool("pull", *serials, "--out", out_dir, "--params")
    p2 = tool("pull", *serials, "--out", out_dir, "--raw")
    check("second runs: everything already there, no link asked for", p1.returncode == 0 and p2.returncode == 0
          and p1.stdout.strip().splitlines()[-1].startswith("0 pulled (0 B), 6 already there")
          and p2.stdout.strip().splitlines()[-1].startswith("0 pulled (0 B), 5 already there, 1 no raw access")
          and grants() == 11, p1.stdout[-300:] + p2.stdout[-300:])
    with open(os.path.join(out_dir, "manifest.jsonl"), encoding="utf-8") as f:
        lines = f.read().splitlines()
    check("the manifest still has a line per log and variant (11)", len(lines) == 11, len(lines))
    return dkey


def edits(st, tmp, args, env, upload_key_file):
    """v3.0: upload's detail flags and edit, on a log of its own (an aircraft
    E2E-UPL-4 with a flight controller of its own), after the parser's checks."""
    fc4 = "E2E00004 E2E00004 E2E00004"
    psql(f"""
      insert into public.aircraft (serial, name, type_id, status, fc_uid, created_by)
      values ('E2E-UPL-4', 'Uploader e2e 4', (select id from public.aircraft_types where name = 'Quiver'),
              'active', '{fc4}', '{ADMIN}');
      insert into public.aircraft_operators (aircraft_id, user_id, granted_by)
      select id, '{OPERATOR}', '{ADMIN}' from public.aircraft where serial = 'E2E-UPL-4';""")
    ekey, ekey_id = make_key("e2e cli editor", "{upload,edit}")
    key_file = os.path.join(tmp, "edit-key")
    with open(key_file, "w") as f:
        f.write(ekey + "\n")
    os.chmod(key_file, 0o600)
    log = copy_log("00000009.BIN", os.path.join(tmp, "edit-logs", "00000120.BIN"), swap=fc4)
    state = os.path.join(tmp, "edit-state.json")

    def tool(*argv, kf=key_file, stdin=None):
        cmd = [args.python, "-I", "-B", TOOL, argv[0], "--key-file", kf]
        if argv[0] == "upload":
            cmd += ["--state", state]
        p = subprocess.run(cmd + list(argv[1:]), capture_output=True, text=True, env=env, input=stdin, timeout=600)
        outputs.append(p.stdout + p.stderr)
        return p

    def flight():
        r = psql("""
          select f.id, coalesce(f.title, ''), coalesce(f.pilot_id::text, ''),
                 coalesce((select string_agg(t.name, ',' order by t.name) from public.flight_tags ft
                            join public.tags t on t.id = ft.tag_id where ft.flight_id = f.id), ''),
                 replace(coalesce(f.notes, ''), chr(10), '/')
            from public.flights f join public.aircraft a on a.id = f.aircraft_id
           where a.serial = 'E2E-UPL-4'""").splitlines()
        return [x.split("|") for x in r if x]

    p = tool("upload", log, "--tag", "auto", kf=upload_key_file)
    check("upload --tag with an upload-only key: exit 2 naming Edit flight details, nothing uploaded",
          p.returncode == 2 and "can't edit flight details" in p.stderr and "Nothing was uploaded" in p.stderr
          and flight() == [], p.stdout + p.stderr)

    p = tool("whoami")
    check("whoami with the edit key: scopes upload, edit and what it edits", p.returncode == 0
          and "scopes    upload, edit" in p.stdout and "edits     title, notes, tags and pilot" in p.stdout,
          p.stdout + p.stderr)

    p = tool("upload", log, "--title", "E2E endurance run", "--append-notes", "Auto mission, 14 min.",
             "--tag", "auto,E2E-Endurance", "--pilot", "me", "--json")
    objs = [json.loads(x) for x in p.stdout.splitlines() if x.strip()]
    first = objs[0] if objs else {}
    f = flight()
    check("upload with details: the log uploaded, then notes, tags and pilot set (the title came with begin)",
          p.returncode == 0 and first.get("outcome") == "uploaded"
          and (first.get("details") or {}).get("changed") == ["notes", "tags", "pilot"]
          and first.get("flight_id") == (f[0][0] if f else None)
          and [x[1:] for x in f] == [["E2E endurance run", OPERATOR, "auto,e2e-endurance", "Auto mission, 14 min."]],
          p.stdout + p.stderr + str(f))
    flight_id = f[0][0] if f else ""

    p = tool("upload", log, "--tag", "other")
    check("the same log again: already there, details left as they are, the line says edit --flight <id>",
          p.returncode == 0 and p.stdout.startswith("already there")
          and f"arrow_flights.py edit --flight {flight_id}" in p.stdout and flight()[0][3] == "auto,e2e-endurance",
          p.stdout + p.stderr)

    p = tool("edit", "--flight", flight_id, "--append-notes-file", "-", "--add-tag", "crash", "--remove-tag", "AUTO",
             "--json", stdin="Landed hard, props fine.\n")
    got = json.loads(p.stdout) if p.returncode == 0 else {}
    check("edit: notes appended from stdin, a tag added and one taken off", got.get("outcome") == "edited"
          and got.get("changed") == ["notes", "tags"] and flight()[0][3:] == [
              "crash,e2e-endurance", "Auto mission, 14 min.//Landed hard, props fine."], p.stdout + p.stderr)

    p = tool("edit", "--flight", flight_id, "--pilot", "Julius")
    check("edit --pilot Julius (not an operator of E2E-UPL-4): exit 1, the app's words, pilot unchanged",
          p.returncode == 1 and "can't be made this flight's pilot with a key" in p.stderr
          and flight()[0][2] == OPERATOR, p.stdout + p.stderr)

    dkey, _ = make_key("e2e cli tag reader", "{download}")
    dfile = os.path.join(tmp, "tag-reader-key")
    with open(dfile, "w") as f2:
        f2.write(dkey + "\n")
    os.chmod(dfile, 0o600)
    p = tool("list", "--flight", flight_id, "--status", "any", "--json", kf=dfile)
    listed = [json.loads(x) for x in p.stdout.splitlines() if x.strip()]
    check("list --json with a download key: the log's flight tags", p.returncode == 0 and listed
          and listed[0].get("tags") == ["crash", "e2e-endurance"], p.stdout + p.stderr)

    trail = psql(f"select string_agg(array_to_string(fields, '+'), ' ' order by id) from public.key_flight_edits "
                 f"where key_id = '{ekey_id}'")
    check("key_flight_edits: the upload's details and the edit, one row each", trail == "notes+tags+pilot notes+tags",
          trail)
    psql("delete from public.tags where name in ('e2e-endurance');")



if __name__ == "__main__":
    sys.exit(main())
