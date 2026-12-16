"""A stand-in for the app's API, enough of it for tools/arrow_flights.py:
the key_* functions (PostgREST answers and error shapes, after
supabase/migrations/20261211130000_v26_upload_keys.sql,
20261211150000_v29_download_keys.sql and 20261215220000_v30_edit_keys.sql),
storage's tus endpoint and its signed
download links. It runs on 127.0.0.1 in a thread and records every request,
so the tests can check what the tool sent and where (the key only in JSON
bodies, the storage token only in x-signature headers, a download link's
token only in its own GET).

Knobs (attributes, set by a test):
  scopes             what the key may do (default upload); a call outside
                     them answers 403 / 28000 with v2.9's hint
  revoked            every key call answers 403 / 28000
  begin_errors       file name -> (HTTP status, PostgREST error body)
  begin_resumed      file names whose begin answers resumed: true
  object_exists      file names whose begin answers object_exists: true
  patch_status_once  list of HTTP statuses the next PATCHes get, one each
  patch_drop_once    how many PATCHes have their connection dropped after
                     the server took the chunk (the answer is lost)
  patch_refuse       substring of object names whose chunks are refused (400)
  echo_secrets       error bodies repeat the key and the token they got
Pulling (add_log puts logs on the app):
  link_expired_once  how many signed GETs answer 400 InvalidJWT (as an
                     expired link does)
  get_status_once    list of HTTP statuses the next signed GETs get
  corrupt            log ids whose files come back with a byte changed
  invalid_links_once how many signed GETs answer 400 InvalidSignature as if
                     the token were bad (with echo_secrets, repeating it)
  list_errors        p_filter keys -> (HTTP status, PostgREST error body)
Editing (key_update_flight, on flights uploads made or add_flight added):
  edit_status_once   list of HTTP statuses the next key_update_flight calls
                     get (before anything changes), one each
  edit_errors        flight id -> (HTTP status, PostgREST error body)
"""
import base64
import hashlib
import json
import os
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

QUIVER = "Quiver"


def fake_jwt(payload):
    """Shaped like a JWT (the uploader scrubs anything that is)."""
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")  # noqa: E731
    return f"{enc({'alg': 'HS256', 'typ': 'JWT'})}.{enc(payload)}.{base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip('=')}"


class FakeApi:
    def __init__(self, key, anon, aircraft, hidden_aircraft=()):
        self.key, self.anon = key, anon
        self.aircraft = list(aircraft)  # what key_whoami lists
        self.all_aircraft = self.aircraft + list(hidden_aircraft)  # incl. ones the owner can't write
        self.known = set()  # checksums on the app (finished, or someone else's)
        self.logs = {}  # log_id -> row
        self.objects = {}  # object path -> bytes
        self.uploads = {}  # tus id -> {path, length, data}
        self.tokens = {}  # token -> object path
        self.requests = []  # (method, path, headers, body bytes)
        self.lock = threading.Lock()
        self.revoked = False
        self.begin_errors = {}
        self.begin_resumed = set()
        self.object_exists = set()
        self.patch_status_once = []
        self.patch_drop_once = 0
        self.patch_refuse = None
        self.echo_secrets = False
        self.scopes = ["upload"]
        self.server_logs = []  # what key_list_logs knows, newest first (add_log)
        self.blobs = {}  # (bucket, object path) -> bytes
        self.params = {}  # log id -> parameters
        self.download_tokens = {}  # token -> 'bucket/path'
        self.grants = []  # (log id, variant) for every link given
        self.link_expired_once = 0
        self.get_status_once = []
        self.corrupt = set()
        self.invalid_links_once = 0
        self.list_errors = {}
        self.flights = {}  # flight id -> {title, notes, tags, pilot} (uploads and add_flight)
        self.edit_status_once = []
        self.edit_errors = {}
        self.server = None

    # -- life ------------------------------------------------------------------
    def start(self, port=0):
        api = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _body(self):
                n = int(self.headers.get("Content-Length") or 0)
                return self.rfile.read(n) if n else b""

            def _send(self, status, obj=None, headers=None):
                data = b"" if obj is None else json.dumps(obj).encode()
                self.send_response(status)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                if obj is not None:
                    self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(data)

            def _dispatch(self):
                body = self._body()
                with api.lock:
                    api.requests.append((self.command, self.path, dict(self.headers), body))
                if urlsplit(self.path).path.startswith("/storage/v1/object/sign/"):
                    return api.signed_get(self)  # the link is the authorization, as storage has it
                if self.headers.get("apikey") != api.anon:
                    return self._send(401, {"message": "Invalid authentication credentials"})
                path = urlsplit(self.path).path
                if path.startswith("/rest/v1/rpc/"):
                    return api.rpc(self, path.rsplit("/", 1)[1], body)
                if path.startswith("/storage/v1/upload/resumable/sign"):
                    return api.tus(self, path, body)
                return self._send(404, {"message": "no route"})

            do_POST = do_PATCH = do_HEAD = do_GET = _dispatch

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def stop(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()

    # -- what the tests look at ---------------------------------------------------
    def calls(self, fn):
        return [json.loads(b) for m, p, h, b in self.requests if p == f"/rest/v1/rpc/{fn}"]

    def tus_calls(self, method=None):
        return [(m, p, h) for m, p, h, b in self.requests
                if p.startswith("/storage/v1/upload/") and (method is None or m == method)]

    # -- PostgREST ------------------------------------------------------------
    def _err(self, h, status, code, message, args=None):
        if self.echo_secrets and args is not None:
            message += f" (you sent {args.get('p_key')}; token {next(iter(self.tokens), '')})"
        return h._send(status, {"code": code, "message": message, "details": None, "hint": None})

    UPLOAD_FNS = ("key_known_checksums", "key_begin_upload", "key_finish_upload", "key_fail_upload")
    DOWNLOAD_FNS = ("key_list_logs", "key_download_urls", "key_log_params")
    EDIT_FNS = ("key_update_flight",)

    def rpc(self, h, fn, body):
        try:
            args = json.loads(body or b"{}")
        except ValueError:
            return h._send(400, {"code": "PGRST102", "message": "Empty or invalid json"})
        if args.get("p_key") != self.key or self.revoked:
            return self._err(h, 403, "28000", "upload key not accepted", args)
        need = ("upload" if fn in self.UPLOAD_FNS else "download" if fn in self.DOWNLOAD_FNS else
                "edit" if fn in self.EDIT_FNS else None)
        if need == "edit" and need not in self.scopes:
            return h._send(403, {"code": "28000", "message": "upload key not accepted", "details": None,
                                 "hint": f"This key can't edit flight details (its scopes: {', '.join(self.scopes)}). "
                                         "Make a key with \"Edit flight details\" ticked on your profile page."})
        if need and need not in self.scopes:
            return h._send(403, {"code": "28000", "message": "upload key not accepted", "details": None,
                                 "hint": f"This key can't {need} logs (its scopes: {', '.join(self.scopes)}). "
                                         f"Make a key with \"{need.title()} logs\" ticked on your profile page."})
        fn_impl = getattr(self, f"rpc_{fn}", None)
        if fn_impl is None:
            return h._send(404, {"code": "PGRST202", "message": f"Could not find the function public.{fn}"})
        with self.lock:
            return fn_impl(h, args)

    def rpc_key_whoami(self, h, args):
        return h._send(200, {
            "owner": {"id": "33333333-3333-3333-3333-333333333333", "name": "Operator Test"},
            "key": {"id": "k1", "name": "test key", "prefix": self.key[:12], "expires_at": None,
                    "scopes": list(self.scopes)},
            "aircraft": [dict(a, type=QUIVER) for a in self.aircraft],
        })

    def rpc_key_known_checksums(self, h, args):
        sums = args.get("p_checksums") or []
        if len(sums) > 1000:
            return self._err(h, 400, "22023", "send up to 1000 checksums at a time")
        unfinished = {r["checksum"] for r in self.logs.values() if r["status"] != "uploaded"}
        return h._send(200, sorted(s for s in sums if s in self.known and s not in unfinished))

    def _aircraft(self, aid):
        return next((a for a in self.all_aircraft if a["id"] == aid), None)

    def rpc_key_begin_upload(self, h, args):
        name = args.get("p_file_name") or ""
        if name in self.begin_errors:
            status, err = self.begin_errors[name]
            return self._err(h, status, err.get("code", "P0001"), err["message"], args)
        ac = self._aircraft(args.get("p_aircraft_id"))
        if ac is None or ac not in self.aircraft:
            return self._err(h, 400, "P0001", "that aircraft isn't one you can upload to", args)
        fc = args.get("p_fc_uid")
        if fc:
            other = next((a for a in self.all_aircraft if a.get("fc_uid") == fc and a["id"] != ac["id"]), None)
            if other:
                return self._err(h, 400, "P0001",
                                 f"flight controller {fc} is linked to {other['serial']}, so its logs go there")
            if ac.get("fc_uid") and ac["fc_uid"] != fc and not args.get("p_allow_mismatch"):
                return self._err(h, 400, "P0001",
                                 f"{ac['serial']} is linked to flight controller {ac['fc_uid']}, "
                                 f"but this log is from {fc}")
        checksum = args["p_checksum"]
        row = next((r for r in self.logs.values() if r["checksum"] == checksum), None)
        if row and row["status"] == "uploaded" or checksum in self.known and not row:
            return self._err(h, 409, "23505", "this log is already on the app: flight f-1 (X)")
        resumed = bool(row) or name in self.begin_resumed
        if not row:
            log_id, flight_id = str(uuid.uuid4()), str(uuid.uuid4())
            row = {"log_id": log_id, "flight_id": flight_id, "checksum": checksum, "status": "uploading",
                   "size": args["p_size_bytes"], "object_path": f"{flight_id}/{checksum[:12]}_{name}",
                   "args": args, "error": None}
            self.logs[log_id] = row
            self.add_flight(flight_id, title=(args.get("p_title") or "").strip() or name)
        row["status"], row["begins"] = "uploading", row.get("begins", 0) + 1
        if name in self.object_exists and row["object_path"] not in self.objects:
            self.objects[row["object_path"]] = b"\0" * row["size"]
        token = fake_jwt({"owner": "33333333", "url": "flight-logs/" + row["object_path"], "n": len(self.tokens)})
        self.tokens[token] = row["object_path"]
        return h._send(200, {
            "flight_id": row["flight_id"], "log_id": row["log_id"], "bucket": "flight-logs",
            "object_path": row["object_path"], "token": token, "token_expires_in": 7200,
            "put_path": f"/storage/v1/object/upload/sign/flight-logs/{row['object_path']}?token={token}",
            "tus_path": "/storage/v1/upload/resumable/sign", "resumed": resumed,
            "object_exists": row["object_path"] in self.objects,
        })

    def rpc_key_finish_upload(self, h, args):
        row = self.logs.get(args.get("p_log_id"))
        if not row:
            return self._err(h, 400, "P0002", "no upload with that id was started with this key")
        if row["status"] == "uploaded":
            return h._send(200, {"log_id": row["log_id"], "status": "uploaded", "queued": False})
        data = self.objects.get(row["object_path"])
        if data is None:
            return self._err(h, 400, "P0001", f"the file isn't in storage yet (nothing at {row['object_path']})")
        if len(data) != row["size"]:
            return self._err(h, 400, "P0001", "storage has the wrong size")
        row["status"] = "uploaded"
        row["sha256_stored"] = hashlib.sha256(data).hexdigest()
        self.known.add(row["checksum"])
        return h._send(200, {"log_id": row["log_id"], "flight_id": row["flight_id"], "status": "uploaded",
                             "queued": True})

    def rpc_key_fail_upload(self, h, args):
        row = self.logs.get(args.get("p_log_id"))
        if not row or row["status"] != "uploading":
            return self._err(h, 400, "P0002", "no unfinished upload with that id was started with this key")
        row["status"], row["error"] = "error", "upload didn't finish: " + (args.get("p_error") or "")
        return h._send(200, {"log_id": row["log_id"], "status": "error", "error": row["error"]})

    # -- storage tus ------------------------------------------------------------
    def tus(self, h, path, body):
        token = h.headers.get("x-signature")
        with self.lock:
            obj = self.tokens.get(token)
            if obj is None:
                return h._send(400, {"statusCode": "403", "error": "Unauthorized", "message": "invalid signature"})
            if h.command == "POST" and path == "/storage/v1/upload/resumable/sign":
                meta = dict(item.split(" ", 1) for item in h.headers.get("Upload-Metadata", "").split(","))
                meta = {k: base64.b64decode(v).decode() for k, v in meta.items()}
                if meta.get("objectName") != obj or meta.get("bucketName") != "flight-logs":
                    return h._send(400, {"message": "the token is for another object"})
                if obj in self.objects:
                    return h._send(409, {"message": "The resource already exists"})
                upload_id = base64.urlsafe_b64encode(f"flight-logs/{obj}/{uuid.uuid4()}".encode()).decode()
                self.uploads[upload_id] = {"path": obj, "length": int(h.headers["Upload-Length"]),
                                           "data": bytearray()}
                # the address storage builds from what it saw behind the edge
                return h._send(201, None, {
                    "Location": f"http://storage.internal:8000/storage/v1/upload/resumable/sign/{upload_id}",
                    "Tus-Resumable": "1.0.0"})
            upload_id = path.rsplit("/", 1)[1]
            up = self.uploads.get(upload_id)
            if up is None or up["path"] != obj:
                return h._send(404, {"message": "no such upload"})
            if h.command == "HEAD":
                return h._send(200, None, {"Upload-Offset": str(len(up["data"])),
                                           "Upload-Length": str(up["length"]), "Tus-Resumable": "1.0.0"})
            if h.command != "PATCH":
                return h._send(405, {"message": "no"})
            if self.patch_refuse and self.patch_refuse in obj:
                return h._send(400, {"message": f"refused chunk for {obj} with token {token}"
                                     if self.echo_secrets else f"refused chunk for {obj}"})
            if self.patch_status_once:
                return h._send(self.patch_status_once.pop(0), {"message": "try again"})
            if int(h.headers["Upload-Offset"]) != len(up["data"]):
                return h._send(409, {"message": "offset mismatch"})
            up["data"] += body
            if len(up["data"]) == up["length"]:
                self.objects[obj] = bytes(up["data"])
            if self.patch_drop_once:
                self.patch_drop_once -= 1
                h.close_connection = True
                h.connection.shutdown(2)
                return None
            return h._send(204, None, {"Upload-Offset": str(len(up["data"])), "Tus-Resumable": "1.0.0"})


    # -- editing --------------------------------------------------------------------
    OWNER = {"id": "33333333-3333-3333-3333-333333333333", "name": "Operator Test"}
    PEOPLE = {"operator test": OWNER, "thomas": {"id": "11111111-1111-1111-1111-111111111111", "name": "Thomas"}}
    OUTSIDERS = {"julius": "Julius"}
    DETAILS = ("title", "notes", "append_notes", "tags", "add_tags", "remove_tags", "pilot")

    def add_flight(self, flight_id=None, title=None, notes=None, tags=(), pilot=None):
        flight_id = flight_id or str(uuid.uuid4())
        self.flights[flight_id] = {"title": title, "notes": notes, "tags": sorted(tags), "pilot": pilot,
                                   "updated": 0}
        return flight_id

    def rpc_key_update_flight(self, h, args):
        if self.edit_status_once:
            status = self.edit_status_once.pop(0)
            return self._err(h, status, "PGRST000" if status >= 500 else "P0001", f"HTTP {status} for a test")
        d, fid = args.get("p_details"), args.get("p_flight_id")
        if not isinstance(d, dict):
            return self._err(h, 400, "22023", "p_details is a JSON object")
        bad = sorted(set(d) - set(self.DETAILS))
        if bad:
            return self._err(h, 400, "22023", f"no flight detail called {', '.join(bad)}: {', '.join(self.DETAILS)}")
        if fid in self.edit_errors:
            status, err = self.edit_errors[fid]
            return self._err(h, status, err.get("code", "P0001"), err["message"], args)
        f = self.flights.get(fid)
        if f is None:
            return h._send(400, {"code": "P0001", "message": "that flight isn't one you can edit", "details": None,
                                 "hint": "A key edits flights its owner can edit signed in."})
        new = dict(f, tags=list(f["tags"]))
        if "title" in d:
            new["title"] = (d["title"] or "").strip() or None
        if "notes" in d:
            new["notes"] = (d["notes"] or "").strip() or None
        more = (d.get("append_notes") or "").strip()
        if more:
            had = (f["notes"] or "").rstrip()
            new["notes"] = more if not had else had if had == more or had.endswith("\n\n" + more) else \
                f"{had}\n\n{more}"
        norm = lambda xs: [x.strip().lower() for x in (xs or [])]  # noqa: E731
        if "tags" in d:
            new["tags"] = sorted(set(norm(d["tags"])))
        new["tags"] = sorted((set(new["tags"]) | set(norm(d.get("add_tags")))) - set(norm(d.get("remove_tags"))))
        if len(new["tags"]) > 10:
            return self._err(h, 400, "22023", f"a flight takes 10 tags at most; this would give it {len(new['tags'])}")
        if "pilot" in d:
            who = (d["pilot"] or "none").strip()
            if who.lower() == "none":
                new["pilot"] = None
            elif who.lower() == "me":
                new["pilot"] = dict(self.OWNER)
            elif who.lower() in self.PEOPLE:
                new["pilot"] = dict(self.PEOPLE[who.lower()])
            elif who.lower() in self.OUTSIDERS:
                return h._send(400, {"code": "P0001", "details": None,
                                     "message": f'"{self.OUTSIDERS[who.lower()]}" can\'t be made this flight\'s pilot with a key',
                                     "hint": "With a key, the pilot is the key's owner (\"me\"), an admin, an operator "
                                             "of the flight's aircraft, or nobody."})
            else:
                return self._err(h, 400, "22023", f'nobody on the app is called "{who}"')
        changed = [k for k in ("title", "notes", "tags", "pilot") if new[k] != f[k]]
        if changed:
            new["updated"] = f["updated"] + 1
            self.flights[fid] = new
        cur = self.flights[fid]
        return h._send(200, {
            "flight_id": fid, "aircraft": {"id": "a1", "serial": "Q-0001", "name": "Quiver 1"},
            "started_at": None, "title": cur["title"], "notes": cur["notes"], "tags": cur["tags"],
            "pilot": cur["pilot"], "updated_at": f"2026-12-15T00:00:{cur['updated']:02d}+00:00", "changed": changed})

    # -- pulling --------------------------------------------------------------------
    def add_log(self, serial, file_name, started_at, raw=b"", sanitized=None, can_raw=True, status="parsed",
                aircraft_type=QUIVER, gps_private=True, params=None, fc_uid=None, uploaded_at=None, log_id=None,
                tags=()):
        """A log on the app as key_list_logs describes it, with its bytes in
        storage. sanitized=None: no GPS-stripped copy. Newest first."""
        log_id = log_id or str(uuid.uuid4())
        flight_id = str(uuid.uuid4())
        path = f"{flight_id}/{hashlib.sha256(raw).hexdigest()[:12]}_{file_name}"
        self.blobs[("flight-logs", path)] = raw
        if sanitized is not None:
            self.blobs[("flight-logs-sanitized", path)] = sanitized
        if params is not None:
            self.params[log_id] = params
        log = {
            "log_id": log_id, "flight_id": flight_id,
            "aircraft": {"id": "ac-" + serial, "serial": serial, "name": None, "type": aircraft_type,
                         "status": "active"},
            "started_at": started_at, "title": file_name, "notes": None, "pilot": None, "site": None,
            "tags": sorted(tags),
            "duration_s": 61.5, "battery": {"mah_used": 1000, "volt_min": 22.0, "sag_v": 1.1}, "health_score": 90,
            "fc_uid": fc_uid, "fc_board": "Pixhawk6C" if fc_uid else None, "file_name": file_name,
            "status": status, "uploaded_at": uploaded_at or started_at, "gps_private": gps_private,
            "raw_size": len(raw), "raw_sha256": hashlib.sha256(raw).hexdigest(),
            "sanitized": sanitized is not None, "sanitized_size": len(sanitized) if sanitized is not None else None,
            "can_raw": can_raw,
            "_path": path,
        }
        self.server_logs.append(log)
        self.server_logs.sort(key=lambda x: (x["started_at"] or "", x["log_id"]), reverse=True)
        return log

    def _public(self, log):
        return {k: v for k, v in log.items() if not k.startswith("_")}

    def rpc_key_list_logs(self, h, args):
        f = args.get("p_filter") or {}
        for name, (status, err) in self.list_errors.items():
            if name in f:
                return self._err(h, status, err.get("code", "22023"), err["message"], args)
        limit = args.get("p_limit") or 100
        if not 1 <= limit <= 500:
            return self._err(h, 400, "22023", f"p_limit is 1 to 500, not {limit}")
        as_list = lambda v: None if v is None else (v if isinstance(v, list) else [v])  # noqa: E731
        statuses = as_list(f.get("status")) or ["parsed"]
        out = []
        for log in self.server_logs:
            a = log["aircraft"]
            if f.get("aircraft") and not {a["serial"].lower(), a["id"]} & {x.lower() for x in as_list(f["aircraft"])}:
                continue
            if f.get("types") and a["type"].lower() not in {x.lower() for x in as_list(f["types"])}:
                continue
            if f.get("started_from") and (log["started_at"] or "") < f["started_from"]:
                continue
            if f.get("started_to") and not (log["started_at"] and log["started_at"] < f["started_to"]):
                continue
            if f.get("flights") and log["flight_id"] not in as_list(f["flights"]):
                continue
            if f.get("fc_uid") and log["fc_uid"] not in as_list(f["fc_uid"]):
                continue
            if "any" not in statuses and log["status"] not in statuses:
                continue
            out.append(self._public(log))
        start = int(args.get("p_cursor") or 0)
        page = out[start:start + limit]
        more = start + limit < len(out)
        return h._send(200, {"logs": page, "next_cursor": str(start + limit) if more else None})

    def rpc_key_download_urls(self, h, args):
        variant = args.get("p_variant", "sanitized")
        ids = args.get("p_log_ids") or []
        if variant not in ("sanitized", "raw"):
            return self._err(h, 400, "22023", "p_variant is sanitized (GPS-stripped, the default) or raw")
        if not 1 <= len(ids) <= 100:
            return self._err(h, 400, "22023", "ask for 1 to 100 logs at a time")
        items = []
        for log_id in dict.fromkeys(ids):
            log = next((x for x in self.server_logs if x["log_id"] == log_id), None)
            if log is None:
                items.append({"log_id": log_id, "error": "unknown", "message": "no log with that id"})
                continue
            if variant == "raw" and not log["can_raw"]:
                items.append({"log_id": log_id, "error": "no_raw_access",
                              "message": "the flight is GPS-private: its raw log is for admins and the flight's owners"})
                continue
            bucket = "flight-logs" if variant == "raw" else "flight-logs-sanitized"
            blob = self.blobs.get((bucket, log["_path"]))
            if blob is None:
                items.append({"log_id": log_id, "error": "not_parsed" if variant == "sanitized" else "not_in_storage",
                              "message": "not there"})
                continue
            token = fake_jwt({"url": f"{bucket}/{log['_path']}", "scope": "download", "n": len(self.download_tokens)})
            self.download_tokens[token] = f"{bucket}/{log['_path']}"
            self.grants.append((log_id, variant))
            items.append({
                "log_id": log_id, "flight_id": log["flight_id"], "variant": variant, "file_name": log["file_name"],
                "size": len(blob), "sha256": log["raw_sha256"] if variant == "raw" else None,
                "path": f"/storage/v1/object/sign/{bucket}/{log['_path']}?token={token}",
                "expires_in": 600, "expires_at": "2099-01-01T00:00:00+00:00",
            })
        return h._send(200, {"variant": variant, "logs": items})

    def rpc_key_log_params(self, h, args):
        ids = args.get("p_log_ids") or []
        if not 1 <= len(ids) <= 100:
            return self._err(h, 400, "22023", "ask for 1 to 100 logs at a time")
        items = []
        for log_id in dict.fromkeys(ids):
            if log_id in self.params:
                items.append({"log_id": log_id, "params": self.params[log_id]})
            elif any(x["log_id"] == log_id for x in self.server_logs):
                items.append({"log_id": log_id, "error": "no_params", "message": "no parameters read from it"})
            else:
                items.append({"log_id": log_id, "error": "unknown", "message": "no log with that id"})
        return h._send(200, {"logs": items})

    # -- storage: signed GET ---------------------------------------------------------
    def signed_get(self, h):
        parts = urlsplit(h.path)
        token = dict(x.split("=", 1) for x in parts.query.split("&") if "=" in x).get("token")
        with self.lock:
            url = self.download_tokens.get(token)
            if self.invalid_links_once:
                self.invalid_links_once -= 1
                url = None
            if url is None or parts.path != "/storage/v1/object/sign/" + url:
                return h._send(400, {"statusCode": "400", "error": "InvalidSignature",
                                     "message": f"The signature is invalid (token {token})" if self.echo_secrets
                                     else "The signature is invalid"})
            if self.link_expired_once:
                self.link_expired_once -= 1
                return h._send(400, {"statusCode": "400", "error": "InvalidJWT",
                                     "message": '"exp" claim timestamp check failed'})
            if self.get_status_once:
                return h._send(self.get_status_once.pop(0), {"message": "try again"})
            bucket, path = url.split("/", 1)
            blob = self.blobs[(bucket, path)]
            log = next(x for x in self.server_logs if x["_path"] == path)
            if log["log_id"] in self.corrupt:
                blob = bytes([blob[0] ^ 0xFF]) + blob[1:]
        h.send_response(200)
        h.send_header("Content-Type", "application/octet-stream")
        h.send_header("Content-Length", str(len(blob)))
        h.end_headers()
        h.wfile.write(blob)
        return None
