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
from urllib.request import HTTPRedirectHandler

from . import __version__, network
from .http_transport import RequestPayloadTooLargeError, build_opener, error_json, mcp_request, retry_after
from .presence import Presence
from .submissions import (
    PendingJobs,
    SubmissionValidationError,
    digest_args,
    is_draft,
    lease_key,
    prepare_submission_payload,
    receipt_operation,
)

POLL_TOOLS = ("list_work", "inspect_task", "search_knowledge")
POLL_ACTIONS = {
    "manage_lease": ("status", "list"),
    "replan_node": ("list",),
    "task_notes": ("list",),
    "notices": ("list",),
}
BUDGETED_TOOLS = ("claim_node", "decompose_node", "manage_task", "update_node")
BUDGET_MESSAGE = "Local participant budget exceeded; call save_checkpoint(release=True) or report_failure and stop"
SUBMISSIONS = ("submit_proof", "decompose_node")


def is_polling_call(name, args):
    if name in POLL_TOOLS:
        return True
    return isinstance(args, dict) and isinstance(name, str) and args.get("action") in POLL_ACTIONS.get(name, ())


def is_submission(name, args):
    return name in SUBMISSIONS and not is_draft(name, args)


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
        return network.open_request(opener, request, timeout)
    except HTTPError as exc:
        delay = (exc.headers or {}).get("Retry-After", "").strip()
        if exc.code != 429 or not retryable or not re.fullmatch("0?[12]", delay) or deadline - time.monotonic() <= int(delay):
            raise
        if http_error_details(exc)[1].get("error") in ("compression_required", "PMEV_GRAYSCALE_INFLIGHT_LIMIT"):
            raise
        time.sleep(int(delay))
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            # The caller still needs the original 429 for its diagnostic.
            raise
        exc.close()
    return network.open_request(opener, request, remaining)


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
    if name not in ("claim_node", "decompose_node") or not request_succeeded(response):
        return None
    if data is None:
        data = tool_data(response)
    if name == "decompose_node" and isinstance(data, dict):
        nested = data.get("decomposition")
        data = (nested if isinstance(nested, dict) else data).get("kept_claim")
    if (not isinstance(data, dict) or data.get("dispatched") is False
            or data.get("status") in ("STAGED", "PRUNED")):
        return None
    node_id, epoch = data.get("node_id"), data.get("lease_epoch")
    agent_id = (arguments.get("agent_id") if isinstance(arguments, dict) else None) or data.get("claimed_by")
    if not isinstance(node_id, str) or type(epoch) is not int or (agent_id is not None and not isinstance(agent_id, str)):
        return None
    return {"node_id": node_id, "lease_epoch": epoch, **({"agent_id": agent_id} if agent_id is not None else {})}


class LeaseTracker:
    """Track verified drafts and durable submission receipts inside one proxy process."""

    def __init__(self):
        self.released_epochs = {}
        self.claims, self.verified, self.receipts, self.pending, self.draft_retired = {}, {}, set(), PendingJobs(), False
        self.retired_epochs = set()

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
        has_body = (
            (isinstance(args.get("proof_body"), str) and bool(args["proof_body"].strip()))
            or (isinstance(args.get("modules"), list) and bool(args["modules"]))
        )
        verified = (self.draft_retired and has_body
                    or digest_args(args, draft=True) in self.verified.get(key, ()))
        return self.claims.get(key, {}).get("lease_epoch") == args["lease_epoch"] and verified

    def retire_through(self, node_id, epoch):
        # Epochs belong to a node, not an agent. A new grant or a confirmed
        # release also ends earlier grants held under a different agent ID.
        self.released_epochs[node_id] = max(epoch, self.released_epochs.get(node_id, 0))
        for key, held in list(self.claims.items()):
            if key[1] == node_id and held["lease_epoch"] <= epoch:
                self.forget(key)

    def observe_release(self, args, receipt, *, current_lease=False):
        node = args.get("node_id")
        if (not isinstance(receipt, dict) or receipt.get("ok") is False
                or receipt.get("released") is not True
                or not isinstance(node, str) or receipt.get("node_id") != node):
            return
        epoch, requested = receipt.get("lease_epoch"), args.get("lease_epoch")
        if type(epoch) is not int or epoch <= 0:
            return
        if requested is not None and (type(requested) is not int or requested != epoch):
            return
        owner = args.get("agent_id", receipt.get("agent_id"))
        if receipt.get("agent_id", owner) != owner:
            return
        for key, held in self.claims.items():
            if key[1] != node:
                continue
            if requested is None and not current_lease and held["lease_epoch"] < epoch:
                return
            if held["lease_epoch"] == epoch and owner is not None and key[0] != owner:
                return
        self.retire_through(node, epoch)
        return True

    def track(self, name, args, data):
        if isinstance(args, dict) and all(isinstance(args.get(k, ""), str) for k in ("node_id", "agent_id", "submission_id")):
            return self.pending.track(name, self.claims.get(self.resolve_key(args)), args, data)

    def forget(self, key):
        self.claims.pop(key, None)
        self.verified.pop(key, None)
        for job in self.pending.drafts.pop(key, ()):
            self.pending.discard(job)

    def forget_retired(self, rows):
        # A failed job alone does not prove a rollback. Trust explicit rows
        # even before a delayed split receipt arrives with its old kept_claim.
        # Expiry or force-release projects STAGED before pruning. The summary
        # may still expose the former claimed_by, so trust status + epoch.
        archived = {(row["node_id"], row["lease_epoch"]) for row in rows
                    if isinstance(row, dict) and row.get("status") in ("PRUNED", "STAGED")
                    and isinstance(row.get("node_id"), str) and type(row.get("lease_epoch")) is int
                    and row["lease_epoch"] > 0}
        self.retired_epochs.update(archived)
        for key, claim in list(self.claims.items()):
            if (claim["node_id"], claim["lease_epoch"]) in archived:
                self.forget(key)

    def observe(self, name, args, response):
        if not isinstance(args, dict):
            return
        success = request_succeeded(response)
        if success and name == "manage_lease" and args.get("action") == "release":
            # Omitting the epoch releases the Host's current lease. Another
            # proxy may have reclaimed the node since our last observation.
            if "lease_epoch" in args and args["lease_epoch"] is None:
                return
            return self.observe_release(args, tool_data(response), current_lease=True)
        if success and (name == "report_failure" or (name == "save_checkpoint" and args.get("release") is True)):
            receipt = tool_data(response)
            # Older Hosts can omit these fields. Preserve the legacy fallback
            # for such replies without using them as a cross-agent watermark.
            if isinstance(receipt, dict) and all(k in receipt for k in ("node_id", "lease_epoch", "released")):
                return self.observe_release(args, receipt)
        if not success:
            res = response.get("result") if isinstance(response, dict) else None
            rejected = isinstance(res, dict) and res.get("isError")
            if is_draft(name, args) and rejected:
                err_text = json.dumps(res.get("content", "")).lower()
                if "retired" in err_text or f"not configured for {receipt_operation(name, args)}" in err_text:
                    self.draft_retired = True
            return rejected or isinstance(response, dict) and "error" in response
        if name == "inspect_task" and args.get("view") == "summary":
            page = tool_data(response)
            if isinstance(page, dict) and page.get("ok") is not False:
                rows = [page["node"]] if "node" in page else page.get("nodes")
                if isinstance(rows, list):
                    self.forget_retired(rows)
            return True
        if (name in ("save_checkpoint", "report_failure")
                or (name == "manage_lease" and args.get("action") == "status")):
            receipt = tool_data(response)
            if isinstance(receipt, dict) and receipt.get("status") in ("PRUNED", "STAGED"):
                if receipt.get("ok") is False or receipt.get("node_id") != args.get("node_id"):
                    return
                if name != "manage_lease" and (receipt.get("released") is not True
                        or (args.get("lease_epoch") is not None and args["lease_epoch"] != receipt.get("lease_epoch"))):
                    return
                self.forget_retired([receipt])
                return True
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
                if name == "decompose_node":
                    if data.get("ok") is False or data.get("status") != "DECOMPOSED":
                        return data.get("ok") is False
                elif not isinstance(result := data.get("result"), dict) or result.get("ok") is not True:
                    return data.get("ok") is False or isinstance(result, dict) and result.get("ok") is False
        key = self.resolve_key(args)
        current = self.claims.get(key)
        if current and args.get("lease_epoch", current["lease_epoch"]) == current["lease_epoch"]:
            if name == "report_failure":
                if not isinstance(receipt, dict) or any(receipt.get(k, v) != v for k, v in current.items()):
                    return
                if receipt.get("released", args.get("release") is not False) is not True:
                    return
            if is_draft(name, args):
                self.verified.setdefault(key, set()).add(digest or digest_args(args, draft=True))
            elif name in (*SUBMISSIONS, "report_failure") or (name == "save_checkpoint" and args.get("release") is True):
                if name == "submit_proof" and args.get("submission_id") and args.get("lease_epoch"):
                    self.receipts.add(digest or digest_args(args))
                self.forget(key)
        if claim := claim_window(name, args, response, data=data):
            if (claim["node_id"], claim["lease_epoch"]) in self.retired_epochs:
                return True
            key = lease_key(claim)
            # A delayed split can arrive before its release receipt. Never
            # replace a newer claim (or discard its pending draft) on replay.
            if claim["lease_epoch"] <= self.released_epochs.get(key[1], -1):
                return True
            if claim["lease_epoch"] > 1:
                self.retire_through(key[1], claim["lease_epoch"] - 1)
            if self.claims.get(key) != claim:
                self.forget(key)
            self.claims[key] = claim
        return True


def _redacted_hint(body):
    parts = [v.strip() for k in ("message", "hint", "detail", "error") if isinstance(v := body.get(k), str) and v.strip()]
    detail = "; ".join(dict.fromkeys(parts))
    return " ".join(re.sub(r"\bpm(?:t|_(?:device|setup))_[A-Za-z0-9_-]+", "[REDACTED]", detail).split())[:300]


def http_error_details(exc):
    """Map an unmapped Host HTTPError to a safe JSON-RPC message and data dict."""
    code = exc.code
    retry = retry_after(exc)
    data = {"http_status": code}
    if code in (400, 422):
        body = error_json(exc)
        raw_err = body.get("error")
        err_code = raw_err.strip() if isinstance(raw_err, str) and raw_err.strip() else "bad_request"
        hint = _redacted_hint(body)
        if err_code == "definitions_budget_exceeded" or "definitions_budget_exceeded" in hint:
            err_code = "definitions_budget_exceeded"
            msg = (
                f"Host HTTP {code} (definitions_budget_exceeded): "
                f"{f'{hint}; ' if hint else ''}role='definitions' 定义模块源码总和超过 2 MiB (2,097,152 B) 预算上限"
            )
        else:
            msg = f"Host HTTP {code} ({err_code})" + (f": {hint}" if hint and hint != err_code else "")
        data["error"] = err_code
        if hint:
            data["detail"] = hint
    elif code == 401:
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
    elif code == 413:
        body = error_json(exc)
        raw_err = body.get("error")
        err_code = raw_err.strip() if isinstance(raw_err, str) and raw_err.strip() else "payload_too_large"
        hint = _redacted_hint(body)
        data["error"] = err_code
        if hint:
            data["detail"] = hint
        msg = (
            f"Host HTTP 413 ({err_code}): {f'{hint}; ' if hint else ''}"
            "请求载荷超过网关/服务端上限（压缩后 <= 16 MiB / 解压后 <= 32 MiB）"
        )
    elif code == 429 and error_json(exc).get("error") == "compression required":
        data["error"] = "compression_required"
        msg = "Host HTTP 429 (compression required): check proxy forwarding of Accept-Encoding: gzip and response decoding"
    elif code == 429 and error_json(exc).get("error") == "PMEV_GRAYSCALE_INFLIGHT_LIMIT":
        body = error_json(exc)
        hint = _redacted_hint(body)
        data["error"] = "PMEV_GRAYSCALE_INFLIGHT_LIMIT"
        if hint:
            data["detail"] = hint
        msg = (
            "Host HTTP 429 (PMEV_GRAYSCALE_INFLIGHT_LIMIT): "
            "PMEV 灰测在途大单/多文件并发已达上限（单成员大单上限 1 / 全站多文件上限 3），请等待在途验证结案后重试"
        )
        if hint and hint != "PMEV_GRAYSCALE_INFLIGHT_LIMIT":
            msg += f" ({hint})"
        if retry is not None:
            data["retry_after_seconds"] = retry
            msg += f"; retry after {retry}s"
    elif code == 503 and error_json(exc).get("error") == "pmev_grayscale_unavailable":
        body = error_json(exc)
        hint = _redacted_hint(body)
        data["error"] = "pmev_grayscale_unavailable"
        if hint:
            data["detail"] = hint
        if retry is not None:
            data["retry_after_seconds"] = retry
        msg = (
            "Host HTTP 503 (pmev_grayscale_unavailable): "
            "PMEV 灰测验证通道暂不可用，请先按原提交号查询结果，勿切换通道或换号重发"
        )
        if hint and hint != "pmev_grayscale_unavailable":
            msg += f" ({hint})"
    elif code == 429 or 500 <= code < 600:
        if retry is not None:
            data["retry_after_seconds"] = retry
        if code == 503 and error_json(exc).get("error") == "host_maintenance":
            data["error"] = "host_maintenance"
            wait = f"请等待 {retry} 秒后重试" if retry is not None else "请稍后重试"
            msg = f"Host HTTP 503 (host_maintenance) 站点维护中，{wait}"
        else:
            data["error"] = "rate_limited" if code == 429 else "server_error"
            msg = f"Host HTTP {code} ({data['error'].replace('_', ' ')})"
            if code == 429 and retry is not None:
                msg += f"; retry after {retry}s"
    else:
        msg = f"Host HTTP {code}"
    return msg, data


def remote(url, token, message, timeout=1100):
    req = mcp_request(url, token, message)
    params = message.get("params") if isinstance(message, dict) else None
    polling = (isinstance(params, dict) and message.get("method") == "tools/call"
               and "id" in message and is_polling_call(params.get("name"), params.get("arguments")))
    try:
        response = open_query(req, timeout, retryable=polling)
    except HTTPError as exc:
        details = {"http_status": exc.code}
        with exc:
            body = error_json(exc) if exc.code == 503 else {}
            reason, mapped = http_error_details(exc)
            if exc.code == 401 or mapped.get("error") in ("compression_required", "PMEV_GRAYSCALE_INFLIGHT_LIMIT"):
                code = -32603 if exc.code == 401 else -32013
                details = mapped
                if exc.code == 401:
                    print(f"Proxy error: HTTPError - {reason}", file=sys.stderr)
            elif exc.code == 429 and polling:
                code, reason = -32013, "Query rate limit exceeded"
            elif exc.code == 503 and body.get("error") == "pmev_grayscale_unavailable":
                code = -32012
                details = mapped
            elif exc.code == 503 and mapped.get("error") == "host_maintenance":
                code, reason, details = -32012, "Host is under maintenance.", mapped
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
        return reply, {"version": None, "tools_hash": None, "refused": True, **mapped}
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


def proxy_failure(message, url, exc, presence):
    """Convert a transport failure to a JSON-RPC error without losing HTTP details."""
    if isinstance(exc, HTTPError):
        detail, data = http_error_details(exc)
        presence.refused(data)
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
        self.presence = Presence()

    def budget_error(self, name, args):
        """Reject mutations that cannot settle existing work once the local budget is exhausted."""
        capped = ((self.args.max_calls is not None and self.calls >= self.args.max_calls)
                  or (self.args.max_minutes is not None
                      and time.monotonic() - self.started >= self.args.max_minutes * 60))
        if not capped:
            return None
        action = args.get("action") if isinstance(args, dict) else None
        if (name in BUDGETED_TOOLS
                or (name == "manage_lease" and action == "renew")
                or (name == "replan_node" and action != "list")
                or is_draft(name, args)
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
            name = params.get("name")
            if name in ("submit_proof", "verify_draft") and isinstance(args, dict):
                try:
                    normalized_args, warnings = prepare_submission_payload(args)
                except UnicodeEncodeError:
                    return error(message, -32602, "提交源码不是有效的 UTF-8 文本"), False
                except SubmissionValidationError as exc:
                    return error(message, -32602, str(exc), data={"error": exc.error_code, **exc.details}), False
                for warning in warnings:
                    print(f"ProofMesh MCP: {warning}", file=sys.stderr)
                if normalized_args is not args:
                    args = normalized_args
                    message = {**message, "params": {**params, "arguments": args}}
            if budget_message := self.budget_error(name, args):
                return error(message, -32010, budget_message), False
            if self.args.auto_release and is_submission(name, args):
                guard = self.leases.track(name, args, {})
        if method == "tools/call":
            self.calls += 1
        try:
            sent = time.monotonic()
            response, meta = remote(self.args.url, self.args.token, message)
            if meta.get("refused"):
                self.presence.refused(meta)
                if method == "tools/call":
                    self.calls -= 1
            elif (isinstance(params, dict) and name in ("submit_proof", "verify_draft")
                  and isinstance(response, dict) and isinstance(result := response.get("result"), dict)
                  and result.get("isError") is True):
                # Native Host wraps domain refusals in HTTP 200 MCP tool results.
                data = tool_data(response)
                if (isinstance(data, dict) and data.get("ok") is False
                        and data.get("error_code", data.get("error")) in
                        ("PMEV_GRAYSCALE_INFLIGHT_LIMIT", "pmev_grayscale_unavailable")):
                    self.calls -= 1
            elif request_succeeded(response):
                # Host timestamps requests on arrival, even for slow tool calls.
                self.presence.defer_until = max(self.presence.defer_until, sent + 60)
            if tools_hash := meta["tools_hash"]:
                notify = self.last_tools_hash not in (None, tools_hash) and method != "tools/list"
                self.last_tools_hash = tools_hash
            remote_client = meta.get("client_version")
            if remote_client and not self.upgrade_warned and tuple(int(p) for p in re.findall(r"\d+", remote_client)[:3]) > tuple(int(p) for p in re.findall(r"\d+", __version__)[:3]):
                self.upgrade_warned = True
                print(f"ProofMesh MCP: 客户端有新版本 {remote_client}（当前 {__version__}），建议升级", file=sys.stderr)
        except RequestPayloadTooLargeError as exc:
            if method == "tools/call":
                self.calls -= 1
            if guard:
                self.leases.pending.pop(guard, None)
            return (
                error(
                    message,
                    -32602,
                    str(exc),
                    data={
                        "error": exc.error_code,
                        "actual_bytes": exc.actual_bytes,
                        "limit_bytes": exc.limit_bytes,
                    },
                ),
                False,
            )
        except (OSError, ValueError, URLError, HTTPException) as exc:
            if not (isinstance(exc, HTTPError) and exc.code in (400, 401, 403, 404, 405, 409, 413, 415, 422, 429)
                    or isinstance(getattr(exc, "reason", exc), ConnectionRefusedError)):
                guard = None
            response = proxy_failure(message, self.args.url, exc, self.presence)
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
        self.presence.close()
        if not self.args.auto_release:
            return
        for key, (name, args) in list(self.leases.pending.items()):
            claim = self.leases.claims.get(lease_key(args))
            if not is_submission(name, args) or not isinstance(key, tuple):
                continue
            if not claim or claim["lease_epoch"] != args["lease_epoch"]:
                continue
            if isinstance(args.get("submission_id"), str):
                lookup = dict(claim, operation=receipt_operation(name, args), submission_id=args["submission_id"])
                self.leases.observe("get_verification_job", lookup, self._close_call("get_verification_job", lookup))
            if key in self.leases.pending:
                print("Auto-release skipped. Check get_verification_job with the original submission key.", file=sys.stderr)
        submitting = {(lease_key(arguments), arguments.get("lease_epoch"))
                      for name, arguments in self.leases.pending.values()
                      if is_submission(name, arguments)}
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
                        help="network proxy mode: auto, direct, system, or http://host:port")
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
    except network.UnsupportedHTTPSProxy as exc:
        parser.error(str(exc))
    except ValueError as exc:
        selection = None
        print(f"ProofMesh MCP warning: {exc}", file=sys.stderr)
    session = ProxySession(args)

    def terminate(signum, frame):
        raise SystemExit(0)

    for sig in (signal.SIGINT, signal.SIGTERM):
        with suppress(ValueError, OSError):
            signal.signal(sig, terminate)
    try:
        if selection and args.token:
            session.presence.start(selection.opener, args.url, args.token)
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
