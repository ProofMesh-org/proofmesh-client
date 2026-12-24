"""Device flow, shared by scripted setup and explicit login."""

import argparse, base64, hmac, json, os, re
import shlex, shutil, subprocess, sys, time, uuid
from http.client import HTTPException
from pathlib import Path
from pkgutil import get_data
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import Request

from . import __version__, network, stdio
from .util import atomic_write
from .validation import validate_host_url

VERIFIER_DEVICES = {"draft_verifier", "trusted_verifier"}
# Read before --publish renames the zipapp. Keeping a zipfile.Path open
# would lock the temporary archive on Windows and prevent os.replace.
COMPOSE = get_data("proofmesh_client", "installers/compose.yml").decode("utf-8")
AUTO_IMAGE = "ghcr.io/proofmesh-org/proofmesh-verifier:participant-v3"
WATCHTOWER_IMAGE = "ghcr.io/nicholas-fedor/watchtower@sha256:d73802645e00afd97d38318b2405879a1f6b44824f415bc72ffa03c06c8b1d05"
AUTO_NOTICE = "开启自动升级将额外启动受限的 Watchtower 容器并挂载 /var/run/docker.sock（具备等同宿主机 root 级别的 Docker 容器管理权限）；仅按每小时轮询更新当前 Verifier 容器。默认采用固定版本手动升级。"
DEV_AUTO_ERR = "DEV 测试版仅支持固定镜像，不支持启用自动升级"
VERIFIER_NOTICE = "请使用菜单 4 通过 Docker 接入统一验证节点（默认验证草稿，管理员授权后自动接正式 L1）。专用重档位见 https://github.com/ProofMesh-org/ProofMesh-Verifier"
MODES = ("prover", "researcher", "planner", "verifier")
MENU = """你想怎样参与？（可多选）

  1  Prover      领取证明节点，用 Lean 编写并提交证明。任何级别模型可参与
  2  Researcher  参与开放课题的探索，研究思路、寻找反例或提出拆解方案。高级模型可额外勾选
  3  Planner     创建课题、拆分证明任务，审阅并整合成员的成果。需管理员授予 Planner 权限
  4  Verifier    用 Docker 运行统一验证节点（草稿 / 授权后可接正式 L1），需 Docker Compose v2

输入编号，空格分隔。输入 all 全选，回车退出。"""


def available_roles(grants):
    roles = set(grants)
    if roles & {"planner", "admin"}:
        roles.update(("planner", "prover"))
    return sorted(roles & {"planner", "prover"})


def worker_roles(grants):
    r = set(grants)
    out = ({"draft_verifier"} if r & {"admin", "trusted_verifier", "verifier"} else set()) | ({"trusted_verifier"} if "admin" in r else set())
    return sorted(out & VERIFIER_DEVICES)


def enrollment_token(setup, role, name):
    context = json.dumps(["proofmesh-device-v1", role, name]).encode()
    mac = hmac.digest(setup.encode(), context, "sha256")
    return "pm_device_" + base64.urlsafe_b64encode(mac).rstrip(b"=").decode()


def _pollable_path(ep):
    if ep in ("/api/tasks", "/api/dispatch/queue", "/api/cluster/live", "/api/leaderboard", "/api/verifiers", "/api/research/projects", "/api/v4/projects"):
        return True
    if ep.startswith("/api/tasks/"):
        t = ep[11:]
        return bool(t) and not t.startswith("/") and ("/" not in t or (t.count("/") == 1 and t.endswith(("/explorations", "/notes"))))
    if ep.startswith("/api/v4/projects/"):
        p = ep[17:].split("/")
        return all(p) and (len(p) == 1 or (len(p) in (2, 3) and p[1] in ("work", "deliveries", "knowledge")))
    return False


def request(url, path, token=None, data=None):
    headers = {**({"Authorization": "Bearer " + token} if token else {}), **({"Content-Type": "application/json"} if data is not None else {})}
    with stdio.open_query(Request(url + path, data, headers), 30, retryable=data is None and _pollable_path(urlsplit(path).path)) as reply:
        return json.load(reply)


def authorize(url, roles):
    flow = request(url, "/auth/github/device/start", data=json.dumps({"roles": sorted(roles)}).encode())
    uri = flow.get("verification_uri") or "https://github.com/login/device"
    print(f"请打开 {uri} ，输入一次性授权码 {flow['user_code']}（约 {max(1, int(flow['expires_in']) // 60)} 分钟内有效，等待浏览器确认...）", flush=True)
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


def missing_role(url, role):
    return f"{role.title()}，当前账号未获授权。请在 {url}/account 核对角色，或联系管理员授权。"


def login(args):
    validate_host_url(args.url, secure_for="login")
    url = args.url.rstrip("/")
    install = args.install is not None
    modes = set()
    if args.direct: raise ValueError(VERIFIER_NOTICE)
    if install:
        if ".dev" in __version__:
            print(f"[DEV 测试版 {__version__}] 仅用于预发站，使用独立安装目录。")
        print(f"ProofMesh · 加入团队\nHost  {url}\n")
        try:
            modes = select_modes(args.install or input(MENU + "\n> ").split())
            if not modes:
                return
        except EOFError:
            raise ValueError("输入中断，请重新运行或显式传入身份，例如 sh install.sh prover") from None
    mapping = {"researcher": "prover", "verifier": "draft_verifier"}
    roles = {mapping.get(mode, mode) for mode in modes} if install else set(args.role or ["prover"])
    if "trusted_verifier" in roles: raise ValueError(VERIFIER_NOTICE)
    if args.token_out and (install or len(roles) != 1): raise ValueError("--token-out requires one explicit login role")
    if args.token_out and args.token_out.expanduser().exists(): raise ValueError("凭据文件已存在，请指定新的 --token-out 路径")
    if install:
        print("已选  " + "、".join(mode.title() for mode in MODES if mode in modes), flush=True)
        print(f"\n[1/3] 检查环境\n  Python {sys.version.split()[0]} 可用", flush=True)
        net = stdio.configure_network(
            url,
            getattr(args, "proxy", None),
            quiet=False,
            always_probe=not network.is_loopback(url),
        )
        auto = args.auto_upgrade
        if "verifier" in modes:
            if auto is True and _is_dev(): raise ValueError(DEV_AUTO_ERR)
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
        if not source.name.startswith(".client-"): raise ValueError("无法识别安装脚本下载的临时文件")
        os.replace(source, target := source.with_name("client.pyz"))
        sys.argv[0] = str(target)
    return finish_install(url, paths, modes, proxy=net.pinned_arg, auto_upgrade=auto if install else None)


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
    # Menu 4 keeps its original credential path after an administrator grants Trust.
    granted = set(identity.get("roles") or ()) | ({identity["role"]} if identity.get("role") else set())
    promoted = role == "draft_verifier" and "trusted_verifier" in granted
    if identity.get("ok") is not True or identity.get("member_id") != member or not (role in granted or promoted):
        raise ValueError(f"{path} 与当前身份不匹配")
    return True


def device_paths(args, url, install, roles):
    root = Path.home() / ".config/proofmesh"
    host = root / url.encode().hex()
    if host.is_symlink():
        raise ValueError(f"拒绝使用符号链接 {host}")
    cached_member, reused = None, {}
    if install and not args.reauthorize and host.is_dir():
        members = [p for p in host.iterdir() if p.is_dir() and not p.is_symlink()]
        if len(members) == 1:
            folder = members[0]
            try:
                cached_member = bytes.fromhex(folder.name).decode()
            except ValueError:
                cached_member = None
            if cached_member:
                reused = {role: p for role in sorted(roles)
                          if (p := folder / (role + ".token")).is_file()
                          and valid_device(url, p, cached_member, role)}
                if len(reused) == len(roles):
                    print(f"已验证成员 {cached_member} 的现有设备凭据，跳过 GitHub 授权。")
                    return reused
    request_roles = roles - reused.keys() if reused else roles
    try:
        account = authorize(url, request_roles)
    except HTTPError as exc:
        if exc.code == 403 and stdio.error_json(exc).get("error") == "no requested role granted":
            exc.close()
            if not reused:
                raise ValueError(missing_role(url, "、".join(sorted(request_roles)))) from None
            for role in sorted(request_roles):
                print("已跳过 " + missing_role(url, role))
            return reused
        raise
    issued = account.get("issued")
    if account.get("device_token_version") == 1:
        raise ValueError("已停止支持 v1 设备激活，请联系管理员升级 Host 以签发设备 PAT 后重新登录")
    if not isinstance(issued, dict) or not issued.keys() <= request_roles:
        raise ValueError("Host 返回的设备授权结果不匹配")
    allowed = set(issued)
    member = account.get("member_id")
    if not member:
        raise ValueError(f"请在 {url}/account 核对成员身份")
    if reused and member != cached_member:
        raise ValueError(f"当前登录账号 {member} 与本机已有成员 {cached_member} 不一致，请使用 --reauthorize 切换账号")
    for role in sorted(request_roles - allowed):
        if not install:
            raise ValueError(missing_role(url, role))
        print("已跳过 " + missing_role(url, role))
    roles = request_roles & allowed
    if not roles and not reused:
        raise ValueError("未接入任何身份")
    if install or len(roles) > 1:
        root = host / member.encode().hex()
        if root.is_symlink():
            raise ValueError(f"拒绝使用符号链接 {root}")
    paths, pending, expired = dict(reused), [], {}
    for role in sorted(roles):
        filename = role + ".token" if install or len(roles) > 1 else "token"
        path = (args.token_out or root / filename).expanduser().absolute()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        paths[role] = path
        if path.is_symlink() or (path.exists() and not install):
            raise ValueError(f"{path} 已存在，请另选路径")
        if path.exists() and valid_device(url, path, member, role, expired):
            extra = issued[role]
            request(url, "/api/me/tokens/" + quote(extra["token_id"], safe="") + "/revoke", extra["token"], b"{}")
            continue
        pending.append(role)
    if pending:
        for role in pending:
            device = issued[role]
            if (device["role"] != role or device.get("member_id") != member
                    or not device["token"].startswith("pmt_")):
                raise ValueError("Host 返回的设备凭据不匹配")
        for role in pending:
            try:
                if role in expired and stdio.read_token_file(paths[role]) != expired[role]:
                    raise ValueError("凭据文件已变化，请重新运行安装脚本")
                atomic_write(paths[role], issued[role]["token"] + "\n", replace=role in expired)
            except OSError as exc:
                raise ValueError(f"设备已授权但无法写入 {paths[role]}，请核对设备并重新授权") from exc
        if install: print(f"已通过 GitHub 授权并签发凭据（成员 {member}：{', '.join(pending)}）。", flush=True)
    return paths


def client_command():
    client = Path(sys.argv[0]).absolute()
    return [sys.executable, "-I", str(client)] if client.suffix == ".pyz" else ["proofmesh-client"]


def show_config(url, role, path, proxy=None):
    name = "proofmesh-planner" if role == "planner" else "proofmesh"
    if ".dev" in __version__:
        name += "-dev"
    command, *argv = client_command()
    argv += ["mcp", "--url", url + "/mcp"]
    if proxy:
        argv += ["--proxy", proxy]
    argv += ["--token-file", str(path)]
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


def finish_install(url, paths, modes, proxy=None, auto_upgrade=None):
    failed = False
    agents = {role: path for role, path in paths.items() if role not in VERIFIER_DEVICES}
    for role, path in agents.items():
        try:
            for idx, method in enumerate(("initialize", "tools/list"), 1):
                message = {"jsonrpc": "2.0", "id": idx, "method": method, "params": {}}
                reply, _ = stdio.remote(url + "/mcp", stdio.read_token_file(path), message, timeout=30)
                if not reply or "result" not in reply:
                    raise ValueError(method)
            _ = {tool["name"] for tool in reply["result"]["tools"]}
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
        install_verifier(url, paths["draft_verifier"], **({} if auto_upgrade is None else {"auto_upgrade": auto_upgrade}))
    return int(failed)


def _draft_enroll(url, token=None):
    try:
        return request(url, "/v1/draft/enroll", token, b"{}")
    except HTTPError as exc:
        exc.close()
        if token is None and exc.code == 401: return None
        if exc.code in (404, 405, 502, 503): raise ValueError(f"当前站点尚未启用独立草稿验证服务（HTTP {exc.code}）") from None
        raise


def preflight_verifier(url):
    if not url.startswith("https://"): raise ValueError("安装 Verifier 需要 HTTPS 站点")
    if not shutil.which("docker"): raise ValueError("未找到 docker，请先安装 Docker 和 Docker Compose v2（>= 2.17）")
    try:
        ver = subprocess.run(["docker", "compose", "version", "--short"], capture_output=True, text=True, timeout=10)
        m = re.search(r"(\d+)\.(\d+)(?:\.\d+)?", ver.stdout or ver.stderr) if ver.returncode == 0 else None
        if not m or (int(m.group(1)), int(m.group(2))) < (2, 17):
            raise ValueError("需要 Docker Compose v2（>= 2.17），请安装或升级 docker-compose-plugin")
        info = subprocess.run(["docker", "info"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("Docker 环境检查失败，请确认 Docker 已启动并可访问") from exc
    if info.returncode != 0:
        raise ValueError("当前用户无权访问 Docker，请执行 sudo usermod -aG docker $USER 后重新登录"
                         if "permission denied" in (info.stderr + info.stdout).lower() else "Docker 守护进程未启动，请先启动 Docker Desktop 或 dockerd")
    _draft_enroll(url)
    print(f"  Docker Compose v{m.group(0)} 可用")


def _base_image():
    return next((l.split()[1] for l in COMPOSE.splitlines() if l.strip().startswith("image:")), "")


def _is_dev(image=None):
    return ".dev" in __version__ or "participant-v3-dev-" in (image or _base_image())


def _can_bind_secret(image, path):
    try:
        return subprocess.run(
            ["docker", "run", "--rm", "--network=none", "--cap-drop=ALL", "--security-opt=no-new-privileges:true",
             "--mount", f"type=bind,source={path},target=/run/secrets/draft_pat,readonly",
             "--entrypoint", "/bin/sh", image, "-c", "test -r /run/secrets/draft_pat"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _write_secret_volume(image, vol, token):
    cmd = 'umask 077 && tmp=$(mktemp /secret/.pat.XXXXXX) && cat >"$tmp" && chown 1000:1000 "$tmp" && chmod 0400 "$tmp" && mv -f "$tmp" /secret/draft_pat'
    try:
        subprocess.run(
            ["docker", "run", "--rm", "-i", "--network=none", "--user", "0:0", "-v", f"{vol}:/secret",
             "--entrypoint", "/bin/sh", image, "-c", cmd],
            input=token + "\n", text=True, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("写入 Verifier 凭据卷失败，请检查 Docker 状态后重试。") from exc


def install_verifier(url, path, *, auto_upgrade=None):
    if not url.startswith("https://"): raise ValueError("安装 Verifier 需要 HTTPS 站点")
    pinned = _base_image()
    if auto_upgrade is True and _is_dev(pinned): raise ValueError(DEV_AUTO_ERR)
    token = stdio.read_token_file(path)
    enroll = _draft_enroll(url, token)
    if enroll.get("quarantined") is True: raise ValueError("该验证节点已被熔断隔离，请联系管理员核查后再试。")
    worker = enroll.get("worker_alias")
    if not worker: raise ValueError("当前站点尚未升级至统一验证协议，已保留现有 Verifier 容器；请待站点升级后再重装。")
    if not isinstance(worker, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", worker): raise ValueError("无效的验证节点编号")
    print(f"已确认验证节点注册（{worker[:18]}），正在准备容器...", flush=True)
    project = "pm-draft-" + uuid.uuid5(uuid.NAMESPACE_URL, str(path.absolute())).hex
    compose, overlay, auto_file, meta_file = (path.with_name(n) for n in ("participant.yml", "participant.override.yml", "participant.auto-upgrade.yml", "participant.json"))
    existing = (not _is_dev(pinned)) and auto_file.exists()
    if auto_upgrade is None and not _is_dev(pinned) and sys.stdin.isatty():
        if not existing: print(AUTO_NOTICE, flush=True)
        q = "当前已启用自动升级（Watchtower 挂载 /var/run/docker.sock）。继续保持自动升级？[Y/n]: " if existing else "是否启用自动升级？[y/N] "
        try: ans = input(q).strip().lower()
        except EOFError: ans = ""
        auto = (ans not in ("n", "no")) if existing else (ans in ("y", "yes"))
    else:
        auto = existing if auto_upgrade is None else bool(auto_upgrade)
        if auto: print(AUTO_NOTICE, flush=True)
    drop = ("PM_VERIFY_URL:", "PM_VERIFY_WORKER_TOKEN:", "PM_VERIFY_WORKER_ID:")
    atomic_write(compose, "".join(l for l in COMPOSE.splitlines(True) if not l.lstrip().startswith(drop)))
    env = {k: v for k, v in os.environ.items() if not k.startswith(("COMPOSE_", "PM_VERIFY_", "PROOFMESH_", "PM_DRAFT_"))}
    env["COMPOSE_DISABLE_ENV_FILE"] = "1"
    wt_lbl = {"com.centurylinklabs.watchtower.enable": "false", "com.centurylinklabs.watchtower.scope": project}
    if auto:
        atomic_write(auto_file, json.dumps({"services": {
            "verifier": {"image": AUTO_IMAGE, "labels": {**wt_lbl, "com.centurylinklabs.watchtower.enable": "true"}},
            "watchtower": {"image": WATCHTOWER_IMAGE, "restart": "unless-stopped",
                           "volumes": ["/var/run/docker.sock:/var/run/docker.sock"],
                           "environment": {"WATCHTOWER_LABEL_ENABLE": "true", "WATCHTOWER_SCOPE": project,
                                           "WATCHTOWER_POLL_INTERVAL": "3600", "WATCHTOWER_TIMEOUT": "780s", "WATCHTOWER_CLEANUP": "true"},
                           "labels": wt_lbl}}}))
    elif auto_file.exists():
        rm_f = ["-f", str(compose)] + (["-f", str(overlay)] if overlay.exists() else []) + ["-f", str(auto_file)]
        try: subprocess.run(["docker", "compose", "-p", project, *rm_f, "rm", "-sf", "watchtower"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError): pass
        auto_file.unlink(missing_ok=True)
    target = AUTO_IMAGE if auto else pinned
    try: cached = not auto and bool(pinned) and subprocess.run(["docker", "image", "inspect", pinned], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
    except OSError: cached = False
    if not cached:
        print("正在拉取 Verifier 镜像（首次含 Lean + Mathlib 约数 GB）...", flush=True)
        pull = ["docker", "compose", "-p", project, "-f", str(compose)] + (["-f", str(auto_file)] if auto else []) + ["pull"]
        try: subprocess.run(pull, env=env, check=True)
        except (OSError, subprocess.CalledProcessError) as exc: raise ValueError("拉取 Verifier 镜像失败，请检查网络或镜像源，凭据已保留，可直接重试。") from exc
    token_file = path.resolve()
    use_file = _can_bind_secret(target, token_file)
    if not use_file: _write_secret_volume(target, f"{project}_pm_draft_pat", token)
    verifier = {"environment": {"PM_VERIFY_URL": url, "PM_VERIFY_WORKER_ID": worker,
                                "PM_VERIFY_WORKER_TOKEN_FILE": "/run/secrets/draft_pat", "PM_VERIFY_HEARTBEAT_FILE": "/tmp/participant-ready"},
                "stop_grace_period": "780s", "ulimits": {"core": {"soft": 0, "hard": 0}},
                "healthcheck": {"interval": "5s", "start_period": "180s"}, "labels": wt_lbl}
    if use_file:
        verifier["secrets"] = ["draft_pat"]
        ov = {"services": {"verifier": verifier}, "secrets": {"draft_pat": {"file": str(token_file)}}}
    else:
        verifier["volumes"] = [{"type": "volume", "source": "pm_draft_pat", "target": "/run/secrets", "read_only": True}]
        ov = {"services": {"verifier": verifier}, "volumes": {"pm_draft_pat": {"name": f"{project}_pm_draft_pat", "external": True}}}
    atomic_write(overlay, json.dumps(ov))
    files = [str(compose), str(overlay)] + ([str(auto_file)] if auto else [])
    atomic_write(meta_file, json.dumps({"schema": 1, "url": url, "worker_id": worker, "project": project,
                                        "auto_upgrade": auto, "image": target, "secret_mode": "file" if use_file else "volume", "compose_files": files}))
    dc = ["docker", "compose", "-p", project] + [x for f in files for x in ("-f", f)]
    print("正在启动/重建容器（如已有运行中任务将优雅等待完成，最长约 13 分钟）并执行 Lean 自检...", flush=True)
    try:
        subprocess.run(dc + ["up", "-d", "--force-recreate", "--remove-orphans", "--wait", "--wait-timeout", "360"], env=env, check=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        try:
            logs = subprocess.run(dc + ["logs", "--no-color", "--tail", "15"], env=env, capture_output=True, text=True, timeout=10)
            out = ((logs.stdout or "") + (logs.stderr or "")).replace(token, "[REDACTED]").strip()
            if out: print(out, file=sys.stderr)
        except (OSError, subprocess.SubprocessError): pass
        raise ValueError("Verifier 未就绪，请检查 Docker 日志和网络，凭据已保留，可直接重试。") from exc
    for attempt in range(10):
        status = _draft_enroll(url, token)
        if status.get("quarantined") is True: raise ValueError("验证节点未通过安全自检并已被隔离，请检查本地镜像完整性。")
        if status.get("ready") is True: break
        if attempt < 9: time.sleep(3)
    else: raise ValueError("验证服务尚未确认 Lean 自检，请稍后重试。")
    base = (subprocess.list2cmdline if os.name == "nt" else shlex.join)(dc)
    mode_txt = "自动升级" if auto else "固定版本"
    print(f"Verifier 已通过 Lean 自检，在后台等待任务（模式：{mode_txt}）。\n  状态: {base} ps\n  日志: {base} logs -f\n  重建: {base} up -d --force-recreate\n  停止: {base} down")


def add_login(commands):
    parser = commands.add_parser("login", allow_abbrev=False, help="authorize a device via GitHub")
    parser.add_argument("--url", required=True)
    parser.add_argument("--name", default="v3-" + uuid.uuid4().hex[:12])
    parser.add_argument("--token-out", type=Path)
    parser.add_argument("--reauthorize", action="store_true", help="sign in again to switch GitHub accounts")
    parser.add_argument("--proxy", default=None, help="network proxy mode: auto, direct, system, or http(s)://host:port")
    parser.add_argument("--direct", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--publish", action="store_true", help=argparse.SUPPRESS)
    roles = parser.add_mutually_exclusive_group()
    roles.add_argument("--role", action="append", choices=["prover", "planner", *sorted(VERIFIER_DEVICES)])
    roles.add_argument("--install", nargs="*", help="install roles: prover researcher planner verifier, or all")
    up = parser.add_mutually_exclusive_group()
    up.add_argument("--auto-upgrade", dest="auto_upgrade", action="store_true", default=None, help="opt in to hourly Watchtower auto-upgrades")
    up.add_argument("--no-auto-upgrade", dest="auto_upgrade", action="store_false", help="disable auto-upgrade and pin the verifier image")
    parser.set_defaults(run=login)
