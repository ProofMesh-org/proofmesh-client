"""Line-delimited remote MCP proxy with local budgets and lease tracking."""

import argparse
from http.client import HTTPException, IncompleteRead
import hashlib
import json
import math
import os
import re
import signal
import sys
import time
import uuid
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request

from . import network
from .http_transport import build_opener

POLL_TOOLS = ("get_task_overview", "get_cluster_verifiers", "get_leaderboard", "get_dispatch_queue", "list_tasks",
              "get_task_summary", "list_exploration", "list_notes", "list_open_nodes", "list_active_leases",
              "get_lease_status", "list_replan_proposals", "search_verified_lemmas", "list_global_notices",
              "search_toolkit_catalog", "search_success_cases", "check_route_barriers", "read_exploration_context")
BUDGETED_TOOLS = ("claim_next_node", "claim_node", "renew_lease", "verify_draft", "submit_refinement",
                  "submit_skeleton", "decompose_node", "create_task", "replan_node", "claim_exploration",
                  "claim_next_exploration", "renew_exploration", "delegate_exploration", "check_exploration",
                  "submit_exploration_candidate", "guide_exploration_node", "apply_exploration_candidate",
                  "review_exploration_candidate", "resolve_exploration")
FINAL_HANDOFF_FIELDS = {"work_id", "agent_id", "epoch", "content", "category", "tokens_used", "model_id", "harness"}
BUDGET_MESSAGE = "Local participant budget exceeded; call save_checkpoint(release=True) or report_failure and stop"
RESEARCH_BUDGET_MESSAGE = "Local participant budget exceeded; publish a final exploration handoff and stop"
DECOMPOSITION_TOOLS = ("submit_skeleton", "submit_refinement")
CLAIM_TOOLS = ("claim_node", "claim_next_node", *DECOMPOSITION_TOOLS)
TERMINAL_TOOLS = ("submit_proof", "report_failure", *DECOMPOSITION_TOOLS)


_ORTHO = {
    "list_work": (None, "list_tasks"), "inspect_task": (None, "get_task_summary"), "search_knowledge": (None, "search_verified_lemmas"),
    "manage_lease": ("action", {"renew": "renew_lease", "status": "get_lease_status", "list": "list_active_leases"}),
    "submit_proof": ("mode", {"draft": "verify_draft"}), "manage_task": ("action", {"create": "create_task"}),
    "decompose_node": ("mode", {"skeleton": "submit_skeleton", "refinement": "submit_refinement"}),
    "replan_node": ("action", {"list": "list_replan_proposals", "propose": "propose_replan"}),
    "task_notes": ("action", {"list": "list_notes"}), "notices": ("action", {"list": "list_global_notices"}),
}


def resolve_tool(name, arguments):
    spec = _ORTHO.get(name)
    if not spec:
        return name
    return spec[1].get(arguments.get(spec[0]) if isinstance(arguments, dict) else None, name) if spec[0] else spec[1]


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


opener = build_opener(NoRedirect())
_owned_opener = opener
active_proxy_mode = None


def configure_network(url, mode=None, *, quiet=False, always_probe=False, diagnose=False, stream=None):
    global opener, _owned_opener, active_proxy_mode
    if opener is not _owned_opener and mode is None and not diagnose:
        return network.NetworkSelection("auto", "system", None, None, opener)
    if diagnose:
        selection = network.diagnose_network(url, mode, extra_handlers=(NoRedirect(),), stream=stream)
    else:
        selection = network.preflight_and_select(
            url, mode, extra_handlers=(NoRedirect(),), quiet=quiet, always_probe=always_probe, stream=stream
        )
    opener = _owned_opener = selection.opener
    active_proxy_mode = selection.effective
    return selection


def error(request, code, message, **fields):
    if isinstance(request, dict) and "id" not in request:
        return None
    rpc_id = request.get("id") if isinstance(request, dict) else None
    return {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": code, "message": message, **fields}}


def open_query(request, timeout, *, retryable):
    """Only replay an explicitly allowed read once, within its original timeout."""
    deadline = time.monotonic() + timeout
    try:
        return opener.open(request, timeout=timeout)
    except HTTPError as exc:
        delay = (exc.headers or {}).get("Retry-After", "").strip()
        if exc.code != 429 or not retryable or not re.fullmatch("0?[12]", delay) or deadline - time.monotonic() <= int(delay):
            raise
        if http_error_details(exc)[1]["error"] == "compression_required":
            raise
        exc.close()
        time.sleep(int(delay))
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise
    return opener.open(request, timeout=remaining)


def budget_exceeded_message(args, started, calls, research=False):
    """Name the exhausted local limit so the model can decide how to settle the lease."""
    used = time.monotonic() - started
    limits = []
    if args.max_calls is not None:
        limits.append(f"calls {calls}/{args.max_calls}")
    if args.max_minutes is not None:
        limits.append(f"minutes {used / 60:.1f}/{args.max_minutes:g}")
    message = RESEARCH_BUDGET_MESSAGE if research else BUDGET_MESSAGE
    return f"{message} (local budget: {', '.join(limits)})" if limits else message


def request_succeeded(response):
    result = response.get("result") if isinstance(response, dict) else None
    return isinstance(result, dict) and "error" not in response and not result.get("isError")


def tool_data(response):
    try:
        return json.loads(response["result"]["content"][0]["text"])
    except (IndexError, KeyError, TypeError, ValueError):
        return None


def claim_window(name, arguments, response):
    """Return the node lease carried by a claim reply, if the reply grants one."""
    name = resolve_tool(name, arguments)
    if name not in CLAIM_TOOLS or not request_succeeded(response):
        return None
    return _claim_from_data(name, arguments, tool_data(response))


def _claim_from_data(name, arguments, data):
    if name in DECOMPOSITION_TOOLS:
        data = data.get("kept_claim") if isinstance(data, dict) else None
    if not isinstance(data, dict) or data.get("dispatched") is False:
        return None
    node_id, epoch = data.get("node_id"), data.get("lease_epoch")
    agent_id = (arguments.get("agent_id") if isinstance(arguments, dict) else None) or data.get("claimed_by")
    if not isinstance(node_id, str) or type(epoch) is not int or (agent_id is not None and not isinstance(agent_id, str)):
        return None
    return {"node_id": node_id, "lease_epoch": epoch, **({"agent_id": agent_id} if agent_id is not None else {})}


def digest_args(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).digest()


class LeaseTracker:
    """Track verified drafts and durable submission receipts inside one proxy process."""

    def __init__(self):
        self.claims, self.verified, self.receipts, self.pending, self.draft_retired = {}, {}, set(), {}, False

    @staticmethod
    def key(args):
        return args.get("agent_id"), args.get("node_id")

    def resolve_key(self, args):
        key = self.key(args)
        if key in self.claims or args.get("agent_id") is not None:
            return key
        matches = [k for k in self.claims if k[1] == key[1]]
        return matches[0] if len(matches) == 1 else key

    def allow_submit(self, args):
        if not isinstance(args, dict) or not args.get("submission_id") or type(args.get("lease_epoch")) is not int:
            return False
        if digest_args(args) in self.receipts:
            return True
        if not isinstance(args.get("node_id"), str) or not isinstance(args.get("agent_id", ""), str):
            return False
        key = self.resolve_key(args)
        verified = (self.draft_retired and isinstance(args.get("proof_body"), str) and bool(args["proof_body"].strip())
                    or digest_args([args.get("proof_body"), args.get("helpers", "")]) in self.verified.get(key, ()))
        return self.claims.get(key, {}).get("lease_epoch") == args["lease_epoch"] and verified

    def _observe_glue_error(self, name, args, response):
        # Native Host returns an MCP tool error after its inline wait expires.
        # Only its job reference for this epoch can protect a lease on exit.
        claim = self.claims.get(self.resolve_key(args))
        if not claim or args.get("lease_epoch", claim["lease_epoch"]) != claim["lease_epoch"]:
            return
        result = response.get("result") if isinstance(response, dict) else None
        if not isinstance(result, dict) or not result.get("isError"):
            return
        try:
            text = result["content"][0]["text"]
        except (IndexError, KeyError, TypeError):
            return
        if not isinstance(text, str):
            return
        match = re.match(r"glue verification pending \(job_id=(vj_[0-9a-f]{32}), lease_epoch=([0-9]+)\)", text)
        if match and match[2] == str(claim["lease_epoch"]):
            self.pending[match[1]] = (name, claim)
            return
        # Retrying the original split may return a terminal Lean rejection.
        data = tool_data(response)
        if isinstance(data, dict) and data.get("ok") is False and isinstance(data.get("job_id"), str):
            self.pending.pop(data["job_id"], None)

    def _settled_job(self, args, reply):
        if reply.get("pending"):
            return None
        # Lookup by submission key returns the job ID in the reply.
        job_id = args.get("job_id") or reply.get("job_id")
        original = self.pending.pop(job_id, None) if isinstance(job_id, str) else None
        result = reply.get("result")
        if original is None or not isinstance(result, dict) or result.get("ok") is False:
            return None
        name, submitted = original
        if name in DECOMPOSITION_TOOLS:
            # A direct retry may already have transferred or released this lease.
            current = self.claims.get(self.resolve_key(submitted))
            if not current or current["lease_epoch"] != submitted["lease_epoch"]:
                return None
            # Job results wrap the outcome, committed receipts return it directly.
            result = result.get("decomposition", result)
            if not isinstance(result, dict) or result.get("status") not in ("DECOMPOSED", "VERIFIED"):
                return None
        return name, submitted, result

    def observe(self, name, args, response):
        if not isinstance(args, dict):
            return
        name = resolve_tool(name, args)
        if name == "verify_draft" and isinstance(response, dict):
            res = response.get("result")
            if isinstance(res, dict) and res.get("isError") and "retired" in json.dumps(res.get("content", "")).lower():
                self.draft_retired = True
        if not request_succeeded(response):
            if name in DECOMPOSITION_TOOLS:
                self._observe_glue_error(name, args, response)
            return
        if name == "report_failure" and args.get("release") is False:
            return
        if name in (*DECOMPOSITION_TOOLS, "verify_draft", "submit_proof", "get_verification_job"):
            data = tool_data(response)
            if not isinstance(data, dict):
                return
            if name == "get_verification_job":
                settled = self._settled_job(args, data)
                if settled is None:
                    return
                name, args, data = settled
            elif data.get("pending"):
                claim = self.claims.get(self.resolve_key(args))
                job_id = data.get("job_id")
                if claim and isinstance(job_id, str):
                    # Bind a result polled later to the lease at enqueue time.
                    self.pending[job_id] = (name, {**claim, **args})
                return
            if name in DECOMPOSITION_TOOLS:
                if data.get("ok") is False:
                    return
            elif not data.get("ok"):
                return
        key = self.resolve_key(args)
        current = self.claims.get(key)
        if current and args.get("lease_epoch", current["lease_epoch"]) == current["lease_epoch"]:
            if name == "verify_draft":
                self.verified.setdefault(key, set()).add(digest_args([args.get("proof_body"), args.get("helpers", "")]))
            if name in TERMINAL_TOOLS or (name == "save_checkpoint" and args.get("release") is True):
                if name == "submit_proof" and args.get("submission_id") and args.get("lease_epoch"):
                    self.receipts.add(digest_args(args))
                self.claims.pop(key)
                self.verified.pop(key, None)
        if name in DECOMPOSITION_TOOLS:
            claim = _claim_from_data(name, args, data)
        else:
            claim = claim_window(name, args, response)
        if claim:
            key = self.key(claim)
            if self.claims.get(key) != claim:
                self.verified.pop(key, None)
            self.claims[key] = claim


def error_json(exc):
    # Retry policy and the final diagnostic share a single bounded body read.
    if hasattr(exc, "_proofmesh_json"):
        return exc._proofmesh_json
    try:
        payload = exc.read(1025) if exc.fp else b""
        body = json.loads(payload) if len(payload) <= 1024 else None
    except (HTTPException, OSError, ValueError, RecursionError):
        body = None
    exc._proofmesh_json = body if isinstance(body, dict) else {}
    return exc._proofmesh_json


def http_error_details(exc):
    """Map an unmapped Host HTTPError to a safe JSON-RPC message and data dict."""
    code = exc.code
    delay = (exc.headers or {}).get("Retry-After", "").strip()
    retry = int(delay) if re.fullmatch(r"[0-9]{1,9}", delay) else None
    data = {"http_status": code}
    if code == 401:
        data["error"] = "unauthorized"
        msg = "Host HTTP 401 (unauthorized): check Host URL and token source; run doctor and reauthorize if needed"
    elif code == 403:
        data["error"] = "forbidden"
        msg = "Host HTTP 403 (forbidden): current credential lacks permission for this endpoint or role"
    elif code == 404:
        data["error"] = "not_found"
        msg = "Host HTTP 404 (not found): check --url points to the Host /mcp endpoint"
    elif code == 429 and error_json(exc).get("error") == "compression required":
        data["error"] = "compression_required"
        msg = "Host HTTP 429 (compression required): check proxy forwarding of Accept-Encoding: gzip and response decoding"
    elif code == 429:
        data["error"] = "rate_limited"
        if retry is not None:
            data["retry_after_seconds"] = retry
        msg = f"Host HTTP 429 (rate limited); retry after {retry}s" if retry is not None else "Host HTTP 429 (rate limited)"
    elif 500 <= code < 600:
        data["error"] = "server_error"
        if retry is not None:
            data["retry_after_seconds"] = retry
        msg = f"Host HTTP {code} (server error)"
    else:
        msg = f"Host HTTP {code}"
    return msg, data


def remote(url, token, message, timeout=1100):
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if token:
        headers["Authorization"] = "Bearer " + token
    req = Request(url, data=json.dumps(message).encode(), headers=headers)
    params = message.get("params") if isinstance(message, dict) else None
    polling = (isinstance(params, dict) and message.get("method") == "tools/call"
               and "id" in message and resolve_tool(params.get("name"), params.get("arguments")) in POLL_TOOLS)
    try:
        response = open_query(req, timeout, retryable=polling)
    except HTTPError as exc:
        details = {"http_status": exc.code}
        with exc:
            body = error_json(exc) if exc.code == 503 else {}
            reason, mapped = http_error_details(exc)
            if exc.code == 401 or mapped.get("error") == "compression_required":
                code = -32603 if exc.code == 401 else -32013
                details = mapped
                if exc.code == 401:
                    print(f"Proxy error: HTTPError - {reason}", file=sys.stderr)
            elif exc.code == 429 and polling:
                code, reason = -32013, "Query rate limit exceeded"
            elif exc.code == 503 and body.get("error") == "host_maintenance":
                code, reason, details["error"] = -32012, "Host is under maintenance.", "host_maintenance"
            elif exc.code == 503 and body == {"error": "Host upgrade in progress"}:
                code, reason = -32011, body["error"]
            else:
                raise
            if "error" not in details and re.fullmatch(r"[0-9]{1,9}", delay := (exc.headers or {}).get("Retry-After", "").strip()):
                details["retry_after_seconds"] = int(delay)
        reply = error(message, code, reason, data=details)
        return reply, {"version": None, "tools_hash": None, "refused": True}
    with response:
        meta = {"version": response.headers.get("X-ProofMesh-Version"),
                "tools_hash": response.headers.get("X-ProofMesh-Tools-Hash")}
        return (None if response.status == 202 else json.load(response)), meta


def token_env_name(value):
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value or ""):
        raise argparse.ArgumentTypeError("--token-env must be an ASCII shell identifier")
    return value


def read_token_file(path):
    candidate = Path(path).expanduser()
    try:
        with candidate.open("rb") as stream:
            if sys.platform != "win32" and os.fstat(stream.fileno()).st_mode & 0o077:
                raise ValueError(f"token file is group/world accessible; run chmod 600 {candidate}")
            token = stream.read().decode("utf-8").strip()
    except OSError as exc:
        raise ValueError(f"cannot read token file: {exc}") from exc
    if not token:
        raise ValueError("token file is empty")
    return token


def mcp_url(value):
    """Accept a Host root or a full /mcp URL; always return the MCP endpoint."""
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None:
        raise ValueError("expected an HTTP(S) Host URL")
    if parts.path in ("", "/"):
        return value.rstrip("/") + "/mcp"
    if parts.path.rstrip("/") == "/mcp":
        return value.rstrip("/")
    return value


def add_credentials(parser):
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--token", default=None)
    group.add_argument("--token-env", default="PROOFMESH_TOKEN", type=token_env_name,
                        help="environment variable holding the member token")
    group.add_argument("--token-file", type=Path,
                        help="read the member token from a private file instead of the environment")


def credential(args):
    if args.token_file is not None:
        return read_token_file(args.token_file)
    return args.token if args.token is not None else os.getenv(args.token_env)


def proxy_failure(message, url, exc):
    """Convert a transport failure to a JSON-RPC error without losing HTTP details."""
    if isinstance(exc, HTTPError):
        detail, data = http_error_details(exc)
        try:
            exc.close()
        except OSError:
            pass
        print(f"Proxy error: HTTPError - {detail}", file=sys.stderr)
        return error(message, -32603, detail, data=data)
    hint = network.format_network_error(exc, url, active_mode=active_proxy_mode)
    print(f"Proxy error: {type(exc).__name__} - {hint}", file=sys.stderr)
    detail = ("Incomplete HTTP response; request outcome unknown"
              if isinstance(exc, IncompleteRead) else f"Proxy request failed: {hint}")
    return error(message, -32603, detail, data={"reason": type(exc).__name__})


class ProxySession:
    """State and policy for a single line-delimited MCP connection."""

    def __init__(self, args):
        self.args = args
        self.started = time.monotonic()
        self.calls = 0
        self.last_tools_hash = None
        self.leases = LeaseTracker()

    def budget_error(self, params):
        """Count calls and reject mutations that cannot settle existing work."""
        capped = ((self.args.max_calls is not None and self.calls >= self.args.max_calls)
                  or (self.args.max_minutes is not None
                      and time.monotonic() - self.started >= self.args.max_minutes * 60))
        self.calls += 1
        if not capped or not isinstance(params, dict):
            return None
        name = params.get("name")
        arguments = params.get("arguments")
        resolved = resolve_tool(name, arguments)
        handoff = (isinstance(arguments, dict) and arguments.get("category") == "handoff"
                   and FINAL_HANDOFF_FIELDS.issuperset(arguments))
        blocked = (resolved in BUDGETED_TOOLS
                   or (resolved == "publish_exploration" and not handoff)
                   or (resolved == "submit_proof" and not self.leases.allow_submit(arguments)))
        if blocked:
            return budget_exceeded_message(self.args, self.started, self.calls, "exploration" in str(name))
        return None

    def process_line(self, line):
        try:
            message = json.loads(line)
        except (ValueError, RecursionError):
            return error(None, -32700, "Parse error"), False
        return self.process_message(message)

    def process_message(self, message):
        tool_call = isinstance(message, dict) and message.get("method") == "tools/call"
        params = message.get("params") if isinstance(message, dict) else None
        notify = False
        try:
            budget_message = self.budget_error(params) if tool_call else None
            if budget_message is not None:
                response = error(message, -32010, budget_message)
            else:
                response, meta = remote(self.args.url, self.args.token, message)
                if tool_call and meta.get("refused"):
                    self.calls -= 1
                tools_hash = meta["tools_hash"]
                if tools_hash:
                    listed = isinstance(message, dict) and message.get("method") == "tools/list"
                    notify = self.last_tools_hash is not None and tools_hash != self.last_tools_hash and not listed
                    self.last_tools_hash = tools_hash
        except (OSError, ValueError, URLError, HTTPException) as exc:
            response = proxy_failure(message, self.args.url, exc)
        if tool_call and isinstance(params, dict):
            self.leases.observe(params.get("name"), params.get("arguments", {}), response)
        return response, notify

    def close(self):
        if not self.args.auto_release:
            return
        submitting = {(self.leases.key(arguments), arguments.get("lease_epoch"))
                      for name, arguments in self.leases.pending.values() if name in TERMINAL_TOOLS}
        for active_claim in self.leases.claims.values():
            if (self.leases.key(active_claim), active_claim["lease_epoch"]) in submitting:
                continue
            arguments = {
                **active_claim,
                "release": True,
                "submission_id": "auto-release-" + uuid.uuid4().hex[:16],
            }
            message = {
                "jsonrpc": "2.0",
                "id": "auto-release",
                "method": "tools/call",
                "params": {"name": "save_checkpoint", "arguments": arguments},
            }
            try:
                reply, _ = remote(self.args.url, self.args.token, message, timeout=15)
                if not request_succeeded(reply):
                    print("Auto-release rejected for", active_claim["node_id"], file=sys.stderr)
            except (OSError, ValueError, URLError, HTTPException) as exc:
                print(f"Auto-release failed: {type(exc).__name__}", file=sys.stderr)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Proxy line-delimited MCP to a ProofMesh Host.")
    parser.add_argument("--url", required=True, help="Host base URL or full /mcp endpoint")
    add_credentials(parser)
    parser.add_argument("--proxy", default=None,
                        help="network proxy mode: auto, direct, system, or http(s)://host:port")
    parser.add_argument("--max-minutes", type=float, default=os.getenv("PROOFMESH_MAX_MINUTES"))
    parser.add_argument("--max-calls", type=int, default=os.getenv("PROOFMESH_MAX_CALLS"))
    parser.add_argument("--auto-release", action="store_true",
                        default=os.getenv("PROOFMESH_AUTO_RELEASE") == "1",
                        help="release an active node lease with save_checkpoint(release=True) when the proxy exits")
    args = parser.parse_args(argv)
    if args.max_minutes is not None and (not math.isfinite(args.max_minutes) or args.max_minutes < 0):
        parser.error("--max-minutes must be finite and non-negative")
    if args.max_calls is not None and args.max_calls < 0:
        parser.error("--max-calls must be non-negative")
    try:
        args.token = credential(args)
        args.url = mcp_url(args.url)
        if args.proxy is not None:
            network.validate_proxy_mode(args.proxy)
    except ValueError as exc:
        parser.error(str(exc))
    try:
        selection = configure_network(args.url, args.proxy, quiet=True)
        if selection.fallback_reason:
            print(f"ProofMesh MCP: {selection.fallback_reason}，已自动切换直连", file=sys.stderr)
    except ValueError as exc:
        print(f"ProofMesh MCP warning: {exc}", file=sys.stderr)
    session = ProxySession(args)

    def terminate(signum, frame):
        raise SystemExit(0)

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, terminate)
        except (ValueError, OSError):
            pass
    try:
        for line in sys.stdin.buffer:
            response, notify = session.process_line(line)
            if response is not None:
                sys.stdout.buffer.write((json.dumps(response, ensure_ascii=False) + "\n").encode("utf-8"))
            if notify:
                sys.stdout.buffer.write(b'{"jsonrpc":"2.0","method":"notifications/tools/list_changed"}\n')
            if response is not None or notify:
                sys.stdout.buffer.flush()
    finally:
        session.close()


if __name__ == "__main__":
    raise SystemExit(main())
