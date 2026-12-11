"""A stand-in for the app's API, enough of it for tools/flights_upload.py:
the key_* functions (PostgREST answers and error shapes, after
supabase/migrations/20261211130000_v26_upload_keys.sql) and storage's tus
endpoint. It runs on 127.0.0.1 in a thread and records every request, so the
tests can check what the uploader sent and where (the key only in JSON bodies,
the storage token only in x-signature headers).

Knobs (attributes, set by a test):
  revoked            every key call answers 403 / 28000
  begin_errors       file name -> (HTTP status, PostgREST error body)
  begin_resumed      file names whose begin answers resumed: true
  object_exists      file names whose begin answers object_exists: true
  patch_status_once  list of HTTP statuses the next PATCHes get, one each
  patch_drop_once    how many PATCHes have their connection dropped after
                     the server took the chunk (the answer is lost)
  patch_refuse       substring of object names whose chunks are refused (400)
  echo_secrets       error bodies repeat the key and the token they got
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

    def rpc(self, h, fn, body):
        try:
            args = json.loads(body or b"{}")
        except ValueError:
            return h._send(400, {"code": "PGRST102", "message": "Empty or invalid json"})
        if args.get("p_key") != self.key or self.revoked:
            return self._err(h, 403, "28000", "upload key not accepted", args)
        fn_impl = getattr(self, f"rpc_{fn}", None)
        if fn_impl is None:
            return h._send(404, {"code": "PGRST202", "message": f"Could not find the function public.{fn}"})
        with self.lock:
            return fn_impl(h, args)

    def rpc_key_whoami(self, h, args):
        return h._send(200, {
            "owner": {"id": "33333333-3333-3333-3333-333333333333", "name": "Operator Test"},
            "key": {"id": "k1", "name": "test key", "prefix": self.key[:12], "expires_at": None},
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
