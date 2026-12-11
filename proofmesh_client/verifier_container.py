"""Compose deployment of the Verifier Worker (the installer's Docker mode).

Docker mode never installs a host process: the installer writes a managed
Compose project under the user's configuration root, starts it and verifies that
the container keeps running.

Image contract, read from the Engine checkout (``origin/dev``):

* ``deploy/Dockerfile.verifier`` ends at ``FROM basic AS verifier`` with **no**
  ``ENTRYPOINT``/``CMD`` and **no** ``COPY`` of ``worker.pyz``. The image carries
  Lean (``ENV PATH=/opt/lean/bin:$PATH``), the pinned Lake project at
  ``WORKDIR /project`` and ``PROOFMESH_LEAN_PROJECT=/project``, and it runs as
  ``USER verifier`` (uid 1000). It does not carry the Worker, so the installer
  mounts ``worker.pyz`` and states the start command itself.
* ``docs/IMAGE_RELEASE.md`` hands the Worker to the Client: the Client starts it
  from the bundle ``argv`` (``{python} -I {artifact} --url {host}
  --token-file {token_file}``) and ``--tier`` picks the image profile, while the
  digest references stay in ``runtime.images`` as metadata (``l1`` = basic,
  ``l2`` = heavy; ``scripts/image_manifest.py``).
* The container *is* the L1 sandbox, so ``--sandbox-external`` belongs on the
  command line: without it the Worker refuses to start where the image provides
  no bwrap/systemd scope (``proofmesh/verifier.py``: "unsandboxed L1 requires
  --sandbox-external").

Everything the project needs lives in one private managed directory (0700, files
0600): ``compose.yml``, ``token`` and ``worker.pyz``. The token is handed to the
container as a Compose secret, never through ``environment``: it would otherwise
show up in ``docker compose config`` and in the container process environment.
"""

import json
import os
import re

from .paths import verifier_root
from .util import atomic_write, write_private

PROJECT_PREFIX = "proofmesh-verifier-"
TIERS = ("basic", "heavy")
# runtime.images keys from the Engine hand-off (scripts/image_manifest.py). The
# basic profile is the L1 image; heavy is the L2/prewarmed image built on it.
TIER_IMAGE_KEYS = {"basic": "l1", "heavy": "l2"}
DEFAULT_TIER = "basic"
# Paths inside the container. The image has no Worker, so the artifact is bind
# mounted read-only; the token arrives as a read-only Compose secret.
ARTIFACT_TARGET = "/opt/proofmesh/worker.pyz"
PROJECT_TARGET = "/project"
TOKEN_SECRET = "proofmesh_token"
TOKEN_TARGET = "/run/secrets/" + TOKEN_SECRET
# The manifest argv starts with ``{python}``: inside the image that is the
# container interpreter, which is also the one thing the verifier image does not
# ship today (see docs/WORKER_IMAGES.md).
INTERPRETER = "python3"
ARTIFACT_NAME = "worker.pyz"
TOKEN_NAME = "token"
COMPOSE_NAME = "compose.yml"
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}")


def _check_name(name):
    if not NAME.fullmatch(name or ""):
        raise ValueError("worker name must start with a letter/digit and use letters, "
                         "digits, '.', '_' or '-'")
    return name


def _checked_reference(value, label):
    """Reject an image reference that would break or inject into the project."""
    text = str(value).strip()
    if not text or text.startswith("-") or any(
            ch.isspace() or ord(ch) < 0x20 for ch in text):
        raise ValueError(f"{label} 不是有效的镜像引用；请给出 name:tag 或 name@sha256:<digest>")
    return text


def project_name(name):
    """A Compose project name derived from the Worker name."""
    slug = re.sub(r"[^a-z0-9_-]+", "-", _check_name(name).lower()).strip("-_") or "worker"
    return PROJECT_PREFIX + slug[:40]


def directory(name):
    """The managed Compose directory for one Worker (created by deploy())."""
    return verifier_root(_check_name(name))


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


def image_reference(manifest, tier, explicit=None):
    """Resolve the verifier image: --verifier-image, then runtime.images, else stop.

    A tag is never guessed: the release has to declare the reference for the
    selected tier, or the operator has to pass one explicitly.
    """
    if explicit is not None:
        return _checked_reference(explicit, "--verifier-image")
    runtime = manifest.get("runtime")
    images = runtime.get("images") if isinstance(runtime, dict) else None
    key = TIER_IMAGE_KEYS.get(tier)
    value = images.get(key) if isinstance(images, dict) and key else None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(
            f"worker-bundle.json 的 runtime.images 没有声明 {key or tier} 镜像，"
            "无法为 Docker 部署解析镜像引用；请用 --verifier-image <ref> 指定，"
            "或改用 --verifier-mode direct（本机进程部署）")
    return _checked_reference(value, "runtime.images." + key)


def container_argv(manifest, host, tier):
    """The Worker command inside the container, from the bundle argv template."""
    template = manifest.get("argv")
    if not isinstance(template, list) or not template:
        raise ValueError("worker bundle manifest has an invalid argv")
    values = {"python": INTERPRETER, "artifact": ARTIFACT_TARGET, "host": host,
              "token_file": TOKEN_TARGET, "project_dir": PROJECT_TARGET}
    try:
        argv = [str(item).format(**values) for item in template]
    except (KeyError, ValueError) as exc:
        raise ValueError("worker bundle argv uses an unknown placeholder") from exc
    if "--tier" not in argv:
        argv += ["--tier", tier]
    if "--sandbox-external" not in argv:
        # The container is the sandbox: the Worker must not look for a bwrap or a
        # systemd scope it will never find inside the image.
        argv.append("--sandbox-external")
    return argv


def _scalar(value):
    """Render one YAML scalar. JSON strings are valid YAML double-quoted scalars."""
    return json.dumps(str(value), ensure_ascii=False)


def compose_text(*, project, image, argv, artifact, token_file=TOKEN_NAME):
    """Render compose.yml for one Worker container.

    The bind mount uses the long syntax so a Windows or spaced path cannot break
    the colon-separated short form; the secret mount keeps the token out of
    ``environment``.
    """
    entrypoint, command = argv[:1], argv[1:]
    lines = [
        "# Managed by the ProofMesh client installer (Verifier Docker mode).",
        "# Regenerate with `proofmesh-client worker update`; do not edit by hand.",
        "name: " + project,
        "services:",
        "  worker:",
        "    image: " + _scalar(image),
        "    # The verifier image ships no ENTRYPOINT, so the installer states it.",
        "    entrypoint: " + json.dumps(entrypoint, ensure_ascii=False),
        "    command: " + json.dumps(command, ensure_ascii=False),
        "    restart: unless-stopped",
        "    volumes:",
        "      - type: bind",
        "        source: " + _scalar(artifact),
        "        target: " + _scalar(ARTIFACT_TARGET),
        "        read_only: true",
        "    # Read-only credential channel: never `environment`.",
        "    secrets:",
        "      - " + TOKEN_SECRET,
        "secrets:",
        "  " + TOKEN_SECRET + ":",
        "    file: " + _scalar(token_file),
    ]
    return "\n".join(lines) + "\n"


def _private_directory(path):
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def write_project(*, name, host, manifest, artifact, token, image=None):
    """Write the managed project files and describe what was written.

    ``artifact`` and ``token`` are already validated by the caller (artifact
    checksum, private token file); this publishes them with private permissions
    next to the generated ``compose.yml``.
    """
    tier = tier_of(manifest)
    argv = container_argv(manifest, host, tier)
    reference = image_reference(manifest, tier, explicit=image)
    project = project_name(name)
    target = _private_directory(directory(name))
    artifact_path = target / ARTIFACT_NAME
    write_private(artifact_path, artifact)
    write_private(target / TOKEN_NAME, str(token).encode("utf-8"))
    compose_file = target / COMPOSE_NAME
    atomic_write(compose_file, compose_text(project=project, image=reference, argv=argv,
                                            artifact=str(artifact_path)))
    if os.name != "nt":
        os.chmod(compose_file, 0o600)
    return {"directory": str(target), "compose": str(compose_file),
            "artifact": str(artifact_path), "project": project, "image": reference,
            "tier": tier, "argv": argv}
