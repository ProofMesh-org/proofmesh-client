"""Start independent participants using the Engine's published Goldbach image."""

from datetime import datetime, timezone
from pathlib import Path
import json
import os
import shutil
import tempfile
import subprocess
import uuid

from . import components
from .paths import data_root, verifier_root, worker_root
from .util import installation_lock, write_private
from .validation import validate_host_url
from .verifier_container import (
    DEFAULT_REPOSITORY, STABLE_TAG, TOKEN_TARGET, container_argv, manifest_image,
    repository_image, tier_of,
)

IMAGE = f"{DEFAULT_REPOSITORY}:{STABLE_TAG}"
COMPOSE_NAME = "compose.json"
TOKEN_NAME = "token"


MATHLIB_PROBE = "import Mathlib\nexample : Nat.Prime 2 := Nat.prime_two\n"


def compose(file, *args):
    return subprocess.run(["docker", "compose", "-f", str(file), *args],
                          check=True, timeout=300, capture_output=True)


def _pull_digest(reference):
    if "@sha256:" in reference:
        return reference
    subprocess.run(["docker", "pull", reference], check=True, timeout=300)
    refs = json.loads(subprocess.check_output(
        ["docker", "image", "inspect", "--format", "{{json .RepoDigests}}", reference],
        text=True, timeout=30))
    repository = reference.rsplit(":", 1)[0] if ":" in reference.rsplit("/", 1)[-1] else reference
    pinned = next((ref for ref in refs if ref.startswith(repository + "@sha256:")), None)
    if pinned is None:
        # Docker can canonicalize shorthand references to a registry-qualified name.
        if len(refs) == 1 and "@sha256:" in refs[0]:
            return refs[0]
        raise ValueError(f"No registry digest found for {reference}")
    return pinned


def prepare_image():
    try:
        pinned = _pull_digest(IMAGE)
        # Exercise the actual container library before enrolling or rotating a device.
        subprocess.run(["docker", "run", "--rm", "-i", "--network", "none", "--entrypoint", "lake",
                        pinned, "env", "lean", "--stdin"], input=MATHLIB_PROBE,
                       text=True, check=True, timeout=180)
        return pinned
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"Docker verifier image pull or Mathlib preflight failed: {IMAGE}") from exc


def resolve_release(release, image):
    from .worker import release_manifest

    manifest = release_manifest(release) if release is not None else None
    if image is not None:
        return repository_image(image), manifest, False
    declared = manifest_image(manifest, tier_of(manifest)) if manifest else None
    if declared:
        return declared, manifest, False
    return prepare_image(), manifest, manifest is not None


def _lock(name):
    from .worker import NAME

    if not NAME.fullmatch(name or ""):
        raise ValueError("invalid Verifier Worker name")
    directory = data_root() / "worker" / ".locks" / name
    directory.mkdir(parents=True, exist_ok=True)
    return installation_lock(directory)


def _current(name):
    return next((row for row in components.load()["workers"] if row["name"] == name), None)


def _managed_file(entry):
    file = Path(entry["compose_file"])
    allowed = (worker_root(entry["host"], entry["name"]), verifier_root(entry["name"]))
    if (file.parent not in allowed or file.parent.is_symlink() or file.parent.parent.is_symlink()
            or file.name not in (COMPOSE_NAME, "compose.yml") or file.is_symlink()):
        raise ValueError("Verifier Compose file is outside its managed directory")
    return file


def install(release, host, name, role, token_file, *, image, manifest=None, override=True):
    from .worker import NAME, ROLE

    validate_host_url(host, secure_for="verifier enrollment")
    if not NAME.fullmatch(name or "") or not ROLE.fullmatch(role or ""):
        raise ValueError("invalid Verifier Worker name or role")
    with _lock(name):
        previous = _current(name)
        if previous and (previous["host"] != host or not previous.get("compose_file")):
            raise ValueError("Worker name already used by a different host or deployment mode")
        return _install(release, host, name, role, token_file, image, manifest, override, previous)


def _install(release, host, name, role, token_file, image, manifest, override, previous,
             *, preserve_config=False):
    from .worker import _artifact, read_token_file, release_manifest

    manifest = manifest or (release_manifest(release) if release is not None else None)
    file = _managed_file(previous) if previous else worker_root(host, name) / COMPOSE_NAME
    directory = file.parent
    if directory.is_symlink() or directory.parent.is_symlink():
        raise ValueError("Verifier Compose directory must be managed by the installer")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    token = read_token_file(token_file).encode("utf-8")
    artifact = None
    if manifest and override:
        name_in_bundle = manifest["artifact"]
        digest = manifest["files"][name_in_bundle]["sha256"]
        artifact = directory / "releases" / digest / name_in_bundle
        write_private(artifact, _artifact(release, manifest))
        artifact.chmod(0o644)
    tier = tier_of(manifest) if manifest else "basic"
    argv = container_argv(manifest, host, tier) if manifest else None
    version = manifest["worker_version"] if manifest else IMAGE
    if preserve_config:
        tier = previous.get("tier", "basic")
        version = previous["version"]
        argv = _installed_argv(file, previous)
    token_path = directory / TOKEN_NAME
    with tempfile.TemporaryDirectory(dir=directory) as staging:
        candidate_token = Path(staging) / TOKEN_NAME
        write_private(candidate_token, token)
        runtime_image = _pull_digest(image)
        project = start(host, file, candidate_token, runtime_image, role, artifact,
                        previous=previous, argv=argv,
                        readiness=artifact is None and runtime_image.startswith(DEFAULT_REPOSITORY + "@"))
        os.replace(candidate_token, token_path)
    entry = {"name": name, "role": role, "host": host, "mode": "docker",
             "version": version,
             "project": project, "tier": tier, "image": image, "service": "",
             "compose_dir": str(directory), "compose_file": str(file),
             "bundle_override": artifact is not None, "token_file": str(token_path)}
    if artifact is not None:
        entry["artifact"] = str(artifact)
    entry["updated_at"] = datetime.now(timezone.utc).isoformat()
    components.upsert_worker(entry, previous=previous)
    return entry


def update(entry, release):
    from .worker import release_manifest

    name = entry["name"]
    with _lock(name):
        if _current(name) != entry:
            raise ValueError("Verifier Worker changed concurrently; retry the update")
        manifest = release_manifest(release) if release is not None else None
        override = entry.get("bundle_override", False)
        if override and manifest is None:
            raise ValueError("provide --release to update a custom Worker bundle")
        image = manifest_image(manifest, tier_of(manifest)) if manifest else None
        if image is None:
            image = entry["image"]
            if override or (entry["version"] == IMAGE
                            and image.startswith(DEFAULT_REPOSITORY + "@sha256:")):
                image = prepare_image()
        updated = _install(release, entry["host"], name, entry["role"], entry["token_file"],
                           image, manifest, override, entry, preserve_config=manifest is None)
    return {**updated, "updated": True, "redeployed": True, "ok": True}


def _volume_token(image, identity, token):
    write_token = ("import os, sys, tempfile; "
                   "fd, path = tempfile.mkstemp(dir='/var/lib/proofmesh-device'); "
                   "f = os.fdopen(fd, 'wb'); f.write(sys.stdin.buffer.read()); f.close(); "
                   "os.replace(path, '/var/lib/proofmesh-device/token')")
    subprocess.run(["docker", "run", "--rm", "-i", "--network", "none", "--mount",
                    f"type=volume,src={identity},dst=/var/lib/proofmesh-device",
                    "--entrypoint", "python3", image, "-c", write_token],
                   input=token, check=True, timeout=30, capture_output=True)


def _remove_volume(identity):
    subprocess.run(["docker", "volume", "rm", "-f", identity], check=True, timeout=30)


def _previous_document(file):
    text = file.read_text(encoding="utf-8")
    # The target branch originally wrote YAML with a host token bind mount.
    # Its project and service names must survive the migration and any rollback.
    return json.loads(text) if text.lstrip().startswith("{") else None


def _installed_argv(file, entry):
    document = _previous_document(file)
    if document is not None:
        service = next(iter(document["services"].values()))
        # start() escapes dollar signs for Compose when it writes the new file.
        return [item.replace("$$", "$") for item in service["command"]]

    # Legacy YAML installations recorded the unescaped argv in the ledger.
    argv = entry.get("argv")
    if not argv:
        raise ValueError("Cannot recover the installed Worker arguments; provide --release")
    argv = argv.copy()
    argv[argv.index("--token-file") + 1] = TOKEN_TARGET
    return argv


def start(host, file, token_path, image, role, artifact=None, *,
          previous=None, argv=None, readiness=True):
    document = _previous_document(file) if previous else None
    project = (document["name"] if document else previous["project"]
               if previous else "proofmesh-" + uuid.uuid4().hex)
    service_name = (next(iter(document["services"])) if document else
                    "worker" if previous else "verifier")
    identity = project + "_identity"
    previous_volume = document and document.get("volumes", {}).get("identity", {}).get("name")
    if previous_volume:
        previous_image = document["services"][service_name]["image"]
        previous_token = subprocess.check_output(
            ["docker", "run", "--rm", "--network", "none", "--mount",
             f"type=volume,src={previous_volume},dst=/var/lib/proofmesh-device,readonly",
             "--entrypoint", "cat", previous_image, TOKEN_TARGET], timeout=30)
    command = argv or ["--url", host, "--token-file", TOKEN_TARGET,
                       "--worker-id", project, "--tier", "basic", "--sandbox-external"]
    role_flags = ("--only-own", "--admission")
    role_flag = "--admission" if role == "trusted_verifier" else "--only-own"
    if [item for item in command if item in role_flags] != [role_flag]:
        command = [item for item in command if item not in role_flags] + [role_flag]
    command = [item.replace("$", "$$") for item in command]
    if "--worker-id" not in command:
        command.extend(["--worker-id", project])
    volumes = ["identity:/var/lib/proofmesh-device:ro"]
    service = {"image": image, "restart": "unless-stopped", "command": command,
               "volumes": volumes, "environment": {"HOME": "/tmp"},
               "cap_drop": ["ALL"], "security_opt": ["no-new-privileges:true"]}
    if readiness:
        service["environment"]["PROOFMESH_CONTAINER_READINESS"] = "1"
        service["healthcheck"] = {
            "test": ["CMD", "python3", "-c", "import os,time; assert time.time()-os.stat('/tmp/proofmesh-heartbeat').st_mtime < 120"],
            "interval": "5s", "timeout": "3s", "start_period": "180s", "retries": 3,
        }
    if artifact is not None:
        volumes.append({"type": "bind", "source": str(artifact.resolve()).replace("$", "$$"),
                        "target": "/run/proofmesh/worker.pyz", "read_only": True})
        service["entrypoint"] = ["python3", "-I", "/run/proofmesh/worker.pyz"]
    candidate = file.with_name("compose.next" + file.suffix)
    config = {"name": project, "services": {service_name: service},
              "volumes": {"identity": {"name": identity, "external": True}}}
    write_private(candidate, json.dumps(config).encode("utf-8"))
    token = token_path.read_bytes()
    wait = ("--wait", "--wait-timeout", "210")
    try:
        _volume_token(image, identity, token)
        compose(candidate, "up", "-d", "--force-recreate", *wait)
        candidate.replace(file)
    except (OSError, subprocess.SubprocessError, KeyboardInterrupt) as exc:
        if previous:
            try:
                if previous_volume:
                    _volume_token(previous_image, previous_volume, previous_token)
                compose(file, "up", "-d", "--force-recreate", *wait)
                if not previous_volume:
                    _remove_volume(identity)
            except (OSError, subprocess.SubprocessError) as rollback_error:
                raise ValueError("Verifier update failed and rollback could not finish") from rollback_error
            raise ValueError("Verifier update failed; the previous Compose service was restored") from exc
        try:
            compose(candidate, "down")
            _remove_volume(identity)
        except (OSError, subprocess.SubprocessError) as cleanup_error:
            raise ValueError("Verifier install failed and Docker cleanup did not finish") from cleanup_error
        raise ValueError("Verifier did not start or the Host did not acknowledge its heartbeat; "
                         "check the team URL, network and device role before retrying") from exc
    finally:
        candidate.unlink(missing_ok=True)
    return project


def remove(entry):
    with _lock(entry["name"]):
        if _current(entry["name"]) != entry:
            raise ValueError("Verifier Worker changed concurrently; retry removal")
        file = _managed_file(entry)
        if file.parent.exists():
            document = _previous_document(file)
            compose(file, "down")
            if document:
                identity = document.get("volumes", {}).get("identity", {}).get("name")
                if identity:
                    _remove_volume(identity)
            shutil.rmtree(file.parent)
        components.remove_worker(entry["name"])


def host_status(entry):
    """Report the Host's own probe result for this device, never pool-wide capacity."""
    from .provider import Connection

    scope = "仅本人草稿" if entry["role"] == "draft_verifier" else "团队 L1 · 等待 Host 准入"
    try:
        document = _previous_document(Path(entry["compose_file"]))
        worker_id = entry.get("project") or (document and document["name"])
        token = Path(entry["token_file"]).read_text(encoding="utf-8").strip()
        snapshot = Connection(entry["host"], token).request("/api/verifiers")
        worker = next((row for row in snapshot.get("workers", []) if row.get("worker_id") == worker_id), None)
        if worker is None:
            return scope + " · Host 尚未列出本设备"
        if worker.get("status") != "ONLINE":
            return scope + " · Host 未报告在线"
        probe = (worker.get("capability_health") or {}).get("L1_MATHLIB", "等待自检")
        if entry["role"] == "trusted_verifier" and worker.get("trusted") and probe == "HEALTHY":
            scope = "团队 L1 · Host 已确认可信身份和 Mathlib 自检"
        return f"{scope} · Mathlib: {probe} · Host 累计完成 {worker.get('jobs_completed', 0)} 项"
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return scope + " · Host 状态暂不可读"
