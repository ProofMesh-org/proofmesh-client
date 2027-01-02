"""Login CLI and compatibility entry points for scripted setup."""

import argparse
import json
import os
import shlex
import shutil  # Kept for callers patching device_login.shutil.which.
import subprocess
import sys
import time
import uuid
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import Request

from . import __version__, device_auth, network, planner, stdio, verifier_enrollment, verifier_installer
from .device_auth import (
    CredentialMismatchError,
    _error_detail,
    available_roles,
    enrollment_token,
    missing_role,
)
from .host_checks import _POLLABLE_STATIC, _pollable_path, probe_mcp, request
from .util import atomic_write, commit_credential_files
from .validation import validate_host_url
from .verifier_installer import (
    AUTO_IMAGE,
    AUTO_NOTICE,
    COMPOSE,
    DEV_AUTO_ERR,
    WATCHTOWER_IMAGE,
)

VERIFIER_DEVICES = {"draft_verifier", "trusted_verifier"}
VERIFIER_NOTICE = (
    "请使用菜单 4 通过 Docker 接入统一验证节点（默认验证草稿，管理员授权后自动接正式 L1）。"
    "专用重档位见 https://github.com/ProofMesh-org/ProofMesh-Verifier"
)
MODES = ("prover", "researcher", "planner", "verifier")
MENU = """你想怎样参与？（可多选）

  1  Prover      领取证明节点，用 Lean 编写并提交证明。任何级别模型可参与
  2  Researcher  参与开放课题的探索，研究思路、寻找反例或提出拆解方案。高级模型可额外勾选
  3  Planner     创建课题、拆分证明任务，审阅并整合成员的成果。支持先通后审的站点可自助开通
  4  Verifier    用 Docker 运行统一验证节点（草稿 / 授权后可接正式 L1），需 Docker Compose v2

输入编号，空格分隔。输入 all 全选，回车退出。"""


def worker_roles(grants):
    r = set(grants)
    out = set()
    if r & {"admin", "trusted_verifier", "verifier"}:
        out.add("draft_verifier")
    if "admin" in r:
        out.add("trusted_verifier")
    return sorted(out & VERIFIER_DEVICES)


# Resolve callbacks here so existing integrations can replace the public hooks.
def authorize(url, roles):
    return device_auth.authorize(url, roles, request=request)


def valid_device(url, path, member, role, expired=None):
    return device_auth.valid_device(url, path, member, role, expired, request=request)


def device_paths(args, url, install, roles):
    return device_auth.device_paths(
        args, url, install, roles,
        authorize=authorize,
        valid_device=valid_device,
        request=request,
        commit_credential_files=commit_credential_files,
    )


def select_modes(choices):
    if choices == ["all"]:
        return set(MODES)
    numbers = dict(zip("1234", MODES))
    modes = {numbers.get(choice, choice) for choice in choices}
    if modes.difference(MODES):
        raise ValueError("请选择 1 到 4、身份名称或 all")
    return modes


def login(args):
    validate_host_url(args.url, secure_for="login")
    url = args.url.rstrip("/")
    install = args.install is not None
    auto_upgrade = getattr(args, "auto_upgrade", None)
    modes = set()
    if args.direct:
        raise ValueError(VERIFIER_NOTICE)
    if auto_upgrade is not None and not install:
        raise ValueError(
            "--auto-upgrade 与 --no-auto-upgrade 仅支持配合 --install verifier 使用"
        )
    if install:
        if ".dev" in __version__:
            print(f"[DEV 测试版 {__version__}] 仅用于预发站，使用独立安装目录。")
        print(f"ProofMesh · 加入团队\nHost  {url}\n")
        try:
            modes = select_modes(args.install or input(MENU + "\n> ").split())
            if not modes:
                return
        except EOFError:
            raise ValueError(
                "输入中断，请重新运行或显式传入身份，例如 sh install.sh prover"
            ) from None
        if auto_upgrade is not None and "verifier" not in modes:
            raise ValueError(
                "--auto-upgrade 与 --no-auto-upgrade 仅适用于包含 verifier 的 --install 安装目标"
            )
    mapping = {"researcher": "prover", "verifier": "draft_verifier"}
    if install:
        roles = {mapping.get(mode, mode) for mode in modes}
    else:
        roles = set(args.role or ["prover"])
    if "trusted_verifier" in roles:
        raise ValueError(VERIFIER_NOTICE)
    if getattr(args, "apply_planner_with", None) is not None and "planner" not in roles:
        raise ValueError("--apply-planner-with 仅用于申请 Planner，请选择 --role planner 或 --install planner")
    if args.token_out and (install or len(roles) != 1):
        raise ValueError("--token-out requires one explicit login role")
    if args.token_out and args.token_out.expanduser().exists():
        raise ValueError("凭据文件已存在，请指定新的 --token-out 路径")
    if install:
        print("已选  " + "、".join(mode.title() for mode in MODES if mode in modes), flush=True)
        print(f"\n[1/3] 检查环境\n  Python {sys.version.split()[0]} 可用", flush=True)
        net = stdio.configure_network(
            url,
            getattr(args, "proxy", None),
            quiet=False,
            always_probe=not network.is_loopback(url),
        )
        if "verifier" in modes:
            if auto_upgrade is True and _is_dev():
                raise ValueError(DEV_AUTO_ERR)
            preflight_verifier(url)
        print("[2/3] 检查设备授权", flush=True)
    else:
        net = stdio.configure_network(url, getattr(args, "proxy", None), quiet=True)
    paths = device_paths(args, url, install, roles)
    if not install:
        for path in paths.values():
            print(path)
        return
    print("[3/3] 安装与检查", flush=True)
    if args.publish:
        source = Path(sys.argv[0]).absolute()
        if not source.name.startswith(".client-"):
            raise ValueError("无法识别安装脚本下载的临时文件")
        target = source.with_name("client.pyz")
        os.replace(source, target)
        sys.argv[0] = str(target)
    return finish_install(url, paths, modes, proxy=net.pinned_arg, auto_upgrade=auto_upgrade)


def client_command():
    client = Path(sys.argv[0]).absolute()
    if client.suffix == ".pyz":
        return [sys.executable, "-I", str(client)]
    return ["proofmesh-client"]


def show_config(url, role, path, proxy=None):
    name = "proofmesh-planner" if role == "planner" else "proofmesh"
    if ".dev" in __version__:
        name += "-dev"
    command, *argv = client_command()
    argv += ["mcp", "--url", url + "/mcp"]
    if proxy and "@" in urlsplit(proxy).netloc:
        print("已从 MCP 配置中省略带凭据的代理地址，请用 HTTPS_PROXY 配置认证代理。", file=sys.stderr)
    elif proxy:
        argv += ["--proxy", proxy]
    argv += ["--token-file", str(path)]
    join = subprocess.list2cmdline if os.name == "nt" else shlex.join
    print(f"""
首次写入或更新配置后，请在 AI 客户端刷新 MCP 连接或重启客户端，以加载工具列表。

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

写入配置后请刷新 MCP 连接。如无法刷新，请提示我重启客户端再检查工具列表。
请保留其他服务。同名冲突先问我。只传入 token 文件路径，不要读取、打印或复制令牌内容。
配置后请通过 MCP 执行 initialize 和 tools/list，汇报连接结果和可用工具。
如需重启或授权，请说明具体操作。暂时不要领取任务。
---------------- 复制结束 ----------------""")
    if role == "planner":
        print(planner.startup_prompt(url, name))


def finish_install(url, paths, modes, proxy=None, auto_upgrade=None):
    failed = False
    agents = {role: path for role, path in paths.items() if role not in VERIFIER_DEVICES}
    for role, path in agents.items():
        try:
            probe_mcp(url, path)
            print(f"{role} 的 MCP 代理已连通 Host。")
            if role == "prover" and "researcher" in modes:
                print("Researcher 与 Prover 共用此连接，研究项目请访问 /api/v4/projects。")
        except HTTPError as exc:
            exc.close()
            print(f"{role} 的 MCP 检查失败（HTTP {exc.code}），请检查网络和设备授权。", file=sys.stderr)
            failed = True
        except (HTTPException, OSError, ValueError, KeyError, TypeError):
            print(f"{role} 的 MCP 检查失败，请检查网络和设备授权。", file=sys.stderr)
            failed = True
    if agents:
        print("客户端安装完成。请选择一种方式接入你的 Agent。")
    for role, path in agents.items():
        show_config(url, role, path, proxy=proxy)
    if "draft_verifier" in paths:
        install_verifier(url, paths["draft_verifier"], auto_upgrade=auto_upgrade)
    return int(failed)


def _worker_enroll(url, token=None):
    return verifier_enrollment.worker_enroll(url, token, request=request)


_draft_enroll = _worker_enroll


def preflight_verifier(url):
    return verifier_installer.preflight_verifier(url, enroll_fn=_worker_enroll)


def _is_dev(image=None):
    return verifier_installer.is_dev_build(__version__, image, compose_text=COMPOSE)


def install_verifier(url, path, *, auto_upgrade=None):
    return verifier_installer.install_verifier(
        url,
        path,
        auto_upgrade=auto_upgrade,
        enroll_fn=_worker_enroll,
        compose_text=COMPOSE,
        version=__version__,
        sleep_fn=time.sleep,
    )


def add_login(commands):
    parser = commands.add_parser("login", allow_abbrev=False, help="authorize a device via GitHub")
    parser.add_argument("--url", required=True)
    parser.add_argument("--name", default="v3-" + uuid.uuid4().hex[:12])
    parser.add_argument("--token-out", type=Path)
    parser.add_argument(
        "--apply-planner-with", type=Path, metavar="PROVER_TOKEN_FILE",
        help="使用同一 Host 的 Prover 凭据文件，交互确认开通 Planner 后继续设备授权",
    )
    parser.add_argument("--reauthorize", action="store_true", help="sign in again to switch GitHub accounts")
    parser.add_argument(
        "--proxy",
        default=None,
        help="network proxy mode: auto, direct, system, or http://host:port",
    )
    parser.add_argument("--direct", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--publish", action="store_true", help=argparse.SUPPRESS)
    roles = parser.add_mutually_exclusive_group()
    roles.add_argument("--role", action="append", choices=["prover", "planner", *sorted(VERIFIER_DEVICES)])
    roles.add_argument(
        "--install",
        nargs="*",
        help="install roles: prover researcher planner verifier, or all",
    )
    up = parser.add_mutually_exclusive_group()
    up.add_argument(
        "--auto-upgrade",
        dest="auto_upgrade",
        action="store_true",
        default=None,
        help="enable hourly Watchtower updates (default for new stable Verifier installs)",
    )
    up.add_argument(
        "--no-auto-upgrade",
        dest="auto_upgrade",
        action="store_false",
        help="disable auto-upgrade and pin the verifier image",
    )
    parser.set_defaults(run=login)
