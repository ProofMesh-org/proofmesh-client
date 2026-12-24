"""Transactional Docker Compose installer for the participant Verifier service.

Organized into three layers:
1. Pure config rendering and auto-upgrade mode resolution (no I/O side effects).
2. Secret binding probe and Mode B named-volume atomic write/snapshot/restore.
3. Staged transaction execution, fail-closed Watchtower shutdown, and rollback.
"""

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from pkgutil import get_data

from . import __version__, stdio
from .util import atomic_write, restore_file, snapshot_file

# Read before --publish renames the zipapp. Keeping a zipfile.Path open
# would lock the temporary archive on Windows and prevent os.replace.
COMPOSE = get_data("proofmesh_client", "installers/compose.yml").decode("utf-8")
AUTO_IMAGE = "ghcr.io/proofmesh-org/proofmesh-verifier:participant-v3"
WATCHTOWER_IMAGE = (
    "ghcr.io/nicholas-fedor/watchtower"
    "@sha256:d73802645e00afd97d38318b2405879a1f6b44824f415bc72ffa03c06c8b1d05"
)
AUTO_NOTICE = (
    "开启自动升级将额外启动受限的 Watchtower 容器并挂载 /var/run/docker.sock"
    "（具备等同宿主机 root 级别的 Docker 容器管理权限）；"
    "仅按每小时轮询更新当前 Verifier 容器。默认采用固定版本手动升级。"
)
DEV_AUTO_ERR = "DEV 测试版仅支持固定镜像，不支持启用自动升级"
WATCHTOWER_ENABLE_LABEL = "com.centurylinklabs.watchtower.enable"
WATCHTOWER_SCOPE_LABEL = "com.centurylinklabs.watchtower.scope"
DRAIN_GRACE_SECS = 780
WAIT_READY_SECS = 360
UP_TIMEOUT_SECS = DRAIN_GRACE_SECS + WAIT_READY_SECS + 60
DOWN_TIMEOUT_SECS = DRAIN_GRACE_SECS + 60

_DROPPED_BASE_ENV_PREFIXES = (
    "PM_VERIFY_URL:",
    "PM_VERIFY_WORKER_TOKEN:",
    "PM_VERIFY_WORKER_ID:",
)
_OCTAL_MODE_RE = re.compile(r"^[0-7]{3,4}$")
_OWNER_RE = re.compile(r"^\d+:\d+$")
_SNAP_HEADER_RE = re.compile(r"^([0-7]{3,4}):(\d+):(\d+)$")
_WORKER_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_PAT_RE = re.compile(r"pmt_[A-Za-z0-9_-]+")
_IMAGE_ID_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_CONTAINER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_STRIPPED_ENV_PREFIXES = ("COMPOSE_", "PM_VERIFY_", "PROOFMESH_", "PM_DRAFT_")


# ---------------------------------------------------------------------------
# Layer 1: Pure config rendering and decision helpers
# ---------------------------------------------------------------------------


def base_image(compose_text=COMPOSE):
    """Extract the first image reference from a Compose YAML template."""
    for line in compose_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("image:"):
            parts = stripped.split(None, 1)
            if len(parts) == 2:
                return parts[1].strip()
    return ""


def is_dev_build(version=__version__, image=None, *, compose_text=None):
    """Return True for dev client versions or dev-tagged Verifier images."""
    target_image = image or base_image(COMPOSE if compose_text is None else compose_text)
    return ".dev" in (version or "") or "participant-v3-dev-" in target_image


def project_name(token_path):
    """Derive a stable Docker Compose project name for a credential path."""
    digest = uuid.uuid5(uuid.NAMESPACE_URL, str(Path(token_path).absolute())).hex
    return "pm-draft-" + digest


def resolve_auto_upgrade_mode(
    requested,
    *,
    existing_auto,
    is_dev,
    is_tty,
    prompt_fn=input,
    notice_fn=None,
):
    """Resolve whether Watchtower auto-upgrade should be enabled."""
    if requested is True and is_dev:
        raise ValueError(DEV_AUTO_ERR)
    if requested is None and not is_dev and is_tty:
        if existing_auto:
            prompt = (
                "当前已启用自动升级（Watchtower 挂载 /var/run/docker.sock）。"
                "继续保持自动升级？[Y/n]: "
            )
        else:
            if notice_fn:
                notice_fn(AUTO_NOTICE)
            prompt = "是否启用自动升级？[y/N] "
        try:
            answer = prompt_fn(prompt).strip().lower()
        except EOFError:
            answer = ""
        if existing_auto:
            return answer not in ("n", "no")
        return answer in ("y", "yes")
    if requested is None:
        auto = False if is_dev else bool(existing_auto)
    else:
        auto = bool(requested)
    if auto and notice_fn:
        notice_fn(AUTO_NOTICE)
    return auto


def render_base_compose(compose_text=COMPOSE):
    """Drop legacy env-injected keys while preserving the rest of compose.yml."""
    kept = []
    for line in compose_text.splitlines(True):
        if not line.lstrip().startswith(_DROPPED_BASE_ENV_PREFIXES):
            kept.append(line)
    return "".join(kept)


def build_override_config(url, worker_id, project, *, token_file, use_file):
    """Build the Compose override dict for Mode A (file secret) or Mode B (volume)."""
    labels = {
        WATCHTOWER_ENABLE_LABEL: "false",
        WATCHTOWER_SCOPE_LABEL: project,
    }
    verifier = {
        "environment": {
            "PM_VERIFY_URL": url,
            "PM_VERIFY_WORKER_ID": worker_id,
            "PM_VERIFY_WORKER_TOKEN_FILE": "/run/secrets/draft_pat",
            "PM_VERIFY_HEARTBEAT_FILE": "/tmp/participant-ready",
        },
        "stop_grace_period": f"{DRAIN_GRACE_SECS}s",
        "ulimits": {"core": {"soft": 0, "hard": 0}},
        "healthcheck": {"interval": "5s", "start_period": "180s"},
        "labels": labels,
    }
    if use_file:
        verifier["secrets"] = ["draft_pat"]
        return {
            "services": {"verifier": verifier},
            "secrets": {"draft_pat": {"file": str(token_file)}},
        }
    verifier["volumes"] = [
        {
            "type": "volume",
            "source": "pm_draft_pat",
            "target": "/run/secrets",
            "read_only": True,
        }
    ]
    return {
        "services": {"verifier": verifier},
        "volumes": {
            "pm_draft_pat": {
                "name": f"{project}_pm_draft_pat",
                "external": True,
            }
        },
    }


def build_auto_upgrade_config(
    project,
    *,
    auto_image=AUTO_IMAGE,
    watchtower_image=WATCHTOWER_IMAGE,
):
    """Build the scoped Watchtower Compose overlay dict."""
    base_labels = {
        WATCHTOWER_ENABLE_LABEL: "false",
        WATCHTOWER_SCOPE_LABEL: project,
    }
    verifier_labels = dict(base_labels)
    verifier_labels[WATCHTOWER_ENABLE_LABEL] = "true"
    return {
        "services": {
            "verifier": {
                "image": auto_image,
                "labels": verifier_labels,
            },
            "watchtower": {
                "image": watchtower_image,
                "restart": "unless-stopped",
                "volumes": ["/var/run/docker.sock:/var/run/docker.sock"],
                "environment": {
                    "WATCHTOWER_LABEL_ENABLE": "true",
                    "WATCHTOWER_SCOPE": project,
                    "WATCHTOWER_POLL_INTERVAL": "3600",
                    "WATCHTOWER_TIMEOUT": f"{DRAIN_GRACE_SECS}s",
                    "WATCHTOWER_CLEANUP": "true",
                },
                "labels": base_labels,
            },
        }
    }


def build_metadata(
    url,
    worker_id,
    project,
    *,
    auto_upgrade,
    image,
    use_file,
    compose_files,
):
    """Build the participant.json metadata record (never contains secrets)."""
    return {
        "schema": 1,
        "url": url,
        "worker_id": worker_id,
        "project": project,
        "auto_upgrade": bool(auto_upgrade),
        "image": image,
        "secret_mode": "file" if use_file else "volume",
        "compose_files": [str(f) for f in compose_files],
    }


def _format_cmd(argv, *, is_windows=None):
    windows = (os.name == "nt") if is_windows is None else is_windows
    return (subprocess.list2cmdline if windows else shlex.join)(argv)


def format_maintenance_commands(dc, *, auto_upgrade, is_windows=None):
    """Render post-install status and maintenance commands."""
    base = _format_cmd(dc, is_windows=is_windows)
    mode_txt = "自动升级" if auto_upgrade else "固定版本"
    return (
        f"Verifier 已通过 Lean 自检，在后台等待任务（模式：{mode_txt}）。\n"
        f"  状态: {base} ps\n"
        f"  日志: {base} logs -f\n"
        f"  重建: {base} up -d --force-recreate\n"
        f"  停止: {base} down"
    )


# ---------------------------------------------------------------------------
# Layer 2: Secret binding probe and Mode B named-volume management
# ---------------------------------------------------------------------------


def _can_bind_secret(image, token_file):
    """Check whether the container user can read a read-only bind-mounted token file."""
    cmd = [
        "docker",
        "run",
        "--rm",
        "--network=none",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
        "--mount",
        f"type=bind,source={token_file},target=/run/secrets/draft_pat,readonly",
        "--entrypoint",
        "/bin/sh",
        image,
        "-c",
        "test -r /run/secrets/draft_pat",
    ]
    try:
        result = subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
        )
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _write_secret_volume(
    image,
    vol_name,
    token,
    *,
    snapshot=False,
    mode="0400",
    owner="1000:1000",
):
    """Atomically write /secret/draft_pat inside a named Docker volume via stdin.

    When snapshot=True, reads and emits the existing file's metadata and raw
    bytes before executing `mv -f`; if reading the previous secret fails, the
    helper exits non-zero without replacing /secret/draft_pat.
    """
    if not _OCTAL_MODE_RE.fullmatch(mode):
        raise ValueError("无效的凭据权限模式")
    if not _OWNER_RE.fullmatch(owner):
        raise ValueError("无效的凭据属主格式")

    payload = token if isinstance(token, bytes) else (token + "\n").encode("utf-8")
    if snapshot:
        script = (
            "umask 077 && tmp=$(mktemp /secret/.pat.XXXXXX) && "
            "trap 'rm -f \"$tmp\"' EXIT && "
            f'cat >"$tmp" && chown {owner} "$tmp" && chmod {mode} "$tmp" && '
            "{ if [ -f /secret/draft_pat ]; then "
            "stat -c '%a:%u:%g' /secret/draft_pat && cat /secret/draft_pat || exit 1; "
            "fi; } && "
            'mv -f "$tmp" /secret/draft_pat'
        )
    else:
        script = (
            "umask 077 && tmp=$(mktemp /secret/.pat.XXXXXX) && "
            "trap 'rm -f \"$tmp\"' EXIT && "
            f'cat >"$tmp" && chown {owner} "$tmp" && chmod {mode} "$tmp" && '
            'mv -f "$tmp" /secret/draft_pat'
        )

    cmd = [
        "docker",
        "run",
        "--rm",
        "-i",
        "--network=none",
        "--user",
        "0:0",
        "-v",
        f"{vol_name}:/secret",
        "--entrypoint",
        "/bin/sh",
        image,
        "-c",
        script,
    ]
    res = subprocess.run(
        cmd,
        input=payload,
        check=True,
        stdout=subprocess.PIPE if snapshot else subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=30,
    )
    if not snapshot:
        return None

    raw = res.stdout
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    elif raw is None:
        raw = b""
    if not raw:
        return None

    header, sep, old_bytes = raw.partition(b"\n")
    if not sep:
        raise ValueError("读取 Verifier 旧凭据快照失败，请检查 Docker 卷状态后重试。")
    try:
        header_text = header.decode("ascii")
    except UnicodeDecodeError as exc:
        raise ValueError("读取 Verifier 旧凭据快照失败，请检查 Docker 卷状态后重试。") from exc
    match = _SNAP_HEADER_RE.fullmatch(header_text)
    if not match:
        raise ValueError("读取 Verifier 旧凭据快照失败，请检查 Docker 卷状态后重试。")
    old_mode, uid, gid = match.groups()
    return (old_bytes, old_mode, f"{uid}:{gid}")


def _restore_secret_volume(image, vol_name, snap):
    """Restore /secret/draft_pat inside a named Docker volume from a snapshot."""
    if snap is None:
        return True
    old_bytes, old_mode, old_owner = snap
    try:
        _write_secret_volume(
            image,
            vol_name,
            old_bytes,
            snapshot=False,
            mode=old_mode,
            owner=old_owner,
        )
        return True
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


# ---------------------------------------------------------------------------
# Layer 3: Transaction execution, Watchtower shutdown, and rollback
# ---------------------------------------------------------------------------


def check_docker():
    """Verify Compose and daemon access before device authorization."""
    if not shutil.which("docker"):
        raise ValueError("未找到 docker，请先安装 Docker 和 Docker Compose v2（>= 2.17）")
    try:
        ver = subprocess.run(
            ["docker", "compose", "version", "--short"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        output = (ver.stdout or ver.stderr) if ver.returncode == 0 else ""
        match = re.search(r"(\d+)\.(\d+)(?:\.\d+)?", output)
        if not match or (int(match.group(1)), int(match.group(2))) < (2, 17):
            raise ValueError("需要 Docker Compose v2（>= 2.17），请安装或升级 docker-compose-plugin")
        info = subprocess.run(["docker", "info"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("Docker 环境检查失败，请确认 Docker 已启动并可访问") from exc
    if info.returncode != 0:
        if "permission denied" in (info.stderr + info.stdout).lower():
            raise ValueError("当前用户无权访问 Docker，请执行 sudo usermod -aG docker $USER 后重新登录")
        raise ValueError("Docker 守护进程未启动，请先启动 Docker Desktop 或 dockerd")
    return match.group(0)


def _compose_cmd(project, files):
    cmd = ["docker", "compose", "-p", project]
    for path in files:
        cmd.extend(("-f", str(path)))
    return cmd


def _clean_compose_env():
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(_STRIPPED_ENV_PREFIXES)
    }
    env["COMPOSE_DISABLE_ENV_FILE"] = "1"
    return env


def _parse_meta(snap):
    if snap is None:
        return {}
    try:
        data = json.loads(snap[0].decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {}


def _config_write(fn, *args, **kwargs):
    """Execute a local config write and wrap OSError as a descriptive ValueError."""
    try:
        return fn(*args, **kwargs)
    except OSError as exc:
        raise ValueError(f"写入 Verifier 配置文件失败：{exc}") from exc


def _redact_logs(dc, env, token):
    """Fetch recent container logs with current and pattern-matched PATs redacted."""
    try:
        logs = subprocess.run(
            dc + ["logs", "--no-color", "--tail", "15"],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    output = (logs.stdout or "") + (logs.stderr or "")
    if token:
        output = output.replace(token, "[REDACTED]")
    return _PAT_RE.sub("[REDACTED]", output).strip()


def _inspect_running_image_id(dc, env):
    """Return the immutable sha256 image ID of the existing verifier container, or None."""
    try:
        ps = subprocess.run(
            dc + ["ps", "-a", "-q", "verifier"],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if ps.returncode != 0:
        return None
    cids = [line.strip() for line in (ps.stdout or "").splitlines() if line.strip()]
    if not cids or not _CONTAINER_ID_RE.fullmatch(cids[0]):
        return None
    try:
        insp = subprocess.run(
            ["docker", "inspect", "--format", "{{.Image}}", cids[0]],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if insp.returncode != 0:
        return None
    image_id = (insp.stdout or "").strip()
    return image_id if _IMAGE_ID_RE.fullmatch(image_id) else None


def _stop_watchtower_safely(project, rm_files, env):
    """Stop and remove Watchtower, failing closed if absence cannot be verified."""
    rm_dc = _compose_cmd(project, rm_files)
    try:
        result = subprocess.run(
            rm_dc + ["rm", "-sf", "watchtower"],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=60,
        )
        rm_ok = result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        rm_ok = False
    if rm_ok:
        return

    confirmed_absent = False
    try:
        ps = subprocess.run(
            rm_dc + ["ps", "-a", "-q", "watchtower"],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        confirmed_absent = ps.returncode == 0 and not (ps.stdout or "").strip()
    except (OSError, subprocess.SubprocessError):
        confirmed_absent = False
    if not confirmed_absent:
        raise ValueError(
            "未能确认停用旧 Watchtower 更新器，已保留自动升级配置以便重试，"
            "请检查 Docker 状态后重新执行 --no-auto-upgrade。"
        )


def _compose_up(dc, env, **kwargs):
    """Use the same recreation and readiness limits for install and rollback."""
    return subprocess.run(
        dc
        + [
            "up",
            "-d",
            "--force-recreate",
            "--remove-orphans",
            "--wait",
            "--wait-timeout",
            str(WAIT_READY_SECS),
        ],
        env=env,
        timeout=UP_TIMEOUT_SECS,
        **kwargs,
    )


def _ensure_image(project, pull_files, env, *, pinned, auto):
    """Pull the selected Verifier image unless the pinned image is cached."""
    if not auto and pinned:
        try:
            result = subprocess.run(
                ["docker", "image", "inspect", pinned],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
            )
            if result.returncode == 0:
                return
        except (OSError, subprocess.SubprocessError):
            pass  # A failed cache probe still allows a pull.

    print("正在拉取 Verifier 镜像（首次含 Lean + Mathlib 约数 GB）...", flush=True)
    pull_cmd = _compose_cmd(project, pull_files) + ["pull"]
    try:
        subprocess.run(pull_cmd, env=env, check=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ValueError(
            "拉取 Verifier 镜像失败，请检查网络或镜像源，凭据已保留，可直接重试。"
        ) from exc


def _legacy_rollback_env(env, snaps, compose, overlay, url, worker, token):
    """Inject pre-#1143 env vars in memory only when rolling back a legacy config."""
    overlay_bytes = snaps[overlay][0] if snaps[overlay] is not None else b""
    compose_bytes = snaps[compose][0] if snaps[compose] is not None else b""
    if b"PM_DRAFT_PAT" not in overlay_bytes and b"${PM_VERIFY_URL:?" not in compose_bytes:
        return env
    rb_env = dict(env)
    rb_env["PM_VERIFY_URL"] = url
    rb_env["PM_VERIFY_WORKER_ID"] = worker
    rb_env["PM_DRAFT_PAT"] = token
    rb_env["PM_VERIFY_HEARTBEAT_FILE"] = "/tmp/participant-ready"
    return rb_env


def _rollback_verifier(
    *,
    has_prev,
    project,
    prev_files,
    cand_pairs,
    rb_override,
    snaps,
    compose,
    overlay,
    prev_used_vol,
    prev_image,
    prev_running_image_id,
    target,
    vol_name,
    vol_mutated,
    vol_snap,
    container_touched,
    commit_started,
    env,
    url,
    worker,
    token,
):
    """Clean up a failed first install or safely roll back a failed reinstall."""
    if not has_prev:
        if container_touched:
            cleanup_files = []
            for cand, final in cand_pairs:
                if cand.exists():
                    cleanup_files.append(cand)
                elif commit_started and final.exists():
                    cleanup_files.append(final)
            if len(cleanup_files) == len(cand_pairs):
                down_cmd = _compose_cmd(project, cleanup_files) + [
                    "down",
                    "--remove-orphans",
                ]
            else:
                down_cmd = [
                    "docker",
                    "compose",
                    "-p",
                    project,
                    "down",
                    "--remove-orphans",
                ]
            try:
                down_res = subprocess.run(
                    down_cmd,
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=DOWN_TIMEOUT_SECS,
                )
                down_ok = down_res.returncode == 0
            except (OSError, subprocess.SubprocessError):
                down_ok = False
        else:
            down_ok = True

        if commit_started:
            failed_files = [p for p, s in snaps.items() if not restore_file(p, s)]
            files_ok = not failed_files
        else:
            failed_files = []
            files_ok = True

        if down_ok and files_ok:
            return ("cleaned", "")

        manual_down = _format_cmd(
            ["docker", "compose", "-p", project, "down", "--remove-orphans"]
        )
        fallback_ps = _format_cmd(
            [
                "docker",
                "ps",
                "-a",
                "--filter",
                f"label=com.docker.compose.project={project}",
                "-q",
            ]
        )
        failed_list = "、".join(str(p) for p in failed_files)
        if not down_ok and files_ok:
            return (
                "cleanup_failed",
                f"已清理本地配置文件，但未能自动停止/清理已启动的容器，请手动执行：{manual_down}"
                f"（如仍残留容器，可通过 {fallback_ps} 查出后执行 docker rm -f）",
            )
        if down_ok and not files_ok:
            return (
                "cleanup_failed",
                f"已停止并清理容器，但未能恢复或清理部分配置文件（{failed_list}），"
                "请手动删除残留配置文件后重试。",
            )
        return (
            "cleanup_failed",
            f"且未能自动清理已启动的容器与部分配置文件（{failed_list}），"
            f"请先手动执行：{manual_down}"
            f"（如仍残留容器，可通过 {fallback_ps} 查出后执行 docker rm -f），"
            "再手动清理残留配置文件后重试。",
        )

    if vol_mutated and prev_used_vol and vol_snap is not None:
        cred_ok = False
        seen_images = set()
        for cand_image in (target, prev_running_image_id, prev_image):
            if not cand_image or cand_image in seen_images:
                continue
            seen_images.add(cand_image)
            if _restore_secret_volume(cand_image, vol_name, vol_snap):
                cred_ok = True
                break
    else:
        cred_ok = True

    if commit_started:
        failed_files = [p for p, s in snaps.items() if not restore_file(p, s)]
        files_ok = not failed_files
    else:
        files_ok = True

    prev_dc = _compose_cmd(project, prev_files)
    manual_cmd = _format_cmd(prev_dc) + " up -d"
    if not (cred_ok and files_ok):
        return (
            "no_cred",
            "且无法恢复旧凭据或配置；已停止自动重建旧 Verifier 服务，"
            f"避免使用不匹配凭据启动。请核查凭据后手动执行：{manual_cmd}",
        )

    if not container_touched:
        return ("untouched", "")

    rb_env = _legacy_rollback_env(env, snaps, compose, overlay, url, worker, token)
    if prev_running_image_id:
        try:
            atomic_write(
                rb_override,
                json.dumps(
                    {"services": {"verifier": {"image": prev_running_image_id}}}
                ),
            )
        except OSError:
            return (
                "restore_failed",
                "已恢复旧凭据与配置，但未能写入回滚镜像锁定文件（未重启旧服务以免拉起异常的浮动标签镜像）；"
                f"若远程 participant-v3 存在异常，请立即执行 --no-auto-upgrade 切回固定版本，或手动核查：{manual_cmd}",
            )
        rb_dc = prev_dc + ["-f", str(rb_override)]
    else:
        rb_dc = prev_dc

    try:
        try:
            rb = _compose_up(
                rb_dc, rb_env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
            rb_ok = rb.returncode == 0
        except (OSError, subprocess.SubprocessError):
            rb_ok = False
    finally:
        rb_override.unlink(missing_ok=True)

    if rb_ok:
        if prev_running_image_id:
            actual_image_id = _inspect_running_image_id(prev_dc, rb_env)
            if actual_image_id == prev_running_image_id:
                return (
                    "restored",
                    "已恢复旧配置并重新启动旧 Verifier 服务（已按旧镜像 ID 核对并恢复旧容器）；"
                    "若远程 participant-v3 存在异常，建议执行 --no-auto-upgrade 停用自动更新以防 Watchtower 再次升级到故障镜像。",
                )
            actual_desc = (actual_image_id[:19] + "...") if actual_image_id else "未知"
            return (
                "restore_failed",
                f"已执行回滚但核对旧镜像 ID 失败（期望 {prev_running_image_id[:19]}...，实际 {actual_desc}）；"
                f"若远程 participant-v3 存在异常，请立即执行 --no-auto-upgrade 切回固定版本，或手动核查：{manual_cmd}",
            )
        return ("restored", "已恢复旧配置并重新启动旧 Verifier 服务。")

    if prev_running_image_id:
        return (
            "restore_failed",
            f"已恢复旧凭据与配置，但按旧镜像 ID（{prev_running_image_id[:19]}...）自动重启旧服务失败；"
            f"若远程 participant-v3 存在异常，建议执行 --no-auto-upgrade 切回固定版本，或手动核查：{manual_cmd}",
        )
    return (
        "restore_failed",
        f"已恢复旧凭据与配置，但自动重启旧服务失败，请手动执行：{manual_cmd}",
    )


def install_verifier(
    url,
    path,
    *,
    auto_upgrade=None,
    enroll_fn,
    compose_text=None,
    version=None,
    sleep_fn=time.sleep,
):
    """Install or update the participant Verifier Compose stack transactionally."""
    if not url.startswith("https://"):
        raise ValueError("安装 Verifier 需要 HTTPS 站点")

    compose_src = COMPOSE if compose_text is None else compose_text
    ver = __version__ if version is None else version
    pinned = base_image(compose_src)
    dev = is_dev_build(ver, pinned, compose_text=compose_src)
    if auto_upgrade is True and dev:
        raise ValueError(DEV_AUTO_ERR)

    path = Path(path)
    token = stdio.read_token_file(path)
    enroll = enroll_fn(url, token)
    if enroll.get("quarantined") is True:
        raise ValueError("该验证节点已被熔断隔离，请联系管理员核查后再试。")
    worker = enroll.get("worker_alias")
    if not worker:
        raise ValueError(
            "当前站点尚未升级至统一验证协议，已保留现有 Verifier 容器；请待站点升级后再重装。"
        )
    if not isinstance(worker, str) or not _WORKER_RE.fullmatch(worker):
        raise ValueError("无效的验证节点编号")
    print(f"已确认验证节点注册（{worker[:18]}），正在准备容器...", flush=True)

    compose = path.with_name("participant.yml")
    overlay = path.with_name("participant.override.yml")
    auto_file = path.with_name("participant.auto-upgrade.yml")
    meta_file = path.with_name("participant.json")
    snaps = {p: snapshot_file(p) for p in (compose, overlay, auto_file, meta_file)}

    has_prev = snaps[compose] is not None and snaps[overlay] is not None
    prev_files = [compose, overlay]
    if snaps[auto_file] is not None:
        prev_files.append(auto_file)
    prev_meta = _parse_meta(snaps[meta_file])
    prev_used_vol = prev_meta.get("secret_mode") == "volume" or (
        snaps[overlay] is not None and b"pm_draft_pat" in snaps[overlay][0]
    )
    prev_image = prev_meta.get("image") or pinned

    project = project_name(path)
    vol_name = f"{project}_pm_draft_pat"
    auto = resolve_auto_upgrade_mode(
        auto_upgrade,
        existing_auto=(not dev and snaps[auto_file] is not None),
        is_dev=dev,
        is_tty=sys.stdin.isatty(),
        notice_fn=lambda msg: print(msg, flush=True),
    )

    cand_compose = path.with_name("participant.next.yml")
    cand_overlay = path.with_name("participant.override.next.yml")
    cand_auto = path.with_name("participant.auto-upgrade.next.yml")
    cand_meta = path.with_name("participant.next.json")
    rb_override = path.with_name("participant.rollback.next.yml")
    cand_pairs = [(cand_compose, compose), (cand_overlay, overlay)] + (
        [(cand_auto, auto_file)] if auto else []
    )
    cand_files = [cand for cand, _final in cand_pairs]
    cand_dc = _compose_cmd(project, cand_files)
    env = _clean_compose_env()
    target = AUTO_IMAGE if auto else pinned

    prev_dc = _compose_cmd(project, prev_files) if has_prev else None
    prev_uses_floating = has_prev and (
        snaps[auto_file] is not None or prev_image == AUTO_IMAGE
    )
    prev_running_image_id = (
        _inspect_running_image_id(prev_dc, env) if prev_uses_floating else None
    )

    vol_mutated = False
    vol_snap = None
    container_touched = False
    commit_started = False
    final_files = [compose, overlay] + ([auto_file] if auto else [])

    try:
        # Phase 1: stage candidate compose files and pull images if needed.
        _config_write(atomic_write, cand_compose, render_base_compose(compose_src))
        if auto:
            _config_write(
                atomic_write, cand_auto, json.dumps(build_auto_upgrade_config(project))
            )

        pull_files = [cand_compose] + ([cand_auto] if auto else [])
        _ensure_image(project, pull_files, env, pinned=pinned, auto=auto)

        # Phase 2: probe Mode A bind secret or atomically snapshot & write Mode B volume.
        token_file = path.resolve()
        use_file = _can_bind_secret(target, token_file)
        if not use_file:
            try:
                vol_snap = _write_secret_volume(
                    target, vol_name, token, snapshot=has_prev
                )
            except (OSError, subprocess.SubprocessError) as exc:
                raise ValueError(
                    "写入 Verifier 凭据卷失败，请检查 Docker 状态后重试。"
                ) from exc
            vol_mutated = True

        override_cfg = build_override_config(
            url,
            worker,
            project,
            token_file=token_file,
            use_file=use_file,
        )
        _config_write(atomic_write, cand_overlay, json.dumps(override_cfg))

        # Phase 3: stop Watchtower (when disabling), start candidate stack, verify health.
        if snaps[auto_file] is not None and not auto:
            rm_files = [p for p in (compose, overlay) if snaps[p] is not None] + [
                auto_file
            ]
            _stop_watchtower_safely(project, rm_files, env)
        container_touched = True
        print(
            "正在启动/重建容器（如已有运行中任务将优雅等待完成，最长约 13 分钟）并执行 Lean 自检...",
            flush=True,
        )
        try:
            _compose_up(cand_dc, env, check=True)
        except subprocess.TimeoutExpired as exc:
            redacted = _redact_logs(cand_dc, env, token)
            if redacted:
                print(redacted, file=sys.stderr)
            raise ValueError(
                f"启动/重建 Verifier 容器超时（超过 {UP_TIMEOUT_SECS} 秒），"
                "请检查运行中任务排空状态、Docker 日志和网络，凭据已保留，可直接重试。"
            ) from exc
        except (OSError, subprocess.CalledProcessError) as exc:
            redacted = _redact_logs(cand_dc, env, token)
            if redacted:
                print(redacted, file=sys.stderr)
            raise ValueError(
                "Verifier 未就绪，请检查 Docker 日志和网络，凭据已保留，可直接重试。"
            ) from exc

        for attempt in range(10):
            status = enroll_fn(url, token)
            if status.get("quarantined") is True:
                raise ValueError("验证节点未通过安全自检并已被隔离，请检查本地镜像完整性。")
            if status.get("ready") is True:
                break
            if attempt < 9:
                sleep_fn(3)
        else:
            raise ValueError("验证服务尚未确认 Lean 自检，请稍后重试。")

        meta = build_metadata(
            url,
            worker,
            project,
            auto_upgrade=auto,
            image=target,
            use_file=use_file,
            compose_files=final_files,
        )
        _config_write(atomic_write, cand_meta, json.dumps(meta))

        # Phase 4: atomically commit staged configs only after all staging files are fsync'd.
        commit_started = True
        _config_write(os.replace, cand_compose, compose)
        _config_write(os.replace, cand_overlay, overlay)
        if auto:
            _config_write(os.replace, cand_auto, auto_file)
        else:
            _config_write(auto_file.unlink, missing_ok=True)
        _config_write(os.replace, cand_meta, meta_file)
    except BaseException as exc:
        _rb_state, rb_msg = _rollback_verifier(
            has_prev=has_prev,
            project=project,
            prev_files=prev_files,
            cand_pairs=cand_pairs,
            rb_override=rb_override,
            snaps=snaps,
            compose=compose,
            overlay=overlay,
            prev_used_vol=prev_used_vol,
            prev_image=prev_image,
            prev_running_image_id=prev_running_image_id,
            target=target,
            vol_name=vol_name,
            vol_mutated=vol_mutated,
            vol_snap=vol_snap,
            container_touched=container_touched,
            commit_started=commit_started,
            env=env,
            url=url,
            worker=worker,
            token=token,
        )
        if isinstance(exc, ValueError):
            if rb_msg:
                sep = " " if str(exc).endswith("。") else "；"
                raise ValueError(f"{exc}{sep}{rb_msg}") from exc
            raise
        if rb_msg:
            print(rb_msg, file=sys.stderr)
        raise
    finally:
        for candidate in (cand_compose, cand_overlay, cand_auto, cand_meta, rb_override):
            candidate.unlink(missing_ok=True)

    print(format_maintenance_commands(_compose_cmd(project, final_files), auto_upgrade=auto))
