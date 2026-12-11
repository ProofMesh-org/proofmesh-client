"""Resolve Engine bundle image references and container arguments."""

import re

# The published participant image. A bare tag on --verifier-image is expanded to
# this repository; a full reference or digest is used as given.
DEFAULT_REPOSITORY = "ghcr.io/proofmesh-org/proofmesh-verifier"
STABLE_TAG = "participant-v1"
TIERS = ("basic", "heavy")
# runtime.images keys from the Engine hand-off (scripts/image_manifest.py). The
# basic profile is the L1 image; heavy is the L2/prewarmed image built on it.
TIER_IMAGE_KEYS = {"basic": "l1", "heavy": "l2"}
DEFAULT_TIER = "basic"
# The image's ENTRYPOINT already runs `python3 -I /opt/proofmesh/worker.pyz`, so
# the manifest argv only contributes Worker flags; the artifact is not mounted.
INTERPRETER = "python3"
TOKEN_NAME = "token"
TOKEN_TARGET = "/var/lib/proofmesh-device/token"
PROJECT_TARGET = "/project"
TAG = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")


def _reject(value, label):
    text = str(value).strip()
    if not text or text.startswith("-") or any(
            ch.isspace() or ord(ch) < 0x20 for ch in text):
        raise ValueError(f"{label} 不是有效的镜像引用；请给出 name:tag 或 name@sha256:<digest>")
    return text


def repository_image(value):
    """Expand a bare tag to the published repository; keep full refs as given."""
    text = _reject(value, "--verifier-image")
    if "/" in text or ":" in text or "@" in text:
        return text
    if not TAG.fullmatch(text):
        raise ValueError("--verifier-image 的 tag 只能用字母、数字、'_'、'.' 和 '-'")
    return DEFAULT_REPOSITORY + ":" + text


def tier_of(manifest):
    """The tier the release asks for, defaulting to the Worker's own default."""
    argv = manifest.get("argv") if isinstance(manifest.get("argv"), list) else []
    if "--tier" in argv:
        index = argv.index("--tier")
        if index + 1 < len(argv) and argv[index + 1] in TIERS:
            return argv[index + 1]
    runtime = manifest.get("runtime")
    tier = runtime.get("tier") if isinstance(runtime, dict) else None
    return tier if tier in TIERS else DEFAULT_TIER


def manifest_image(manifest, tier):
    runtime = manifest.get("runtime")
    images = runtime.get("images") if isinstance(runtime, dict) else None
    key = TIER_IMAGE_KEYS[tier]
    value = images.get(key) if isinstance(images, dict) else None
    if value is not None:
        return _reject(value, "runtime.images." + key)
    return None


def container_argv(manifest, host, tier):
    """The Worker arguments appended to the image ENTRYPOINT.

    The image already runs ``python3 -I /opt/proofmesh/worker.pyz`` as its
    entrypoint, so the template's launcher tokens are dropped instead of being
    rendered: only flags and their values reach the Compose ``command``.
    """
    template = manifest.get("argv")
    if not isinstance(template, list) or not template:
        raise ValueError("worker bundle manifest has an invalid argv")
    args = [str(item) for item in template]
    while args and args[0] in ("{python}", INTERPRETER, "python", "-I", "{artifact}"):
        args.pop(0)
    values = {"host": host, "token_file": TOKEN_TARGET, "project_dir": PROJECT_TARGET}
    try:
        argv = [item.format(**values) for item in args]
    except (KeyError, ValueError) as exc:
        raise ValueError("worker bundle argv uses an unknown placeholder") from exc
    if "--url" not in argv:
        argv = ["--url", host, *argv]
    if "--token-file" not in argv:
        argv += ["--token-file", TOKEN_TARGET]
    if "--tier" not in argv:
        argv += ["--tier", tier]
    if "--sandbox-external" not in argv:
        # The container is the sandbox: the Worker must not look for a bwrap or a
        # systemd scope it will never find inside the image.
        argv.append("--sandbox-external")
    return argv
