"""Optional Verifier Worker component manager.

The Worker is an Engine artifact, not part of this package. The client only
downloads a release descriptor, verifies the artifact, writes a private token
file and registers an independent user service.
"""

from contextlib import nullcontext
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from . import components, docker_worker
from .paths import data_root, worker_root
from .service import register_user_unit, remove_user_unit, restart_user_unit, user_unit_status
from .util import installation_lock
from .validation import validate_host_url

MANIFEST = "worker-bundle.json"
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}")
ROLE = re.compile(r"(?:draft_verifier|trusted_verifier)")
SHA256 = re.compile(r"[a-f0-9]{64}")


def _source_is_url(source):
    parts = urlsplit(str(source))
    return parts.scheme in ("http", "https")


def _read(source, path):
    if _source_is_url(source):
        request = Request(str(source).rstrip("/") + "/" + path)
        with urlopen(request, timeout=30) as response:
            return response.read()
    return (Path(source) / path).read_bytes()


def _manifest(source):
    try:
        value = json.loads(_read(source, MANIFEST))
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        raise ValueError("worker release has no valid " + MANIFEST) from exc
    if not isinstance(value, dict) or value.get("schema") != 1:
        raise ValueError("unsupported worker bundle manifest")
    for key in ("worker_version", "artifact", "argv"):
        if key not in value:
            raise ValueError(f"worker bundle manifest has no {key}")
    artifact = value["artifact"]
    if not isinstance(artifact, str) or Path(artifact).name != artifact or not artifact:
        raise ValueError("worker artifact must be a plain file name")
    files = value.get("files")
    if not isinstance(files, dict) or not isinstance(files.get(artifact), dict):
        raise ValueError("worker bundle manifest has no artifact entry")
    entry = files[artifact]
    if not isinstance(entry.get("sha256"), str) or not SHA256.fullmatch(entry["sha256"]):
        raise ValueError("worker artifact has an invalid SHA-256")
    if "size" in entry and (type(entry["size"]) is not int or entry["size"] < 0):
        raise ValueError("worker artifact has an invalid size")
    if not isinstance(value["argv"], list) or not value["argv"] or \
            any(not isinstance(item, str) for item in value["argv"]):
        raise ValueError("worker bundle manifest has an invalid argv")
    return value


def release_manifest(source):
    """Validate and return a release descriptor (directory or HTTPS base)."""
    return _manifest(source)


def _artifact(source, manifest):
    name = manifest["artifact"]
    data = _read(source, name)
    entry = manifest["files"][name]
    if hashlib.sha256(data).hexdigest() != entry["sha256"]:
        raise ValueError("worker artifact checksum mismatch")
    if "size" in entry and len(data) != entry["size"]:
        raise ValueError("worker artifact size mismatch")
    return data


def _token(path):
    path = Path(path).expanduser()
    try:
        with path.open("rb") as stream:
            if os.name != "nt" and os.fstat(stream.fileno()).st_mode & 0o077:
                raise ValueError(f"worker token file must be private (chmod 600 {path})")
            value = stream.read().decode("utf-8").strip()
    except OSError as exc:
        raise ValueError(f"cannot read worker token file: {exc}") from exc
    if not value:
        raise ValueError("worker token file is empty")
    return value


def _argv(manifest, python, artifact, host, token_file, project_dir=None):
    values = {"python": python, "artifact": str(artifact), "host": host,
              "token_file": str(token_file)}
    if project_dir is not None:
        values["project_dir"] = str(project_dir)
    try:
        return [item.format(**values) for item in manifest["argv"]]
    except (KeyError, ValueError) as exc:
        raise ValueError("worker bundle argv uses an unknown placeholder") from exc


def project_directory(value):
    """Return the absolute directory a Worker must run in (None keeps the cwd)."""
    path = Path(os.path.abspath(os.path.expanduser(str(value))))
    if not path.is_dir():
        raise ValueError("worker project directory does not exist: " + str(path))
    return path


def _write_private(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".proofmesh-worker-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _record(entry):
    components.upsert_worker(entry)


def install(release, host, name, role, token_file, *, python=None, service=True,
            project_dir=None, image=None):
    validate_host_url(host, secure_for="verifier enrollment")
    if not NAME.fullmatch(name or ""):
        raise ValueError("worker name must start with a letter/digit and use letters, digits, '.', '_' or '-'")
    if not ROLE.fullmatch(role or ""):
        raise ValueError("worker role must be draft_verifier or trusted_verifier")
    project = project_directory(project_dir) if project_dir is not None else None
    directory = worker_root(host, name)
    directory.mkdir(parents=True, exist_ok=True)
    with installation_lock(directory) if image else nullcontext():
        return _install_component(release, host, name, role, token_file, python, service, project, image, directory)


def _install_component(release, host, name, role, token_file, python, service, project, image, directory):
    existing = next((item for item in components.load()["workers"] if item["name"] == name), None)
    if existing and (existing["host"] != host or bool(existing.get("compose_file")) != bool(image)):
        raise ValueError("Worker name already used by a different host or deployment mode")
    token = _token(token_file)
    manifest = _manifest(release) if release is not None else None
    data = _artifact(release, manifest) if manifest else None
    artifact = directory / manifest["artifact"] if manifest else None
    if image and artifact is not None:
        # Keep the previous Compose file's bind mount intact until the new revision is healthy.
        artifact = directory / "releases" / manifest["files"][manifest["artifact"]]["sha256"] / artifact.name
    if artifact is not None:
        _write_private(artifact, data)
    token_path = directory / "token"
    if image:
        if artifact is not None:
            artifact.chmod(0o644)  # Public release mounted read-only by the container UID.
        # Keep the active token available for status checks and update retries.
        with tempfile.TemporaryDirectory(dir=directory) as staging:
            candidate_token = Path(staging) / "token"
            _write_private(candidate_token, token.encode("utf-8"))
            file = docker_worker.start(host, directory, candidate_token, image, role, artifact)
            os.replace(candidate_token, token_path)
        entry = {"name": name, "role": role, "host": host, "version": manifest["worker_version"] if manifest else docker_worker.IMAGE,
                 "compose_file": str(file), "image": image, "bundle_override": bool(manifest), "artifact": str(artifact or file), "token_file": str(token_path),
                 "service": "", "updated_at": datetime.now(timezone.utc).isoformat()}
        _record(entry)
        return entry
    _write_private(token_path, token.encode("utf-8"))
    os.chmod(token_path, 0o600) if os.name != "nt" else None
    argv = _argv(manifest, python or sys.executable, artifact, host, token_path, project)
    service_name = "proofmesh-worker-" + name if service else ""
    entry = {
        "name": name,
        "role": role,
        "host": host,
        "version": manifest["worker_version"],
        "artifact": str(artifact),
        "sha256": manifest["files"][manifest["artifact"]]["sha256"],
        "token_file": str(token_path),
        "argv": argv,
        "python": python or sys.executable,
        "service": service_name,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    if project is not None:
        # Absolute Worker cwd: systemd gets it as WorkingDirectory=, and platforms
        # without a unit (Windows/manual) keep it here as the launch configuration.
        entry["project_dir"] = str(project)
    if service:
        extra = {} if project is None else {"working_directory": str(project)}
        try:
            registered = register_user_unit(service_name, f"ProofMesh Worker {name}", argv, **extra)
        except (OSError, subprocess.SubprocessError):
            registered = False
        if not registered:
            entry["service"] = ""
            entry["manual"] = True
    _record(entry)
    return entry


def update(release, name=None):
    entries = [item for item in components.load()["workers"] if name is None or item.get("name") == name]
    if not entries:
        raise ValueError("no matching Verifier Worker is installed")
    results = []
    for current in entries:
        if current.get("compose_file"):
            image = docker_worker.prepare_image()
            if release is None and current.get("bundle_override"):
                raise ValueError("provide --release to update a custom Worker bundle")
            entry = install(release, current["host"], current["name"], current["role"], current["token_file"], image=image)
            results.append({**entry, "updated": True, "restarted": True})
            continue
        if release is None:
            raise ValueError("provide --release to update a directly installed Worker")
        manifest = _manifest(release)
        artifact = _artifact(release, manifest)
        expected = manifest["files"][manifest["artifact"]]["sha256"]
        artifact_updated = current.get("sha256") != expected
        service_name = current.get("service")
        if artifact_updated:
            target = Path(current["artifact"]).with_name(manifest["artifact"])
            token_path = Path(current["token_file"])
            project = (project_directory(current["project_dir"])
                       if current.get("project_dir") else None)
            argv = _argv(manifest, current.get("python", sys.executable), target,
                         current["host"], token_path, project)
            _write_private(target, artifact)
            current = {**current, "version": manifest["worker_version"], "artifact": str(target),
                       "sha256": expected, "argv": argv,
                       "updated_at": datetime.now(timezone.utc).isoformat()}
            if service_name:
                current["restart_required"] = True
            _record(current)

        result = {**current, "updated": artifact_updated}
        if service_name and current.get("restart_required"):
            result["restarted"] = restart_user_unit(service_name)
            if result["restarted"]:
                settled = current.copy()
                del settled["restart_required"]
                # A slow restart may overlap a newer update or removal.
                components.upsert_worker(settled, previous=current)
                del result["restart_required"]
            else:
                result["ok"] = False
                result["error"] = "worker service did not restart; retry the update or restart it manually"
        elif artifact_updated:
            result["restarted"] = False
        results.append(result)
    return results


def remove(name):
    document = components.load()
    current = next((item for item in document["workers"] if item.get("name") == name), None)
    if current is None:
        raise ValueError("Verifier Worker is not installed: " + name)
    if current.get("compose_file"):
        docker_worker.compose(current["compose_file"], "down")
        identity = json.loads(Path(current["compose_file"]).read_text(encoding="utf-8"))["volumes"]["identity"]["name"]
        subprocess.run(["docker", "volume", "rm", identity], check=True)
    if current.get("service"):
        remove_user_unit(current["service"])
    directory = Path(current["artifact"]).parent
    if directory.parent == data_root() / "worker" or data_root() / "worker" in directory.parents:
        shutil.rmtree(directory, ignore_errors=True)
    components.remove_worker(name)
    return current


def status(name=None):
    rows = [row for row in components.describe() if row.get("type") == "worker"]
    return [row for row in rows if name is None or row.get("name") == name]


def unit_status(entry):
    return user_unit_status(entry["service"]) if entry.get("service") else "manual"
