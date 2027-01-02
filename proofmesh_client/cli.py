"""Remote ProofMesh commands."""

import argparse
import json
import re
import subprocess
import sys
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit

from . import __version__, device_login, network, planner, stdio, submissions
from .grayscale import read_utf8_file
from .http_transport import MAX_UNCOMPRESSED_REQUEST_BYTES
from .validation import validate_host_url


def _version_key(value):
    parts = re.findall(r"\d+", str(value or ""))
    return tuple(int(p) for p in parts[:3]) if parts else ()


def _check_client_update(url, runtime):
    latest = runtime.get("recommended_client_version") or runtime.get("client_version")
    if not latest:
        try:
            bundle = device_login.request(url, "/client/v3/client-bundle.json")
            latest = bundle.get("client_version") if isinstance(bundle, dict) else None
        except Exception:
            latest = None
    if latest and _version_key(latest) > _version_key(__version__):
        print(
            f"提示：检测到新版客户端 {latest}（当前 {__version__}），"
            f"请重新运行安装脚本升级：{url}/install.ps1 或 {url}/install.sh",
            file=sys.stderr,
        )


def _doctor_runtime(url, token, verifier):
    # Verifier credentials cannot read /api/runtime. Private dashboards may
    # also deny anonymous runtime requests, but bootstrap is always public.
    try:
        runtime = device_login.request(url, "/api/runtime", None if verifier else token)
    except HTTPError as exc:
        if not verifier or exc.code not in (401, 403):
            raise
        exc.close()
        runtime = device_login.request(url, "/api/web/bootstrap")
        if not isinstance(runtime, dict) or not planner.available(runtime):
            raise ValueError("/api/runtime 受限，无法确认站点能力") from None
        print("/api/runtime 受限，已通过 /api/web/bootstrap 核对站点能力")
        return runtime
    if not isinstance(runtime, dict) or runtime.get("service") != "ProofMesh":
        raise ValueError("/api/runtime failed")
    print("/api/runtime OK")
    return runtime


def doctor(url, token, proxy=None):
    if sys.version_info < (3, 11):
        raise ValueError("Python 3.11+ required")
    print("Python", sys.version.split()[0])
    if url:
        stdio.configure_network(url, proxy, diagnose=True)
        health = device_login.request(url, "/api/health", token)
        if health.get("ok") is not True:
            raise ValueError("/api/health failed")
        print("/api/health OK")
        primary_role = health.get("role")
        roles = set(health.get("roles") or ()) | ({primary_role} if primary_role else set())
        runtime = _doctor_runtime(url, token, primary_role in device_login.VERIFIER_DEVICES)
        _check_client_update(url, runtime)
        if token and health.get("member_id") and planner.available(runtime):
            planner.show_status(url, token, device_login.request, role=primary_role)
        if primary_role in device_login.VERIFIER_DEVICES or "trusted_verifier" in roles:
            enroll = device_login._worker_enroll(url, token)
            if enroll.get("quarantined") is True:
                raise ValueError("该验证节点已被熔断隔离，请联系管理员核查")
            if "trusted_verifier" in roles:
                if enroll.get("trusted") is not True:
                    raise ValueError("站点尚未接通参与者可信验证，请检查 Verifier 接入服务")
                print("可信 L1 已授权，" + ("可接单" if enroll.get("ready") else "等待自检或冷却结束"))
            print(f"verifier enroll OK (ready={enroll.get('ready')})")
        elif "draft_verifier" in roles:
            print("verifier enroll: skipped (非验证器主令牌，默认 draft_verifier 不影响 MCP 使用)")


def _build_api_request_data(args, path):
    has_pack_flags = any(
        x is not None
        for x in (args.channel, args.proof_file, args.module_dir, args.module, args.root_module)
    )
    if args.data_file is not None:
        payload = json.loads(read_utf8_file(args.data_file, MAX_UNCOMPRESSED_REQUEST_BYTES, "request_payload_too_large"))
    elif args.data is not None:
        payload = json.loads(args.data)
    elif has_pack_flags:
        payload = {}
    else:
        return None

    if has_pack_flags:
        if not isinstance(payload, dict):
            raise ValueError("灰测通道或多文件打包参数要求 JSON 请求体为对象 (object)")
        payload = dict(payload)
        if args.proof_file is not None:
            if "proof_body" in payload and payload["proof_body"] is not None:
                raise ValueError("不能同时指定 --proof-file 与 JSON 中的 proof_body")
            channel = args.channel or payload.get("verifier_channel")
            limit = (submissions.PMEV_SINGLE_FILE_MAX_BYTES if channel == "pmev"
                     else submissions.DEFAULT_SINGLE_FILE_MAX_BYTES)
            if args.module_dir is not None or args.module or payload.get("modules") is not None:
                limit = submissions.PMEV_SINGLE_MODULE_MAX_BYTES
            payload["proof_body"] = read_utf8_file(args.proof_file, limit, "single_file_size_exceeded").replace("\r\n", "\n")
        if args.module_dir is not None or args.module is not None:
            if "modules" in payload and payload["modules"] is not None:
                raise ValueError("不能同时指定 --module-dir/--module 与 JSON 中的 modules")
            body = payload.get("proof_body")
            payload["modules"] = submissions.pack_modules(
                extra_source_bytes=len(body.encode("utf-8")) if isinstance(body, str) and body.strip() else 0,
                module_dir=args.module_dir,
                module_files=args.module,
                root_module=args.root_module,
            )
        elif args.root_module is not None:
            if not isinstance(payload.get("modules"), list):
                raise ValueError("--root-module 需要配合 --module-dir、--module 或 JSON 中的 modules 使用")
            payload["modules"] = submissions.apply_root_module(
                [dict(m) if isinstance(m, dict) else m for m in payload["modules"]],
                args.root_module,
            )
        if args.channel is not None:
            payload["verifier_channel"] = args.channel

    clean_path = urlsplit(path).path.rstrip("/")
    if has_pack_flags or (isinstance(payload, dict) and clean_path == "/api/verification-jobs"):
        payload, warnings = submissions.prepare_submission_payload(payload)
        for warning in warnings:
            print(warning, file=sys.stderr)

    return json.dumps(payload, allow_nan=False).encode("utf-8")


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "mcp":
        return stdio.main(argv[1:])
    from . import olean

    parser = argparse.ArgumentParser(prog="proofmesh-client", allow_abbrev=False)
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("mcp", help="proxy MCP over stdio")
    device_login.add_login(commands)
    check = commands.add_parser("doctor", help="check Python and optionally the Host")
    api = commands.add_parser("api", help="send a JSON GET or POST to the Host")
    olean.add_commands(commands.add_parser("olean", help="查看或拉取 Lake 编译缓存", allow_abbrev=False))
    for command in (check, api):
        command.add_argument("--url", default=None)
        command.add_argument("--proxy", default=None,
                             help="network proxy mode: auto, direct, system, or http://host:port")
        stdio.add_credentials(command)
    api.add_argument("path", metavar="PATH")
    body_group = api.add_mutually_exclusive_group()
    body_group.add_argument("--data", metavar="JSON", help="inline JSON request body")
    body_group.add_argument("--data-file", type=Path, metavar="FILE", help="read JSON request body from a UTF-8 file")
    channel_group = api.add_mutually_exclusive_group()
    channel_group.add_argument(
        "--channel",
        choices=submissions.VERIFIER_CHANNELS,
        default=None,
        help="select verifier channel ('default' or 'pmev')",
    )
    channel_group.add_argument(
        "--pmev",
        dest="channel",
        action="store_const",
        const="pmev",
        help="shortcut for --channel pmev",
    )
    api.add_argument("--proof-file", type=Path, metavar="FILE", help="read single-file Lean proof into proof_body")
    api.add_argument("--module-dir", type=Path, metavar="DIR", help="pack .lean files under DIR into modules")
    api.add_argument("--module", action="append", default=None, metavar="FILE", help="pack a .lean file into modules (repeatable)")
    api.add_argument("--root-module", default=None, metavar="MODULE", help="mark root module by module_name or .lean path")
    api.add_argument("--dry-run", action="store_true", help="validate and print packed JSON payload without sending HTTP request")
    args = parser.parse_args(argv)
    if args.command == "api" and not args.dry_run and not args.url:
        parser.error("the following arguments are required: --url")
    try:
        if args.command == "login":
            return device_login.login(args) or 0
        if args.command == "olean":
            return olean.run(args)
        if args.url is not None:
            validate_host_url(args.url, secure_for=args.command)
            args.url = args.url.rstrip("/")
        token = stdio.credential(args)
        if args.command == "doctor":
            doctor(args.url, token, args.proxy)
        else:
            path = args.path
            if not path.startswith("/") or path.startswith("//") or "\\" in path or "#" in path:
                raise ValueError("expected a Host-relative path starting with a single /")
            data = _build_api_request_data(args, path)
            if args.dry_run:
                print(data.decode("utf-8") if data is not None else "null")
                return 0
            stdio.configure_network(args.url, args.proxy, quiet=True)
            print(json.dumps(device_login.request(args.url, path, token, data), ensure_ascii=False))
        return 0
    except KeyboardInterrupt:
        print("已取消", file=sys.stderr)
        return 130
    except HTTPError as exc:
        if args.command == "api" and exc.code == 429:
            hint = planner.rate_limit_message(args.url, stdio.error_json(exc))
            if hint:
                exc.close()
                print(hint, file=sys.stderr)
                return 1
        delay = (exc.headers or {}).get("Retry-After", "").strip()
        with exc:
            message, details = stdio.http_error_details(exc)
            detail = device_login._error_detail(exc)
        if details.get("error") in ("compression_required", "host_maintenance"):
            print(message, file=sys.stderr)
            return 1
        wait = f"; retry after {delay}s" if exc.code == 429 and "retry_after_seconds" in details else ""
        req_path = urlsplit(getattr(exc, "url", "") or "").path
        path_note = f" [path={req_path}]" if req_path and (exc.code != 429 or args.command == "doctor") else ""
        extra = ""
        if exc.code == 401:
            if args.command == "doctor":
                extra = " (请核对站点和凭据来源，必要时重新授权)"
            else:
                extra = " (请核对站点和凭据来源，使用 doctor 检查，必要时重新授权)"
        elif exc.code == 403:
            extra = f" (当前凭据无权访问该接口或角色：{detail})" if detail else " (当前凭据无权访问该接口或角色)"
        elif exc.code == 404:
            extra = f" ({detail}; 请核对 --url 与路径)" if detail else " (请核对 --url 与路径)"
        elif exc.code == 413:
            extra = f" ({detail}; 请求体超过服务端或网关上限)" if detail else " (payload_too_large: 请求体超过服务端或网关上限)"
        elif exc.code == 429 and details.get("error") == "PMEV_GRAYSCALE_INFLIGHT_LIMIT":
            note = f"{detail}；" if detail and detail != "PMEV_GRAYSCALE_INFLIGHT_LIMIT" else ""
            extra = f" (PMEV_GRAYSCALE_INFLIGHT_LIMIT: {note}PMEV 灰测在途大单/多文件并发已达上限，请等待在途验证结案后重试)"
        elif exc.code == 503 and details.get("error") == "pmev_grayscale_unavailable":
            note = f"；{detail}" if detail and detail != "pmev_grayscale_unavailable" else ""
            extra = f" (pmev_grayscale_unavailable: PMEV 灰测验证通道暂不可用，请先按原提交号查询结果{note})"
        elif details.get("error") == "definitions_budget_exceeded":
            extra = f" ({detail}；role='definitions' 定义模块源码总和不得超过 2 MiB)"
        elif 400 <= exc.code < 500 and exc.code != 429 and detail:
            extra = f" ({detail})"
        elif exc.code == 400:
            extra = " (请求无效或参数错误)"
        elif 500 <= exc.code < 600 and detail:
            extra = f" ({detail})"
        print(f"Host HTTP {exc.code}{wait}{extra}{path_note}", file=sys.stderr)
    except HTTPException as exc:
        if getattr(args, "url", None):
            print(f"{args.command} failed: {network.format_network_error(exc, args.url, active_mode=stdio.active_proxy_mode)}", file=sys.stderr)
        else:
            print(f"{args.command} failed: {type(exc).__name__}", file=sys.stderr)
    except (subprocess.SubprocessError, KeyError, TypeError, json.JSONDecodeError) as exc:
        print(f"{args.command} failed: {type(exc).__name__}", file=sys.stderr)
    except OSError as exc:
        if getattr(args, "url", None):
            print(f"{args.command}: {network.format_network_error(exc, args.url, active_mode=stdio.active_proxy_mode)}", file=sys.stderr)
        else:
            print(f"{args.command}: {exc}", file=sys.stderr)
    except ValueError as exc:
        print(f"{args.command}: {exc}", file=sys.stderr)
    return 1
