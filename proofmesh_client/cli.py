"""Member CLI for a remote ProofMesh Host.

Host operators use the Engine package's ``proofmesh`` command. This module keeps
only member-facing commands and never imports the database, service, verifier or
Host implementation.
"""

import argparse
import base64
import hashlib
import json
import math
import os
import shlex
import subprocess
import sys
import tempfile
import time
import tomllib
from collections import Counter
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request

from . import __version__
from . import clients as client_adapters
from . import components, prompts, provider, updater, worker as worker_component
from .attribution import normalize_model_id
from .http_transport import build_opener
from .stdio import NoRedirect
from .util import atomic_write
from .validation import validate_host_url

KPROOF_MAGIC = b"KPRF\x01"


def print_json(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


def mcp_config_health(path):
    """Check a UTF-8 JSON or TOML MCP client config without a BOM."""
    path = path.expanduser()
    try:
        raw = path.read_bytes()
    except OSError as exc:
        return False, f"cannot read {path}: {exc}"
    if raw.startswith(b"\xef\xbb\xbf"):
        return False, f"{path} starts with a UTF-8 BOM; save it as UTF-8 without BOM"
    if path.suffix.lower() == ".toml":
        config_format, loads = "TOML", tomllib.loads
    else:
        config_format, loads = "JSON", json.loads
    try:
        loads(raw.decode("utf-8"))
    except ValueError as exc:
        return False, f"{path} is not valid UTF-8 {config_format}: {exc}"
    return True, f"{path} is UTF-8 {config_format} without BOM"


def request_json(args, path, data=None):
    if urlsplit(args.url).scheme not in {"http", "https"}:
        raise ValueError("expected an HTTP(S) server URL")
    headers = {"Authorization": "Bearer " + args.token} if args.token else {}
    body = None
    if data is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(data).encode("utf-8")
    request = Request(args.url.rstrip("/") + path, data=body, headers=headers)
    with build_opener(NoRedirect).open(request, timeout=30) as response:
        return json.load(response)


def _needs_url(args):
    if not getattr(args, "url", None):
        raise ValueError("this command requires --url; it does not open a local database")


def status(args):
    _needs_url(args)
    if args.task_id is not None and args.ready_only:
        raise ValueError("--ready-only applies only to the task catalogue; omit task_id")
    path = "/api/tasks"
    if args.task_id is not None:
        path += "/" + quote(args.task_id, safe="")
    elif args.ready_only:
        path += "?ready_only=true"
    data = request_json(args, path)
    if args.task_id is None:
        if args.json:
            print_json(data)
            return 0
        for task in data:
            fields = [task["task_id"], task["module_name"], task["status"], task["backend"]]
            if "priority" in task:
                fields.extend([f"owner={task['owner_planner'] or '—'}", f"priority={task['priority']}",
                               f"open={task['open_nodes']}", f"leased={task['leased_nodes']}"])
            if "paused_count" in task:
                fields.append(f"paused_count={task['paused_count']}")
            print(*fields, sep="  ")
        if not data:
            print("No tasks")
        return 0
    counts = Counter(node["status"] for node in data["nodes"])
    now = time.time()
    leases, alerts, deps = [], [], {}
    for node in data["nodes"]:
        key = node["node_id"]
        if node["status"] == "LEASED" and node["lease_expires_at"] > now:
            leases.append(dict(node_id=key, holder=node["claimed_by"],
                               remaining_seconds=math.ceil(node["lease_expires_at"] - now)))
        if node["status"] == "NEEDS_REPLAN":
            alerts.append(key)
        if node["depends_on"]:
            deps[key] = node["depends_on"]
    states = ("OPEN", "LEASED", "DECOMPOSED", "VERIFIED", "NEEDS_REPLAN", "PRUNED")
    counts = {state: counts[state] for state in states}
    pause = {"paused_count": data["paused_count"]} if "paused_count" in data else {}
    if args.json:
        print_json({**pause, "task_id": data["task_id"], "module_name": data["module_name"],
                    "status": data["status"], "backend": data["backend"],
                    "merge_error": data["merge_error"], "node_counts": counts,
                    "active_leases": leases, "needs_replan": alerts, "depends_on": deps})
        return 0
    print(f"{data['task_id']}  {data['module_name']}  {data['backend']}  {data['status']}")
    if data["merge_error"]:
        print(data["merge_error"])
    print("  ".join(f"{key}={value}" for key, value in (counts | pause).items()))
    for lease in leases:
        print("lease {node_id}  {holder}  {remaining_seconds}s".format(**lease))
    for key in alerts:
        print("NEEDS_REPLAN", key)
    for key, nodes in deps.items():
        print(key, "depends_on", ", ".join(nodes))
    return 0


def planner_watch(args):
    _needs_url(args)
    if not math.isfinite(args.interval) or args.interval <= 0:
        raise ValueError("interval must be positive")
    command = args.on_event_cmd
    if command:
        command = shlex.split(command, posix=(os.name != "nt"))
    previous = set()
    while True:
        current = set()
        event = {"needs_replan_nodes": [], "pending_replan_proposals": []}
        tasks = request_json(args, "/api/tasks") if not args.task_id else [{"task_id": args.task_id}]
        for task in tasks:
            if not task.get("needs_replan_nodes", 1) and not task.get("pending_replan_proposals", 1):
                continue
            overview = request_json(args, "/api/tasks/" + quote(task["task_id"], safe=""))
            for node in overview["nodes"]:
                if node["status"] != "NEEDS_REPLAN":
                    continue
                notice = dict(task_id=task["task_id"], node_id=node["node_id"])
                if args.changes_only:
                    notice["version"] = node["version"]
                    key = (task["task_id"], node["node_id"], node["version"])
                    current.add(key)
                    if key in previous:
                        continue
                event["needs_replan_nodes"].append(notice)
            for proposal in overview["pending_proposals"]:
                key = (task["task_id"], proposal["proposal_id"])
                if args.changes_only:
                    current.add(key)
                    if key in previous:
                        continue
                event["pending_replan_proposals"].append(
                    {k: proposal[k] for k in ("task_id", "target_node_id", "proposal_id")})
        previous = current
        has_events = any(event.values())
        if has_events or args.once:
            print(json.dumps(event, ensure_ascii=False), flush=True)
        if command and has_events:
            env = {**os.environ, "PROOFMESH_WATCH_EVENT_JSON": json.dumps(event, ensure_ascii=False)}
            subprocess.run(command, env=env, check=False)
        if args.once:
            return 0
        try:
            time.sleep(args.interval)
        except KeyboardInterrupt:
            return 0


def live(args):
    _needs_url(args)
    path = "/api/cluster/live"
    if args.token:
        data = request_json(args, path)
    else:
        try:
            data = request_json(args, path + "?public=0")
        except HTTPError as exc:
            if exc.code != 401:
                raise
            exc.close()
            data = request_json(args, path)
    if args.json:
        print_json(data)
        return 0
    online, runtime, outcomes = data["online"], data["runtime"], data["outcomes"]
    pool = online["verifiers"]
    print(f"ProofMesh Live ({pool['verifier_mode']}, {pool['backend']})  uptime {runtime['uptime_seconds']}s")
    print(f"Online: {online['planners']['count']} planners, {online['provers']['count']} provers, "
          f"{pool['online_workers']} verifiers ({pool['busy_slots']}/{pool['total_slots']} slots)")
    print(f"Active: {runtime['total_active_minutes']} min  Compile: {runtime['total_compile_seconds']}s  "
          f"Pass: {runtime['verify_pass_rate_pct']}% of {runtime['verify_runs_total']} runs")
    print(f"Merged: {outcomes['tasks_merged']}/{outcomes['tasks_total']}  "
          f"Verified leaves: {outcomes['verified_leaves']}")
    print(f"Tokens [SELF-REPORTED]: {data['tokens']['self_reported_total']}")
    for alert in data["alerts"]:
        print(alert["code"], alert["message"])
    return 0


def dispatch_queue(args):
    _needs_url(args)
    parameters = {"model_id": args.model_id, "limit": args.limit}
    if args.ready_only:
        parameters["ready_only"] = "true"
    data = request_json(args, "/api/dispatch/queue?" + urlencode(parameters))
    if args.json:
        print_json(data)
        return 0
    print(f"Dispatch queue ({data['backend']})")
    if "paused_count" in data:
        print(f"paused_count={data['paused_count']}")
    for rank, node in enumerate(data["queue"], 1):
        print(rank, node["task_id"], node["node_id"], f"priority={node['priority']}",
              f"load={node['fair_share_load']:.3f}", sep="  ")
    if not data["queue"]:
        print("No claimable open nodes")
    return 0


def task_certificate(args):
    validate_host_url(args.url, secure_for="certificate access")
    path = "/api/tasks/" + quote(args.task_id, safe="") + "/certificate"
    if args.retry:
        print_json(request_json(args, path + "/retry", {}))
        return 0
    result = request_json(args, path + ("?download=1" if args.out_dir else ""))
    if args.out_dir and result["status"] == "READY":
        source = result.pop("lean").encode("utf-8")
        proof = base64.b64decode(result.pop("kproof"), validate=True)
        statement = result.pop("statement")
        if (hashlib.sha256(source).hexdigest() != result.get("source_sha256")
                or hashlib.sha256(proof).hexdigest() != result.get("kproof_sha256")
                or not proof.startswith(KPROOF_MAGIC)
                or len(proof) <= len(KPROOF_MAGIC)):
            raise ValueError("certificate bundle digest or format mismatch")
        destination = args.out_dir
        if destination.exists() or destination.is_symlink():
            raise FileExistsError("certificate output directory already exists")
        with tempfile.TemporaryDirectory(prefix=".proofmesh-", dir=destination.parent) as temporary:
            bundle = Path(temporary) / "bundle"
            bundle.mkdir(mode=0o700)
            (bundle / "proof.lean").write_bytes(source)
            (bundle / "proof.kproof").write_bytes(proof)
            (bundle / "statement.txt").write_bytes(statement.encode("utf-8"))
            (bundle / "manifest.json").write_text(
                json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            bundle.rename(destination)
        result["out_dir"] = str(destination)
    print_json(result)
    return int(args.out_dir is not None and result["status"] != "READY")


def tiers(args):
    _needs_url(args)
    endpoint = "/api/models/tiers"
    models = [normalize_model_id(model) for model in args.models]
    if models:
        result = [request_json(args, endpoint + "?" + urlencode({"model_id": model}))["classification"]
                  for model in models]
    else:
        result = request_json(args, endpoint)
    if args.json:
        print_json(result)
    elif models:
        for item in result:
            print(f"[{item['tier']}] {item['canonical_model']} ({item['label']}, {item['matched_by']})")
    else:
        print(" · ".join(result["sources"]))
        for tier, group in result["tiers"].items():
            print(f"[{tier}] {group['label']} — {group['description']}")
            if group["models"]:
                print("    " + ", ".join(group["models"]))
    return 0


def search_toolkit(args):
    _needs_url(args)
    parameters = {"query": args.query, "only_importable": "true" if args.only_importable else "false"}
    for key in ("task_id", "kind", "stage"):
        if getattr(args, key, None) is not None:
            parameters[key] = getattr(args, key)
    parameters.update(limit=args.limit, offset=args.offset)
    result = request_json(args, "/api/toolkit/search?" + urlencode(parameters))
    if args.json:
        print_json(result)
    elif not result["available"]:
        print(result["hint"])
    else:
        for entry in result["entries"]:
            details = entry.get("import") or entry.get("category") or entry.get("source_kind", "reference")
            mode = entry.get("reuse_mode", "reference")
            print(entry["id"], entry["kind"], details, mode, entry["summary"], sep="  ")
    return 0


def notes(args):
    _needs_url(args)
    path = "/api/tasks/" + quote(args.task_id, safe="") + "/notes"
    options = {key: getattr(args, key) for key in ("kind", "node_id", "content", "limit", "since_id")
               if getattr(args, key, None) is not None}
    post = args.action == "post"
    if not post and options:
        path += "?" + urlencode(options)
    result = request_json(args, path, options if post else None)
    if args.json:
        print_json(result)
    else:
        for note in [result["note"]] if post else result["notes"]:
            print(note["note_id"], note["kind"], note["authority"], note["author_member"],
                  note["node_id"] or "—", note["content"], sep="  ")
    return 0


def proposals(args):
    _needs_url(args)
    listing = args.action == "list"
    path = "/api/tasks/" + quote(args.task_id, safe="") + "/proposals"
    data = None
    if listing:
        if args.status:
            path += "?" + urlencode({"status": args.status})
    else:
        pid = args.proposal_id or args.identifier
        if not pid or (args.proposal_id and args.identifier):
            raise ValueError("specify one proposal ID")
        path += "/" + quote(pid, safe="") + "/review"
        data = dict(decision=args.action, review_note=args.review_note,
                    small_case=args.small_case, counterexample=args.counterexample)
    result = request_json(args, path, data)
    if args.json:
        print_json(result)
    else:
        for row in result["proposals"] if listing else [result["proposal"]]:
            print(row["proposal_id"], row["status"], row["target_node_id"],
                  row["proposer_member"], row["rationale"])
    return 0


def credits(args):
    _needs_url(args)
    data = request_json(args, "/api/tasks/" + quote(args.task_id, safe="") + "/credits")
    print_json(data) if args.json else print(data["attribution_markdown"])
    return 0


def leaderboard(args):
    _needs_url(args)
    data = request_json(args, "/api/leaderboard")
    print_json(data) if args.json else print(data["leaderboard_markdown"])
    return 0


def verifiers(args):
    _needs_url(args)
    data = request_json(args, "/api/verifiers")
    if not args.text:
        print_json(data)
        return 0
    print(f"Verifier pool ({data['verifier_mode']}, {data['backend']}), online: {data['online_workers']}")
    print("  ".join(f"{name}={count}" for name, count in data["jobs"].items()))
    for w in data["workers"]:
        print(w["worker_id"], w["status"], w["backend"], f"{w['active_jobs']}/{w['max_concurrency']} slots",
              "trusted" if w["trusted"] else "draft-only", f"completed={w['jobs_completed']}", f"failed={w['jobs_failed']}", sep="  ")
    return 0


def export_merged(args):
    _needs_url(args)
    data = request_json(args, "/api/tasks/" + quote(args.task_id, safe="") + "/merged")
    source = data.get("merged_source")
    if not source:
        raise ValueError(data.get("merge_error") or f"{args.task_id} has no merged proof ({data['status']})")
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(args.out, source)
        print(args.out)
    else:
        sys.stdout.write(source)
    return 0


def metacognition(args):
    _needs_url(args)
    path = "/api/tasks/" + quote(args.task_id, safe="") + "/metacognition"
    path += "?" + urlencode({"detail": args.detail})
    report = request_json(args, path)
    if not args.text:
        print_json(report)
        return int(report.get("enabled") is False)
    if report.get("enabled") is False or not report.get("available", True):
        print(report.get("error") or "Metacognition unavailable", file=sys.stderr)
        return 0
    summary = report["summary"]
    print(f"Metacognition {report['task_id']}: {summary['active']} active · {summary['open']} open · "
          f"{summary['leased']} leased · {summary['closed']} closed · [meta] {summary['meta_coverage']:.0%} · "
          f"pending {summary['pending_proposals']} · {summary['highest_severity']}")
    for signal in report["global_signals"]:
        print(f"  {signal['severity'].upper():5} {signal['code']}: {signal['detail']}")
    for node in report["nodes"]:
        for signal in node["signals"]:
            print(f"  {signal['severity'].upper():5} {node['node_id']}: {signal['code']}: {signal['detail']}")
    if report["recommended_actions"]:
        print("Next actions:")
        for action in report["recommended_actions"]:
            nodes = " [" + ", ".join(action["nodes"]) + "]" if action["nodes"] else ""
            print(f"  - {action['action']}{nodes}")
    else:
        print("No metacognitive signals")
    return 0


def reflect(args):
    _needs_url(args)
    parameters = {"max_findings": args.max_findings}
    if args.node_id:
        parameters["node_id"] = args.node_id
    if args.has_human_lead is not None:
        parameters["has_human_lead"] = "true" if args.has_human_lead else "false"
    path = "/api/tasks/" + quote(args.task_id, safe="") + "/reflect?" + urlencode(parameters)
    report = request_json(args, path)
    if not args.text:
        print_json(report)
        return 0
    if not report.get("available", True):
        print(report.get("error") or "Reflector unavailable", file=sys.stderr)
        return 0
    feas = report["feasibility"]
    target = f"{report['task_id']}/{report['node_id']}" if report.get("node_id") else report["task_id"]
    dec = report.get("route_decision") or {}
    rlevel = report.get("risk_level", "low")
    auth = dec.get("decision_authority", "unknown")
    sw = dec.get("switch_scope", "none")
    print(f"Reflect {target}: feasibility={feas['level']} ({feas['score']}/100, confidence={feas['confidence']}) "
          f"· risk={rlevel} · switch={sw} ({auth}) · action={report['recommended_action']}")
    pre = report.get("pre_assessment")
    if pre and pre.get("summary"):
        print(f"  Pre-assessment [{pre.get('readiness')}]: {pre['summary']}")
    pf = report.get("prover_feedback")
    if pf and pf.get("observation_summary"):
        print(f"  Prover feedback: {pf['observation_summary']}")
    for risk in report["risks"]:
        print(f"  {risk['severity'].upper():5} [{risk['category']}] {risk['node_id']} {risk['code']}: {risk['claim']}")
        print(f"        check: {risk['minimal_check']}")
    if report.get("hotspots"):
        print("Hotspots:")
        for spot in report["hotspots"]:
            print(f"  - {spot['node_id']} (v{spot['version']}, {spot['status']}): "
                  f"{spot['feasibility_level']} ({spot['feasibility_score']}/100) -> {spot['recommended_action']}")
    if report["recommendations"]:
        print("Recommendations:")
        for rec in report["recommendations"]:
            preserve = f" [preserve: {', '.join(rec['preserve_verified_nodes'])}]" if rec.get("preserve_verified_nodes") else ""
            print(f"  - [{rec['priority']}] {rec['action']}: {rec['rationale']}{preserve}")
    return 0


def red_team(args):
    _needs_url(args)
    report = request_json(args, "/api/tasks/" + quote(args.task_id, safe="") + "/red-team")
    if args.json:
        print_json(report)
        return 0
    summary = report["summary"]
    print(f"Red team {report['task_id']}: {summary['findings']} findings · {summary['highest_severity']}")
    for finding in report["findings"]:
        node = f"[{finding['node_id']}] " if finding.get("node_id") else ""
        print(f"  {finding['severity'].upper():4} {finding['code']}: {node}{finding['detail']}")
        if finding.get("suggested_action"):
            print(f"       -> {finding['suggested_action']}")
    return 0


def worker_enroll(args):
    from .client_setup import device_login, member_account
    from .device_login import enroll_device, worker_roles

    if args.token_out.exists():
        raise ValueError(f"{args.token_out} already exists; remove it or choose another path")
    setup = device_login(args.host)
    account = member_account(setup)
    granted = worker_roles(account.get("roles", []))
    if args.role not in granted:
        raise ValueError(f"current member has no {args.role} role; available: {', '.join(granted) or 'none'}")
    token = enroll_device(setup, args.role, args.name)
    args.token_out.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(args.token_out, token + "\n")
    if args.json:
        print_json({"host": args.host, "name": args.name, "role": args.role,
                    "token_file": str(args.token_out)})
    else:
        print(args.token_out)
    return 0


def list_components(args):
    rows = components.describe()
    if args.json:
        print_json({"components": rows})
        return 0
    if not rows:
        print("No ProofMesh components installed.")
        return 0
    print(f"{'TYPE':7}{'NAME':22}{'VERSION':10}{'STATUS':10}SERVICE")
    for row in rows:
        name = row.get("name") or f"{row.get('role', 'client')}@{row.get('host', '—')}"
        print(f"{row['type']:7}{name:22}{row.get('version', '—'):10}{row.get('status', '—'):10}"
              f"{row.get('service') or '—'}")
    return 0


def worker_command(args):
    if args.worker_action == "install":
        entry = worker_component.install(args.release, args.host, args.name, args.role,
                                         args.token_file, service=not args.no_service)
        if args.json:
            print_json(entry)
        else:
            print(f"installed worker {entry['name']} {entry['version']}")
            if entry.get("service"):
                print("service", entry["service"])
            else:
                print("manual start:", " ".join(entry["argv"]))
        return 0
    if args.worker_action == "update":
        results = worker_component.update(args.release, args.name, restart=args.restart)
        if args.json:
            print_json({"workers": results})
            return 0 if all(item.get("ok", True) for item in results) else 1
        for item in results:
            detail = item.get("error", "")
            if item.get("updated"):
                action = "updated"
                if item.get("mode") == "docker":
                    detail = "compose project redeployed"
                elif not item.get("service"):
                    detail = "restart the worker manually if it is running"
            elif item.get("redeployed"):
                action = "redeployed"
            elif item.get("restarted"):
                action = "restarted"
            elif item.get("restart_required"):
                action = "restart required"
            else:
                action = "already current"
            print(item["name"], action, item.get("version"), detail)
        return 0 if all(item.get("ok", True) for item in results) else 1
    if args.worker_action == "remove":
        entry = worker_component.remove(args.name)
        print("removed", entry["name"]) if not args.json else print_json(entry)
        return 0
    rows = worker_component.status(args.name)
    if args.json:
        print_json({"workers": rows})
    elif not rows:
        print("No Verifier Worker installed.")
    else:
        for row in rows:
            status = row.get("status")
            if row.get("restart_required"):
                status = f"{status} (restart required)"
            print(row.get("name"), row.get("version"), status, row.get("service") or "—")
    return 0


def list_clients(args):
    rows = [{"id": client.id, "label": client.label, "harness": client.harness_id,
             "transport": client.transport, "config_path": client.config_path,
             "scope": client.scope, "docs": client.docs}
            for client in client_adapters.all_clients()]
    if args.json:
        print_json({"clients": rows})
        return 0
    id_width = max(len("ID"), *(len(row["id"]) for row in rows)) + 2
    label_width = max(len("CLIENT"), *(len(row["label"]) for row in rows)) + 2
    harness_width = max(len("HARNESS"), *(len(row["harness"]) for row in rows)) + 2
    print(f"{'ID':<{id_width}}{'CLIENT':<{label_width}}{'HARNESS':<{harness_width}}{'MODE':<9}CONFIG")
    for row in rows:
        config = row["config_path"] + (f"（{row['scope']}）" if row["config_path"] else "")
        print(f"{row['id']:<{id_width}}{row['label']:<{label_width}}{row['harness']:<{harness_width}}"
              f"{row['transport']:<9}{config}")
    if any(row["id"] != row["harness"] for row in rows):
        print()
        print("# HARNESS 是认领时 harness 参数应填的值，与 ID 不同处已按注册表映射")
    return 0


def connect(args):
    client = client_adapters.find(args.client)
    rendered = client_adapters.render(client, args.mode, url=args.url, token_env=args.token_env,
                                      token_file=args.token_file)
    payload = rendered["payload"]
    if args.write:
        if rendered["kind"] != "json" or isinstance(payload, str):
            print(f"{client.id} does not use a JSON config file; --write supports JSON clients only",
                  file=sys.stderr)
            return 2
        path = args.write.expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        try:
            atomic_write(path, text, replace=args.force)
        except FileExistsError:
            print(f"{path} already exists; pass --force to overwrite it", file=sys.stderr)
            return 2
        print(path)
        return 0
    if args.json:
        if rendered["kind"] == "argv":
            print_json({"client": client.id, "kind": "command", "shell": args.shell, "command": payload})
        else:
            snippet = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, indent=2)
            print_json({"client": client.id, "kind": rendered["kind"], "config_path": client.config_path,
                        "scope": client.scope, "snippet": snippet})
        return 0
    if rendered["kind"] == "argv":
        print(client_adapters.command_line(payload, args.shell))
    else:
        if client.config_path:
            print(f"# {client.label}: 写入 {client_adapters.config_hint(client)}")
        print(payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, indent=2))
    if client.note:
        print()
        print(f"# {client.note}")
    return 0


def doctor(args):
    """Check the local client and, optionally, the Host contract."""
    checks = {}

    def check(name, ok, detail):
        checks[name] = {"ok": bool(ok), "detail": str(detail)}

    check("python", sys.version_info >= (3, 11), sys.version.split()[0])
    required = {"python"}
    if args.mcp_config:
        check("mcp_config", *mcp_config_health(args.mcp_config))
        required.add("mcp_config")
    if args.url:
        try:
            health = request_json(args, "/api/health")
            check("host_health", health.get("ok") is True,
                  f"ProofMesh {health.get('version', 'unknown')} · {health.get('api_mode', 'legacy')}")
            runtime = request_json(args, "/api/runtime")
            check("host_runtime", runtime.get("service") == "ProofMesh",
                  f"api_mode={runtime.get('api_mode', 'legacy')} · "
                  f"client_artifacts={runtime.get('client_artifacts_hosted', False)}")
        except HTTPError as exc:
            check("host_health", False, f"Host HTTP {exc.code}: {exc.reason}")
        except (OSError, ValueError) as exc:
            check("host_health", False, f"{type(exc).__name__}: {exc}")
        required.add("host_health")
    ok = all(checks[name]["ok"] for name in required)
    if args.json:
        print_json({"ok": ok, "checks": checks})
    else:
        for name, item in checks.items():
            status_text = "OK" if item["ok"] else ("FAIL" if name in required else "WARN")
            print(f"{status_text:4}  {name:16}  {' '.join(item['detail'].splitlines())}")
    return 0 if ok else 1


def prover_prompt_command(args):
    action = args.prover_prompt_action
    if action == "init":
        path = prompts.global_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            atomic_write(path, prompts.builtin_text(), replace=args.force, newline="\n")
        except FileExistsError:
            print(f"{path} already exists; pass --force to overwrite it", file=sys.stderr)
            return 2
        print(path)
        return 0
    if action == "path":
        print(prompts.resolve().source)
        return 0
    config = prompts.resolve()
    if args.tier:
        body = config.body(args.agent, args.tier)
        if body:
            print(body)
        return 0
    sections = [("common", config.common)]
    sections.extend((f"tier {tier}", config.tiers.get(tier, "")) for tier in prompts.TIERS)
    sections.append(("default", config.tiers.get("default", "")))
    for index, (label, text) in enumerate(sections):
        if index:
            print()
        print(f"# {label}")
        print(text.strip() if text.strip() else "(empty)")
    return 0


def upgrade(args):
    if args.url is None and args.version is None and args.source is None:
        raise ValueError("upgrade requires --url, --version, or --source")
    result = updater.upgrade(args)
    if args.json:
        print_json(result)
    else:
        print(f"Current {result['previous_version']} | Target {result['target_version'] or result['spec']} | "
              f"Update available: {result['update_available']}")
        if result.get("installed_version"):
            print("Installed", result["installed_version"])
        if result.get("current_sha256") and result.get("remote_sha256"):
            print("Local", result["current_sha256"][:12], "Host", result["remote_sha256"][:12])
        if result.get("path"):
            print("Updated", result["path"])
        if result.get("restart_required"):
            print("Restart the profile service to use the new client.")
        if result.get("restarted"):
            print("Profile service restarted.")
        if result.get("error"):
            print(result["error"], file=sys.stderr)
    return 0 if result["ok"] else 1


def provide_command(args):
    return provider.provide(args)


def task_argument(parser):
    task = parser.add_mutually_exclusive_group(required=True)
    task.add_argument("task_id", nargs="?", default=argparse.SUPPRESS)
    task.add_argument("--task-id", dest="task_id")


def build_parser():
    parser = argparse.ArgumentParser(prog="proofmesh-client", description=__doc__)
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)

    p = commands.add_parser("components", help="list installed client profiles and optional components")
    p.add_argument("--json", action="store_true")
    p.set_defaults(run=list_components)

    worker_parser = commands.add_parser("worker", help="manage the optional Verifier Worker")
    worker_actions = worker_parser.add_subparsers(dest="worker_action", required=True)
    wp = worker_actions.add_parser("enroll", help="authorize a verifier device and write its token")
    wp.add_argument("--host", required=True)
    wp.add_argument("--name", required=True)
    wp.add_argument("--role", choices=("draft_verifier", "trusted_verifier"), default="draft_verifier")
    wp.add_argument("--token-out", type=Path, required=True)
    wp.add_argument("--json", action="store_true")
    wp.set_defaults(run=worker_enroll)

    wp = worker_actions.add_parser("install", help="install a worker release and register its service")
    wp.add_argument("--release", required=True, help="local release directory or HTTPS base URL")
    wp.add_argument("--host", required=True)
    wp.add_argument("--name", required=True)
    wp.add_argument("--role", choices=("draft_verifier", "trusted_verifier"), default="draft_verifier")
    wp.add_argument("--token-file", type=Path, required=True, help="private verifier device token")
    wp.add_argument("--no-service", action="store_true", help="write files only; print the command")
    wp.add_argument("--json", action="store_true")
    wp.set_defaults(run=worker_command)
    wp = worker_actions.add_parser("update", help="update an installed worker release")
    wp.add_argument("--release", required=True)
    wp.add_argument("--name")
    wp.add_argument("--restart", action="store_true",
                    help="restart even when the artifact is unchanged "
                         "(docker mode always redeploys the compose project)")
    wp.add_argument("--json", action="store_true")
    wp.set_defaults(run=worker_command)
    wp = worker_actions.add_parser("remove", help="stop and remove the worker")
    wp.add_argument("--name", required=True)
    wp.add_argument("--json", action="store_true")
    wp.set_defaults(run=worker_command)
    wp = worker_actions.add_parser("status", help="show worker service status")
    wp.add_argument("--name")
    wp.add_argument("--json", action="store_true")
    wp.set_defaults(run=worker_command)

    p = commands.add_parser("clients", help="list agent clients with documented MCP registration")
    p.add_argument("--json", action="store_true")
    p.set_defaults(run=list_clients)

    p = commands.add_parser("connect", help="print the MCP registration snippet for one agent client")
    p.add_argument("--client", required=True, help="client id from `proofmesh-client clients`")
    p.add_argument("--url", default=os.getenv("PROOFMESH_URL") or client_adapters.DEFAULT_URL)
    p.add_argument("--token-env", default=client_adapters.DEFAULT_TOKEN_ENV)
    p.add_argument("--token-file")
    p.add_argument("--mode", choices=client_adapters.MODES)
    p.add_argument("--shell", choices=client_adapters.SHELLS,
                   default="cmd" if sys.platform == "win32" else "posix")
    p.add_argument("--json", action="store_true")
    p.add_argument("--write", type=Path, metavar="PATH")
    p.add_argument("--force", action="store_true")
    p.set_defaults(run=connect)

    p = commands.add_parser("doctor", help="inspect the local client and optionally the Host")
    p.add_argument("--url", default=os.getenv("PROOFMESH_URL"))
    p.add_argument("--token", default=os.getenv("PROOFMESH_TOKEN"))
    p.add_argument("--mcp-config", type=Path, help="validate a JSON or TOML MCP config")
    p.add_argument("--json", action="store_true")
    p.set_defaults(run=doctor)

    p = commands.add_parser("upgrade", help="check or install a trusted client release")
    p.add_argument("--url")
    p.add_argument("--token", default=os.getenv("PROOFMESH_TOKEN"))
    p.add_argument("--version")
    p.add_argument("--source")
    p.add_argument("--check", action="store_true")
    p.add_argument("--restart", action="store_true",
                   help="restart the per-profile user service after replacing client.pyz")
    p.add_argument("--json", action="store_true")
    p.set_defaults(run=upgrade)

    p = commands.add_parser("provide", help="run the independent Provers enabled in the dashboard")
    p.add_argument("--url", default=os.getenv("PROOFMESH_URL"))
    p.add_argument("--client", choices=("codex", "claude-code"), required=True)
    p.add_argument("--model", required=True)
    p.add_argument("--task")
    p.add_argument("--max-agents", type=int, default=provider.MAX_INSTANCES)
    p.add_argument("--prover-tier", choices=prompts.TIERS,
                   help="override the model tier used to select the prompt section")
    p.add_argument("--prover-prompt", type=Path, metavar="FILE",
                   help="read the Prover prompt TOML from FILE")
    p.set_defaults(run=provide_command)

    p = commands.add_parser("prover-prompt", help="inspect or install the configurable Prover prompt")
    actions = p.add_subparsers(dest="prover_prompt_action", required=True)
    pp = actions.add_parser("init", help="write the built-in prompt file to the global path")
    pp.add_argument("--force", action="store_true", help="overwrite an existing file")
    pp.set_defaults(run=prover_prompt_command)
    pp = actions.add_parser("show", help="print the prompt text a Prover would receive")
    pp.add_argument("--tier", choices=prompts.TIERS)
    pp.add_argument("--agent", default="prover")
    pp.set_defaults(run=prover_prompt_command)
    pp = actions.add_parser("path", help="print the active prompt file, or builtin")
    pp.set_defaults(run=prover_prompt_command)

    p = commands.add_parser("status", help="read the task catalogue or one task's status")
    p.add_argument("task_id", nargs="?")
    p.add_argument("--url", default=os.getenv("PROOFMESH_URL"))
    p.add_argument("--token", default=os.getenv("PROOFMESH_TOKEN"))
    p.add_argument("--json", action="store_true")
    p.add_argument("--ready-only", action="store_true")
    p.set_defaults(run=status)

    p = commands.add_parser("planner-watch", help="watch for blocked nodes and pending replan proposals")
    p.add_argument("--url", default=os.getenv("PROOFMESH_URL"))
    p.add_argument("--token", default=os.getenv("PROOFMESH_TOKEN"))
    p.add_argument("--task-id")
    p.add_argument("--interval", type=float, default=15)
    p.add_argument("--once", action="store_true")
    p.add_argument("--changes-only", action="store_true")
    p.add_argument("--on-event-cmd", help="pass event JSON to this executable via PROOFMESH_WATCH_EVENT_JSON")
    p.add_argument("--json", action="store_true", help="emit JSON (default)")
    p.set_defaults(run=planner_watch)

    p = commands.add_parser("live", help="read the public cluster snapshot")
    p.add_argument("--url", default=os.getenv("PROOFMESH_URL"))
    p.add_argument("--token", default=os.getenv("PROOFMESH_TOKEN"))
    p.add_argument("--json", action="store_true")
    p.set_defaults(run=live)

    p = commands.add_parser("dispatch-queue", help="preview the Host dispatch queue")
    p.add_argument("--url", default=os.getenv("PROOFMESH_URL"))
    p.add_argument("--token", default=os.getenv("PROOFMESH_TOKEN"))
    p.add_argument("--model-id", default="unknown")
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--ready-only", action="store_true")
    p.add_argument("--json", action="store_true")
    p.set_defaults(run=dispatch_queue)

    p = commands.add_parser("certificate", help="inspect, retrieve or retry a task certificate")
    p.add_argument("task_id")
    p.add_argument("--url", required=True)
    p.add_argument("--token", default=os.getenv("PROOFMESH_TOKEN"))
    delivery = p.add_mutually_exclusive_group()
    delivery.add_argument("--out-dir", type=Path)
    delivery.add_argument("--retry", action="store_true")
    p.set_defaults(run=task_certificate)

    p = commands.add_parser("tiers", help="inspect the Host model capability catalogue")
    p.add_argument("models", nargs="*")
    p.add_argument("--url", default=os.getenv("PROOFMESH_URL"))
    p.add_argument("--token", default=os.getenv("PROOFMESH_TOKEN"))
    p.add_argument("--json", action="store_true")
    p.set_defaults(run=tiers)

    p = commands.add_parser("search-toolkit", help="search the Host toolkit catalogue")
    p.add_argument("query")
    p.add_argument("--url", default=os.getenv("PROOFMESH_URL"))
    p.add_argument("--token", default=os.getenv("PROOFMESH_TOKEN"))
    p.add_argument("--task-id")
    p.add_argument("--kind", choices=("kit", "barrier"))
    p.add_argument("--stage")
    p.add_argument("--only-importable", action="store_true")
    p.add_argument("--limit", type=int, default=5)
    p.add_argument("--offset", type=int, default=0)
    p.add_argument("--json", action="store_true")
    p.set_defaults(run=search_toolkit)

    p = commands.add_parser("credits", help="read a task's contribution markdown")
    task_argument(p)
    p.add_argument("--url", default=os.getenv("PROOFMESH_URL"))
    p.add_argument("--token", default=os.getenv("PROOFMESH_TOKEN"))
    p.add_argument("--json", action="store_true")
    p.set_defaults(run=credits)

    p = commands.add_parser("leaderboard", help="read the cross-task leaderboard")
    p.add_argument("--url", default=os.getenv("PROOFMESH_URL"))
    p.add_argument("--token", default=os.getenv("PROOFMESH_TOKEN"))
    p.add_argument("--json", action="store_true")
    p.set_defaults(run=leaderboard)

    p = commands.add_parser("verifiers", help="read the Host verifier pool")
    p.add_argument("--url", default=os.getenv("PROOFMESH_URL"))
    p.add_argument("--token", default=os.getenv("PROOFMESH_TOKEN"))
    output = p.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true", help="emit JSON (default)")
    output.add_argument("--text", action="store_true", help="print the human-readable report")
    p.set_defaults(run=verifiers)

    p = commands.add_parser("export-merged", help="download a task's merged Lean source")
    task_argument(p)
    p.add_argument("--url", default=os.getenv("PROOFMESH_URL"))
    p.add_argument("--token", default=os.getenv("PROOFMESH_TOKEN"))
    p.add_argument("--out", type=Path)
    p.set_defaults(run=export_merged)

    p = commands.add_parser("metacognition", help="read the planner metacognition report")
    task_argument(p)
    p.add_argument("--url", default=os.getenv("PROOFMESH_URL"))
    p.add_argument("--token", default=os.getenv("PROOFMESH_TOKEN"))
    p.add_argument("--detail", choices=("summary", "full"), default="full")
    output = p.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true", help="emit JSON (default)")
    output.add_argument("--text", action="store_true", help="print the human-readable report")
    p.set_defaults(run=metacognition)

    p = commands.add_parser("reflect", help="read a task route reflection")
    task_argument(p)
    p.add_argument("--url", default=os.getenv("PROOFMESH_URL"))
    p.add_argument("--token", default=os.getenv("PROOFMESH_TOKEN"))
    p.add_argument("--node-id")
    p.add_argument("--max-findings", type=int, default=3)
    lead = p.add_mutually_exclusive_group()
    lead.add_argument("--human-lead", dest="has_human_lead", action="store_true", default=None)
    lead.add_argument("--autonomous", dest="has_human_lead", action="store_false")
    output = p.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true", help="emit JSON (default)")
    output.add_argument("--text", action="store_true", help="print the human-readable report")
    p.set_defaults(run=reflect)

    p = commands.add_parser("red-team", help="read a deterministic proof-tree audit")
    task_argument(p)
    p.add_argument("--url", default=os.getenv("PROOFMESH_URL"))
    p.add_argument("--token", default=os.getenv("PROOFMESH_TOKEN"))
    p.add_argument("--json", action="store_true")
    p.set_defaults(run=red_team)

    notes_actions = commands.add_parser("notes").add_subparsers(required=True)
    for action in ("list", "post"):
        p = commands.add_parser(f"notes-{action}", help=f"{action} task notes")
        p.add_argument("--task-id", required=True)
        p.add_argument("--url", default=os.getenv("PROOFMESH_URL"))
        p.add_argument("--token", default=os.getenv("PROOFMESH_TOKEN"))
        p.add_argument("--kind")
        p.add_argument("--node-id")
        p.add_argument("--limit", type=int)
        p.add_argument("--since-id", type=int)
        if action == "post":
            p.add_argument("--content", required=True)
        p.add_argument("--json", action="store_true")
        p.set_defaults(run=notes, action=action)
        notes_actions.add_parser(action, parents=[p], add_help=False)

    proposals_actions = commands.add_parser("proposals").add_subparsers(required=True)
    for action in ("list", "approve", "reject"):
        p = commands.add_parser(f"proposals-{action}", help=f"{action} replan proposals")
        p.add_argument("--task-id", required=True)
        p.add_argument("--url", default=os.getenv("PROOFMESH_URL"))
        p.add_argument("--token", default=os.getenv("PROOFMESH_TOKEN"))
        p.add_argument("--status")
        p.add_argument("--json", action="store_true")
        if action == "list":
            p.set_defaults(run=proposals, action=action)
        else:
            p.add_argument("identifier", nargs="?")
            p.add_argument("--proposal-id")
            p.add_argument("--review-note", default="")
            p.add_argument("--small-case", default="")
            p.add_argument("--counterexample", default="")
            p.set_defaults(run=proposals, action=action)
        proposals_actions.add_parser(action, parents=[p], add_help=False)
    return parser


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args(argv)
    try:
        return args.run(args) or 0
    except HTTPError as exc:
        try:
            message = json.load(exc).get("error", exc.reason)
        except (ValueError, AttributeError):
            message = exc.reason
        print(f"Host HTTP {exc.code}: {message}", file=sys.stderr)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        print(f"proofmesh-client: {exc}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
