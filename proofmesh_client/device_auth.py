"""GitHub device authorization and local device credential lifecycle."""

import base64
import hmac
import json
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote

from . import planner, stdio


def available_roles(grants):
    roles = set(grants)
    if roles & {"planner", "admin"}:
        roles.update(("planner", "prover"))
    return sorted(roles & {"planner", "prover"})


def enrollment_token(setup, role, name):
    context = json.dumps(["proofmesh-device-v1", role, name]).encode()
    mac = hmac.digest(setup.encode(), context, "sha256")
    return "pm_device_" + base64.urlsafe_b64encode(mac).rstrip(b"=").decode()


def _error_detail(exc):
    return stdio._redacted_hint(stdio.error_json(exc))


def authorize(url, roles, *, request):
    try:
        flow = request(
            url,
            "/auth/github/device/start",
            data=json.dumps({"roles": sorted(roles)}).encode(),
        )
    except HTTPError as exc:
        if exc.code in (400, 403):
            detail = _error_detail(exc)
            exc.close()
            if exc.code == 400:
                suffix = f"（{detail}）" if detail else ""
                raise ValueError(
                    f"无法发起设备授权{suffix}，请检查站点配置或升级客户端"
                ) from None
            raise ValueError(
                f"无法发起设备授权：{detail or '当前站点未开放授权或权限不足'}"
            ) from None
        raise
    uri = flow.get("verification_uri") or "https://github.com/login/device"
    minutes = max(1, int(flow["expires_in"]) // 60)
    print(
        f"请打开 {uri} ，输入一次性授权码 {flow['user_code']}"
        f"（约 {minutes} 分钟内有效，等待浏览器确认...）",
        flush=True,
    )
    interval = max(1, int(flow["interval"]))
    until = time.monotonic() + int(flow["expires_in"])
    data = json.dumps({"device_code": flow["device_code"]}).encode()
    while time.monotonic() + interval < until:
        time.sleep(interval)
        try:
            result = request(url, "/auth/github/device/poll", data=data)
        except HTTPError as exc:
            if exc.code == 429:
                exc.close()
                interval += 5
                continue
            if exc.code in (400, 403):
                body = stdio.error_json(exc)
                if exc.code == 403 and (
                    body.get("error") == "no requested role granted"
                    or ("planner" in roles and body.get("error") == planner.COOLDOWN_ERROR)
                ):
                    raise
                detail = _error_detail(exc)
                exc.close()
                if exc.code == 400:
                    suffix = f"（{detail}）" if detail else ""
                    raise ValueError(
                        f"设备授权码已失效或服务端已重启{suffix}，请重新运行登录命令"
                    ) from None
                raise ValueError(f"授权失败：{detail or '授权被拒绝或权限不足'}") from None
            raise
        if result["status"] == "approved":
            return result
        if result["status"] == "slow_down":
            interval += 5
        elif result["status"] != "authorization_pending":
            raise ValueError("授权被拒绝或已过期")
    raise ValueError("授权码已过期，请重试")


def missing_role(url, role, cooldown=None):
    if role == "planner":
        return planner.onboarding_message(url, cooldown)
    return f"{role.title()}，当前账号未获授权。请在 {url}/account 核对角色，或联系管理员授权。"


class CredentialMismatchError(ValueError):
    """Saved token is accepted by Host, but its identity does not match (member, role)."""

    def __init__(self, path, token):
        super().__init__(f"{path} 与当前身份不匹配，请使用 --reauthorize 重新授权")
        self.token = token


def valid_device(url, path, member, role, expired=None, *, request):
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
    # The Verifier keeps its original credential path after an administrator grants Trust.
    granted = set(identity.get("roles") or ())
    if identity.get("role"):
        granted.add(identity["role"])
    promoted = role == "draft_verifier" and "trusted_verifier" in granted
    if (
        identity.get("ok") is not True
        or identity.get("member_id") != member
        or not (role in granted or promoted)
    ):
        raise CredentialMismatchError(path, token)
    return True


def _cached_devices(host, url, roles, valid_device):
    """Reuse credentials only when a single member can be identified safely."""
    members = [p for p in host.iterdir() if p.is_dir() and not p.is_symlink()]
    if len(members) != 1:
        return None, {}
    folder = members[0]
    try:
        member = bytes.fromhex(folder.name).decode()
    except ValueError:
        return None, {}
    if not member:
        return None, {}

    reused = {}
    for role in sorted(roles):
        path = folder / (role + ".token")
        if (path.is_symlink() or path.is_file()) and valid_device(url, path, member, role):
            reused[role] = path
    return member, reused


def _granted_devices(url, account, request_roles, install, cached_member):
    issued = account.get("issued")
    if account.get("device_token_version") == 1:
        raise ValueError("已停止支持 v1 设备激活，请联系管理员升级 Host 以签发设备 PAT 后重新登录")
    if not isinstance(issued, dict) or not issued.keys() <= request_roles:
        raise ValueError("Host 返回的设备授权结果不匹配")
    allowed = set(issued)
    member = account.get("member_id")
    if not member:
        raise ValueError(f"请在 {url}/account 核对成员身份")
    if cached_member is not None and member != cached_member:
        raise ValueError(
            f"当前登录账号 {member} 与本机已有成员 {cached_member} 不一致，请使用 --reauthorize 切换账号"
        )
    for role, device in issued.items():
        if (
            not isinstance(device, dict)
            or device.get("role") != role
            or device.get("member_id") != member
            or not isinstance(device.get("token"), str)
            or not device["token"].startswith("pmt_")
        ):
            raise ValueError("Host 返回的设备凭据不匹配")
    cooldown = account.get("planner_apply_error")
    if not isinstance(cooldown, dict) or cooldown.get("error") != planner.COOLDOWN_ERROR:
        cooldown = None
    for role in sorted(request_roles - allowed):
        notice = missing_role(url, role, cooldown)
        if not install:
            raise ValueError(notice)
        print("已跳过 " + notice)
    return member, issued


def _apply_planner(url, path, host, member, request):
    path = path.expanduser()
    if path.is_symlink() or not path.is_file():
        raise ValueError("请指定普通文件作为 Prover 凭据，不能使用符号链接")
    # Installer-managed credentials encode both identities. In particular,
    # reject another site's file before sending a bearer to the requested URL.
    folder = path.resolve().parent
    if folder.parent.parent == host.parent.resolve():
        if folder.parent != host.resolve():
            raise ValueError("申请凭据属于其他站点，请核对 Host 和 Prover 凭据文件。")
        try:
            owner = bytes.fromhex(folder.name).decode()
        except ValueError:
            raise ValueError("无法识别申请凭据的成员目录") from None
        if not owner or (member is not None and owner != member):
            raise ValueError("申请凭据与本机设备账号不一致，请核对账号。")
        member = owner
    return planner.apply_for_login(url, stdio.read_token_file(path), member, request)


def device_paths(
    args, url, install, roles, *, authorize, valid_device, request, commit_credential_files
):
    """Authorize missing roles and validate the whole response before changing credentials."""
    root = Path.home() / ".config/proofmesh"
    host = root / url.encode().hex()
    if host.is_symlink():
        raise ValueError(f"拒绝使用符号链接 {host}")
    cached_member, reused = None, {}
    if install and not args.reauthorize and host.is_dir():
        cached_member, reused = _cached_devices(host, url, roles, valid_device)
        if cached_member and len(reused) == len(roles):
            print(f"已验证成员 {cached_member} 的现有设备凭据，跳过 GitHub 授权。")
            return reused

    request_roles = roles - reused.keys()
    application = getattr(args, "apply_planner_with", None)
    applicant = None
    if application is not None and "planner" in request_roles:
        if not install and len(roles) == 1 and not args.token_out and (root / "token").exists():
            raise ValueError("已有默认凭据，请用 --token-out 指定新的 Planner 凭据路径后再申请")
        applicant = _apply_planner(url, application, host, cached_member, request)
    try:
        account = authorize(url, request_roles)
    except HTTPError as exc:
        body = stdio.error_json(exc) if exc.code == 403 else {}
        cooldown = body if "planner" in request_roles and body.get("error") == planner.COOLDOWN_ERROR else None
        if body.get("error") == "no requested role granted" or cooldown is not None:
            exc.close()
            notices = [missing_role(url, role, cooldown) for role in sorted(request_roles)]
            if not reused:
                raise ValueError(" ".join(notices)) from None
            for notice in notices:
                print("已跳过 " + notice)
            return reused
        raise

    if applicant is not None and account.get("member_id") != applicant:
        raise ValueError("设备授权与申请账号不一致，未保存新凭据。请在个人中心核对并撤销误签的凭据。")
    member, issued = _granted_devices(
        url, account, request_roles, install, cached_member if reused else None
    )
    roles = set(issued)
    if not roles and not reused:
        raise ValueError("未接入任何身份")

    managed = install or len(roles) > 1
    if managed:
        root = host / member.encode().hex()
        if root.is_symlink():
            raise ValueError(f"拒绝使用符号链接 {root}")
    paths, pending, keep_existing, expired = dict(reused), [], [], {}
    for role in sorted(roles):
        filename = role + ".token" if managed else "token"
        path = (args.token_out or root / filename).expanduser().absolute()
        paths[role] = path
        if path.is_symlink():
            raise ValueError(f"拒绝使用符号链接 {path}")
        if path.exists():
            if not install:
                raise ValueError(f"{path} 已存在，请另选路径")
            try:
                is_valid = valid_device(url, path, member, role, expired)
            except CredentialMismatchError as exc:
                if not args.reauthorize:
                    raise
                # A valid token for another role may still be the user's
                # working credential. Snapshot it for an atomic replacement,
                # but never revoke it as part of this role's reauthorization.
                expired[role] = exc.token
                is_valid = False
            if is_valid:
                keep_existing.append(role)
                continue
        pending.append(role)

    for role in keep_existing:
        extra = issued[role]
        revoke_path = "/api/me/tokens/" + quote(extra["token_id"], safe="") + "/revoke"
        request(url, revoke_path, extra["token"], b"{}")
    if pending:
        commit_credential_files(
            paths, pending, {role: issued[role]["token"] for role in pending}, expired, managed=managed
        )
        if install:
            print(
                f"已通过 GitHub 授权并签发凭据（成员 {member}：{', '.join(pending)}）。",
                flush=True,
            )
    return paths
