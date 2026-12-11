"""A contract-shaped fake Host for client tests.

Only the endpoints the client consumes are implemented. It is deliberately
stateful enough to exercise enrollment, the MCP proxy, lease auto-release and
bundle updates without Lean, Docker or a team database.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from proofmesh_client.device_login import enrollment_token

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
        self.tool_results = {}
        self.get_results = {}
        self.requests = []
        self.mcp_calls = []
        self.issued = {}
        self.verification_job = None
        self.verification_receipt = None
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
                    if not self._authorized():
                        return self._send(401, {"error": "credential required"})
                    bearer = self.headers.get("Authorization", "").removeprefix("Bearer ")
                    role = owner.issued.get(bearer, "prover")
                    return self._send(200, {"ok": True, "version": "2.15.0", "backend": "mock",
                                            "verifier_mode": "remote", "role": role,
                                            "roles": ["planner", "prover"], "member_id": "m1"})
                if path == "/client-bundle.json" and owner.bundle and owner.manifest_available:
                    return self._send(200, (owner.bundle / "client-bundle.json").read_bytes())
                if path == "/api/runtime":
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
                if path == "/api/tasks":
                    if not self._authorized():
                        return self._send(401, {"error": "credential required"})
                    return self._send(200, [{"task_id": "demo", "module_name": "Demo", "status": "ACTIVE",
                                             "backend": "mock", "paused_count": 1}])
                if path == "/api/tasks/demo":
                    return self._send(200, {"task_id": "demo", "module_name": "Demo", "status": "ACTIVE",
                                            "backend": "mock", "merge_error": None, "paused_count": 0,
                                            "pending_proposals": [],
                                            "nodes": [{"node_id": "n1", "status": "OPEN", "claimed_by": None,
                                                       "lease_expires_at": 0, "depends_on": []}]})
                if path == "/api/cluster/live":
                    return self._send(200, {
                        "online": {"planners": {"count": 1}, "provers": {"count": 2},
                                   "verifiers": {"verifier_mode": "remote", "backend": "mock",
                                                 "online_workers": 1, "busy_slots": 0, "total_slots": 1}},
                        "runtime": {"uptime_seconds": 10, "total_active_minutes": 1,
                                    "total_compile_seconds": 0, "verify_pass_rate_pct": 100,
                                    "verify_runs_total": 1},
                        "outcomes": {"tasks_merged": 0, "tasks_total": 1, "verified_leaves": 0},
                        "tokens": {"self_reported_total": 0}, "alerts": []})
                if path == "/api/leaderboard":
                    return self._send(200, {"leaderboard_markdown": "board-md"})
                if path == "/api/verifiers":
                    return self._send(200, {"mode": "remote", "workers": []})
                if path == "/api/tasks/demo/credits":
                    return self._send(200, {"attribution_markdown": "credits-md"})
                if path == "/api/tasks/demo/merged":
                    return self._send(200, {"status": "MERGED", "merge_error": None,
                                            "merged_source": "theorem demo : True := by trivial\n"})
                if path == "/api/tasks/demo/metacognition":
                    return self._send(200, {"enabled": True, "task_id": "demo", "findings": []})
                if path == "/api/tasks/demo/reflect":
                    return self._send(200, {"task_id": "demo", "findings": []})
                if path == "/api/tasks/demo/red-team":
                    return self._send(200, {"task_id": "demo", "findings": [],
                                            "summary": {"findings": 0, "highest_severity": "none"}})
                if path == "/api/dispatch/queue":
                    return self._send(200, {"backend": "mock", "paused_count": 0, "queue": []})
                if path == "/api/models/tiers":
                    return self._send(200, {"sources": ["test"], "tiers": {}})
                if path == "/api/toolkit/search":
                    return self._send(200, {"available": True, "entries": []})
                return self._send(404, {"error": "not found"})

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(length)
                try:
                    body = json.loads(raw) if raw else {}
                except ValueError:
                    body = None
                path = urlsplit(self.path).path
                with owner._lock:
                    owner.requests.append(("POST", path, body))
                if path.startswith("/api/verifiers/"):
                    token = self.headers.get("Authorization", "").removeprefix("Bearer ")
                    if owner.issued.get(token) != "draft_verifier":
                        return self._send(403, {"error": "expected an enrolled draft verifier"})
                    if path.endswith("/heartbeat"):
                        caps = body.get("capabilities", {})
                        batch = caps.get("inventory_batch", {})
                        check = (caps.get("selfcheck") or {}).get("result") or {}
                        return self._send(200, {"selfcheck_accepted": check.get("id"),
                                                "inventory_batch": batch.get("id")})
                    if path.endswith("/builds/claim"):
                        return self._send(200, {"build": None})
                    if path.endswith("/jobs/claim"):
                        if body.get("only_own") is not True:
                            return self._send(403, {"error": "draft claims require only_own"})
                        with owner._lock:
                            job, owner.verification_job = owner.verification_job, None
                        return self._send(200, {"job": job})
                    if path == "/api/verifiers/jobs/participant-fixture/complete":
                        owner.verification_receipt = body["result"]
                        return self._send(200, {"ok": True})
                if path == "/auth/github/device/start":
                    return self._send(200, {"device_code": "dev", "user_code": "ABCD-1234",
                                            "expires_in": 900, "interval": 1})
                if path == "/auth/github/device/poll":
                    return self._send(200, {"status": "approved", "setup_token": SETUP_TOKEN,
                                            "device_token_version": 1})
                if path == "/auth/github/device/activate":
                    if self.headers.get("Authorization") != "Bearer " + SETUP_TOKEN:
                        return self._send(403, {"error": "bad setup token"})
                    devices = body.get("devices") if isinstance(body, dict) and "devices" in body else [body]
                    issued = {item["role"]: {"role": item["role"], "token":
                                             enrollment_token(SETUP_TOKEN, item["role"], item["name"])}
                              for item in devices}
                    with owner._lock:
                        owner.issued.update({item["token"]: item["role"] for item in issued.values()})
                    if isinstance(body, dict) and "devices" not in body:
                        return self._send(201, issued[body["role"]])
                    return self._send(201, issued)
                if path == "/auth/github/account":
                    return self._send(200, {"member_id": "m1", "roles": owner.roles,
                                            "verifier_mode": "remote", "login": "demo"})
                if path.startswith("/api/me/agents"):
                    if path.endswith("/attach"):
                        return self._send(200, {"token": "pm_agent_test", "agent_id": "a1"})
                    if path.endswith("/heartbeat"):
                        return self._send(200, {"stop": False})
                    if path.endswith("/disconnect"):
                        return self._send(200, {"ok": True})
                if path == "/mcp":
                    if not self._authorized():
                        return self._send(401, {"error": "credential required"})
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
                if method == "initialize":
                    reply = {"jsonrpc": "2.0", "id": message.get("id"),
                             "result": {"protocolVersion": "2024-11-05", "capabilities": {},
                                        "serverInfo": {"name": "fake", "version": "1"}}}
                elif method == "tools/list":
                    reply = {"jsonrpc": "2.0", "id": message.get("id"),
                             "result": {"tools": [{"name": "claim_node"}, {"name": "save_checkpoint"}]}}
                elif method == "tools/call":
                    params = message.get("params") or {}
                    name = params.get("name")
                    if name in owner.tool_results:
                        reply = {"jsonrpc": "2.0", "id": message.get("id"), "result": {
                            "content": [{"type": "text", "text": json.dumps(owner.tool_results[name])}]}}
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
                data = json.dumps(reply).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("X-ProofMesh-Version", "2.15.0")
                self.send_header("X-ProofMesh-Tools-Hash", "hash-1")
                self.end_headers()
                self.wfile.write(data)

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
