"""Interactive GitHub sign-in, local runtime setup and user service entry point.

Exit codes: 0 installed or nothing left to do, 1 error, 2 cancelled or not
installed (no configuration was written).
"""
import argparse
from contextlib import ExitStack
from dataclasses import dataclass
from getpass import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
import webbrowser

from . import __version__, agent_config, agent_discovery, components
from .agent_discovery import Agent
from .validation import validate_host_url
from .clients import find
from .cli import main as cli_main
from .util import atomic_write, installation_lock
from .device_login import available_roles, enroll_device, enrollment_token, worker_roles
from .components import record_client
from .paths import profile_root, worker_host_root
from .provider import Connection
from .service import has_systemctl, remove_user_unit

ROLE_NAMES = {"prover": "Prover（后台证明服务）", "planner": "Planner（交互式 MCP）",
              "interactive_prover": "Prover（仅注册交互式 MCP，不启动后台服务）",
              "verifier": "Verifier（独立验证节点）"}
ROLE_ORDER = ("prover", "planner", "interactive_prover", "verifier")
CLIENT_ROLES = ("prover", "planner", "interactive_prover")
MCP_ROLES = {"planner", "interactive_prover"}
DEVICE_URL = "https://github.com/login/device"
PROMPT_FOOTER = "输入 ? 查看本步说明，q 取消安装。"


class Cancelled(Exception):
    """The user asked to stop, or the wizard cannot continue without writing."""


def _stdin_interactive():
    try:
        return bool(sys.stdin and sys.stdin.isatty())
    except (AttributeError, ValueError):
        return False


def _readline(prompt):
    return input(prompt)


def _password(prompt):
    return getpass(prompt)


def _prompt(message, *, help_text=None):
    while True:
        try:
            raw = _readline(message).strip()
        except EOFError:
            raise Cancelled("输入已经结束，安装没有继续，也没有写入配置。") from None
        if raw == "?":
            print(help_text or f"当前步骤：{message}\n{PROMPT_FOOTER}")
            continue
        if raw == "q":
            raise Cancelled("已取消安装，未写入任何配置。")
        return raw


def _secret_prompt(message, *, help_text=None):
    """Read a value that must not echo (team invite code, member token).

    Deliberately separate from `_prompt` instead of a `secret=` flag: a shared
    return path makes *every* ordinary prompt look like it may carry a password
    to static analysis, which then taints the worker name, model name and the
    systemd unit we write from them.  The two functions keep the same `?`/`q`
    contract by construction, and both call sites below are the only secret
    reads in the installer.
    """
    while True:
        try:
            raw = _password(message).strip()
        except EOFError:
            raise Cancelled("输入已经结束，安装没有继续，也没有写入配置。") from None
        if raw == "?":
            print(help_text or f"当前步骤：{message}\n{PROMPT_FOOTER}")
            continue
        if raw == "q":
            raise Cancelled("已取消安装，未写入任何配置。")
        return raw


def pause(message, *, help_text=None):
    while True:
        raw = _prompt(message, help_text=help_text)
        if not raw:
            return
        print("直接按回车继续；输入 ? 查看说明，q 取消安装。")


def confirm(message, *, default=False, help_text=None):
    suffix = "[Y/n]" if default else "[y/N]"
    while True:
        raw = _prompt(f"{message} {suffix} ", help_text=help_text).lower()
        if not raw:
            return default
        if raw in ("y", "yes"):
            return True
        if raw in ("n", "no"):
            return False
        print("请输入 y 或 n；输入 ? 查看说明，q 取消安装。")


def select(prompt, options, *, multiple=False, default_all=False, empty_cancels=False,
           help_text=None):
    if not options:
        raise ValueError("没有可用选项")
    while True:
        print(prompt)
        for index, (_, label) in enumerate(options, 1):
            print(f"  {index}. {label}")
        if multiple:
            hint = "选择编号，可多选" + ("；回车全选，输入 0 跳过" if default_all else "") + "："
        else:
            hint = "选择 [1]："
        choice = _prompt(hint + "（? 帮助 / q 退出）", help_text=help_text)
        if multiple and default_all and choice == "0":
            # Documented in the hint above: 0 means "skip", Enter means "all".
            return []
        if not choice:
            if default_all:
                return [key for key, _ in options]
            if empty_cancels:
                raise Cancelled("没有选择任何角色，已取消安装，未写入任何配置。")
            choice = "1"
        picks = re.split(r"[,，\s]+", choice) if multiple else [choice]
        if all(p.isascii() and p.isdecimal() and len(p) <= len(str(len(options))) and
               1 <= int(p) <= len(options) for p in picks):
            selected = [options[int(p)-1][0] for p in picks]
            return list(dict.fromkeys(selected)) if multiple else selected[0]
        print("请输入列表中的编号；输入 ? 查看说明，q 取消安装。")


def _display_path(value):
    """Shorten a path for user output: home-relative, else its last two segments."""
    path = Path(value)
    try:
        resolved = path.expanduser().resolve()
        home = Path.home().expanduser().resolve()
    except OSError:
        resolved, home = path, None
    if home is not None:
        try:
            return "~/" + resolved.relative_to(home).as_posix()
        except ValueError:
            pass
    tail = [part for part in resolved.parts if part not in (resolved.anchor, "")]
    if not tail:
        return str(resolved)
    return "<外部路径>/" + "/".join(tail[-2:])


def _clipboard_commands():
    if os.name == "nt":
        return (("clip",),)
    if sys.platform == "darwin":
        return (("pbcopy",),)
    return (("wl-copy",), ("xclip", "-selection", "clipboard"), ("xsel", "--clipboard", "--input"))


def copy_to_clipboard(text):
    """Copy text with the first available desktop tool; False when headless."""
    for argv in _clipboard_commands():
        if shutil.which(argv[0]) is None:
            continue
        try:
            subprocess.run(argv, input=text, text=True, check=True, capture_output=True, timeout=10)
            return True
        except (OSError, subprocess.SubprocessError):
            continue
    return False


def open_browser(url):
    try:
        return bool(webbrowser.open(url))
    except (OSError, webbrowser.Error):
        return False


def _http_error_detail(exc):
    try:
        payload = json.load(exc)
    except (ValueError, OSError, TypeError):
        payload = None
    finally:
        exc.close()
    if isinstance(payload, dict) and isinstance(payload.get("error"), str):
        return payload["error"]
    return "无错误详情"


def check_host(host):
    """Check network reachability separately from OAuth and device credentials."""
    print("[1/4] Host 连接", flush=True)
    try:
        health = Connection(host, None).request("/api/health")
    except HTTPError as exc:
        status = exc.code
        detail = _http_error_detail(exc)
        if status in (401, 403):
            print("  Host 已就绪（需要登录，这是正常的）。", flush=True)
            return
        raise ValueError(
            f"Host 健康检查失败（HTTP {status}: {detail}）。请确认 Host 服务已启动、反向代理指向正确的 "
            "ProofMesh 版本，并检查服务器的启动日志。") from exc
    except (OSError, ValueError) as exc:
        raise ValueError(
            f"无法连接 Host {host}（{type(exc).__name__}: {exc}）。请检查域名、VPN/代理、DNS、TLS "
            "证书和防火墙；本机可以先用 curl -i " + host.rstrip("/") + "/api/health 复现。") from exc
    if not isinstance(health, dict) or health.get("ok") is not True:
        raise ValueError("Host /api/health 返回无效内容，可能是反向代理指向了错误服务")
    version = health.get("version", "unknown")
    print(f"  Host 已就绪：ProofMesh {version}。", flush=True)


def device_login(host, *, interactive=None):
    if interactive is None:
        interactive = _stdin_interactive()
    print("[2/4] GitHub 授权", flush=True)
    try:
        flow = Connection(host, None).request("/auth/github/device/start", {})
    except HTTPError as exc:
        status = exc.code
        detail = _http_error_detail(exc)
        if status == 404:
            hint = ("Host 未启用 GitHub OAuth。请检查服务器的 PROOFMESH_GITHUB_CLIENT_ID、"
                    "PROOFMESH_GITHUB_CLIENT_SECRET 和 PROOFMESH_ORIGIN，然后重启 Host。")
        elif status == 429:
            hint = "登录请求被 Host 限流。等待几分钟后重试。"
        elif status == 503:
            hint = ("Host 无法向 GitHub 启动 Device Flow。请检查 OAuth App 的 Client ID、Device Flow "
                    "开关、服务器出站 HTTPS 和系统时间。")
        else:
            hint = "请检查 Host 版本、反向代理和 GitHub OAuth 配置。"
        raise ValueError(f"GitHub OAuth 检查失败（HTTP {status}: {detail}）。{hint}") from exc
    except (OSError, ValueError) as exc:
        raise ValueError(
            f"GitHub OAuth 检查无法完成（{type(exc).__name__}: {exc}）。Host 连通性此前已通过，"
            "请检查反向代理是否允许 POST /auth/github/device/start。") from exc
    print("  已取得设备授权码。", flush=True)
    code = flow["user_code"]
    until = time.monotonic() + int(flow["expires_in"])
    if copy_to_clipboard(code):
        print(f"授权码 {code} 已复制到剪贴板，可直接粘贴。")
    else:
        print(f"无法访问剪贴板，请手动复制授权码：{code}")
    print(f"请在浏览器打开 {DEVICE_URL} 并输入授权码。")
    if interactive:
        pause("按回车打开浏览器（? 查看说明，q 取消）：", help_text=(
            "回车会用默认浏览器打开 GitHub 设备授权页；如果打不开，安装器会再打印一次网址。"
            "在网页里粘贴剪贴板中的授权码并确认后，回到本窗口等待即可。"))
        if not open_browser(DEVICE_URL):
            print(f"未能自动打开浏览器，请手动访问 {DEVICE_URL}")
    else:
        print("安装程序会自动等待授权，无需按任何键。")
    interval = max(1, int(flow["interval"]))
    while time.monotonic() + interval < until:
        time.sleep(interval)
        try:
            result = Connection(host, None).request("/auth/github/device/poll", {"device_code": flow["device_code"]})
        except HTTPError as exc:
            if exc.code != 429:
                status = exc.code
                detail = _http_error_detail(exc)
                raise ValueError(
                    f"GitHub OAuth 轮询失败（HTTP {status}: {detail}）。若授权码已失效或被拒绝，"
                    "请重新运行安装程序；若为 503，请检查 Host 到 GitHub 的出站连接。") from exc
            exc.close()
            interval += 5
            continue
        except (OSError, ValueError) as exc:
            raise ValueError(
                f"GitHub OAuth 轮询期间无法连接 Host（{type(exc).__name__}: {exc}）。"
                "请恢复 Host 或网络后重新运行安装程序。") from exc
        if result["status"] == "approved":
            if result.get("device_token_version") != 1:
                raise ValueError("请先升级 Host 以支持可恢复的设备注册")
            return Connection(host, result["setup_token"])
        if result["status"] == "slow_down":
            interval += 5
        elif result["status"] != "authorization_pending":
            raise ValueError("登录被拒绝")
    raise ValueError("授权码已过期，请重新运行安装程序")


def member_account(setup, *, verifier_only=False):
    account = setup.request("/auth/github/account", {})
    print("GitHub 用户", account["login"])
    while not account["member_id"]:
        if account["pending"]:
            pause(f"成员 {account['pending']} 的绑定申请等待管理员审批。审批完成后按回车检查"
                  "（? 查看说明，q 取消）：", help_text=(
                      "这一步只重新读取 GitHub 账号的成员绑定状态，不会写入本机配置。"
                      "管理员在团队页批准后会出现在这里；也可以按 q 退出，稍后重新运行安装器。"))
            data = {}
        elif select("加入团队", [("invite", "使用邀请码注册"), ("token", "申请绑定旧 Token")],
                    help_text=("还没有成员身份时，用团队邀请码注册，或绑定一个已有的具名成员 Token。"
                               "两者都会先提交给 Host 审批。")) == "invite":
            roles = ["verifier"] if verifier_only else select(
                "申请的团队角色", [(role, ROLE_NAMES[role]) for role in ("prover", "planner", "verifier")],
                multiple=True, help_text="只选择你确实需要的角色；管理员可能按团队策略授予。")
            data = dict(code=_secret_prompt("邀请码：", help_text=(
                "邀请码由团队管理员提供，输入时不回显。")),
                member_id=_prompt("成员 ID：", help_text=(
                    "成员 ID 是团队内的稳定标识，可在团队邀请页或管理员处查到。")),
                roles=roles)
        else:
            data = {"token": _secret_prompt("原具名成员 Token：", help_text=(
                "粘贴已发放的成员 Token，输入时不回显。"))}
        try:
            account = setup.request("/auth/github/account", data)
        except HTTPError as exc:
            if not data or exc.code not in (400, 403, 409):
                raise
            print(json.load(exc).get("error", exc.reason), file=sys.stderr)
            # Refresh first so an expired setup credential terminates the flow.
            account = setup.request("/auth/github/account", {})
    return account


def powershell(script, *, env=None, stdin=None):
    return subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                           "$ErrorActionPreference='Stop'; " + script], check=True,
                          env=env, input=stdin, text=True, capture_output=True).stdout.strip()


def _dpapi(data, *, decrypt=False):
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.c_void_p)]

    buffer = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.addressof(buffer))
    result = Blob()
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    transform = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    transform.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.POINTER(Blob),
                          ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    transform.restype = wintypes.BOOL
    # Current user, no optional entropy, and no interactive prompts.
    if not transform(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(result.data))


def protect(token):
    # Match Windows PowerShell's DPAPI-backed SecureString representation.
    return _dpapi(token.encode("utf-16-le")).hex()


def unprotect(ciphertext):
    return _dpapi(bytes.fromhex(ciphertext), decrypt=True).decode("utf-16-le")


def profile_dir(host, member, role):
    key = hashlib.sha256(json.dumps([host, member, role]).encode()).hexdigest()[:20]
    return profile_root() / key


def systemd_arg(value):
    if not value.isprintable():
        raise ValueError("服务路径中包含控制字符")
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%').replace('$', '$$') + '"'


def command(directory, action):
    return [sys.executable, "-I", str(directory/"client.pyz"), action, str(directory)]


def windows_host():
    """Report whether this host registers background services as scheduled tasks."""
    return os.name == "nt"


def register_service(directory):
    name = "proofmesh-" + directory.name
    argv = command(directory, "run")
    if windows_host():
        # Task names are machine-wide; the profile path includes the current user.
        name += "-" + hashlib.sha256(str(directory).encode()).hexdigest()[:8]
        env = dict(os.environ, PM_TASK=name, PM_EXE=argv[0], PM_ARGS=subprocess.list2cmdline(argv[1:]))
        powershell("""
$user=[Security.Principal.WindowsIdentity]::GetCurrent().Name
$action=New-ScheduledTaskAction -Execute $env:PM_EXE -Argument $env:PM_ARGS
$trigger=New-ScheduledTaskTrigger -AtLogOn -User $user
$principal=New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$settings=New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
if (Get-ScheduledTask -TaskName $env:PM_TASK -ErrorAction SilentlyContinue) { Stop-ScheduledTask -TaskName $env:PM_TASK }
Register-ScheduledTask -TaskName $env:PM_TASK -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
Start-ScheduledTask -TaskName $env:PM_TASK
Start-Sleep -Seconds 2
if ((Get-ScheduledTask -TaskName $env:PM_TASK).State -ne 'Running') { throw 'Task did not stay running' }
""", env=env)
        return name
    if not has_systemctl():
        # macOS has no systemd user session, so a background service can never
        # run there. Say so instead of failing on a missing systemctl binary.
        raise ValueError("当前平台没有 systemd，无法注册后台 Prover 服务")
    units = Path(os.getenv("XDG_CONFIG_HOME") or Path.home()/".config")/"systemd/user"
    units.mkdir(parents=True, exist_ok=True)
    unit = name + ".service"
    atomic_write(units/unit, "[Unit]\nDescription=ProofMesh client\n[Service]\nType=simple\nExecStart="
                 + " ".join(map(systemd_arg, argv)) + "\nRestart=on-failure\nRestartSec=15\n"
                 "[Install]\nWantedBy=default.target\n")
    for args in (["daemon-reload"], ["enable", unit], ["restart", unit], ["is-active", "--quiet", unit]):
        subprocess.run(["systemctl", "--user", *args], check=True)
    return unit


def unregister_service(service):
    """Stop and remove one client service; True once the service is gone.

    Where systemd exists, remove_user_unit() raises when the stop cannot run
    (a timeout, or a systemctl that disappeared) or exits non-zero while the
    unit file is still there, so the caller must keep this profile and report
    a still running service instead of deleting configuration for a live
    process. A unit systemd has already forgotten (stop exits 5) whose file is
    gone is not a failure and counts as removed. Where no systemd exists at
    all (macOS), remove_user_unit() drops the leftover unit file and the
    removal counts as done.
    """
    if not service:
        return False
    if os.name == "nt":
        env = dict(os.environ, PM_TASK=service)
        try:
            output = powershell("""
if (Get-ScheduledTask -TaskName $env:PM_TASK -ErrorAction SilentlyContinue) {
    Stop-ScheduledTask -TaskName $env:PM_TASK -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $env:PM_TASK -Confirm:$false
    'True'
} else {
    'False'
}
""", env=env)
        except (OSError, subprocess.SubprocessError):
            return False
        return output.strip().lower() == "true"
    return remove_user_unit(service.removesuffix(".service"))


def install_runtime(directory):
    source = Path(sys.argv[0]).resolve()
    if source.suffix != ".pyz":
        raise ValueError("请通过团队 Host 的 install.sh 或 install.ps1 安装")
    # Replace atomically so a running service can continue using its previous runtime.
    tmp = tempfile.NamedTemporaryFile(dir=directory, delete=False)
    try:
        with tmp, source.open("rb") as stream:
            shutil.copyfileobj(stream, tmp)
        os.replace(tmp.name, directory/"client.pyz")
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def _ask_slots(default):
    while True:
        raw = _prompt(f"本机最大并发数 [{default}]：", help_text=(
            "并发数决定本机同时运行多少个证明 Agent，范围 1–32；"
            "按机器内存与 CPU 选择，直接回车使用方括号中的默认值。"))
        value = str(default) if not raw else raw
        if value.isascii() and value.isdecimal() and 1 <= int(value) <= 32:
            return int(value)
        print("请输入 1–32 之间的整数；输入 ? 查看说明，q 取消安装。")


def settings(role, *, agents=None, providers=None, automatic=False, model=None, slots=1):
    config = {"role": "prover" if role == "interactive_prover" else role, "path": os.environ["PATH"]}
    if role == "interactive_prover":
        config["interactive"] = True
    if agents is not None:
        config["agents"] = {agent.client.id: str(agent.target) for agent in agents}
        return config
    if providers is None:
        client = select("使用哪个已登录的客户端？", [("codex", "Codex"), ("claude", "Claude Code")],
                        help_text="选择本机已安装并已登录的原生 Codex 或 Claude Code CLI。")
        exe = shutil.which(client + (".exe" if os.name == "nt" else ""))
    else:
        choices = [(key, label) for key, label in
                   (("codex", "Codex"), ("claude", "Claude Code")) if key in providers]
        if not choices:
            raise ValueError("未检测到可用的 Codex 或 Claude Code 原生 CLI；请先安装并登录")
        if automatic or len(choices) == 1:
            client = choices[0][0]
        else:
            client = select("选择一个已登录的后台 Prover 客户端", choices, help_text=(
                "后台 Prover 会用所选客户端的登录态运行证明任务；只能选择本机检测到的原生 CLI。"))
        exe = providers[client]
        # The Provider resolves the client name at startup. Preserve the
        # selected executable's directory when it was found outside PATH.
        config["path"] = os.pathsep.join((str(Path(exe).parent), config["path"]))
    if not exe:
        raise ValueError(f"请先安装原生 {client} CLI 并登录")
    config.update(client=client, exe=str(Path(exe).resolve()))
    if role == "prover":
        if automatic:
            if not model:
                raise ValueError("非交互安装后台 Prover 需要 --model 指定客户端模型 ID")
        elif model is None:
            while not model:
                model = _prompt("客户端实际模型 ID：", help_text=(
                    "填写该客户端实际使用的模型 ID（例如 gpt-5.4）；"
                    "安装器不会猜测模型，也不会探测账号可用模型。"))
                if not model:
                    print("模型 ID 不能为空；输入 ? 查看说明，q 取消安装。")
        config["model"] = model
        config["slots"] = slots if automatic else _ask_slots(slots)
        if not 1 <= config["slots"] <= 32:
            raise ValueError("并发数必须在 1–32 之间")
    return config


def register(directory, config):
    if config["role"] != "planner" and not config.get("interactive"):
        return register_service(directory)
    name = "proofmesh-" + directory.name
    if "agents" in config:
        root = directory.parent / "agent-backups"
        root.mkdir(mode=0o700, exist_ok=True)
        failures = []
        with installation_lock(root):
            journal = agent_config.journal_dir(root, config["host"])
            for client_id, target in config["agents"].items():
                agent = Agent(find(client_id), None, Path(target))
                try:
                    backup = agent_config.merge_registration(
                        agent, name, command(directory, "mcp"), journal)
                    print(f"  {agent.client.label} · 已写入 MCP 配置")
                    if backup:
                        print("  已备份原配置（可由 --uninstall 还原）。")
                except ValueError as exc:
                    failures.append(f"{agent.client.label}：{exc}")
                except (OSError, RecursionError):
                    failures.append(f"{agent.client.label}：无法安全写入配置")
        if failures:
            raise ValueError("；".join(failures))
        return name
    # Profiles written before multi-client installation still support register.
    args = ["mcp", "add"]
    if config["client"] == "claude":
        # Claude rejects a duplicate add. The registration name is unique to this local profile.
        lookup = subprocess.run([config["exe"], "mcp", "get", name], capture_output=True, text=True)
        if lookup.returncode == 0:
            if str(directory/"client.pyz") not in lookup.stdout:
                raise ValueError(f"MCP 名称 {name} 已被其他配置占用")
            return name
        args += ["--scope", "user"]
    subprocess.run([config["exe"], *args, name, "--", *command(directory, "mcp")], check=True)
    return name


def read_credential(directory, config):
    if config["store"] == "keyring":
        token = subprocess.check_output(["secret-tool", "lookup", "proofmesh-profile", config.get("keyring_slot", directory.name)], text=True).strip()
    else:
        token = config["credential"]
        if config["store"] == "dpapi":
            token = unprotect(token)
    return token


def recover_rotation(directory):
    pending = directory / "pending-profile.json"
    if not pending.exists():
        return
    config = json.loads(pending.read_text(encoding="utf-8"))
    token = read_credential(directory, config)
    try:
        Connection(config["host"], token).request("/api/health")
    except HTTPError as exc:
        if exc.code != 401:
            raise
        exc.close()
        pending.unlink()
        return
    os.replace(pending, directory / "profile.json")


def stage_credential(directory, config, previous, setup):
    token = enrollment_token(setup.token, config["role"], config["name"])
    if config["store"] == "keyring":
        # Alternate slots so a failed reinstall keeps the active credential readable.
        first = directory.name + "-a"
        slot = directory.name + "-b" if previous.get("keyring_slot") == first else first
        config["keyring_slot"] = slot
        subprocess.run(["secret-tool", "store", "--label", "ProofMesh " + config["host"], "proofmesh-profile", slot],
                       input=token, text=True, check=True)
    else:
        config["credential"] = protect(token) if config["store"] == "dpapi" else token
    if read_credential(directory, config) != token:
        raise ValueError("新设备凭据读取失败")
    atomic_write(directory / "pending-profile.json", json.dumps(config, ensure_ascii=False))
    return token


@dataclass
class Profile:
    directory: Path
    config: dict
    previous: dict


def activate_profiles(profiles, setup):
    devices = []
    tokens = {}
    for profile in profiles:
        config = profile.config
        role = config["role"]
        tokens[role] = stage_credential(profile.directory, config, profile.previous, setup)
        devices.append(dict(name=config["name"], role=role))
    if len(devices) == 1:
        result = setup.request("/auth/github/device/activate", devices[0])
        issued = {result["role"]: result}
    else:
        issued = setup.request("/auth/github/device/activate", {"devices": devices})
    for role, token in tokens.items():
        if issued[role]["token"] != token:
            raise ValueError("Host 与客户端的设备凭据版本不匹配")
    for profile in profiles:
        os.replace(profile.directory / "pending-profile.json", profile.directory / "profile.json")
    return tokens


def discover():
    """Discover local MCP clients through the module attribute.

    The indirection keeps the installer replaceable in tests without patching
    a name that other modules import directly.
    """
    return agent_discovery.discover()


def choose_agents(agents, mode):
    """Show local evidence and select only safe user-wide merge targets."""
    by_id = {agent.client.id: agent for agent in agents}
    if mode in ("auto", "all", "none"):
        requested = set(by_id) if mode == "all" else set()
    else:
        requested = set(mode.split(","))
        unknown = requested - by_id.keys()
        if unknown:
            raise ValueError("未知客户端 ID：" + ", ".join(sorted(unknown)))
    detected = any(agent.evidence for agent in agents)
    print("本机 Agent 客户端：")
    if not detected:
        print("  未检测到已安装的 Agent。")
    choices = {}
    for key, agent in by_id.items():
        if not agent.evidence and key not in requested:
            continue
        problem = agent_config.availability(agent)
        status = problem or "可自动配置"
        print(f"  {agent.client.label} [{key}] · {status}")
        if problem is None and (key in requested or mode == "auto"):
            choices[key] = agent
    if not choices:
        print("手动接入：在团队邀请页选择客户端，或运行 proofmesh-client connect --client <ID> 查看配置。")
    return list(choices.values())


def installed_profiles(host):
    """Profiles belonging to this Host, with the service recorded for each.

    Only the real service name recorded at install time is used. Interactive
    profiles are stored as role "prover" with ``interactive: true`` but never
    register a service, so guessing a unit name here would make --uninstall
    call unregister_service() for a service that was never registered.
    """
    host = host.rstrip("/")
    found = {}
    for item in components.load()["clients"]:
        if item.get("host") != host or not item.get("profile"):
            continue
        found[Path(item["profile"])] = item.get("service") or ""
    root = profile_root()
    try:
        children = sorted(root.iterdir())
    except OSError:
        children = []
    for directory in children:
        if directory in found or not directory.is_dir():
            continue
        try:
            config = json.loads((directory/"profile.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if config.get("host") == host:
            found[directory] = ""
    return found


def _retained_worker_names(host):
    """Worker names whose artifact/token directory survived a ledger cleanup."""
    try:
        return sorted(child.name for child in worker_host_root(host).iterdir() if child.is_dir())
    except OSError:
        return []


def uninstall_agents(host):
    """Undo this Host's local configuration without touching device tokens.

    Stopping the services is the only half that may abort: unregister_service()
    and remove_user_unit() raise while a unit file survives or a stop cannot
    run, so a service that will not stop keeps its profile, artifacts and
    ledger row for a retry instead of being recorded as removed. Once every
    service is gone, the rest (Agent config rollback, client and worker rows)
    is cleanup that --uninstall can simply repeat.
    """
    host = host.rstrip("/")
    profiles = installed_profiles(host)
    workers = [item for item in components.load()["workers"] if item.get("host") == host]
    root = profile_root() / "agent-backups"
    journal = agent_config.journal_dir(root, host)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    services = 0
    for directory, service in sorted(profiles.items()):
        # Raises (and aborts the uninstall) while the unit still exists, so a
        # client service that will not stop keeps its profile and its row.
        if service and unregister_service(service):
            services += 1
    worker_services = 0
    stopped_containers = 0
    kept_containers = []
    for item in workers:
        if item.get("compose_file"):
            # Stop what this install started before dropping any record: a
            # project that will not stop keeps its directory, token and ledger.
            try:
                from . import docker_worker
                docker_worker.remove(item)
                stopped_containers += 1
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                kept_containers.append((item.get("name") or "worker", str(exc)))
            continue
        service = item.get("service") or ""
        # remove_user_unit() raises unless the unit is really gone (exit 5 with
        # the file already deleted counts as gone), so a Worker that does not
        # stop aborts here with its artifacts, token and ledger row intact.
        if service and remove_user_unit(service):
            worker_services += 1
    with installation_lock(root):
        protected_entries = agent_config.journal_entries(root)
        if journal.exists():
            restored, conflicts = agent_config.rollback(journal)
        else:
            restored, conflicts = [], []
        protected_paths = {path for path, _ in conflicts}
        removed, manual, skipped = agent_config.legacy_uninstall(
            discover(), host, protected_paths, protected_entries)
    components.remove_clients(host)
    kept_names = {name for name, _ in kept_containers}
    for item in workers:
        if item.get("name") in kept_names:
            continue
        components.remove_worker(item["name"])
    for path in restored:
        print(f"已撤销 Agent 配置：{_display_path(path)}")
    for path, backup in conflicts:
        print(f"配置已有其他改动，需手动移除 ProofMesh 条目：{_display_path(path)}"
              + (f"（原备份：{_display_path(backup)}）" if backup else ""), file=sys.stderr)
    for path, name in removed:
        print(f"已撤销旧版 Agent 配置：{_display_path(path)}（{name}）")
    for path, name, owner in skipped:
        print(f"跳过其他 Host 或受保护的旧版配置：{_display_path(path)}"
              f"（{name or '未知条目'}；{owner}）")
    for path, name, reason in manual:
        print(f"旧版配置无法安全移除：{_display_path(path)}"
              f"（{name or '未知条目'}；{reason}）", file=sys.stderr)
    if services:
        print(f"已移除 {services} 个客户端服务单元。")
    if stopped_containers:
        print(f"已停止 {stopped_containers} 个 Docker 部署的 Verifier 容器并删除受管目录。")
    for name, message in kept_containers:
        print(f"Docker 部署的 Verifier 容器未能停止（{name}）；" + message, file=sys.stderr)
    retained_workers = _retained_worker_names(host)
    host_workers = [item for item in workers if not item.get("compose_file")]
    if worker_services:
        print(f"已移除 {worker_services} 个 Verifier Worker 服务单元。")
    elif host_workers:
        print(f"已移除 {len(host_workers)} 个 Verifier Worker 组件记录（未注册服务单元）。")
    changed = bool(restored or conflicts or removed or manual or services or workers)
    if changed:
        if profiles:
            print("设备凭据已保留；重新安装会沿用设备名并轮换凭据。")
        if host_workers or retained_workers:
            print("Verifier Worker 的设备凭据与制品目录已保留；重新部署会沿用设备名。")
        elif stopped_containers:
            print("Verifier Worker 的设备凭据已保留；Compose 受管目录（含 token 副本）已删除。")
    elif profiles or retained_workers:
        print("没有需要撤销的配置或服务；设备凭据仍保留，重新安装会沿用设备名。")
    else:
        print("当前 Host 没有需要撤销的配置或服务。")
    return 1 if conflicts or manual or kept_containers else 0


ROLE_HELP = ("角色决定要写哪些配置：Planner / 交互式 Prover 只注册 MCP，"
             "后台 Prover 会注册并启动用户服务，Verifier 部署在独立验证节点上。"
             "菜单只显示当前账号真有的角色；回车不选会取消安装。")
MCP_HELP = ("勾选要写入 ProofMesh stdio MCP 的客户端。安装器只合并带 journal 的 JSON/TOML 配置，"
            "不会写入密钥；之后可用同一安装脚本 --uninstall 还原。")
CONFIRM_HELP = ("确认后才会写入本机配置、注册服务并轮换设备凭据；"
                "在此之前按 q 取消不会留下半截配置。")
WORKER_RELEASE_HELP = ("Engine 发布的 worker-bundle.json 所在目录或 HTTPS 基址（含 worker-bundle.json 和制品）。"
                       "Client 只下载、校验并注册独立服务，不包含 Worker 代码。")
LEAN_SETUP_HINT = ("安装 Lean/Mathlib：curl -fsSL "
                   "https://raw.githubusercontent.com/leanprover/elan/master/elan-init.sh | sh -s -- -y，"
                   "然后新开终端执行 lake exe cache get")


def _worker_name_default():
    raw = socket.gethostname()[:48] or "verifier"
    cleaned = re.sub(r"[^A-Za-z0-9_.-]", "-", raw).lstrip(".-_") or "verifier"
    return cleaned[:80]


def probe_verifier_environment():
    """Detect the two supported Verifier deployments without touching Agents."""
    docker = shutil.which("docker")
    compose = False
    if docker:
        try:
            result = subprocess.run([docker, "compose", "version"], capture_output=True,
                                    text=True, timeout=15, check=False)
            compose = result.returncode == 0
        except (OSError, subprocess.SubprocessError):
            compose = False
    return {"docker": docker, "compose": compose, "lake": shutil.which("lake"),
            "lean": shutil.which("lean") or shutil.which("elan"),
            "bwrap": shutil.which("bwrap")}


def _print_environment_preview(environment):
    print("Verifier 环境：")
    print("  Docker Compose：" + ("可用" if environment.get("docker") and environment.get("compose")
                                  else "不可用"))
    print("  Lean 工具链：" + ("可用" if environment.get("lake") else "不可用"))


def lean_project_problem(value):
    target = Path(value).expanduser()
    if not target.exists():
        return "目录不存在"
    if not target.is_dir():
        return "不是目录"
    if not (target/"lean-toolchain").is_file():
        return "缺少 lean-toolchain"
    if not ((target/"lakefile.toml").is_file() or (target/"lakefile.lean").is_file()):
        return "缺少 lakefile"
    return None


def _verifier_alternatives():
    print("请选择一条出路：")
    print("  1. 切 Docker 部署（无需本地 Lean）：安装 Docker Compose 后重试，"
          "或加 --verifier-mode docker")
    print(f"  2. 打印 Lean 安装步骤：{LEAN_SETUP_HINT}")
    print("  3. 跳过 Verifier：本次不安装验证节点，其它角色不受影响")


def ask_lean_directory(*, automatic):
    """Ask for a Lean project up to three times, then stop asking for good."""
    if automatic:
        candidates = []
        override = os.getenv("PROOFMESH_LEAN_DIR")
        if override:
            candidates.append(override)
        candidates.append(str(Path.cwd()))
        for candidate in candidates:
            if lean_project_problem(candidate) is None:
                return Path(candidate).expanduser()
        print("没有找到可用的 Lean 项目目录（需要 lean-toolchain 与 lakefile）。")
        _verifier_alternatives()
        raise Cancelled("Verifier 直接部署没有可用的 Lean 项目目录，已停止；请按上面的三条出路操作。")
    for attempt in range(1, 4):
        raw = _prompt(f"Lean 项目目录（包含 lean-toolchain）[{_display_path(Path.cwd())}]：", help_text=(
            "直接部署的 Verifier 需要本机 Lean/Mathlib 项目目录。目录里必须同时有 "
            "lean-toolchain 与 lakefile.toml 或 lakefile.lean；回车使用当前目录。"))
        target = Path(raw).expanduser() if raw else Path.cwd()
        problem = lean_project_problem(target)
        if problem is None:
            return target
        print(f"  目录不可用：{problem}（第 {attempt}/3 次）")
    print("连续 3 次没有找到可用的 Lean 项目目录，已停止询问。")
    _verifier_alternatives()
    return None


def _direct_missing(environment):
    """Direct mode needs a working lake/Lean toolchain *and* the bwrap sandbox."""
    missing = []
    if not environment.get("lake"):
        missing.append("lake/Lean 工具链")
    if not environment.get("bwrap"):
        missing.append("bwrap 沙箱")
    return missing


def choose_verifier_mode(environment, *, automatic, preference=None):
    docker_ready = bool(environment.get("docker") and environment.get("compose"))
    missing = _direct_missing(environment)
    direct_ready = not missing
    if preference == "docker":
        if not docker_ready:
            raise ValueError("本机没有可用的 Docker Compose；请先安装 Docker，"
                             "或改用 --verifier-mode direct")
        return "docker"
    if preference == "direct":
        if not direct_ready:
            print("直接部署缺少：" + "、".join(missing) + "。")
            _verifier_alternatives()
            raise ValueError("本机无法直接部署（缺少 " + "、".join(missing)
                             + "）；请按上面的三条出路操作")
        return "direct"
    if automatic:
        if docker_ready:
            return "docker"
        if direct_ready:
            return "direct"
        print("本机既没有 Docker Compose，也没有完整的直接部署环境"
              "（直接部署缺少：" + "、".join(missing) + "）。")
        _verifier_alternatives()
        return None
    options = []
    if docker_ready:
        options.append(("docker", "Docker（推荐：零本地 Lean 依赖）"))
    if direct_ready:
        options.append(("direct", "直接部署（bwrap + 本地 Lean/Mathlib）"))
    if not options:
        print("本机既没有 Docker Compose，也没有完整的直接部署环境"
              "（直接部署缺少：" + "、".join(missing) + "）。")
        _verifier_alternatives()
        return None
    if len(options) == 1:
        return options[0][0]
    return select("Verifier 部署方式", options, help_text=(
        "Docker 方式不需要本机 Lean；直接部署需要 bwrap、Lean/Mathlib 和一个包含 "
        "lean-toolchain 的项目目录。"))


def release_source(value):
    """Normalize a Worker release location: an HTTPS base stays str, else Path.

    argparse must not declare ``type=Path`` for this option: Path rewrites
    ``https://host/base`` into ``https:/host/base`` (``https:\\host\\base`` on
    Windows), which defeats worker._source_is_url().
    """
    text = str(value).strip()
    if urlsplit(text).scheme in ("http", "https"):
        return text
    return Path(text).expanduser()


def prepare_verifier(*, automatic, grants, mode_preference, lean_dir, release, name,
                     role, token_file, image=None):
    if role == "auto":
        role = "trusted_verifier" if "trusted_verifier" in grants else "draft_verifier"
    if role not in grants:
        raise ValueError(f"当前成员没有 {role} 权限；可用：{', '.join(grants) or '无'}")
    environment = probe_verifier_environment()
    deployment = choose_verifier_mode(environment, automatic=automatic, preference=mode_preference)
    if deployment is None:
        return None
    if image is not None and deployment != "docker":
        raise ValueError("--verifier-image 只用于 Docker 部署；本次选择了直接部署，"
                         "请去掉该选项，或加 --verifier-mode docker")
    project = None
    if deployment == "direct":
        if lean_dir is not None:
            problem = lean_project_problem(lean_dir)
            if problem:
                print(f"指定的 Lean 项目目录不可用：{problem}")
                _verifier_alternatives()
                raise ValueError("Lean 项目目录无效；请按上面的三条出路操作")
            project = Path(lean_dir).expanduser()
        else:
            project = ask_lean_directory(automatic=automatic)
            if project is None:
                return None
    if deployment == "direct" and release is None:
        if automatic:
            raise ValueError("Verifier 部署需要 --worker-release（Engine 发布的 worker-bundle.json "
                             "目录或 HTTPS 基址）")
        release = _prompt("Verifier Worker 发布目录或 URL：", help_text=WORKER_RELEASE_HELP)
    if release is not None and not str(release).strip():
        raise ValueError("Verifier Worker 发布目录不能为空")
    release = release_source(release) if release is not None else None
    if name is None:
        default = _worker_name_default()
        if automatic:
            name = default
        else:
            raw = _prompt(f"Verifier 名称 [{default}]：", help_text=(
                "该名称用于 Worker 服务名与设备记录，避免与同机其它 Verifier 重复。"))
            name = raw or default
    print("Verifier 部署方式：" + ("Docker" if deployment == "docker"
                                   else "直接部署（bwrap + 本地 Lean/Mathlib）"))
    if project is not None:
        print("Lean 项目目录：" + _display_path(project))
    return {"mode": deployment, "lean_dir": project, "release": release, "name": name,
            "role": role, "token_file": token_file, "image": image}


def _registered_worker_unit(name):
    """The user unit this run registered, or "" when it starts manually.

    The unit file alone cannot answer this: a first install that fails after
    replacing a stale definition restores it, so the file exists even though
    register_user_unit() returned False; worker.install() records that case as
    service="" / manual=True. A failed update of a service that was already in
    the ledger is different: install() keeps the previous row and raises, so
    this never reads a half-recorded state. The ledger row is the source of
    truth and the message cannot claim a service the ledger does not manage.
    """
    if os.name == "nt":
        return ""
    unit = "proofmesh-worker-" + name
    row = next((item for item in components.load()["workers"]
                if item.get("name") == str(name)), None)
    return unit if row and row.get("service") else ""


def install_worker_release(host, setup, account, *, release, name, role, token_file,
                           project_dir=None, deployment="direct", image=None):
    from .worker import install as install_worker, release_manifest
    from . import docker_worker
    source = release_source(release) if release is not None else None
    if deployment == "docker":
        image, manifest, override = docker_worker.resolve_release(source, image)
    temporary = None
    try:
        if token_file is None:
            granted = worker_roles(account["roles"])
            if role not in granted:
                raise ValueError(f"当前成员没有 {role} 权限；可用：{', '.join(granted) or '无'}")
            token = enroll_device(setup, role, str(name))
            fd, path = tempfile.mkstemp(prefix="proofmesh-worker-token-")
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(token)
            os.chmod(path, 0o600)
            token_file = Path(path)
            temporary = token_file
        if deployment == "docker":
            # Docker mode owns a Compose project, not a host process: the Worker
            # runs in the verifier image with the identity mounted read-only.
            entry = docker_worker.install(source, host, str(name), role, token_file,
                                          image=image, manifest=manifest, override=override)
            scope = docker_worker.host_status(entry)
            if role == "draft_verifier":
                scope += "；贡献团队 L1 请管理员授予可信算力权限"
            return {"version": entry["version"], "mode": "docker",
                    "project": entry["project"], "scope": scope}
        # Build the report from taint-free sources only. The dict returned by
        # worker.install() carries token_file, so printing any of its fields would
        # leak a value derived from the Worker device token (clear-text logging).
        version = release_manifest(source)["worker_version"]
        install_worker(release=source, host=host, name=str(name), role=role,
                       token_file=token_file, project_dir=project_dir)
        return {"version": version, "service": _registered_worker_unit(str(name)),
                "mode": "direct"}
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def background_supported(platform=None):
    """Report whether this platform can host the background Prover service.

    macOS only supports the interactive MCP roles; the background Prover needs
    a systemd user session (Linux) or a scheduled task (Windows).
    """
    platform = sys.platform if platform is None else platform
    if platform == "win32":
        return True
    return platform.startswith("linux") and has_systemctl()


def install(host, *, clients="auto", yes=False, dry_run=False, uninstall=False, role=None,
            with_verifier=False, worker_release=None, worker_name=None,
            worker_role="draft_verifier", worker_token_file=None, model=None, slots=1,
            verifier_mode=None, lean_dir=None, verifier_image=None):
    validate_host_url(host, secure_for="客户端登录")
    parts = urlsplit(host)
    if parts.query or parts.fragment or parts.path not in ("", "/"):
        raise ValueError("请使用 Host 根地址")
    host = host.rstrip("/")
    if uninstall:
        return uninstall_agents(host)
    if with_verifier and role != "verifier" and not all((worker_release, worker_name)):
        raise ValueError("--with-verifier 需要 --worker-release 和 --worker-name；"
                         "不传 --worker-token-file 时自动走 GitHub 设备授权")
    if not with_verifier and role != "verifier" and any(
            (worker_release, worker_name, worker_token_file)):
        raise ValueError("Verifier Worker 选项需要同时加 --with-verifier")
    if (verifier_mode or lean_dir or verifier_image) and role not in (None, "verifier"):
        raise ValueError("--verifier-mode、--lean-dir 和 --verifier-image 只决定 Verifier "
                         "的部署方式；请配合 --role verifier 使用，或在交互向导中选择 Verifier")
    print("团队 Host", host)
    if not background_supported():
        print("提示：当前平台仅支持交互式 MCP（Planner / 交互式 Prover）；后台 Prover 需要 Linux 或 Windows。")
    interactive = _stdin_interactive()
    automatic = yes or not interactive

    # Explicit previews never contact the Host and never write configuration.
    if dry_run or (yes and not role) or (not interactive and not (yes and role)):
        if role == "verifier":
            _print_environment_preview(probe_verifier_environment())
        else:
            agents = discover()
            selected = choose_agents(agents, clients)
            print("预览 MCP 客户端：" + (", ".join(agent.client.id for agent in selected) or "无"))
        if dry_run:
            return
        print("未执行安装：请在终端运行向导，或使用 --yes --role <角色> 并完成浏览器授权。")
        return 2

    # Fixed order: connection, authorization, role, then role-specific probes.
    check_host(host)
    setup = device_login(host, interactive=interactive and not yes)
    account = (setup.request("/auth/github/account", {}) if automatic
               else member_account(setup, verifier_only=role == "verifier"))
    if automatic and role == "verifier" and not account.get("member_id"):
        print(f"请本人在 {host}/join 完成 GitHub 成员绑定并选择 Verifier。安装程序会等待 5 分钟。",
              flush=True)
        deadline = time.monotonic() + 300
        while not account.get("member_id") and time.monotonic() < deadline:
            time.sleep(5)
            account = setup.request("/auth/github/account", {})
    if not account.get("member_id"):
        raise ValueError(f"请先在 {host}/join 完成 GitHub 成员绑定，再运行同一安装命令")
    client_grants = set(available_roles(account["roles"]))
    verifier_grants = worker_roles(account["roles"])
    background = background_supported()
    eligible = {
        "prover": background and "prover" in client_grants,
        "planner": "planner" in client_grants,
        "interactive_prover": "prover" in client_grants,
        "verifier": bool(verifier_grants),
    }
    if role:
        if not eligible.get(role):
            if role == "prover" and not background:
                raise ValueError("当前平台不支持后台 Prover 服务，请改用 planner 或 interactive-prover")
            raise ValueError("当前成员没有所选角色的权限")
        roles = [role]
    else:
        options = [(key, ROLE_NAMES[key]) for key in ROLE_ORDER if eligible[key]]
        if not options:
            print("本机与当前成员权限没有可安装的角色。请参阅团队邀请页的手动接入说明。")
            return 2
        roles = select("这台设备的角色", options, multiple=True, empty_cancels=True,
                       help_text=ROLE_HELP)
        while {"prover", "interactive_prover"}.issubset(roles):
            print("每次安装请选择一种 Prover 接入方式。可再次运行向导安装另一种。")
            roles = select("这台设备的角色", options, multiple=True, empty_cancels=True,
                           help_text=ROLE_HELP)

    verifier_selected = "verifier" in roles
    client_roles = [item for item in roles if item in CLIENT_ROLES]
    if not verifier_selected and (verifier_mode or lean_dir or verifier_image):
        raise ValueError("--verifier-mode、--lean-dir 和 --verifier-image 只在安装 Verifier "
                         "时生效；本次没有选择 Verifier，请改用 --role verifier、在向导中选择 "
                         "Verifier，或去掉这几个选项")
    print("[3/4] 角色与本地探测", flush=True)

    # Agent probing happens only after a Prover/Planner role was selected.
    agents = []
    selected = []
    providers = {}
    if client_roles:
        agents = discover()
        selected = choose_agents(agents, clients)
        for agent in agents:
            key = {"codex": "codex", "claude-code": "claude"}.get(agent.client.id)
            if key and agent.executable and (os.name != "nt"
                                             or agent.executable.lower().endswith(".exe")):
                providers[key] = agent.executable
        if MCP_ROLES.intersection(client_roles) and not selected:
            raise ValueError("未检测到可注册的 Agent 客户端；请先安装 Codex、Claude Code 等客户端，"
                             "或使用 --clients all 预览可手动接入的客户端")
        if "prover" in client_roles and not providers:
            raise ValueError("未检测到 Codex 或 Claude Code 原生 CLI；后台 Prover 需要已安装并登录的客户端")
        if MCP_ROLES.intersection(client_roles) and interactive and not yes:
            selected = select("勾选要注册 ProofMesh MCP 的客户端",
                              [(agent, agent.client.label) for agent in selected],
                              multiple=True, default_all=True, help_text=MCP_HELP)
            if not selected:
                # "0" skips MCP registration only: keep the other roles selected in
                # this run (for example a background Prover service) and fall through
                # to the "nothing to install" exit when only MCP roles were chosen.
                client_roles = [item for item in client_roles if item not in MCP_ROLES]
    if not client_roles and not verifier_selected:
        print("没有选择任何安装项，未写入任何配置。")
        return 2

    verifier = None
    if verifier_selected:
        verifier = prepare_verifier(automatic=automatic, grants=verifier_grants,
                                    mode_preference=verifier_mode, lean_dir=lean_dir,
                                    release=worker_release, name=worker_name,
                                    role=worker_role, token_file=worker_token_file,
                                    image=verifier_image)
        if verifier is None:
            # Skipping the Verifier must never fall through to the legacy
            # --with-verifier path with the same unset worker options.
            with_verifier = False
            if not client_roles:
                print("已跳过 Verifier 部署，本次没有安装任何内容，未写入配置。")
                return 2
            print("已跳过 Verifier 部署，已按跳过处理，未安装 Worker；继续安装所选其它角色。")

    profiles = [prepare_profile(host, account, item,
                                agents=selected if item in MCP_ROLES else None,
                                providers=providers, automatic=automatic,
                                model=model, slots=slots)
                for item in client_roles]
    if not automatic:
        if not confirm("确认安装所选角色？", help_text=CONFIRM_HELP):
            raise Cancelled("已取消安装，未写入任何配置。")

    if profiles:
        with ExitStack() as locks:
            for profile in profiles:
                directory = profile.directory
                directory.mkdir(parents=True, mode=0o700, exist_ok=True)
                locks.enter_context(installation_lock(directory))
                recover_rotation(directory)
                device_file = directory / "profile.json"
                current = json.loads(device_file.read_text(encoding="utf-8")) if device_file.exists() else {}
                if current != profile.previous:
                    raise ValueError("配置已由另一个安装程序更新，请重新运行")
                install_runtime(directory)
            tokens = activate_profiles(profiles, setup)
            failures = []
            print("[4/4] 设备凭据校验", flush=True)
            for profile in profiles:
                role_name = profile.config["role"]
                try:
                    health = Connection(host, tokens[role_name]).request("/api/health")
                    if health["member_id"] != account["member_id"] or health["role"] != role_name:
                        raise ValueError("设备身份核对失败")
                    print(f"  {role_name} 设备凭据已生效。", flush=True)
                    registered = register(profile.directory, profile.config)
                    service = (registered if profile.config["role"] == "prover"
                               and not profile.config.get("interactive") else None)
                    record_client(host, profile.config["role"], profile.directory, __version__, service)
                    print("已注册", ROLE_NAMES.get(role_name, "Prover"), registered)
                    if role_name == "planner" or profile.config.get("interactive"):
                        print(f"MCP 启动依赖固定路径：Python {sys.executable}；"
                              f"客户端 {profile.directory / 'client.pyz'}。"
                              "移动或删除后请重新运行安装脚本修复注册。")
                except HTTPError as exc:
                    status = exc.code
                    detail = _http_error_detail(exc)
                    hint = ("设备凭据未生效或已被轮换，请重新运行安装程序"
                            if status in (401, 403) else "请检查 Host 服务日志")
                    failures.append(f"{role_name}：健康检查 HTTP {status}: {detail}；{hint}")
                except (OSError, ValueError, subprocess.SubprocessError) as exc:
                    failures.append(f"{role_name}：{exc}")
            if MCP_ROLES.intersection(client_roles):
                print("可使用同一 Host 的安装脚本 --uninstall（PowerShell: -Uninstall）撤销本机 MCP 配置。")
            if failures:
                raise ValueError("以下角色注册失败，可单独重试：" + "；".join(failures))

    if verifier is not None:
        print("[4/4] Verifier 部署" if not profiles else "[Verifier] 部署", flush=True)
        entry = install_worker_release(host, setup, account, release=verifier["release"],
                                       name=verifier["name"], role=verifier["role"],
                                       token_file=verifier["token_file"],
                                       project_dir=verifier["lean_dir"],
                                       deployment=verifier["mode"],
                                       image=verifier.get("image"))
        if entry.get("mode") == "docker":
            print(f"已部署 Verifier Worker {entry['version']} · "
                  f"Compose 项目 {entry['project']}（Docker 模式） · {entry['scope']}", flush=True)
        else:
            print(f"已安装 Verifier Worker {entry['version']} · "
                  f"{entry['service'] or '手动启动'}（直接部署）", flush=True)
    elif with_verifier and not verifier_selected:
        entry = install_worker_release(host, setup, account, release=worker_release,
                                       name=worker_name, role=worker_role,
                                       token_file=worker_token_file)
        print(f"已安装 Verifier Worker {entry['version']} · "
              f"{entry['service'] or '手动启动'}", flush=True)
    if profiles:
        print(f"已安装 ProofMesh 客户端 {__version__}。")


def prepare_profile(host, account, role, *, agents, providers, automatic, model=None, slots=1):
    directory = profile_dir(host, account["member_id"], role)
    if role not in MCP_ROLES and not windows_host():
        if not has_systemctl():
            raise ValueError("当前平台没有 systemd，无法安装后台 Prover 服务")
        try:
            subprocess.run(["systemctl", "--user", "show-environment"], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError("后台 Prover 需要可用的 systemd 用户会话；"
                             "请先启用 systemd --user 后重试") from exc
    device_file = directory/"profile.json"
    if directory.exists():
        with installation_lock(directory):
            recover_rotation(directory)
    previous = json.loads(device_file.read_text(encoding="utf-8")) if device_file.exists() else {}
    name = previous.get("name") or f"{socket.gethostname()[:48]}-{secrets.token_hex(4)}"
    config = settings(role, agents=agents, providers=providers, automatic=automatic,
                      model=model, slots=slots)
    config.update(host=host, member=account["member_id"], name=name)
    print(f"{host} · 成员 {config['member']} · 设备 {name}")
    print(ROLE_NAMES.get(role, "Prover"))
    if role == "prover":
        print(f"客户端 {config['client']} · 模型 {config['model']} · 最大并发 {config['slots']}")
    if role in ("planner", "interactive_prover"):
        print("将向所选客户端注册当前用户的 ProofMesh stdio MCP。")
    else:
        print("将注册并启动当前用户的后台服务。")
    if os.name == "nt":
        config["store"] = "dpapi"
        print("凭据用 Windows 当前用户 DPAPI 加密。")
    else:
        stores = [("file", "仅当前用户可读的 0600 文件")]
        if shutil.which("secret-tool"):
            stores.insert(0, ("keyring", "系统密钥环（需在服务运行时可解锁）"))
        if automatic:
            config["store"] = "keyring" if previous.get("store") == "keyring" and stores[0][0] == "keyring" else "file"
        else:
            config["store"] = select("设备凭据保存方式", stores, help_text=(
                "设备凭据用于本机访问 Host；文件方式会写成本用户可读的 0600 文件，"
                "密钥环方式依赖登录会话解锁。"))
    if previous:
        print("同一成员与角色将更新本机配置并轮换旧设备凭据。")
    return Profile(directory, config, previous)


def run(directory, action):
    profile_file = directory / "profile.json"
    if not profile_file.is_file():
        raise ValueError(f"本机配置 {profile_file} 不存在；MCP 启动条目依赖原安装路径，请重新运行安装脚本修复注册")
    config = json.loads(profile_file.read_text(encoding="utf-8"))
    os.environ["PATH"] = config["path"]
    if action == "register":
        print("已注册", register(directory, config))
        return
    token = read_credential(directory, config)
    os.environ["PROOFMESH_TOKEN"] = token
    if action == "mcp":
        from . import stdio
        sys.argv = [sys.argv[0], "--url", config["host"] + "/mcp"]
        return stdio.main()
    if config.get("interactive"):
        raise ValueError("此配置仅用于交互式 MCP；请在桌面客户端连接")
    if config["role"] == "prover":
        client = "claude-code" if config["client"] == "claude" else "codex"
        return cli_main(["provide", "--url", config["host"], "--client", client, "--model", config["model"],
                         "--max-agents", str(config["slots"])])
    raise ValueError("此配置用于交互式 MCP")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("action", choices=("install", "register", "run", "mcp"))
    parser.add_argument("target")
    parser.add_argument("--clients", default="auto", metavar="auto|all|none|ID[,ID...]",
                        help="MCP client selection (default: detected clients)")
    parser.add_argument("--yes", action="store_true",
                        help="non-interactive: accept defaults, skip confirmation and never read stdin")
    operation = parser.add_mutually_exclusive_group()
    operation.add_argument("--dry-run", action="store_true", help="detect clients without login or writes")
    operation.add_argument("--uninstall", action="store_true",
                           help="remove this Host's MCP registration and user services; keep device token")
    parser.add_argument("--role", choices=("planner", "interactive-prover", "prover", "verifier"),
                        help="select one role; prover needs --model, direct verifier needs --worker-release")
    parser.add_argument("--model", help="background Prover model id (with --role prover)")
    parser.add_argument("--slots", type=int, default=1, metavar="N",
                        help="background Prover concurrency, 1-32 (default: 1)")
    parser.add_argument("--with-verifier", action="store_true", help="also install an Engine Verifier Worker")
    parser.add_argument("--worker-release",
                        help="worker release directory or HTTPS base URL "
                             "(worker-bundle.json plus artifacts)")
    parser.add_argument("--worker-name", help="worker service name")
    parser.add_argument("--worker-role", choices=("auto", "draft_verifier", "trusted_verifier"),
                        default="draft_verifier")
    parser.add_argument("--worker-token-file", type=Path, help="private verifier device token")
    parser.add_argument("--verifier-mode", choices=("docker", "direct"),
                        help="force the Verifier deployment probe result")
    parser.add_argument("--lean-dir", type=Path,
                        help="Lean project directory for --verifier-mode direct")
    parser.add_argument("--verifier-image",
                        help="Verifier image reference for --verifier-mode docker "
                             "(defaults to the release's runtime.images entry for the tier)")
    args = parser.parse_args(argv)
    if args.action != "install" and (args.clients != "auto" or args.yes or args.dry_run or args.uninstall
                                     or args.role or args.with_verifier or args.worker_release
                                     or args.worker_name or args.worker_token_file or args.model
                                     or args.slots != 1 or args.verifier_mode or args.lean_dir
                                     or args.verifier_image):
        parser.error("installer options require the install action")
    if args.uninstall and (args.clients != "auto" or args.role or args.with_verifier
                           or args.worker_release or args.worker_name
                           or args.worker_role != "draft_verifier"
                           or args.worker_token_file or args.model or args.slots != 1
                           or args.verifier_mode or args.lean_dir or args.verifier_image):
        parser.error("--uninstall rolls back this Host independently of the installer options "
                     "(--clients, --role, --with-verifier, --worker-*, --verifier-mode, "
                     "--lean-dir, --verifier-image, --model, --slots)")
    if not 1 <= args.slots <= 32:
        parser.error("--slots must be between 1 and 32")
    try:
        if args.action == "install":
            result = install(args.target, clients=args.clients, yes=args.yes, dry_run=args.dry_run,
                             uninstall=args.uninstall,
                             role=args.role.replace("-", "_") if args.role else None,
                             with_verifier=args.with_verifier, worker_release=args.worker_release,
                             worker_name=args.worker_name, worker_role=args.worker_role,
                             worker_token_file=args.worker_token_file, model=args.model,
                             slots=args.slots, verifier_mode=args.verifier_mode,
                             lean_dir=args.lean_dir, verifier_image=args.verifier_image)
        else:
            result = run(Path(args.target), args.action)
        return 0 if result is None else result
    except Cancelled as exc:
        print(f"ProofMesh: {exc}", file=sys.stderr)
        return 2
    except HTTPError as exc:
        try:
            message = json.load(exc).get("error", exc.reason)
        except (ValueError, AttributeError):
            message = exc.reason
        print(f"Host HTTP {exc.code}: {message}", file=sys.stderr)
    except (OSError, ValueError, EOFError, subprocess.SubprocessError) as exc:
        print(f"ProofMesh: {exc}", file=sys.stderr)
    except KeyboardInterrupt:
        return 130
    return 1




