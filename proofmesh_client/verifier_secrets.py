"""Build Docker secret commands and decode the previous volume contents."""

import re

_OCTAL_MODE_RE = re.compile(r"^[0-7]{3,4}$")
_OWNER_RE = re.compile(r"^\d+:\d+$")
_SNAP_HEADER_RE = re.compile(r"^([0-7]{3,4}):(\d+):(\d+)$")


def _bind_secret_cmd(image, token_file):
    return [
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


def _secret_volume_cmd(image, vol_name, token, *, snapshot, mode, owner):
    """Keep the secret in the stdin payload, separate from the shell script."""
    if not _OCTAL_MODE_RE.fullmatch(mode):
        raise ValueError("无效的凭据权限模式")
    if not _OWNER_RE.fullmatch(owner):
        raise ValueError("无效的凭据属主格式")

    payload = token if isinstance(token, bytes) else (token + "\n").encode("utf-8")
    script = (
        "umask 077 && tmp=$(mktemp /secret/.pat.XXXXXX) && "
        "trap 'rm -f \"$tmp\"' EXIT && "
        f'cat >"$tmp" && chown {owner} "$tmp" && chmod {mode} "$tmp" && '
    )
    if snapshot:
        script += (
            "{ if [ -f /secret/draft_pat ]; then "
            "stat -c '%a:%u:%g' /secret/draft_pat && cat /secret/draft_pat || exit 1; "
            "fi; } && "
        )
    script += 'mv -f "$tmp" /secret/draft_pat'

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
    return cmd, payload


def _parse_secret_snapshot(raw):
    """Read the ASCII metadata line without decoding the secret bytes."""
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
