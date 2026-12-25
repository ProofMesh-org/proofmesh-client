"""Remote ProofMesh commands."""

import argparse
import json
import subprocess
import sys
from http.client import HTTPException
from urllib.error import HTTPError

from . import __version__, device_login, network, stdio
from .validation import validate_host_url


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
        roles = set(health.get("roles") or ()) | ({health["role"]} if health.get("role") else set())
        runtime = device_login.request(url, "/api/runtime", None if health.get("role") in device_login.VERIFIER_DEVICES else token)
        if runtime.get("service") != "ProofMesh":
            raise ValueError("/api/runtime failed")
        print("/api/runtime OK")
        if roles & device_login.VERIFIER_DEVICES:
            enroll = device_login._worker_enroll(url, token)
            if enroll.get("quarantined") is True:
                raise ValueError("该验证节点已被熔断隔离，请联系管理员核查")
            if "trusted_verifier" in roles:
                if enroll.get("trusted") is not True:
                    raise ValueError("站点尚未接通参与者可信验证，请检查 Verifier 接入服务")
                print("可信 L1 已授权，" + ("可接单" if enroll.get("ready") else "等待自检或冷却结束"))
            print(f"verifier enroll OK (ready={enroll.get('ready')})")


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "mcp":
        return stdio.main(argv[1:])
    parser = argparse.ArgumentParser(prog="proofmesh-client", allow_abbrev=False)
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("mcp", help="proxy MCP over stdio")
    device_login.add_login(commands)
    check = commands.add_parser("doctor", help="check Python and optionally the Host")
    api = commands.add_parser("api", help="send a JSON GET or POST to the Host")
    for command in (check, api):
        command.add_argument("--url", required=command is api)
        command.add_argument("--proxy", default=None,
                             help="network proxy mode: auto, direct, system, or http(s)://host:port")
        stdio.add_credentials(command)
    api.add_argument("path", metavar="PATH")
    api.add_argument("--data", metavar="JSON")
    args = parser.parse_args(argv)
    try:
        if args.command == "login":
            return device_login.login(args) or 0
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
            data = None if args.data is None else json.dumps(json.loads(args.data), allow_nan=False).encode()
            stdio.configure_network(args.url, args.proxy, quiet=True)
            print(json.dumps(device_login.request(args.url, path, token, data), ensure_ascii=False))
        return 0
    except KeyboardInterrupt:
        print("已取消", file=sys.stderr)
        return 130
    except HTTPError as exc:
        delay = (exc.headers or {}).get("Retry-After", "").strip()
        with exc:
            message, details = stdio.http_error_details(exc)
            detail = device_login._error_detail(exc)
        if details.get("error") == "compression_required":
            print(message, file=sys.stderr)
            return 1
        wait = f"; retry after {delay}s" if exc.code == 429 and "retry_after_seconds" in details else ""
        extra = ""
        if exc.code == 401:
            extra = " (请核对站点和凭据来源，使用 doctor 检查，必要时重新授权)"
        elif exc.code == 403:
            extra = f" (当前凭据无权访问该接口或角色：{detail})" if detail else " (当前凭据无权访问该接口或角色)"
        elif exc.code == 404:
            extra = " (请核对 --url 与路径)"
        elif 400 <= exc.code < 500 and exc.code != 429 and detail:
            extra = f" ({detail})"
        elif exc.code == 400:
            extra = " (请求无效或参数错误)"
        print(f"Host HTTP {exc.code}{wait}{extra}", file=sys.stderr)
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
