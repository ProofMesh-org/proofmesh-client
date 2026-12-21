"""Device flow, shared by scripted setup and explicit login."""

import argparse
import base64
import getpass
import hmac
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
import uuid
from http.client import HTTPException
from importlib.resources import files
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import Request

from . import __version__, stdio
from .util import atomic_write
from .validation import validate_host_url

# login --publish renames the running zipapp. Its resource loader retains the
# temporary filename, so read the bundled manifest while it is still available.
COMPOSE = files("proofmesh_client").joinpath("installers", "compose.yml").read_text(encoding="utf-8")
VERIFIER_DEVICES = {"draft_verifier", "trusted_verifier"}
MODES = ("prover", "researcher", "planner", "verifier")
MENU = """你想怎样参与？（可多选）

  1  Prover      领取证明节点，用 Lean 编写并提交证明。任何级别模型可参与
  2  Researcher  参与开放课题的探索，研究思路、寻找反例或提出拆解方案。高级模型可额外勾选
  3  Planner     创建课题、拆分证明任务，审阅并整合成员的成果。仅限受邀的数学组成员
  4  Verifier    提供本机算力，运行 Lean 检查证明。

输入编号，空格分隔。输入 all 全选，回车退出。"""


def available_roles(grants):
    roles = set(grants)
    if roles & {"planner", "admin"}:
        roles.update(("planner", "prover"))
    return sorted(roles & {"planner", "prover"})


def worker_roles(grants):
    roles = set(grants)
    if roles & {"admin", "trusted_verifier", "verifier"}:
        roles.add("draft_verifier")
    if "admin" in roles:
        roles.add("trusted_verifier")
    return sorted(roles & VERIFIER_DEVICES)


def enrollment_token(setup, role, name):
    context = json.dumps(["proofmesh-device-v1", role, name]).encode()
    mac = hmac.digest(setup.encode(), context, "sha256")
    return "pm_device_" + base64.urlsafe_b64encode(mac).rstrip(b"=").decode()


def request(url, path, token=None, data=None):
    headers = {"Authorization": "Bearer " + token} if token else {}
    if data is not None:
        headers["Content-Type"] = "application/json"
    endpoint = urlsplit(path).path
    tail = endpoint.removeprefix("/api/tasks/")
    polling = data is None and (endpoint in ("/api/tasks", "/api/dispatch/queue", "/api/cluster/live", "/api/leaderboard", "/api/verifiers", "/api/research/projects")
                                or (tail != endpoint and bool(tail) and not tail.startswith("/") and ("/" not in tail or (tail.count("/") == 1 and tail.endswith(("/explorations", "/notes"))))))
    with stdio.open_query(Request(url + path, data, headers), 30, retryable=polling) as reply:
        return json.load(reply)


def authorize(url, roles):
    flow = request(url, "/auth/github/device/start", data=json.dumps({"roles": sorted(roles)}).encode())
    print("请打开 https://github.com/login/device ，输入一次性授权码", flow["user_code"], flush=True)
    interval = max(1, int(flow["interval"]))
    until = time.monotonic() + int(flow["expires_in"])
    data = json.dumps({"device_code": flow["device_code"]}).encode()
    while time.monotonic() + interval < until:
        time.sleep(interval)
        try:
            result = request(url, "/auth/github/device/poll", data=data)
        except HTTPError as exc:
            if exc.code != 429:
                raise
            exc.close()
            interval += 5
            continue
        if result["status"] == "approved":
            return result
        if result["status"] == "slow_down":
            interval += 5
        elif result["status"] != "authorization_pending":
            raise ValueError("授权被拒绝或已过期")
    raise ValueError("授权码已过期，请重试")


def select_modes(choices):
    if choices == ["all"]:
        return set(MODES)
    numbers = dict(zip("1234", MODES))
    modes = {numbers.get(choice, choice) for choice in choices}
    if modes.difference(MODES):
        raise ValueError("请选择 1 到 4、身份名称或 all")
    return modes


def join_team(url, setup, account, roles):
    if account.get("pending") and not account.get("member_id"):
        raise ValueError("旧成员绑定申请正在等待管理员核准，请勿重复加入")
    missing = roles.difference(available_roles(account["roles"]), worker_roles(account["roles"]))
    code = ""
    if "planner" in missing:
        if sys.stdin.isatty():
            code = getpass.getpass("高级邀请码（没有请回车跳过 Planner）：").strip()
        if not code:
            missing.remove("planner")
    member = account.get("member_id") or account["login"]
    while missing:
        requested = sorted("verifier" if role == "draft_verifier" else role for role in missing)
        data = json.dumps(dict(member_id=member, roles=requested, code=code)).encode()
        try:
            return request(url, "/api/github/join", setup, data)
        except HTTPError as exc:
            exc.close()
            if exc.code == 403 and code:
                missing.remove("planner")
                code = ""
            elif exc.code in (400, 409) and not account.get("member_id") and sys.stdin.isatty():
                member = input("成员 ID 不可用，请另填 ID：").strip()
                if not member:
                    raise ValueError("已取消加入") from None
            elif exc.code in (403, 404, 405):
                break
            else:
                raise
    return account


def login(args):
    validate_host_url(args.url, secure_for="login")
    url = args.url.rstrip("/")
    install = args.install is not None
    modes = set()
    if install:
        if ".dev" in __version__:
            print(f"[DEV 测试版 {__version__}] 仅用于预发站，使用独立安装目录。")
        print(f"ProofMesh · 加入团队\nHost  {url}\n")
        try:
            modes = select_modes(args.install or input(MENU + "\n> ").split())
            if not modes:
                return
            if "verifier" in modes and not args.install and not args.direct:
                print("\nVerifier 接入方式（正式验证需管理员手动授权）")
                print("  1  Docker 一键接入（推荐）  后台运行，自检通过后可接本人和其他成员的共享草稿。")
                print("  2  复用本机已有环境        仅接本人草稿，需已配置 Linux 沙箱、Lean、Mathlib 和 Worker，前台运行。")
                choice = input("请输入编号，回车选择 1：").strip()
                if choice not in ("", "1", "2"):
                    raise ValueError("请选择 1 或 2")
                args.direct = choice == "2"
        except EOFError:
            raise ValueError("输入中断，请重新运行或显式传入身份，例如 sh install.sh verifier") from None
    mapping = {"researcher": "prover", "verifier": "draft_verifier"}
    roles = {mapping.get(mode, mode) for mode in modes} if install else set(args.role or ["prover"])
    if args.direct and "verifier" not in modes:
        raise ValueError("--direct 仅适用于安装 Verifier")
    if args.token_out and (install or len(roles) != 1):
        raise ValueError("--token-out requires one explicit login role")
    if len(roles & VERIFIER_DEVICES) > 1:
        raise ValueError("choose one verifier role")
    if args.token_out and args.token_out.expanduser().exists():
        raise ValueError("凭据文件已存在，请指定新的 --token-out 路径")
    if install:
        print("已选  " + "、".join(mode.title() for mode in MODES if mode in modes))
        print(f"开放派单课题的草稿源码可能发到其他成员的验证设备上。\n\n[1/3] 检查环境\n  Python {sys.version.split()[0]} 可用\n[2/3] 检查设备授权")
    paths = device_paths(args, url, install, roles)
    if not install:
        for path in paths.values():
            print(path)
        return
    print("[3/3] 安装与检查")
    if args.publish:
        source = Path(sys.argv[0]).absolute()
        target = source.with_name("client.pyz")
        if not source.name.startswith(".client-"):
            raise ValueError("无法识别安装脚本下载的临时文件")
        os.replace(source, target)
        sys.argv[0] = str(target)
    return finish_install(url, paths, modes, args.direct)


def valid_device(url, path, member, role, expired=None):
    if path.is_symlink():
        raise ValueError(f"拒绝使用符号链接 {path}")
    token = stdio.read_token_file(path)
    try:
        identity = request(url, "/api/health", token)
    except HTTPError as exc:
        if exc.code not in (401, 403):
            raise
        exc.close()
        if expired is not None:
            expired[role] = token
        return False
    if identity.get("ok") is not True or identity.get("member_id") != member or identity.get("role") != role:
        raise ValueError(f"{path} 与当前身份不匹配")
    return True


def device_paths(args, url, install, roles):
    root = Path.home() / ".config/proofmesh"
    host = root / url.encode().hex()
    if host.is_symlink():
        raise ValueError(f"拒绝使用符号链接 {host}")
    if install and not args.reauthorize and host.is_dir():
        members = [p for p in host.iterdir() if p.is_dir() and not p.is_symlink()]
        if len(members) == 1:
            folder = members[0]
            try:
                member = bytes.fromhex(folder.name).decode()
            except ValueError:
                member = None
            paths = {role: folder / (role + ".token") for role in sorted(roles)}
            if member and all(p.is_file() and valid_device(url, p, member, role) for role, p in paths.items()):
                print(f"已验证成员 {member} 的现有设备凭据，跳过 GitHub 授权。")
                return paths
    account = authorize(url, roles)
    issued = account.get("issued")
    if issued is None and account.get("device_token_version") == 1:
        setup = account["setup_token"]
        account = request(url, "/auth/github/account", setup, b"{}")
        if install:
            account = join_team(url, setup, account, roles)
        allowed = set(available_roles(account["roles"]) + worker_roles(account["roles"]))
    elif isinstance(issued, dict) and issued.keys() <= roles:
        allowed = set(issued)
    else:
        raise ValueError("Host 返回的设备授权结果不匹配")
    member = account.get("member_id")
    if not member:
        raise ValueError(f"请在 {url}/account 核对成员身份")
    for role in sorted(roles - allowed):
        if not install:
            raise ValueError(f"未获授权：{role}")
        print(f"已跳过 {role.title()}，当前账号未获授权。")
    roles &= allowed
    if not roles:
        raise ValueError("未接入任何身份")
    if install or len(roles) > 1:
        root = host / member.encode().hex()
        if root.is_symlink():
            raise ValueError(f"拒绝使用符号链接 {root}")
    paths, pending, expired = {}, [], {}
    for role in sorted(roles):
        filename = role + ".token" if install or len(roles) > 1 else "token"
        path = (args.token_out or root / filename).expanduser().absolute()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        paths[role] = path
        if path.is_symlink() or (path.exists() and not install):
            raise ValueError(f"{path} 已存在，请另选路径")
        if path.exists() and valid_device(url, path, member, role, expired):
            if issued is not None:
                extra = issued[role]
                request(url, "/api/me/tokens/" + quote(extra["token_id"], safe="") + "/revoke", extra["token"], b"{}")
            continue
        pending.append({"role": role, "name": args.name})
    if pending:
        legacy = issued is None
        if legacy:
            payload = json.dumps({"devices": pending}).encode()
            issued = request(url, "/auth/github/device/activate", setup, payload)
        for spec in pending:
            role = spec["role"]
            device = issued[role]
            if (device["role"] != role or device.get("member_id") != member
                    or (legacy and device["token"] != enrollment_token(setup, role, args.name))
                    or (not legacy and not device["token"].startswith("pmt_"))):
                raise ValueError("Host 返回的设备凭据不匹配")
        for spec in pending:
            role = spec["role"]
            try:
                if role in expired and stdio.read_token_file(paths[role]) != expired[role]:
                    raise ValueError("凭据文件已变化，请重新运行安装脚本")
                atomic_write(paths[role], issued[role]["token"] + "\n", replace=role in expired)
            except OSError as exc:
                raise ValueError(f"设备已授权但无法写入 {paths[role]}，请核对设备并重新授权") from exc
    return paths


def client_command():
    client = Path(sys.argv[0]).absolute()
    return [sys.executable, "-I", str(client)] if client.suffix == ".pyz" else ["proofmesh-client"]


def show_config(url, role, path):
    name = "proofmesh-planner" if role == "planner" else "proofmesh"
    if ".dev" in __version__:
        name += "-dev"
    command, *argv = client_command()
    argv += ["mcp", "--url", url + "/mcp", "--token-file", str(path)]
    join = subprocess.list2cmdline if os.name == "nt" else shlex.join
    print(f"""
方式一：手动配置 MCP
将下面的启动命令填入你的 Agent 的 MCP 配置，服务名称填 {name}，连接方式选 stdio。
如果命令和参数分开填写，请按方式二中的 command 和 args 填写。
{join([command, *argv])}

方式二：将以下内容发给这台电脑上的 Agent（推荐）
---------------- 复制开始 ----------------
请帮我接入 ProofMesh 协作证明平台，在你当前使用的 MCP 配置中注册以下服务。
服务名称：{name}，连接方式：stdio
command：{command}
args：{json.dumps(argv, ensure_ascii=False)}

请保留其他服务。同名冲突先问我。只传入 token 文件路径，不要读取、打印或复制令牌内容。
配置后请通过 MCP 执行 initialize 和 tools/list，汇报连接结果和可用工具。
如需重启或授权，请说明具体操作。暂时不要领取任务。
---------------- 复制结束 ----------------""")


def finish_install(url, paths, modes, direct):
    failed = False
    agents = {role: path for role, path in paths.items() if role not in VERIFIER_DEVICES}
    for role, path in agents.items():
        try:
            for idx, method in enumerate(("initialize", "tools/list"), 1):
                message = {"jsonrpc": "2.0", "id": idx, "method": method, "params": {}}
                reply, _ = stdio.remote(url + "/mcp", stdio.read_token_file(path), message, timeout=30)
                if not reply or "result" not in reply:
                    raise ValueError(method)
            names = {tool["name"] for tool in reply["result"]["tools"]}
            print(f"{role} 的 MCP 代理已连通 Host。")
            if role == "prover" and "researcher" in modes:
                print("Researcher 与 Prover 共用此连接。")
                if not names.intersection({"claim_exploration", "claim_next_exploration"}):
                    print("当前未开放探索工单认领，可先做证明。开放后无需重新配置。")
        except (HTTPException, OSError, ValueError, KeyError, TypeError):
            print(f"{role} 的 MCP 检查失败，请检查网络和设备授权。", file=sys.stderr)
            failed = True
    if agents:
        print("客户端安装完成。请选择一种方式接入你的 Agent。")
        for role, path in agents.items():
            show_config(url, role, path)
    if "draft_verifier" in paths:
        try:
            deploy(url, paths["draft_verifier"], direct)
        except (OSError, HTTPException, subprocess.CalledProcessError) as exc:
            raise ValueError("Verifier 未就绪，请检查部署资产与运行环境，凭据已保留，可单独重试。") from exc
    return int(failed)


def deploy(url, path, direct):
    if direct:
        worker = Path(os.environ.get("PROOFMESH_WORKER_PYZ", ""))
        if not worker.is_absolute() or not worker.is_file():
            raise ValueError("请将 PROOFMESH_WORKER_PYZ 设为可信 worker.pyz 的绝对路径")
        print("正在前台启动 Direct Verifier，仅接本人草稿，退出终端将停止服务。", flush=True)
        subprocess.run([sys.executable, "-I", str(worker), "--url", url, "--token-file", str(path),
                        "--only-own", "--no-auto-discover"], check=True)
        return
    if not shutil.which("docker"):
        message = "未找到 Docker。请安装并启动 Docker（含 Compose v2），然后重跑原安装命令。"
        if sys.platform == "linux":
            retry = shlex.join([*client_command(), "login", "--url", url, "--install", "verifier", "--direct"])
            message += f"\n仅限已配置 Lean 沙箱、PROOFMESH_LEAN_PROJECT 和 PROOFMESH_WORKER_PYZ 的 Linux 主机：\n{retry}"
        raise ValueError(message)
    compose = path.with_name("compose.yml")
    atomic_write(compose, COMPOSE)
    env = {key: value for key, value in os.environ.items() if not key.startswith("COMPOSE_")}
    env.update(PROOFMESH_URL=url, PROOFMESH_TOKEN=stdio.read_token_file(path), COMPOSE_DISABLE_ENV_FILE="1")
    project = f"pm-{path.parent.parent.name}-{path.parent.name}"
    if len(project) > 63:
        project = "pm-" + uuid.uuid5(uuid.NAMESPACE_URL, project).hex
    subprocess.run(["docker", "compose", "-p", project, "-f", str(compose),
                    "up", "-d", "--wait", "--wait-timeout", "360"], env=env, check=True)
    print("Verifier 已在后台运行，Host 已确认 Lean 和 Mathlib 自检通过。可接本人和其他成员的共享草稿，正式验证需管理员手动授权。")


def add_login(commands):
    parser = commands.add_parser("login", allow_abbrev=False, help="authorize a device via GitHub")
    parser.add_argument("--url", required=True)
    parser.add_argument("--name", default="v3-" + uuid.uuid4().hex[:12])
    parser.add_argument("--token-out", type=Path)
    parser.add_argument("--reauthorize", action="store_true", help="sign in again to switch GitHub accounts")
    parser.add_argument("--direct", action="store_true", help="run a configured local Worker with --install verifier")
    parser.add_argument("--publish", action="store_true", help=argparse.SUPPRESS)
    roles = parser.add_mutually_exclusive_group()
    roles.add_argument("--role", action="append", choices=["prover", "planner", *sorted(VERIFIER_DEVICES)])
    roles.add_argument("--install", nargs="*", help="install roles: prover researcher planner verifier, or all")
    parser.set_defaults(run=login)
