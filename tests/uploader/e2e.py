#!/usr/bin/env python3
"""tools/flights_upload.py end to end on the local dev stack: the CLI run the
way a card reader runs it (--cards on a card folder, macOS's system python3
when there is one), against the real key functions, PostgREST and Storage,
then the dev parser.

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
    logged.

Usage, from the main checkout with the dev stack up:
  python3 tests/uploader/e2e.py [--no-parse] [--python PATH]
It needs fixtures/nas-logs (gitignored) and makes aircraft E2E-UPL-1..3 for
operator@example.com through psql in the db container. If another aircraft
holds the fixtures' flight controller, it's unlinked for the run and linked
again after. Everything the run makes is removed at the end.
"""
import argparse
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
CLI = os.path.join(REPO, "tools", "flights_upload.py")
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
      delete from public.flights where aircraft_id in (select id from public.aircraft where serial like 'E2E-UPL-%');
      delete from public.aircraft_operators where aircraft_id in (select id from public.aircraft where serial like 'E2E-UPL-%');
      delete from public.aircraft where serial like 'E2E-UPL-%';
      delete from public.upload_keys where name like 'e2e cli %';""")
    for serial, fc in held:
        psql(f"update public.aircraft set fc_uid = '{fc}' where serial = '{serial}' and fc_uid is null;")


def make_key():
    """As the profile page makes one: create_upload_key as the signed-in operator."""
    out = psql(f"""
      begin;
      select set_config('request.jwt.claims', '{{"sub":"{OPERATOR}","role":"authenticated"}}', true);
      select set_config('request.jwt.claim.sub', '{OPERATOR}', true);
      set local role authenticated;
      select (public.create_upload_key('e2e cli uploader', null))::text;
      commit;""")
    made = json.loads(out.splitlines()[-1])
    return made["key"], made["id"]


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--no-parse", action="store_true", help="don't run the dev parser")
    ap.add_argument("--python", default="/usr/bin/python3" if os.path.exists("/usr/bin/python3") else sys.executable,
                    help="the python that runs the CLI (default: the system one)")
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
        cmd = [args.python, "-I", "-B", CLI, "--key-file", key_file]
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
    print(f"(CLI under {args.python}: {py})")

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
    check("no token either (nothing JWT-shaped, nothing key-shaped)",
          "eyJ" not in everything and not re.search(r"aft_[A-Za-z0-9_-]{43}", everything)
          and st["ANON_KEY"] not in everything)
    check("the --log file has every run's lines", everything.count("2 uploaded, 0 already there, 1 unmatched") >= 2)


if __name__ == "__main__":
    sys.exit(main())
