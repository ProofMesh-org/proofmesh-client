"""Docker secret-binding probes, Mode B volume I/O, and container helpers."""

import json
import re
import shutil
import subprocess

from .util import atomic_write, restore_file
from .verifier_config import (
    DOWN_TIMEOUT_SECS,
    UP_TIMEOUT_SECS,
    WAIT_READY_SECS,
    _compose_cmd,
    _format_cmd,
    _legacy_rollback_env,
)
from .verifier_rollback import _cleanup_files, _cleanup_result, _rollback_result
from .verifier_secrets import _OCTAL_MODE_RE as _OCTAL_MODE_RE
from .verifier_secrets import _OWNER_RE as _OWNER_RE
from .verifier_secrets import _SNAP_HEADER_RE as _SNAP_HEADER_RE
from .verifier_secrets import (
    _bind_secret_cmd,
    _parse_secret_snapshot,
    _secret_volume_cmd,
)

COMPOSE_PULL_TIMEOUT_S = 600
_PAT_RE = re.compile(r"pmt_[A-Za-z0-9_-]+")
_IMAGE_ID_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_CONTAINER_ID_RE = re.compile(r"^[0-9a-f]{12,64}$")


def check_docker():
    """Check Compose and daemon access without touching any containers."""
    if not shutil.which("docker"):
        raise ValueError("未找到 docker，请先安装 Docker 和 Docker Compose v2（>= 2.17）")
    try:
        ver = subprocess.run(
            ["docker", "compose", "version", "--short"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        version = ver.stdout or ver.stderr
        match = re.search(r"(\d+)\.(\d+)(?:\.\d+)?", version) if ver.returncode == 0 else None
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


def _can_bind_secret(image, token_file):
    """Check whether the container user can read a read-only bind-mounted token file."""
    cmd = _bind_secret_cmd(image, token_file)
    return _run_quietly(cmd, env=None, timeout=30)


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
    cmd, payload = _secret_volume_cmd(
        image, vol_name, token, snapshot=snapshot, mode=mode, owner=owner,
    )
    res = subprocess.run(
        cmd,
        input=payload,
        check=True,
        stdout=subprocess.PIPE if snapshot else subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=30,
    )
    return _parse_secret_snapshot(res.stdout) if snapshot else None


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


def _capture_docker(cmd, env, timeout):
    try:
        return subprocess.run(
            cmd,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _redact_logs(dc, env, token):
    """Fetch recent container logs with current and pattern-matched PATs redacted."""
    logs = _capture_docker(dc + ["logs", "--no-color", "--tail", "15"], env, timeout=10)
    if logs is None:
        return ""
    output = (logs.stdout or "") + (logs.stderr or "")
    if token:
        output = output.replace(token, "[REDACTED]")
    return _PAT_RE.sub("[REDACTED]", output).strip()


def _docker_query(cmd, env):
    """Keep a successful empty listing distinct from a failed Docker query."""
    result = _capture_docker(cmd, env, timeout=15)
    if result is None or result.returncode != 0 or result.stdout is None:
        return None
    return result.stdout.strip()


def _inspect_verifier(dc, env):
    """Return (immutable image ID, running) for one container, or (None, False) if absent."""
    cid = _docker_query(dc + ["ps", "-a", "-q", "verifier"], env)
    if cid == "":
        return None, False
    if cid and _CONTAINER_ID_RE.fullmatch(cid):
        cmd = ["docker", "inspect", "--format", "{{.Image}} {{.State.Status}}", cid]
        result = _docker_query(cmd, env)
        image_id, _, state = (result or "").partition(" ")
        if _IMAGE_ID_RE.fullmatch(image_id) and state in ("running", "created", "exited"):
            return image_id, state == "running"
    raise ValueError("无法确认旧 Verifier 镜像 ID 或容器状态，请检查 Docker 后重试。")


def _watchtower_absent(dc, env):
    cid = _docker_query(dc + ["ps", "-a", "-q", "watchtower"], env)
    if cid == "":
        return True
    if cid and _CONTAINER_ID_RE.fullmatch(cid):
        return False
    raise ValueError("无法确认旧 Watchtower 容器状态，请检查 Docker 后重试。")


def _run_quietly(cmd, env, timeout):
    try:
        result = subprocess.run(
            cmd,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
        )
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _ensure_image(project, pull_files, env, *, pinned, auto):
    """Only pinned images may skip a pull when present locally."""
    if not auto and pinned and _run_quietly(["docker", "image", "inspect", pinned], None, 15):
        return

    print("正在拉取 Verifier 镜像（首次含 Lean + Mathlib 约数 GB）...", flush=True)
    pull_cmd = _compose_cmd(project, pull_files) + ["pull"]
    try:
        subprocess.run(pull_cmd, env=env, check=True, timeout=COMPOSE_PULL_TIMEOUT_S)
    except subprocess.TimeoutExpired as exc:
        raise ValueError(
            f"拉取 Verifier 镜像超时（超过 {COMPOSE_PULL_TIMEOUT_S} 秒），"
            "请检查网络或镜像源，凭据已保留，可直接重试。"
        ) from exc
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ValueError(
            "拉取 Verifier 镜像失败，请检查网络或镜像源，凭据已保留，可直接重试。"
        ) from exc


def _stop_watchtower_safely(project, rm_files, env):
    """Stop and remove Watchtower, failing closed if absence cannot be verified."""
    rm_dc = _compose_cmd(project, rm_files)
    if _run_quietly(rm_dc + ["rm", "-sf", "watchtower"], env, 60):
        return
    if _docker_query(rm_dc + ["ps", "-a", "-q", "watchtower"], env) != "":
        raise ValueError(
            "未能确认停用旧 Watchtower 更新器，已保留自动升级配置以便重试，"
            "请检查 Docker 状态后重新执行 --no-auto-upgrade。"
        )


def _up_cmd(dc):
    return dc + [
        "up",
        "-d",
        "--force-recreate",
        "--remove-orphans",
        "--wait",
        "--wait-timeout",
        str(WAIT_READY_SECS),
    ]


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
    prev_image_id,
    restart_verifier,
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
    remove_watchtower=False,
    atomic_write_fn=atomic_write,
    restore_file_fn=restore_file,
):
    """Clean up a failed first install or safely roll back a failed reinstall."""
    def restore_configs():
        if not commit_started:
            return []
        return [path for path, snap in snaps.items() if not restore_file_fn(path, snap)]

    if not has_prev:
        if container_touched:
            cleanup_files = _cleanup_files(cand_pairs, commit_started)
            down_cmd = _compose_cmd(project, cleanup_files) + ["down", "--remove-orphans"]
            down_ok = _run_quietly(down_cmd, env, DOWN_TIMEOUT_SECS)
        else:
            down_ok = True
        return _cleanup_result(project, down_ok, restore_configs())

    if vol_mutated and prev_used_vol and vol_snap is not None:
        cred_ok = False
        seen_images = set()
        for cand_image in (target, prev_image_id, prev_image):
            if not cand_image or cand_image in seen_images:
                continue
            seen_images.add(cand_image)
            if _restore_secret_volume(cand_image, vol_name, vol_snap):
                cred_ok = True
                break
    else:
        cred_ok = True

    files_ok = not restore_configs()
    prev_dc = _compose_cmd(project, prev_files)
    # A manual up with the restored floating tag could start the failed image again.
    manual_cmd = _format_cmd(prev_dc) + (
        " ps -a" if prev_image_id or not restart_verifier else " up -d"
    )
    if not (cred_ok and files_ok):
        return (
            "no_cred",
            "且无法恢复旧凭据或配置；已停止自动重建旧 Verifier 服务，"
            f"避免使用不匹配凭据启动。请核查凭据后手动执行：{manual_cmd}",
        )

    if not container_touched:
        return ("untouched", "")

    rb_env = _legacy_rollback_env(env, snaps, compose, overlay, url, worker, token)
    if not restart_verifier and not prev_image_id:
        services = ["verifier", "watchtower"] if remove_watchtower else ["verifier"]
        if _run_quietly(prev_dc + ["rm", "-sf", *services], rb_env, DOWN_TIMEOUT_SECS):
            return ("cleaned", "安装前没有旧 Verifier 容器，已清理候选容器并保留旧配置。")
        return ("cleanup_failed", f"未能清理候选容器（{', '.join(services)}），请手动核查：{manual_cmd}")

    if prev_image_id:
        try:
            atomic_write_fn(
                rb_override,
                json.dumps({"services": {"verifier": {"image": prev_image_id}}}),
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
        if restart_verifier:
            cmd = _up_cmd(rb_dc)
        else:
            cmd = rb_dc + ["create", "--force-recreate", "verifier"]
        rb_ok = _run_quietly(cmd, rb_env, UP_TIMEOUT_SECS)
    finally:
        rb_override.unlink(missing_ok=True)

    actual_image_id, running = None, False
    if rb_ok and prev_image_id:
        try:
            actual_image_id, running = _inspect_verifier(prev_dc, rb_env)
        except ValueError:
            pass
    return _rollback_result(
        rb_ok, prev_image_id, restart_verifier, actual_image_id, running, manual_cmd,
    )
