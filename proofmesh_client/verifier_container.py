"""Compose deployment of the Verifier Worker (the installer's Docker mode).

Docker mode never installs a host process: the installer writes a managed
Compose project under the user's configuration root, starts it and verifies that
the container keeps running.

Image contract, read from the published participant image and from the Engine
checkout (``origin/dev`` plus the unmerged ``origin/pull/474/head``):

* The published image is ``ghcr.io/proofmesh-org/proofmesh-verifier``
  (``.github/workflows/participant-image.yml:10``). It is pushed under the
  version tag ``verifier-image-v1-*`` and the stable alias ``participant-v1``
  (``:4``, ``:101``), for linux/amd64 and linux/arm64. There is no ``latest``.
* The image **does** carry the Worker: ``COPY --from=worker_bundle worker.pyz
  /opt/proofmesh/worker.pyz`` (``deploy/Dockerfile.verifier:34``, readable
  ``0444`` at ``:35``) with ``ENTRYPOINT ["python3", "-I",
  "/opt/proofmesh/worker.pyz"]`` (``:36``) and ``python3`` installed at ``:16``.
  The installer therefore never mounts ``worker.pyz``: it only appends Worker
  arguments as the Compose ``command``.
* The image runs as ``USER verifier`` (uid 1000) in ``WORKDIR /project`` with
  Lean on ``PATH`` and ``PROOFMESH_LEAN_PROJECT=/project`` (``:28-37``), and it
  is labelled ``org.proofmesh.verifier.profile=basic`` (``:15``).
* ``deploy/Dockerfile.verifier`` on ``dev`` still lacks both the interpreter and
  the entrypoint; only the participant image (PR #474) has them, so an installer
  pointed at a raw ``dev`` image cannot start a Worker.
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
0600): ``compose.yml`` and ``token``. The token is bind mounted read-only, never
passed through ``environment``: it would otherwise show up in
``docker compose config`` and in the container process environment.
"""

import json
import os
from pathlib import Path
from datetime import datetime, timezone
import re
import shutil
import subprocess
import time

from . import components
from .paths import verifier_root
from .util import atomic_write, write_private
from .validation import validate_host_url

PROJECT_PREFIX = "proofmesh-verifier-"
# The published participant image. A bare tag on --verifier-image is expanded to
# this repository; a full reference or digest is used as given.
DEFAULT_REPOSITORY = "ghcr.io/proofmesh-org/proofmesh-verifier"
STABLE_TAG = "participant-v1"
VERSION_TAG_PREFIX = "verifier-image-v1-"
TIERS = ("basic", "heavy")
# runtime.images keys from the Engine hand-off (scripts/image_manifest.py). The
# basic profile is the L1 image; heavy is the L2/prewarmed image built on it.
TIER_IMAGE_KEYS = {"basic": "l1", "heavy": "l2"}
DEFAULT_TIER = "basic"
# The image's ENTRYPOINT already runs `python3 -I /opt/proofmesh/worker.pyz`, so
# the manifest argv only contributes Worker flags; the artifact is not mounted.
INTERPRETER = "python3"
TOKEN_NAME = "token"
COMPOSE_NAME = "compose.yml"
# The update candidate. A redeploy starts this file first and only publishes it
# as compose.yml once the container is running, so a failed update never
# replaces the Compose revision the old container was started from.
CANDIDATE_NAME = "compose.next.yml"
# Inside the container. The token is a read-only file mount.
TOKEN_TARGET = "/run/proofmesh/token"
PROJECT_TARGET = "/project"
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}")
TAG = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
# How long the container has to reach a running state, and the pause between
# `docker compose ps` probes. A Lean image that has to pull first can be slow.
POLL_TIMEOUT = 120.0
POLL_INTERVAL = 2.0
COMMAND_TIMEOUT = 300


class ComposeError(ValueError):
    """A Compose deployment step failed; the message names the next step."""


def _check_name(name):
    if not NAME.fullmatch(name or ""):
        raise ValueError("worker name must start with a letter/digit and use letters, "
                         "digits, '.', '_' or '-'")
    return name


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
        return repository_image(explicit)
    runtime = manifest.get("runtime")
    images = runtime.get("images") if isinstance(runtime, dict) else None
    key = TIER_IMAGE_KEYS.get(tier)
    value = images.get(key) if isinstance(images, dict) and key else None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(
            f"worker-bundle.json 的 runtime.images 没有声明 {key or tier} 镜像，"
            "无法为 Docker 部署解析镜像引用；请用 --verifier-image 指定"
            f"（例如 --verifier-image {STABLE_TAG} 或 {VERSION_TAG_PREFIX}<版本>，"
            f"仓库是 {DEFAULT_REPOSITORY}），或改用 --verifier-mode direct（本机进程部署）")
    return _reject(value, "runtime.images." + key)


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


def _scalar(value):
    """Render one YAML scalar. JSON strings are valid YAML double-quoted scalars."""
    return json.dumps(str(value), ensure_ascii=False)


def compose_text(*, project, image, argv, token_file=TOKEN_NAME):
    """Render compose.yml for one Worker container.

    The image supplies the entrypoint, so only the Worker arguments are written
    as ``command``. The mount uses the long syntax so a Windows or spaced path
    cannot break the colon-separated short form, and the token is a read-only
    file mount rather than an environment value.
    """
    lines = [
        "# Managed by the ProofMesh client installer (Verifier Docker mode).",
        "# Regenerate with `proofmesh-client worker update`; do not edit by hand.",
        "name: " + project,
        "services:",
        "  worker:",
        "    image: " + _scalar(image),
        "    # The image entrypoint already starts the Worker; these are its flags.",
        "    command: " + json.dumps(argv, ensure_ascii=False),
        "    restart: unless-stopped",
        "    volumes:",
        "      - type: bind",
        "        source: " + _scalar(token_file),
        "        target: " + _scalar(TOKEN_TARGET),
        "        read_only: true",
    ]
    return "\n".join(lines) + "\n"


def _private_directory(path):
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def _project(*, name, host, manifest, image=None):
    """Render the managed project and every path it binds.

    Rendering is pure: publishing the private token copy and the Compose file is
    the caller's job, because an update has to snapshot the token bytes before
    they are replaced (see ``_token_snapshot()``).
    """
    tier = tier_of(manifest)
    argv = container_argv(manifest, host, tier)
    reference = image_reference(manifest, tier, explicit=image)
    project = project_name(name)
    target = _private_directory(directory(name))
    token_path = target / TOKEN_NAME
    text = compose_text(project=project, image=reference, argv=argv, token_file=str(token_path))
    return {"directory": str(target), "token": str(token_path), "project": project,
            "image": reference, "tier": tier, "argv": argv, "text": text}


def _publish_token(planned, token):
    """Write the private token copy the Compose mount binds, always 0600."""
    token_path = Path(planned["token"])
    write_private(token_path, str(token).encode("utf-8"))
    return token_path


def _token_snapshot(path):
    """Remember the managed token bytes a redeploy is about to replace.

    The running revision and the candidate bind the same host path, so this
    file is shared state: an update has to put the old bytes back before it
    re-raises the old service, or that service starts with the new credential
    and the Host that issued the old token stops accepting it. The snapshot
    keeps the bytes plus permissions and owner, so restoring is not a rewrite
    with different metadata.
    """
    path = Path(path)
    try:
        info = path.stat()
        return (path.read_bytes(), info.st_mode & 0o777, info.st_uid, info.st_gid)
    except OSError:
        return None


def _restore_token(path, snapshot):
    """Put the previous managed token bytes back; False when that failed.

    A False return tells the caller not to rebuild the old revision: it would
    start with the wrong credential anyway, so a manual step is the honest
    answer.
    """
    if snapshot is None:
        # Nothing was replaced (first install, or a token path the candidate and
        # the old revision do not share): there is nothing to put back.
        return True
    data, mode, uid, gid = snapshot
    try:
        write_private(path, data)
        if os.name != "nt":
            try:
                os.chmod(path, mode)
            except OSError:
                pass
            try:
                os.chown(path, uid, gid)
            except OSError:
                pass
    except OSError:
        return False
    return True


def _written(planned):
    """The public description of a rendered project (no Compose text)."""
    written = {key: value for key, value in planned.items() if key != "text"}
    written["compose"] = str(Path(planned["directory"]) / COMPOSE_NAME)
    return written


def _publish(planned):
    """Write the rendered project to the managed ``compose.yml``."""
    compose_file = Path(planned["directory"]) / COMPOSE_NAME
    atomic_write(compose_file, planned["text"])
    if os.name != "nt":
        os.chmod(compose_file, 0o600)
    return compose_file


def _write_candidate(planned):
    """Write the update candidate next to the managed ``compose.yml``.

    The preparing steps of a redeploy (this file and the private token copy both
    live in the managed directory) must not leave the installation half
    replaced. The candidate is written first because it is this run's own file:
    a candidate that cannot be written or chmodded fails here, before the shared
    token the *running* container mounts is touched. The returned path is what
    ``_redeploy`` starts; only a successful start publishes it as ``compose.yml``.
    """
    compose_file = Path(planned["directory"]) / COMPOSE_NAME
    candidate = compose_file.with_name(CANDIDATE_NAME)
    try:
        atomic_write(candidate, planned["text"])
        if os.name != "nt":
            os.chmod(candidate, 0o600)
    except OSError as exc:
        # atomic_write() cleans its own temp file; a chmod failure leaves the
        # fresh candidate behind, and it must not survive a run that never
        # started it.
        try:
            candidate.unlink(missing_ok=True)
        except OSError:
            pass
        raise ComposeError(
            f"无法准备更新用的候选 Compose 文件 {candidate}（{type(exc).__name__}）；"
            "受管 token 还没有被替换，旧服务仍在按原来的 compose.yml 运行，账本未改动。"
            "请检查受管目录的权限后重试") from exc
    return candidate


def write_project(*, name, host, manifest, token, image=None):
    """Write the managed project files for a first install and describe them.

    ``token`` is already validated by the caller (private device token file);
    this publishes it with private permissions next to the generated
    ``compose.yml``.
    """
    planned = _project(name=name, host=host, manifest=manifest, image=image)
    _publish_token(planned, token)
    _publish(planned)
    return _written(planned)


def _entry(*, name, role, host, manifest, written):
    """The ledger record for a Compose-deployed Worker.

    ``service`` stays empty on purpose: Docker mode registers no host unit, and
    ``client_setup._registered_worker_unit()`` must keep meaning "unit file".
    """
    return {
        "name": name,
        "role": role,
        "host": host,
        "version": manifest["worker_version"],
        "mode": "docker",
        "image": written["image"],
        "tier": written["tier"],
        "argv": written["argv"],
        "project": written["project"],
        "compose_dir": written["directory"],
        "compose_file": written["compose"],
        "token_file": written["token"],
        "service": "",
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


def _docker():
    binary = shutil.which("docker")
    if not binary:
        raise ComposeError("Docker 部署需要 docker 命令；请先安装 Docker Compose，"
                           "或改用 --verifier-mode direct（本机进程部署）")
    return binary


def _compose(args, *, compose_file, project, timeout=COMMAND_TIMEOUT):
    """Run one `docker compose` subcommand and return the completed process."""
    command = [_docker(), "compose", "-f", str(compose_file), "-p", project, *args]
    try:
        return subprocess.run(command, capture_output=True, text=True,
                              timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        # Never echo the captured output: it can carry registry or token material.
        raise ComposeError(f"无法执行 docker compose {args[0]}（{type(exc).__name__}）；"
                           "请确认 Docker 守护进程正在运行") from exc


def _containers(*, compose_file, project):
    result = _compose(["ps", "--format", "json"], compose_file=compose_file, project=project)
    if result.returncode != 0:
        raise ComposeError("docker compose ps 执行失败；请确认 Docker Compose 可用")
    return _parse_ps(result.stdout)


def _parse_ps(text):
    """Parse `docker compose ps --format json` in both output shapes.

    Compose v2.21+ prints a JSON array; older 2.x printed one JSON object per
    line. Anything else is a broken probe, not an empty project.
    """
    text = (text or "").strip()
    if not text:
        return []
    try:
        value = json.loads(text)
    except ValueError:
        rows = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except ValueError as exc:
                raise ComposeError("docker compose ps 输出了无法解析的 JSON") from exc
        return [row for row in rows if isinstance(row, dict)]
    if isinstance(value, dict):
        return [value]
    if isinstance(value, list):
        return [row for row in value if isinstance(row, dict)]
    raise ComposeError("docker compose ps 输出了无法解析的 JSON")


def _container_state(rows):
    """Report (running, broken, label) for the project's containers.

    ``label`` is built from the state/health fields only: it never carries
    container output, so it is safe to put in an error message.
    """
    if not rows:
        return False, False, "尚未创建"
    labels = []
    running = True
    broken = False
    for row in rows:
        state = str(row.get("State") or row.get("state") or "unknown").lower()
        health = str(row.get("Health") or row.get("health") or "").lower()
        labels.append(state + ("/" + health if health else ""))
        # ``unless-stopped`` brings a crashed container back; only a container
        # that is up counts as deployed. An unhealthy one is already broken.
        if state != "running":
            running = False
        if state == "running" and health == "unhealthy":
            broken = True
            running = False
    return running, broken, ",".join(labels)


def _failure_message(project, compose_file, label):
    return (
        f"Docker 部署失败：Compose 项目 {project} 的容器没有进入运行状态"
        f"（最后状态：{label}）。已停止并清理本次创建的容器。\n"
        f"排查：docker compose -f {compose_file} -p {project} logs --tail 50\n"
        "Worker 由镜像自带入口启动（ENTRYPOINT python3 -I /opt/proofmesh/worker.pyz），"
        f"如果日志显示找不到该入口或 python3，说明所用镜像不是已发布的参与者镜像；"
        f"请用 --verifier-image {STABLE_TAG} 或 {VERSION_TAG_PREFIX}<版本>。\n"
        "如果日志显示 token 无权限：受管 token 是 0600，容器以镜像用户运行"
        "（镜像 USER verifier 是 uid 1000），请让运行安装器的用户 uid 与镜像用户一致。")


def _update_failure_message(project, compose_file, label):
    """What a failed redeploy reports before the rollback outcome is added."""
    return (
        f"Compose 项目 {project} 的新配置没有进入运行状态（最后状态：{label}）。\n"
        f"排查：docker compose -f {compose_file} -p {project} logs --tail 50")


def _wait_running(*, compose_file, project, message=_failure_message):
    """Poll until every container of the project is running, or give up."""
    deadline = time.monotonic() + POLL_TIMEOUT
    label = "尚未创建"
    while True:
        rows = _containers(compose_file=compose_file, project=project)
        running, broken, label = _container_state(rows)
        if running:
            return label
        if broken or time.monotonic() >= deadline:
            raise ComposeError(message(project, compose_file, label))
        time.sleep(POLL_INTERVAL)


def _down(compose_file, project):
    """Best-effort `compose down`; the original failure is what the user needs."""
    try:
        _compose(["down"], compose_file=compose_file, project=project)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass


def _up(*, compose_file, project, force_recreate=False, message=_failure_message):
    """`up -d --pull always` one revision, then verify it keeps running.

    ``compose_file`` may be the candidate file: the project name is pinned with
    ``-p``, so Compose treats both revisions as the same project and replaces
    the running container instead of starting a second one.
    """
    args = ["up", "-d", "--pull", "always"]
    if force_recreate:
        # The candidate lives at a different path; recreate rather than let
        # Compose decide the running container is close enough to keep.
        args.append("--force-recreate")
    result = _compose(args, compose_file=compose_file, project=project)
    if result.returncode != 0:
        raise ComposeError(message(project, compose_file, "up 返回非零"))
    _wait_running(compose_file=compose_file, project=project, message=message)


def _start(entry):
    """First install: start the project; on failure remove what this run created."""
    compose_file = entry["compose_file"]
    project = entry["project"]
    print(f"启动 Verifier 容器（Compose 项目 {project}）…", flush=True)
    try:
        _up(compose_file=compose_file, project=project)
    except BaseException:
        # A half-started project would keep a failing container (and its
        # restart policy) around; remove exactly what this run created.
        _down(compose_file, project)
        raise


def _restore_previous(entry):
    """Bring the ledger's revision back up after a failed update; never raises.

    ``entry["compose_file"]`` was not touched by the failed update, so this is
    the exact revision that was running before. It must be an ``up``, never a
    ``down``: a down would delete the old service the update has to preserve.
    """
    compose_file, project = entry["compose_file"], entry["project"]
    try:
        result = _compose(["up", "-d", "--force-recreate"],
                          compose_file=compose_file, project=project)
        if result.returncode != 0:
            return False
        _wait_running(compose_file=compose_file, project=project,
                      message=_update_failure_message)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    return True


def _redeploy(previous, *, entry, planned, token, token_before):
    """Replace a running project with a candidate revision.

    Two phases keep a failed update from leaving the installation half
    replaced:

    * the candidate is prepared first (``_write_candidate()``). It is this
      run's own file, and failing here leaves the shared token file — the one
      the *running* container mounts — completely untouched;
    * only then is the token published and the candidate started. From that
      point both revisions bind the same host token path, so a failure restores
      the previous token bytes first, then re-raises the old revision with
      ``up -d`` (never ``down``) and leaves the ledger untouched. A successful
      start is the only path that publishes the candidate as ``compose.yml``.
    """
    compose_file = Path(planned["directory"]) / COMPOSE_NAME
    project = planned["project"]
    candidate = _write_candidate(planned)
    try:
        _publish_token(planned, token)
    except BaseException as failure:
        candidate.unlink(missing_ok=True)
        if not _restore_token(Path(planned["token"]), token_before):
            raise ComposeError(
                "更新 Verifier Worker 失败：受管 token 文件没能恢复旧内容；"
                f"旧服务仍在运行，但它挂载的 {planned['token']} 可能已被改动。"
                f"请先恢复该文件的内容，再执行 docker compose -f "
                f"{previous['compose_file']} -p {previous['project']} up -d") from failure
        raise
    print(f"更新 Verifier 容器（Compose 项目 {project}）…", flush=True)
    try:
        _up(compose_file=candidate, project=project, force_recreate=True,
            message=_update_failure_message)
    except BaseException as failure:
        credentials = _restore_token(Path(planned["token"]), token_before)
        restored = _restore_previous(previous) if credentials else False
        candidate.unlink(missing_ok=True)
        if not isinstance(failure, ComposeError):
            raise
        if not credentials:
            note = ("更新失败，并且受管 token 文件没能恢复旧内容；旧服务未重建。"
                    f"请先恢复 {planned['token']} 的内容，再执行 docker compose -f "
                    f"{previous['compose_file']} -p {previous['project']} up -d")
        elif restored:
            note = ("更新失败，已恢复受管 token 并已用上一个 compose.yml 重新启动旧服务；"
                    "账本仍记录旧版本。")
        else:
            note = ("更新失败，受管 token 已恢复，但用上一个 compose.yml 恢复旧服务也失败了；"
                    "请手动执行 docker compose -f "
                    f"{previous['compose_file']} -p {previous['project']} up -d")
        raise ComposeError(
            f"更新 Verifier Worker 失败：{failure}\n{note}") from failure
    os.replace(candidate, compose_file)
    components.upsert_worker(entry, previous=previous)


def install(*, release, host, name, role, token_file, image=None):
    """Deploy one Verifier Worker as a Compose project and record it.

    A re-run over an installed project is an update: the candidate Compose file
    and the managed token are both prepared inside ``_redeploy()``, candidate
    first, because the old container and the candidate mount the same host token
    path. A failed candidate therefore never touches that credential, and a
    failed candidate start gets the old token back before the old revision is
    re-raised.
    """
    from .worker import read_token_file, release_manifest

    validate_host_url(host, secure_for="verifier enrollment")
    _check_name(name)
    manifest = release_manifest(release)
    token = read_token_file(token_file)
    planned = _project(name=name, host=host, manifest=manifest, image=image)
    entry = _entry(name=name, role=role, host=host, manifest=manifest, written=_written(planned))
    previous = next((item for item in components.load()["workers"]
                     if item.get("name") == name and item.get("mode") == "docker"), None)
    token_path = Path(planned["token"])
    token_before = _token_snapshot(token_path) if previous is not None else None
    if previous is not None:
        # A re-run of the installer over an installed project is an update: the
        # same candidate/rollback path keeps a failing revision from tearing
        # down the running one. _redeploy() prepares the candidate before it
        # publishes this run's token bytes.
        _redeploy(previous, entry=entry, planned=planned, token=token,
                  token_before=token_before)
        return entry
    _publish_token(planned, token)
    _publish(planned)
    _start(entry)
    components.upsert_worker(entry)
    return entry


def update(entry, release):
    """Redeploy an installed Docker Worker, possibly from a newer release.

    The image reference comes from the new hand-off when it declares one for the
    tier, otherwise the installed reference is kept. The project is always
    re-raised with ``--pull always``: that is this mode's "restart". The
    candidate is prepared before this run's token bytes are published, so a
    candidate that cannot be written leaves the credential the running
    container mounts exactly as it was.
    """
    from .worker import read_token_file, release_manifest

    manifest = release_manifest(release)
    runtime = manifest.get("runtime")
    images = runtime.get("images") if isinstance(runtime, dict) else None
    key = TIER_IMAGE_KEYS.get(tier_of(manifest))
    declared = images.get(key) if isinstance(images, dict) and key else None
    reference = declared if isinstance(declared, str) and declared.strip() else entry.get("image")
    token = read_token_file(entry["token_file"])
    planned = _project(name=entry["name"], host=entry["host"], manifest=manifest, image=reference)
    updated = _entry(name=entry["name"], role=entry["role"], host=entry["host"],
                     manifest=manifest, written=_written(planned))
    token_path = Path(planned["token"])
    token_before = _token_snapshot(token_path)
    _redeploy(entry, entry=updated, planned=planned, token=token, token_before=token_before)
    return {"name": updated["name"], "version": updated["version"],
            "updated": updated["version"] != entry.get("version")
                       or updated["image"] != entry.get("image"),
            "redeployed": True, "ok": True, "mode": "docker", "service": ""}


def remove_directory(name):
    """Delete the managed project directory (compose file and token copy)."""
    target = directory(name)
    if target.parent != verifier_root(name).parent:
        raise ValueError("refusing to remove a directory outside the managed root")
    shutil.rmtree(target, ignore_errors=True)
    return target


def remove(entry):
    """Stop the Compose project and delete the managed directory.

    The stop comes first: a project that does not stop keeps its directory, its
    token copy and its ledger record, exactly like a Worker unit that does not
    stop (issue #20).
    """
    compose_file, project = entry["compose_file"], entry["project"]
    result = _compose(["down"], compose_file=compose_file, project=project)
    if result.returncode != 0:
        raise ComposeError(
            f"无法停止 Compose 项目 {project}；受管目录与账本已保留。\n"
            f"请手动执行 docker compose -f {compose_file} -p {project} down 后重试")
    remove_directory(entry["name"])
