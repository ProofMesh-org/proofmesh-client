"""A contract-shaped fake Host for client tests.

Only the endpoints the client consumes are implemented. It is deliberately
stateful enough to exercise enrollment, the MCP proxy, lease auto-release and
bundle updates without Lean, Docker or a team database.
"""

import gzip
import json
import threading
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import repeat
from pathlib import Path
from urllib.parse import urlsplit

SETUP_TOKEN = "pm_setup_" + "t" * 32
MEMBER_TOKEN = "member-token"


class FakeHost:
    def __init__(self, bundle=None, *, token=MEMBER_TOKEN, protected=False, roles=None):
        self.token = token
        self.protected = protected
        self.roles = roles or ["planner", "prover"]
        self.bundle = Path(bundle) if bundle is not None else None
        self.manifest_available = True
        self.mode = "ok"
        self.device_pats = {role: {"member_id": "m1", "role": role, "token_id": "pat_" + role,
                                   "token": "pmt_" + role} for role in self.roles}
        self.device_roles = None
        self.device_start_error = None
        self.device_poll_error = None
        self.planner_apply_result = None
        self.draft_enroll = None
        self.disable_native_enroll = False
        self.tools_hash = "hash-1"
        self.tool_results = {}
        self.get_results = {}
        self.post_results = {}
        self.requests = []
        self.post_meta = []
        self.mcp_calls = []
        self.mcp_auth = []
        self.ping_headers = []
        self.ping_replies = repeat((200, {}))
        self._server = None
        self._thread = None
        self._lock = threading.Lock()

    @property
    def origin(self):
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def start(self):
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def _send(self, status, body, content_type="application/json", headers=None):
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(data)

            def _authorized(self):
                return not owner.protected or self.headers.get("Authorization") == "Bearer " + owner.token

            def do_GET(self):
                path = urlsplit(self.path).path
                with owner._lock:
                    owner.requests.append(("GET", path, None))
                if self.path in owner.get_results:
                    return self._send(*owner.get_results[self.path])
                if path == "/api/health":
                    for role, device in (owner.device_pats or {}).items():
                        if self.headers.get("Authorization") == "Bearer " + device["token"]:
                            payload = {"ok": True, "member_id": device["member_id"], "role": role}
                            if "roles" in device:
                                payload["roles"] = device["roles"]
                            return self._send(200, payload)
                    if not self._authorized():
                        return self._send(401, {"error": "credential required"})
                    return self._send(200, {"ok": True, "version": "2.15.0", "backend": "mock",
                                            "verifier_mode": "remote", "role": "prover",
                                            "roles": ["planner", "prover"], "member_id": "m1"})
                if path == "/client-bundle.json" and owner.bundle and owner.manifest_available:
                    return self._send(200, (owner.bundle / "client-bundle.json").read_bytes())
                if path == "/api/runtime":
                    for role, device in (owner.device_pats or {}).items():
                        if role in ("draft_verifier", "trusted_verifier") and self.headers.get("Authorization") == "Bearer " + device["token"]:
                            return self._send(403, {"error": "verifier role restricted to worker endpoints"})
                    return self._send(200, {"service": "ProofMesh", "api_mode": "headless",
                                            "client_artifacts_hosted": owner.bundle is not None,
                                            "version": "2.14.0",
                                            "endpoints": {"runtime": "/api/runtime"}})
                if path == "/client.pyz" and owner.bundle:
                    return self._send(200, (owner.bundle / "client.pyz").read_bytes(),
                                      "application/octet-stream")
                if path == "/client.pyz.sha256" and owner.bundle:
                    return self._send(200, (owner.bundle / "client.pyz.sha256").read_bytes(), "text/plain")
                if path in ("/install.sh", "/install.ps1") and owner.bundle:
                    name = path[1:]
                    return self._send(200, (owner.bundle / name).read_text().replace("__ORIGIN__", owner.origin),
                                      "text/plain")
                if path == "/api/tasks/demo":
                    return self._send(200, {"task_id": "demo", "module_name": "Demo", "status": "ACTIVE",
                                            "backend": "mock", "merge_error": None, "paused_count": 0,
                                            "pending_proposals": [],
                                            "nodes": [{"node_id": "n1", "status": "OPEN", "claimed_by": None,
                                                       "lease_expires_at": 0, "depends_on": []}]})
                return self._send(404, {"error": "not found"})

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0") or 0)
                wire_raw = self.rfile.read(length)
                encoding = self.headers.get("Content-Encoding", "").strip().lower()
                if encoding in ("gzip", "x-gzip"):
                    try:
                        raw = gzip.decompress(wire_raw)
                    except (OSError, EOFError, zlib.error):
                        return self._send(400, {"error": "invalid_gzip_body"})
                elif encoding:
                    return self._send(415, {"error": f"unsupported Content-Encoding: {encoding}"})
                else:
                    raw = wire_raw
                try:
                    body = json.loads(raw) if raw else {}
                except ValueError:
                    body = None
                path = urlsplit(self.path).path
                with owner._lock:
                    owner.requests.append(("POST", path, body))
                    owner.post_meta.append(
                        {
                            "path": path,
                            "content_encoding": encoding or None,
                            "wire_bytes": len(wire_raw),
                            "decoded_bytes": len(raw),
                        }
                    )
                for key in (self.path, path):
                    if key in owner.post_results:
                        spec = owner.post_results[key]
                        if len(spec) == 3 and (spec[2] is None or isinstance(spec[2], dict)):
                            return self._send(spec[0], spec[1], headers=spec[2])
                        return self._send(*spec)
                if path == "/api/verification-jobs":
                    if not self._authorized():
                        return self._send(401, {"error": "credential required"})
                    return self._send(
                        200,
                        {
                            "ok": True,
                            "pending": True,
                            "job_id": "job-gray-1",
                            "verifier_channel": (body or {}).get("verifier_channel", "default"),
                            "module_count": len((body or {}).get("modules") or ()),
                        },
                    )
                if path == "/api/me/planner/apply" and owner.planner_apply_result is not None:
                    if self.headers.get("Authorization") != "Bearer " + owner.token:
                        return self._send(401, {"error": "credential required"})
                    if body != {} or self.headers.get("Content-Type") != "application/json":
                        return self._send(400, {"error": "unexpected_apply_fields"})
                    return self._send(*owner.planner_apply_result)
                if path == "/auth/github/device/start":
                    if owner.device_start_error is not None:
                        return self._send(*owner.device_start_error)
                    owner.device_roles = set(body.get("roles", [])) if isinstance(body, dict) and "roles" in body else None
                    return self._send(200, {"device_code": "dev", "user_code": "ABCD-1234",
                                            "expires_in": 900, "interval": 1})
                if path.endswith("/revoke") and owner.device_pats is not None:
                    return self._send(200, {"active": False})
                if path == "/auth/github/device/poll":
                    if owner.device_poll_error is not None:
                        return self._send(*owner.device_poll_error)
                    if owner.device_pats is not None:
                        issued = ({k: v for k, v in owner.device_pats.items() if k in owner.device_roles}
                                  if owner.device_roles is not None else owner.device_pats)
                        if not issued:
                            return self._send(403, {"error": "no requested role granted"})
                        return self._send(200, {"status": "approved", "member_id": "m1", "issued": issued})
                    return self._send(200, {"status": "approved", "setup_token": SETUP_TOKEN,
                                            "device_token_version": 1})
                if path == "/api/echo":
                    return self._send(200, body)
                if path in ("/v1/enroll", "/v1/draft/enroll"):
                    if path == "/v1/enroll" and owner.disable_native_enroll:
                        code = (
                            owner.disable_native_enroll
                            if isinstance(owner.disable_native_enroll, int)
                            and not isinstance(owner.disable_native_enroll, bool)
                            else 404
                        )
                        return self._send(code, {"error": "not found"})
                    if owner.draft_enroll is not None:
                        return self._send(*owner.draft_enroll)
                    verifier = (owner.device_pats or {}).get("draft_verifier")
                    if verifier and self.headers.get("Authorization") == "Bearer " + verifier["token"]:
                        return self._send(200, {"worker_id": "draft1", "worker_alias": "draft-1234567890ab", "ready": True})
                    return self._send(401, {"error": "credential required"})
                if path == "/mcp":
                    owner.mcp_auth.append(self.headers.get("Authorization"))
                    if not self._authorized():
                        return self._send(401, {"error": "credential required"})
                    if owner.mode == "rate_limit":
                        return self._send(429, {"error": "rate limit"}, headers={"Retry-After": "60"})
                    if owner.mode == "pmev_inflight_limit":
                        return self._send(
                            429,
                            {"error": "PMEV_GRAYSCALE_INFLIGHT_LIMIT", "message": "member large inflight limit (1) reached"},
                            headers={"Retry-After": "15"},
                        )
                    if owner.mode == "pmev_unavailable":
                        return self._send(
                            503,
                            {"error": "pmev_grayscale_unavailable", "message": "PMEV beta backend unreachable"},
                        )
                    if owner.mode == "definitions_budget_exceeded":
                        return self._send(
                            400,
                            {"error": "definitions_budget_exceeded", "message": "definitions modules exceed 2 MiB budget"},
                        )
                    if owner.mode == "payload_too_large":
                        return self._send(
                            413,
                            {"error": "payload_too_large", "message": "compressed request exceeds 16 MiB"},
                        )
                    if owner.mode == "maintenance":
                        return self._send(503, {"error": "host_maintenance"})
                    if owner.mode == "upgrade":
                        return self._send(503, {"error": "Host upgrade in progress"},
                                          headers={"Retry-After": "3"})
                    return self._mcp(body)
                return self._send(404, {"error": "not found"})

            def _mcp(self, message):
                with owner._lock:
                    owner.mcp_calls.append(message)
                method = message.get("method") if isinstance(message, dict) else None
                if method == "ping":
                    owner.ping_headers.append(self.headers)
                    if (response := next(owner.ping_replies, None)) is None:
                        self.close_connection = True
                        return
                    status, payload = response
                    if status != 200:
                        return self._send(status, payload, headers={"Retry-After": "350", "Connection": "close"})
                    reply = {"jsonrpc": "2.0", "id": message["id"], "result": payload}
                elif method == "initialize":
                    reply = {"jsonrpc": "2.0", "id": message.get("id"),
                             "result": {"protocolVersion": "2024-11-05", "capabilities": {},
                                        "serverInfo": {"name": "fake", "version": "1"}}}
                elif method == "tools/list":
                    reply = {"jsonrpc": "2.0", "id": message.get("id"),
                             "result": {"tools": [{"name": "claim_node"}, {"name": "save_checkpoint"}]}}
                elif method == "tools/call":
                    params = message.get("params") or {}
                    name = params.get("name")
                    arguments = params.get("arguments") or {}
                    result_key = "submit_proof_draft" if name == "submit_proof" and arguments.get("mode") == "draft" else name
                    if result_key in owner.tool_results:
                        reply = {"jsonrpc": "2.0", "id": message.get("id"), "result": {
                            "content": [{"type": "text", "text": json.dumps(owner.tool_results[result_key])}]}}
                    elif name == "claim_node":
                        payload = {"node_id": "n1", "lease_epoch": 3, "dispatched": True,
                                   "agent_id": (params.get("arguments") or {}).get("agent_id")}
                        reply = {"jsonrpc": "2.0", "id": message.get("id"),
                                 "result": {"content": [{"type": "text", "text": json.dumps(payload)}]}}
                    elif name in ("save_checkpoint", "submit_proof"):
                        reply = {"jsonrpc": "2.0", "id": message.get("id"),
                                 "result": {"content": [{"type": "text", "text": "{\"ok\": true}"}]}}
                    else:
                        reply = {"jsonrpc": "2.0", "id": message.get("id"),
                                 "result": {"content": [{"type": "text", "text": "{}"}]}}
                else:
                    reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32601, "message": "no"}}
                headers = {"X-ProofMesh-Version": "2.15.0", "X-ProofMesh-Tools-Hash": owner.tools_hash}
                self._send(200, reply, headers=headers)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self):
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._thread.join(timeout=5)

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()
