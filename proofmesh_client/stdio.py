"""Line-delimited remote MCP proxy with local budgets and lease tracking."""

import argparse
from contextlib import suppress
from http.client import HTTPException, IncompleteRead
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

from . import __version__, network
from .http_transport import build_opener
from .submissions import PendingJobs, digest_args, lease_key

POLL_TOOLS = (
    "get_task_overview", "get_cluster_verifiers", "get_leaderboard", "get_dispatch_queue",
    "list_tasks", "get_task_summary", "list_notes", "list_open_nodes", "list_active_leases",
    "get_lease_status", "list_replan_proposals", "search_verified_lemmas", "list_global_notices",
)
BUDGETED_TOOLS = (
    "claim_next_node", "claim_node", "renew_lease", "verify_draft",
    "submit_refinement", "submit_skeleton", "decompose_node",
    "create_task", "update_task_policy", "manage_task",
    "set_node_guidance", "set_node_routing", "set_node_dispatch", "force_release_node", "update_node",
    "replan_node", "propose_replan",
)
BUDGET_MESSAGE = "Local participant budget exceeded; call save_checkpoint(release=True) or report_failure and stop"
CLAIM_TOOLS = ("claim_node", "claim_next_node", "submit_skeleton", "submit_refinement")
SUBMISSIONS = ("submit_proof", "submit_skeleton", "submit_refinement")
TERMINAL_TOOLS = (*SUBMISSIONS, "decompose_node", "report_failure")

_ORTHO = {
    "list_work": (None, "list_tasks"), "inspect_task": (None, "get_task_summary"), "search_knowledge": (None, "search_verified_lemmas"),
    "manage_lease": ("action", {"renew": "renew_lease", "status": "get_lease_status", "list": "list_active_leases"}),
    "submit_proof": ("mode", {"draft": "verify_draft"}),
    "manage_task": ("action", {"create": "create_task", "update_policy": "update_task_policy"}),
    "update_node": ("action", {"guidance": "set_node_guidance", "routing": "set_node_routing",
                               "dispatch": "set_node_dispatch", "force_release": "force_release_node"}),
    "decompose_node": ("mode", {"skeleton": "submit_skeleton", "refinement": "submit_refinement"}),
    "replan_node": ("action", {"list": "list_replan_proposals", "propose": "propose_replan", "execute": "replan_node"}),
    "task_notes": ("action", {"list": "list_notes"}), "notices": ("action", {"list": "list_global_notices"}),
}


def resolve_tool(name, arguments):
    field, target = _ORTHO.get(name, (None, name))
    choice = arguments.get(field) if isinstance(arguments, dict) else None
    return target.get(choice, name) if field else target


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


def budget_exceeded_message(args, started, calls):
    """Name the exhausted local limit so the model can decide how to settle the lease."""
    used = time.monotonic() - started
    limits = []
    if args.max_calls is not None:
        limits.append(f"calls {calls}/{args.max_calls}")
    if args.max_minutes is not None:
        limits.append(f"minutes {used / 60:.1f}/{args.max_minutes:g}")
    return f"{BUDGET_MESSAGE} (local budget: {', '.join(limits)})" if limits else BUDGET_MESSAGE


def request_succeeded(response):
    result = response.get("result") if isinstance(response, dict) else None
    return isinstance(result, dict) and "error" not in response and not result.get("isError")


def tool_data(response):
    try:
        return json.loads(response["result"]["content"][0]["text"])
    except (IndexError, KeyError, TypeError, ValueError):
        return None


def claim_window(name, arguments, response, *, data=None):
    """Return the node lease carried by a claim reply, if the reply grants one."""
    name = resolve_tool(name, arguments)
    if name not in CLAIM_TOOLS or not request_succeeded(response):
        return None
    if data is None:
        data = tool_data(response)
    if name in ("submit_skeleton", "submit_refinement") and isinstance(data, dict):
        nested = data.get("decomposition")
        data = (nested if isinstance(nested, dict) else data).get("kept_claim")
    if not isinstance(data, dict) or data.get("dispatched") is False:
        return None
    node_id, epoch = data.get("node_id"), data.get("lease_epoch")
    agent_id = (arguments.get("agent_id") if isinstance(arguments, dict) else None) or data.get("claimed_by")
    if not isinstance(node_id, str) or type(epoch) is not int or (agent_id is not None and not isinstance(agent_id, str)):
        return None
    return {"node_id": node_id, "lease_epoch": epoch, **({"agent_id": agent_id} if agent_id is not None else {})}


class LeaseTracker:
    """Track verified drafts and durable submission receipts inside one proxy process."""

    def __init__(self):
        self.claims, self.verified, self.receipts, self.pending, self.draft_retired = {}, {}, set(), PendingJobs(), False

    def resolve_key(self, args):
        key = lease_key(args)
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
                    or digest_args(args, draft=True) in self.verified.get(key, ()))
        return self.claims.get(key, {}).get("lease_epoch") == args["lease_epoch"] and verified

    def track(self, name, args, data):
        if isinstance(args, dict) and all(isinstance(args.get(k, ""), str) for k in ("node_id", "agent_id", "submission_id")):
            return self.pending.track(name, self.claims.get(self.resolve_key(args)), args, data)

    def forget(self, key):
        self.claims.pop(key, None)
        self.verified.pop(key, None)
        for job in self.pending.drafts.pop(key, ()):
            self.pending.discard(job)

    def observe(self, name, args, response):
        if not isinstance(args, dict):
            return
        name = resolve_tool(name, args)
        if not request_succeeded(response):
            res = response.get("result") if isinstance(response, dict) else None
            rejected = isinstance(res, dict) and res.get("isError")
            if name == "verify_draft" and rejected:
                err_text = json.dumps(res.get("content", "")).lower()
                if "retired" in err_text or "not configured for verify_draft" in err_text:
                    self.draft_retired = True
            return rejected or isinstance(response, dict) and "error" in response
        data = None
        digest = None
        if name in (*SUBMISSIONS, "verify_draft", "get_verification_job"):
            data = tool_data(response)
            if not isinstance(data, dict):
                return
            if name == "get_verification_job":
                original = self.pending.settle(dict(args, agent_id=self.resolve_key(args)[0]), data)
                if not original:
                    return
                name, args = original
                digest = args.get("digest")
                data = data.get("result", {})
            elif data.get("pending"):
                self.track(name, args, data)
                return
            elif data.get("ok") is not True:
                if name in ("submit_skeleton", "submit_refinement"):
                    if data.get("ok") is False or data.get("status") != "DECOMPOSED":
                        return data.get("ok") is False
                elif not isinstance(result := data.get("result"), dict) or result.get("ok") is not True:
                    return data.get("ok") is False or isinstance(result, dict) and result.get("ok") is False
        key = self.resolve_key(args)
        current = self.claims.get(key)
        if current and args.get("lease_epoch", current["lease_epoch"]) == current["lease_epoch"]:
            if name == "report_failure":
                receipt = tool_data(response)
                if not isinstance(receipt, dict) or any(receipt.get(k, v) != v for k, v in current.items()):
                    return
                if receipt.get("released", args.get("release") is not False) is not True:
                    return
            if name == "verify_draft":
                self.verified.setdefault(key, set()).add(digest or digest_args(args, draft=True))
            if name in TERMINAL_TOOLS or (name == "save_checkpoint" and args.get("release") is True):
                if name == "submit_proof" and args.get("submission_id") and args.get("lease_epoch"):
                    self.receipts.add(digest or digest_args(args))
                self.forget(key)
        if claim := claim_window(name, args, response, data=data):
            key = lease_key(claim)
            if self.claims.get(key) != claim:
                self.forget(key)
            self.claims[key] = claim
        return True


def error_json(exc):
    # Retry policy and the final diagnostic share a single bounded body read.
    if hasattr(exc, "_proofmesh_json"):
        return exc._proofmesh_json
    try:
        payload = exc.read(4097) if exc.fp else b""
        body = json.loads(payload) if len(payload) <= 4096 else None
    except (HTTPException, OSError, ValueError, RecursionError):
        body = None
    exc._proofmesh_json = body if isinstance(body, dict) else {}
    return exc._proofmesh_json


def _redacted_hint(body):
    parts = [v.strip() for k in ("message", "hint", "detail", "error") if isinstance(v := body.get(k), str) and v.strip()]
    detail = "; ".join(dict.fromkeys(parts))
    return " ".join(re.sub(r"\bpm(?:t|_(?:device|setup))_[A-Za-z0-9_-]+", "[REDACTED]", detail).split())[:300]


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
        hint = _redacted_hint(error_json(exc))
        data.update({"detail": hint} if hint else {})
        msg = f"Host HTTP 404 (not found): {f'{hint}; ' if hint else ''}check --url points to the Host /mcp endpoint"
    elif code == 429 and error_json(exc).get("error") == "compression required":
        data["error"] = "compression_required"
        msg = "Host HTTP 429 (compression required): check proxy forwarding of Accept-Encoding: gzip and response decoding"
    elif code == 429 or 500 <= code < 600:
        data["error"] = "rate_limited" if code == 429 else "server_error"
        msg = f"Host HTTP {code} ({data['error'].replace('_', ' ')})"
        if retry is not None:
            data["retry_after_seconds"] = retry
            if code == 429:
                msg += f"; retry after {retry}s"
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
                # Deprecated pre-#387 Python Host compat; Rust pm-host emits 503 host_maintenance (-32012).
                code = -32011
                reason = (
                    "Host upgrade in progress "
                    "(deprecated legacy Python Host status; modern Hosts emit -32012 host_maintenance)"
                )
                details["deprecated"] = True
                details["replacement_code"] = -32012
            else:
                raise
            if "error" not in details and "retry_after_seconds" in mapped:
                details["retry_after_seconds"] = mapped["retry_after_seconds"]
        reply = error(message, code, reason, data=details)
        return reply, {"version": None, "tools_hash": None, "refused": True}
    with response:
        meta = {"version": response.headers.get("X-ProofMesh-Version"),
                "client_version": response.headers.get("X-ProofMesh-Client-Version"),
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
    """Accept an HTTPS Host root/MCP URL (or loopback HTTP for local testing); always return /mcp."""
    parts = urlsplit(value)
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
    ):
        raise ValueError("expected an HTTP(S) Host URL without credentials")
    _ = parts.port
    if parts.scheme == "http" and parts.hostname not in ("localhost", "127.0.0.1", "::1"):
        raise ValueError("mcp requires an HTTPS Host or local loopback")
    if any(c in value for c in "?#\\") or any(c.isspace() for c in value) or not value.isprintable():
        raise ValueError("expected a clean Host root or /mcp URL")
    if parts.path in ("", "/"):
        return value.rstrip("/") + "/mcp"
    if parts.path.rstrip("/") == "/mcp":
        return value.rstrip("/")
    raise ValueError("expected the Host root URL or /mcp endpoint")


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
        with suppress(OSError):
            exc.close()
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
        self.upgrade_warned = False
        self.leases = LeaseTracker()

    def budget_error(self, name, args):
        """Reject mutations that cannot settle existing work once the local budget is exhausted."""
        capped = ((self.args.max_calls is not None and self.calls >= self.args.max_calls)
                  or (self.args.max_minutes is not None
                      and time.monotonic() - self.started >= self.args.max_minutes * 60))
        if not capped:
            return None
        if (name in BUDGETED_TOOLS
                or (name == "save_checkpoint" and (not isinstance(args, dict) or args.get("release") is not True))
                or (name == "submit_proof" and not self.leases.allow_submit(args))):
            return budget_exceeded_message(self.args, self.started, self.calls)

    def process_line(self, line):
        try:
            message = json.loads(line)
        except (ValueError, RecursionError):
            return error(None, -32700, "Parse error"), False
        return self.process_message(message)

    def process_message(self, message):
        method = message.get("method") if isinstance(message, dict) else None
        params = message.get("params") if method == "tools/call" else None
        notify = False
        guard = None
        if isinstance(params, dict):
            args = params.get("arguments", {})
            name = resolve_tool(params.get("name"), args)
            if budget_message := self.budget_error(name, args):
                return error(message, -32010, budget_message), False
            if self.args.auto_release and name in SUBMISSIONS:
                guard = self.leases.track(name, args, {})
        if method == "tools/call":
            self.calls += 1
        try:
            response, meta = remote(self.args.url, self.args.token, message)
            if method == "tools/call" and meta.get("refused"):
                self.calls -= 1
            if tools_hash := meta["tools_hash"]:
                notify = self.last_tools_hash not in (None, tools_hash) and method != "tools/list"
                self.last_tools_hash = tools_hash
            remote_client = meta.get("client_version")
            if remote_client and not self.upgrade_warned and tuple(int(p) for p in re.findall(r"\d+", remote_client)[:3]) > tuple(int(p) for p in re.findall(r"\d+", __version__)[:3]):
                self.upgrade_warned = True
                print(f"ProofMesh MCP: 客户端有新版本 {remote_client}（当前 {__version__}），建议升级", file=sys.stderr)
        except (OSError, ValueError, URLError, HTTPException) as exc:
            if not (isinstance(exc, HTTPError) and exc.code in (400, 401, 403, 404, 405, 409, 413, 415, 422, 429)
                    or isinstance(getattr(exc, "reason", exc), ConnectionRefusedError)):
                guard = None
            response = proxy_failure(message, self.args.url, exc)
        if isinstance(params, dict) and self.leases.observe(name, args, response) and guard:
            self.leases.pending.pop(guard, None)
        return response, notify

    def _close_call(self, name, arguments):
        message = {"jsonrpc": "2.0", "id": "auto-release", "method": "tools/call",
                   "params": {"name": name, "arguments": arguments}}
        try:
            return remote(self.args.url, self.args.token, message, timeout=15)[0]
        except (OSError, ValueError, URLError, HTTPException) as exc:
            print(f"Auto-release {name} failed: {type(exc).__name__}", file=sys.stderr)

    def close(self):
        if not self.args.auto_release:
            return
        for key, (name, args) in list(self.leases.pending.items()):
            claim = self.leases.claims.get(lease_key(args))
            if name not in SUBMISSIONS or not isinstance(key, tuple) or not claim or claim["lease_epoch"] != args["lease_epoch"]:
                continue
            if isinstance(args.get("submission_id"), str):
                lookup = dict(claim, operation=name, submission_id=args["submission_id"])
                self.leases.observe("get_verification_job", lookup, self._close_call("get_verification_job", lookup))
            if key in self.leases.pending:
                print("Auto-release skipped. Check get_verification_job with the original submission key.", file=sys.stderr)
        submitting = {(lease_key(arguments), arguments.get("lease_epoch"))
                      for name, arguments in self.leases.pending.values()
                      if name in SUBMISSIONS}
        for active_claim in self.leases.claims.values():
            if (lease_key(active_claim), active_claim["lease_epoch"]) in submitting:
                continue
            arguments = dict(active_claim, release=True, submission_id="auto-release-" + uuid.uuid4().hex[:16])
            if (reply := self._close_call("save_checkpoint", arguments)) is not None and not request_succeeded(reply):
                print("Auto-release rejected for", active_claim["node_id"], file=sys.stderr)


def main(argv=None):
    for s in (sys.stdout, sys.stderr):
        getattr(s, "reconfigure", lambda **_: None)(encoding="utf-8", errors="replace")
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
        with suppress(ValueError, OSError):
            signal.signal(sig, terminate)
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
