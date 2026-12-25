"""Pure Compose rendering, constants, and mode resolution for the Verifier installer."""

import json
import os
import shlex
import subprocess
import uuid
from pathlib import Path
from pkgutil import get_data

from . import __version__

# Read before --publish renames the zipapp. Keeping a zipfile.Path open
# would lock the temporary archive on Windows and prevent os.replace.
COMPOSE = get_data("proofmesh_client", "installers/compose.yml").decode("utf-8")
AUTO_IMAGE = "ghcr.io/proofmesh-org/proofmesh-verifier:participant-v3"
WATCHTOWER_IMAGE = (
    "ghcr.io/nicholas-fedor/watchtower"
    "@sha256:d73802645e00afd97d38318b2405879a1f6b44824f415bc72ffa03c06c8b1d05"
)
AUTO_NOTICE = (
    "正式渠道新装默认开启自动升级。启用后，Watchtower 每小时检查当前项目的 Verifier 镜像（participant-v3），"
    "需挂载 /var/run/docker.sock（具备等同宿主机 root 级别的 Docker 容器管理权限）。"
    "如需固定版本，请传入 --no-auto-upgrade（PowerShell 安装脚本用 -NoAutoUpgrade）。"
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
_STRIPPED_ENV_PREFIXES = ("COMPOSE_", "PM_VERIFY_", "PROOFMESH_", "PM_DRAFT_")


def base_image(compose_text=COMPOSE):
    """Extract the first image reference from a Compose YAML template."""
    for line in compose_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("image:"):
            parts = stripped.split(None, 1)
            if len(parts) == 2:
                return parts[1].strip()
    return ""


def is_dev_build(version=__version__, image=None, *, compose_text=COMPOSE):
    """Return True for dev client versions or dev-tagged Verifier images."""
    target_image = image or base_image(compose_text)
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
    existing_configured=False,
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
                "继续保持自动升级？回车或 EOF 保持开启，输入 n 关闭 [Y/n]: "
            )
        else:
            if notice_fn:
                notice_fn(AUTO_NOTICE)
            current = "当前使用固定版本。" if existing_configured else ""
            prompt = f"{current}是否启用自动升级？回车或 EOF 启用，输入 n 使用固定版本 [Y/n]: "
        try:
            answer = prompt_fn(prompt).strip().lower()
        except EOFError:
            answer = ""
        return answer not in ("n", "no")
    if requested is None:
        auto = False if is_dev else (bool(existing_auto) if existing_configured else True)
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
            "PM_VERIFY_HEARTBEAT_FILE": "/tmp/proofmesh-heartbeat",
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
