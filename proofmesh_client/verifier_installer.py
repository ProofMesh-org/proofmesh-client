"""Transactional Docker Compose installer for the participant Verifier service.

Organized into three modules:
1. verifier_config: pure config rendering and auto-upgrade mode resolution.
2. verifier_docker: secret binding probe, Mode B volume I/O, and Docker helpers.
3. verifier_installer: staged transaction execution, rollback, and public facade.
"""

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from . import __version__, stdio
from .util import atomic_write, restore_file, snapshot_file
from .verifier_config import (
    AUTO_IMAGE,
    AUTO_NOTICE,
    COMPOSE,
    DEV_AUTO_ERR,
    DOWN_TIMEOUT_SECS,
    DRAIN_GRACE_SECS,
    UP_TIMEOUT_SECS,
    WAIT_READY_SECS,
    WATCHTOWER_ENABLE_LABEL,
    WATCHTOWER_IMAGE,
    WATCHTOWER_SCOPE_LABEL,
    _clean_compose_env,
    _compose_cmd,
    _format_cmd,
    _legacy_rollback_env,
    _parse_meta,
    base_image,
    build_auto_upgrade_config,
    build_metadata,
    build_override_config,
    format_maintenance_commands,
    is_dev_build,
    project_name,
    render_base_compose,
    resolve_auto_upgrade_mode,
)
from .verifier_docker import (
    _can_bind_secret,
    _inspect_verifier,
    _redact_logs,
    _restore_secret_volume,
    _rollback_verifier as _rollback_verifier_impl,
    _stop_watchtower_safely,
    _up_cmd,
    _watchtower_absent,
    _write_secret_volume,
)

COMPOSE_PULL_TIMEOUT_S = 600
_WORKER_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

__all__ = [
    "AUTO_IMAGE",
    "AUTO_NOTICE",
    "COMPOSE",
    "DEV_AUTO_ERR",
    "DOWN_TIMEOUT_SECS",
    "DRAIN_GRACE_SECS",
    "UP_TIMEOUT_SECS",
    "WAIT_READY_SECS",
    "WATCHTOWER_ENABLE_LABEL",
    "WATCHTOWER_IMAGE",
    "WATCHTOWER_SCOPE_LABEL",
    "base_image",
    "build_auto_upgrade_config",
    "build_metadata",
    "build_override_config",
    "format_maintenance_commands",
    "install_verifier",
    "is_dev_build",
    "project_name",
    "render_base_compose",
    "resolve_auto_upgrade_mode",
]


def _config_write(fn, *args, **kwargs):
    """Execute a local config write and wrap OSError as a descriptive ValueError."""
    try:
        return fn(*args, **kwargs)
    except OSError as exc:
        raise ValueError(f"写入 Verifier 配置文件失败：{exc}") from exc


def _rollback_verifier(**kwargs):
    """Clean up a failed first install or safely roll back a failed reinstall."""
    return _rollback_verifier_impl(
        **kwargs,
        atomic_write_fn=atomic_write,
        restore_file_fn=restore_file,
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
        existing_configured=(not dev and (snaps[meta_file] is not None or snaps[auto_file] is not None)),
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
    prev_image_id, restart_verifier = (
        _inspect_verifier(prev_dc, env) if prev_uses_floating else (None, True)
    )
    # After compose down the files remain, but up may create both services.
    remove_watchtower = (
        auto and not restart_verifier and not prev_image_id and _watchtower_absent(prev_dc, env)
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

        cached = False
        if not auto and pinned:
            try:
                cached = (
                    subprocess.run(
                        ["docker", "image", "inspect", pinned],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=15,
                    ).returncode
                    == 0
                )
            except (OSError, subprocess.SubprocessError):
                cached = False

        if not cached:
            print("正在拉取 Verifier 镜像（首次含 Lean + Mathlib 约数 GB）...", flush=True)
            pull_files = [cand_compose] + ([cand_auto] if auto else [])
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

        container_touched = True
        print(
            "正在启动/重建容器（如已有运行中任务将优雅等待完成，最长约 13 分钟）并执行 Lean 自检...",
            flush=True,
        )
        try:
            subprocess.run(
                _up_cmd(cand_dc),
                env=env,
                check=True,
                timeout=UP_TIMEOUT_SECS,
            )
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
            prev_image_id=prev_image_id,
            restart_verifier=restart_verifier,
            remove_watchtower=remove_watchtower,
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
