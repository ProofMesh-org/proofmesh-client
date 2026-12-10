"""Interactive GitHub sign-in, local runtime setup and user service entry point."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, suppress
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

from . import __version__
from .validation import validate_host_url
from .agent_config import availability, journal_dir, journal_entries, legacy_uninstall, merge_registration, rollback
from .agent_discovery import Agent, discover
from .clients import find
from .cli import main as cli_main
from .util import atomic_write
from .device_login import available_roles, enroll_device, enrollment_token, worker_roles
from .components import record_client
from .service import has_systemctl
from .paths import profile_root
from .provider import Connection

ROLE_NAMES = {"prover": "Prover（后台证明服务）", "planner": "Planner（交互式 MCP）",
              "interactive_prover": "Prover（仅注册交互式 MCP，不启动后台服务）"}


def select(prompt, options, *, multiple=False, default_all=False):
    if not options:
        raise ValueError("没有可用选项")
    while True:
        print(prompt)
        for index, (_, label) in enumerate(options, 1):
            print(f"  {index}. {label}")
        hint = "选择编号，可用逗号或空格多选 [1]：" if multiple else "选择 [1]："
        if default_all:
            hint = "选择编号，可多选；回车全选，输入 0 跳过："
        choice = input(hint).strip()
        if default_all and choice in ("", "0"):
            return [key for key, _ in options] if not choice else []
        choice = choice or "1"
        picks = re.split(r"[,，\s]+", choice) if multiple else [choice]
        if all(p.isascii() and p.isdecimal() and len(p) <= len(str(len(options))) and
               1 <= int(p) <= len(options) for p in picks):
            selected = [options[int(p)-1][0] for p in picks]
            return list(dict.fromkeys(selected)) if multiple else selected[0]
        print("请输入列表中的编号。")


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
    print("[诊断 1/4] Host 服务连通性", flush=True)
    try:
        health = Connection(host, None).request("/api/health")
    except HTTPError as exc:
        status = exc.code
        detail = _http_error_detail(exc)
        if status in (401, 403):
            print(f"  通过：Host 已响应 GET /api/health（HTTP {status}，需要登录）。", flush=True)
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
    backend = health.get("backend", "unknown")
    print(f"  通过：ProofMesh {version}，验证后端 {backend}。", flush=True)


def device_login(host):
    print("[诊断 2/4] GitHub OAuth 凭据", flush=True)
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
    print("  通过：Host 已从 GitHub 取得 Device Flow 授权码。", flush=True)
    print(f"请在浏览器打开 https://github.com/login/device ，输入本次授权码 {flow['user_code']}。")
    interval = max(1, int(flow["interval"]))
    until = time.monotonic() + int(flow["expires_in"])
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


def member_account(setup):
    account = setup.request("/auth/github/account", {})
    print("GitHub 用户", account["login"])
    while not account["member_id"]:
        if account["pending"]:
            input(f"成员 {account['pending']} 的绑定申请等待管理员审批。审批完成后按回车检查。")
            data = {}
        elif select("加入团队", [("invite", "使用邀请码注册"), ("token", "申请绑定旧 Token")]) == "invite":
            roles = select("申请的团队角色", [(role, label) for role, label in ROLE_NAMES.items() if role != "interactive_prover"], multiple=True)
            data = dict(code=getpass("邀请码：").strip(), member_id=input("成员 ID：").strip(),
                        roles=roles)
        else:
            data = {"token": getpass("原具名成员 Token：").strip()}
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


@contextmanager
def installation_lock(directory):
    with (directory/"install.lock").open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ValueError("此配置正在由另一个安装程序更新") from exc
        yield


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


def settings(role, *, agents=None, providers=None):
    config = {"role": "prover" if role == "interactive_prover" else role, "path": os.environ["PATH"]}
    if role == "interactive_prover":
        config["interactive"] = True
    if agents is not None:
        config["agents"] = {agent.client.id: str(agent.target) for agent in agents}
    else:
        if providers is None:
            client = select("使用哪个已登录的客户端？", [("codex", "Codex"), ("claude", "Claude Code")])
            exe = shutil.which(client + (".exe" if os.name == "nt" else ""))
        else:
            choices = [(key, f"{label} · {providers[key]}") for key, label in
                       (("codex", "Codex"), ("claude", "Claude Code")) if key in providers]
            client = select("选择一个已登录的后台 Prover 客户端", choices)
            exe = providers[client]
            # The Provider resolves the client name at startup. Preserve the
            # selected executable's directory when it was found outside PATH.
            config["path"] = os.pathsep.join((str(Path(exe).parent), config["path"]))
        if not exe:
            raise ValueError(f"请先安装原生 {client} CLI 并登录")
        config.update(client=client, exe=str(Path(exe).resolve()))
        if role == "prover":
            config["model"] = input("客户端实际模型 ID：").strip()
            if not config["model"]:
                raise ValueError("模型 ID 不能为空")
            config["slots"] = int(input("本机最大并发数 [1]：").strip() or 1)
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
            journal = journal_dir(root, config["host"])
            for client_id, target in config["agents"].items():
                agent = Agent(find(client_id), None, Path(target))
                try:
                    backup = merge_registration(agent, name, command(directory, "mcp"), journal)
                    print(f"  {agent.client.label} · {target}")
                    if backup:
                        print(f"  备份：{backup}")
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
        problem = availability(agent)
        status = problem or f"可自动配置 → {agent.target}"
        print(f"  {agent.client.label} [{key}] · {agent.evidence or '未检测到'} · {status}")
        if problem is None and (key in requested or mode == "auto"):
            choices[key] = agent
    if not choices:
        print("手动接入：在团队邀请页选择客户端，或运行 proofmesh-client connect --client <ID> 查看配置。")
    return list(choices.values())


def uninstall_agents(host):
    root = profile_root() / "agent-backups"
    journal = journal_dir(root, host)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with installation_lock(root):
        protected_entries = journal_entries(root)
        if journal.exists():
            restored, conflicts = rollback(journal)
        else:
            restored, conflicts = [], []
        protected_paths = {path for path, _ in conflicts}
        removed, manual, skipped = legacy_uninstall(discover(), host, protected_paths, protected_entries)
    for path in restored:
        print(f"已撤销 Agent 配置：{path}")
    for path, backup in conflicts:
        print(f"配置已有其他改动，需手动移除 ProofMesh 条目：{path}"
              + (f"（原备份：{backup}）" if backup else ""), file=sys.stderr)
    for path, name in removed:
        print(f"已撤销旧版 Agent 配置：{path}（{name}）")
    for path, name, owner in skipped:
        print(f"跳过其他 Host 或受保护的旧版配置：{path}（{name or '未知条目'}；{owner}）")
    for path, name, reason in manual:
        print(f"旧版配置无法安全移除：{path}（{name or '未知条目'}；{reason}）", file=sys.stderr)
    if not restored and not conflicts and not removed and not manual:
        print("当前 Host 没有可撤销的 Agent 配置。")
    return 1 if conflicts or manual else 0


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
            worker_role="draft_verifier", worker_token_file=None):
    validate_host_url(host, secure_for="客户端登录")
    parts = urlsplit(host)
    if parts.query or parts.fragment or parts.path not in ("", "/"):
        raise ValueError("请使用 Host 根地址")
    host = host.rstrip("/")
    if uninstall:
        return uninstall_agents(host)
    worker_options = (worker_release, worker_name)
    if with_verifier and not all(worker_options):
        raise ValueError("--with-verifier 需要 --worker-release 和 --worker-name；"
                         "不传 --worker-token-file 时自动走 GitHub 设备授权")
    if not with_verifier and any((*worker_options, worker_token_file)):
        raise ValueError("Verifier Worker 选项需要同时加 --with-verifier")
    print("团队 Host", host)
    if not background_supported():
        print("提示：当前平台仅支持交互式 MCP（Planner / 交互式 Prover）；后台 Prover 需要 Linux 或 Windows。")
    interactive = sys.stdin.isatty()
    agents = discover()
    selected = choose_agents(agents, clients)
    if dry_run:
        print("预览 MCP 客户端：" + (", ".join(agent.client.id for agent in selected) or "无"))
        return
    if not interactive and not (yes and role):
        print("预览 MCP 客户端：" + (", ".join(agent.client.id for agent in selected) or "无"))
        print("未执行安装：请在终端运行向导，或使用 --yes --role planner/interactive-prover 并完成浏览器授权。")
        return 2
    providers = {}
    for agent in agents:
        key = {"codex": "codex", "claude-code": "claude"}.get(agent.client.id)
        if key and agent.executable and (os.name != "nt" or agent.executable.lower().endswith(".exe")):
            providers[key] = agent.executable
    background = background_supported()
    if role and not selected:
        return
    if not role and not selected and not (background and providers):
        if yes or not background or input("继续设置后台 Prover 服务？[y/N] ").strip().lower() not in ("y", "yes"):
            return

    check_host(host)
    setup = device_login(host)
    account = member_account(setup) if interactive else setup.request("/auth/github/account", {})
    if not account["member_id"]:
        raise ValueError("请先在团队邀请页绑定 GitHub 成员，或在终端运行向导")
    grants = set(available_roles(account["roles"]))
    eligible = {
        "prover": background and bool(providers) and "prover" in grants,
        "planner": bool(selected) and "planner" in grants,
        "interactive_prover": bool(selected) and "prover" in grants,
    }
    options = [(key, label) for key, label in ROLE_NAMES.items() if eligible[key]]
    if role:
        if not eligible[role]:
            if role == "prover" and not background:
                raise ValueError("当前平台不支持后台 Prover 服务，请改用 planner 或 interactive-prover")
            raise ValueError("当前成员没有所选角色的权限")
        roles = [role]
    else:
        if not options:
            print("本机与当前成员权限没有可安装的角色。请参阅团队邀请页的手动接入说明。")
            return
        while True:
            roles = select("这台设备的角色", options, multiple=True)
            if not {"interactive_prover", "prover"}.issubset(roles):
                break
            print("每次安装请选择一种 Prover 接入方式。可再次运行向导安装另一种。")
    mcp_roles = {"planner", "interactive_prover"}
    if mcp_roles.intersection(roles) and interactive and not yes:
        selected = select("勾选要注册 ProofMesh MCP 的客户端",
                          [(agent, f"{agent.client.label} · {agent.target}") for agent in selected],
                          multiple=True, default_all=True)
        if not selected:
            roles = [item for item in roles if item not in mcp_roles]
    if not roles:
        return
    profiles = [prepare_profile(host, account, item, agents=selected if item in mcp_roles else None,
                                providers=providers, automatic=not interactive) for item in roles]
    if not yes and input("确认安装所选角色？[y/N] ").strip().lower() not in ("y", "yes"):
        return
    with ExitStack() as locks:
        for profile in profiles:
            directory = profile.directory
            locks.enter_context(installation_lock(directory))
            recover_rotation(directory)
            device_file = directory / "profile.json"
            current = json.loads(device_file.read_text(encoding="utf-8")) if device_file.exists() else {}
            if current != profile.previous:
                raise ValueError("配置已由另一个安装程序更新，请重新运行")
            install_runtime(directory)
        tokens = activate_profiles(profiles, setup)
        failures = []
        print("[诊断 4/4] 设备凭据与 Host 服务健康", flush=True)
        for profile in profiles:
            role = profile.config["role"]
            try:
                health = Connection(host, tokens[role]).request("/api/health")
                if health["member_id"] != account["member_id"] or health["role"] != role:
                    raise ValueError("设备身份核对失败")
                print(f"  通过：{role} 设备凭据有效，Host 健康状态正常。", flush=True)
                registered = register(profile.directory, profile.config)
                service = (registered if profile.config["role"] == "prover"
                           and not profile.config.get("interactive") else None)
                record_client(host, profile.config["role"], profile.directory, __version__, service)
                print("已注册", ROLE_NAMES.get(role, "Prover"), registered)
                if role == "planner" or profile.config.get("interactive"):
                    print(f"MCP 启动依赖固定路径：Python {sys.executable}；客户端 {profile.directory / 'client.pyz'}。"
                          "移动或删除后请重新运行安装脚本修复注册。")
            except HTTPError as exc:
                status = exc.code
                detail = _http_error_detail(exc)
                hint = "设备凭据未生效或已被轮换，请重新运行安装程序" if status in (401, 403) else "请检查 Host 服务日志"
                failures.append(f"{role}（{profile.directory}）：健康检查 HTTP {status}: {detail}；{hint}")
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                failures.append(f"{role}（{profile.directory}）：{exc}")
        if mcp_roles.intersection(roles):
            print("可使用同一 Host 的安装脚本 --uninstall（PowerShell: -Uninstall）撤销本机 MCP 配置。")
        if failures:
            raise ValueError("以下角色注册失败，可单独重试：" + "；".join(failures))
    if with_verifier:
        from .worker import install as install_worker
        token_path = worker_token_file
        temporary_token = None
        try:
            if token_path is None:
                granted = worker_roles(account["roles"])
                if worker_role not in granted:
                    raise ValueError(f"当前成员没有 {worker_role} 权限；可用：{', '.join(granted) or '无'}")
                token = enroll_device(setup, worker_role, str(worker_name))
                fd, name = tempfile.mkstemp(prefix="proofmesh-worker-token-")
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    stream.write(token)
                os.chmod(name, 0o600)
                token_path = Path(name)
                temporary_token = token_path
            entry = install_worker(str(worker_release), host, str(worker_name), worker_role,
                                   token_path)
        finally:
            if temporary_token is not None:
                temporary_token.unlink(missing_ok=True)
        print(f"已安装 Verifier Worker {entry['version']} · "
              f"{entry.get('service') or '手动启动'}", flush=True)
    print(f"已安装 ProofMesh 客户端 {__version__}。")


def prepare_profile(host, account, role, *, agents, providers, automatic):
    directory = profile_dir(host, account["member_id"], role)
    if role not in ("planner", "interactive_prover") and not windows_host():
        if not has_systemctl():
            raise ValueError("当前平台没有 systemd，无法安装后台 Prover 服务")
        subprocess.run(["systemctl", "--user", "show-environment"], check=True, stdout=subprocess.DEVNULL)
    device_file = directory/"profile.json"
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    with installation_lock(directory):
        recover_rotation(directory)
    previous = json.loads(device_file.read_text(encoding="utf-8")) if device_file.exists() else {}
    name = previous.get("name") or f"{socket.gethostname()[:48]}-{secrets.token_hex(4)}"
    config = settings(role, agents=agents, providers=providers)
    config.update(host=host, member=account["member_id"], name=name)
    print(f"{host} · 成员 {config['member']} · {name}\n{ROLE_NAMES.get(role, 'Prover')} · {directory}")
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
            config["store"] = select("设备凭据保存方式", stores)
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("action", choices=("install", "register", "run", "mcp"))
    parser.add_argument("target")
    parser.add_argument("--clients", default="auto", metavar="auto|all|none|ID[,ID...]",
                        help="MCP client selection (default: detected clients)")
    parser.add_argument("--yes", action="store_true", help="accept client selection and skip final confirmation")
    operation = parser.add_mutually_exclusive_group()
    operation.add_argument("--dry-run", action="store_true", help="detect clients without login or writes")
    operation.add_argument("--uninstall", action="store_true", help="undo this Host's Agent configuration writes")
    parser.add_argument("--role", choices=("planner", "interactive-prover"),
                        help="select one MCP role; use with --yes for a session without a terminal "
                             "(macOS: interactive roles only)")
    parser.add_argument("--with-verifier", action="store_true", help="also install an Engine Verifier Worker")
    parser.add_argument("--worker-release", type=Path, help="worker release directory")
    parser.add_argument("--worker-name", help="worker service name")
    parser.add_argument("--worker-role", choices=("draft_verifier", "trusted_verifier"),
                        default="draft_verifier")
    parser.add_argument("--worker-token-file", type=Path, help="private verifier device token")
    args = parser.parse_args()
    if args.action != "install" and (args.clients != "auto" or args.yes or args.dry_run or args.uninstall
                                     or args.role or args.with_verifier or args.worker_release
                                     or args.worker_name or args.worker_token_file):
        parser.error("installer options require the install action")
    if args.uninstall and (args.clients != "auto" or args.role):
        parser.error("--uninstall rolls back the Host independently of --clients and --role")
    try:
        if args.action == "install":
            return install(args.target, clients=args.clients, yes=args.yes, dry_run=args.dry_run,
                           uninstall=args.uninstall, role=args.role.replace("-", "_") if args.role else None,
                           with_verifier=args.with_verifier, worker_release=args.worker_release,
                           worker_name=args.worker_name, worker_role=args.worker_role,
                           worker_token_file=args.worker_token_file)
        return run(Path(args.target), args.action)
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




