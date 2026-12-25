"""Docker secret-binding probes, Mode B volume I/O, and container helpers."""

import json
import re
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

_OCTAL_MODE_RE = re.compile(r"^[0-7]{3,4}$")
_OWNER_RE = re.compile(r"^\d+:\d+$")
_SNAP_HEADER_RE = re.compile(r"^([0-7]{3,4}):(\d+):(\d+)$")
_PAT_RE = re.compile(r"pmt_[A-Za-z0-9_-]+")
_IMAGE_ID_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_CONTAINER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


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
    atomic_write_fn=atomic_write,
    restore_file_fn=restore_file,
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
            failed_files = [p for p, s in snaps.items() if not restore_file_fn(p, s)]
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
        failed_files = [p for p, s in snaps.items() if not restore_file_fn(p, s)]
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
            atomic_write_fn(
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
            rb = subprocess.run(
                rb_dc
                + [
                    "up",
                    "-d",
                    "--force-recreate",
                    "--remove-orphans",
                    "--wait",
                    "--wait-timeout",
                    str(WAIT_READY_SECS),
                ],
                env=rb_env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=UP_TIMEOUT_SECS,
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
