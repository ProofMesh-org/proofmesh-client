"""Optional Verifier Worker component manager.

The Worker is an Engine artifact, not part of this package. The client only
downloads a release descriptor, verifies the artifact, writes a private token
file and registers an independent user service.
"""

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

from . import components
from .paths import data_root, worker_root
from .service import (
    register_user_unit, remove_user_unit, restart_user_unit, restore_user_unit,
    snapshot_user_unit, stop_user_unit, user_unit_status)
from .util import write_private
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


def read_token_file(path):
    """Read and validate a private Worker device token file."""
    return _token(path)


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
    write_private(path, data)


def _record(entry):
    components.upsert_worker(entry)


def _staged_copy(staging, label, path):
    """Copy one managed file into the rollback staging directory, or return None.

    The copy is written 0600 exactly like the files this module publishes, and
    it only exists for the duration of one install(): committing or rolling
    back removes it with the staging directory.
    """
    if path is None or not path.is_file():
        return None
    copy = Path(staging) / label
    _write_private(copy, path.read_bytes())
    return copy


def _restore_files(backups, created):
    """Put the bytes a failed install replaced back on disk.

    ``backups`` maps each final path to the private copy taken before the write,
    so the artifact and token the surviving ledger row points at are restored
    byte for byte. Files this run created and the previous installation never
    had (a release that renames its artifact) are removed instead: the ledger
    must not come to describe files that do not exist.
    """
    for target, backup in backups.items():
        _write_private(target, Path(backup).read_bytes())
    for target in created:
        Path(target).unlink(missing_ok=True)


def _discard_unit(service_name):
    """Best-effort removal of a unit this run registered but never recorded.

    A first install that dies after registering its unit would otherwise leave
    it enabled and running outside the ledger, where worker.remove() never
    looks. Failing to remove it must not replace the install error itself.
    """
    try:
        remove_user_unit(service_name)
    except (OSError, subprocess.SubprocessError):
        pass


def install(release, host, name, role, token_file, *, python=None, service=True,
            project_dir=None):
    """Install (or update) one direct-mode Verifier Worker.

    An install whose name is already in the ledger is an update: it replaces
    the artifact bytes and the token copy the running service starts with. Both
    are snapshotted first, because a failed registration must leave that
    service with the bytes its surviving ledger row describes; only a first
    install (no row) has nothing to restore and removes what it created.

    The unit definition is part of that state. ``restart`` is the last
    registration step, so a failed registration has already restored the old
    unit text (register_user_unit() does that) and never leaves the new
    definition started. The only failure after registration is the ledger
    write, and by then the unit on disk *is* the new definition (a renamed
    artifact, a new WorkingDirectory); restarting it would start a release this
    rollback just deleted. So the update path snapshots the unit before
    registering, and that rollback puts the old definition and its enablement
    back, reloads systemd, and only then restarts the service it was running
    before (a unit that was *not* running before is stopped instead, which is
    the state registration's own start replaced). A failed restart step has
    already stopped the old unit, so the rollback starts it again once the old
    bytes are back.
    """
    validate_host_url(host, secure_for="verifier enrollment")
    if not NAME.fullmatch(name or ""):
        raise ValueError("worker name must start with a letter/digit and use letters, digits, '.', '_' or '-'")
    if not ROLE.fullmatch(role or ""):
        raise ValueError("worker role must be draft_verifier or trusted_verifier")
    # Derived from the arguments alone, and computed before any step that can
    # fail: the rollback branch below reads it, so a failed artifact/token write
    # or an unresolvable manifest argv must surface as the real OSError/ValueError
    # instead of an UnboundLocalError raised while handling it.
    service_name = "proofmesh-worker-" + name if service else ""
    # The ledger is keyed by name, so this is the row an install with the same
    # name replaces. It decides whether a failed registration is a first
    # install or a failed update of a service the user already runs, and it
    # names the artifact and token bytes that service starts with today.
    previous = next((item for item in components.load()["workers"]
                     if item.get("name") == name), None)
    project = project_directory(project_dir) if project_dir is not None else None
    token = _token(token_file)
    manifest = _manifest(release)
    data = _artifact(release, manifest)
    directory = worker_root(host, name)
    existed = directory.is_dir()
    directory.mkdir(parents=True, exist_ok=True)
    artifact = directory / manifest["artifact"]
    token_path = directory / "token"
    old_artifact = Path(previous["artifact"]) if previous and previous.get("artifact") else None
    old_token = Path(previous["token_file"]) if previous and previous.get("token_file") else None
    staging = tempfile.TemporaryDirectory(prefix=".proofmesh-rollback-", dir=directory)
    try:
        # The same-name update overwrites the artifact and token the running
        # service still reads, so both are copied aside before the new bytes
        # land. A first install has nothing to keep and takes no backup.
        backups = {}
        for label, path in (("artifact", old_artifact), ("token", old_token)):
            copy = _staged_copy(staging.name, label, path)
            if copy is not None:
                backups[path] = copy
        created = [target for target in (artifact, token_path)
                   if not os.path.lexists(target)]
        registered = False
        # Set immediately before register_user_unit() and nowhere else: the
        # rollback may only touch systemd when this run actually asked it to
        # change something. A failure in any earlier step leaves the live
        # service exactly as this run found it.
        registration_attempted = False
        unit_before = None
        try:
            _write_private(artifact, data)
            _write_private(token_path, token.encode("utf-8"))
            os.chmod(token_path, 0o600) if os.name != "nt" else None
            argv = _argv(manifest, python or sys.executable, artifact, host, token_path, project)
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
                # Absolute Worker cwd: systemd gets it as WorkingDirectory=, and
                # platforms without a unit (Windows/manual) keep it here as the
                # launch configuration.
                entry["project_dir"] = str(project)
            if service:
                extra = {} if project is None else {"working_directory": str(project)}
                if previous is not None and previous.get("service"):
                    # The surviving row already names this unit, so registration
                    # is about to replace the definition that row points at.
                    # register_user_unit() forgets its own snapshot once it
                    # succeeds, and the ledger write below is the one step after
                    # it that can still fail: keep our own copy so the rollback
                    # can put back the unit text (and the running state) the row
                    # names instead of restarting this run's definition.
                    unit_before = snapshot_user_unit(service_name)
                registration_attempted = True
                try:
                    registered = register_user_unit(
                        service_name, f"ProofMesh Worker {name}", argv, **extra)
                except (OSError, subprocess.SubprocessError):
                    registered = False
                if not registered:
                    if previous is not None and previous.get("service"):
                        # This run was updating a Worker that already had a
                        # service. register_user_unit() has just put the
                        # previous definition and its autostart link back, so
                        # the unit on disk is the one the old ledger row points
                        # at. Keep that row untouched (service, artifact, token
                        # and project_dir) and fail loudly: rewriting it as
                        # manual would hide the restored unit from
                        # worker.remove()/--uninstall, leaving it enabled
                        # outside the ledger.
                        raise ValueError(
                            f"未能更新 Verifier Worker {name} 的用户服务：systemd 拒绝了新的单元定义，"
                            "已恢复上一个单元及其原来的自启状态，并写回旧制品与旧 token 字节；"
                            "账本仍保留原来的服务记录。请检查 systemd --user 后重试安装。")
                    # A first install (no row, or a row that was already manual)
                    # falls back to the documented manual mode instead of
                    # failing the install; its files are what manual mode runs.
                    entry["service"] = ""
                    entry["manual"] = True
            _record(entry)
            return entry
        except BaseException:
            _restore_files(backups, created)
            owns_unit = previous is not None and previous.get("service")
            if registered and service_name:
                if owns_unit:
                    # register_user_unit() returned True, so the new definition
                    # is installed, enabled and its process already runs the new
                    # bytes while the disk just went back to the old release.
                    # The only step after registration is the ledger write, and
                    # that is what failed. Restarting now would start this run's
                    # definition (a renamed artifact, a new WorkingDirectory)
                    # against bytes the rollback has already replaced, so the old
                    # unit text and its enablement go back on disk and systemd
                    # re-reads them first.
                    if unit_before is not None and restore_user_unit(service_name, unit_before):
                        if unit_before.get("active") is False:
                            # It was not running before this run: registration
                            # started it, so the pre-run state is a stop. Restart
                            # would leave a process the row never described.
                            stop_user_unit(service_name)
                        else:
                            # It was running (or systemd could not say, and a
                            # restart of the restored definition is the safe
                            # side): make the live process match the old row.
                            restart_user_unit(service_name)
                    else:
                        # There was no unit file to restore (the row named one the
                        # user removed) or the old definition could not be written
                        # back. The unit on disk is still this run's definition,
                        # so restarting it would start a release this rollback no
                        # longer owns: drop the unit this run registered, exactly
                        # like a first install does. The definition that could not
                        # be restored is named in the error that follows.
                        _discard_unit(service_name)
                else:
                    # No surviving ledger row owns a unit (a first install, or a
                    # previous row that was already manual), so an enabled
                    # leftover would be invisible to every later remove.
                    _discard_unit(service_name)
            elif registration_attempted and owns_unit and service_name:
                # Registration failed and register_user_unit() restored the old
                # definition and autostart link itself, so only the running state
                # is left to put back — and only when this run was the one that
                # asked systemd to change it.
                if unit_before is None:
                    # No unit file to compare against: registration created one
                    # and its own failure path removed it again, so there is
                    # nothing running to go back to.
                    pass
                elif unit_before.get("active") is False:
                    # systemd said the service was not running before this run.
                    # A failed restart may already have stopped it; a start would
                    # be this rollback inventing a service the user had stopped,
                    # so stop instead (a no-op when it is already down).
                    stop_user_unit(service_name)
                elif user_unit_status(service_name) in ("inactive", "failed"):
                    # It was running (or systemd could not say, and restarting the
                    # restored definition is the safe side) and a failed restart
                    # step has already stopped it (systemd stops before it
                    # starts), so start it again on the restored bytes.
                    restart_user_unit(service_name)
            raise
    finally:
        staging.cleanup()
        if not existed:
            # A first install that failed leaves a directory that only held this
            # run's files: drop it instead of an empty managed path. Temporary
            # errors keep the directory, exactly like remove() does.
            try:
                directory.rmdir()
            except OSError:
                pass


def update(release, name=None, *, restart=False):
    entries = [item for item in components.load()["workers"] if name is None or item.get("name") == name]
    if not entries:
        raise ValueError("no matching Verifier Worker is installed")
    results = []
    for current in entries:
        if current.get("mode") == "docker":
            # A row the removed installer Docker line wrote. Its container is now
            # the hand-written deploy/verifier/compose.yml, so this command must
            # not touch it (the row has no `artifact` path to update either).
            results.append({**current, "updated": False, "ok": False,
                            "error": "legacy container record: redeploy with deploy/verifier/compose.yml, "
                                     "then clear this row with `worker remove --name "
                                     + str(current.get("name")) + "`"})
            continue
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
        elif restart and service_name:
            # `worker update --restart` forces a restart even when the artifact
            # did not change (for example after an operator-side config edit).
            result["restarted"] = restart_user_unit(service_name)
            if not result["restarted"]:
                result["ok"] = False
                result["error"] = "worker service did not restart; retry the update or restart it manually"
        elif artifact_updated:
            result["restarted"] = False
        results.append(result)
    return results


def remove(name):
    """Stop and remove one Verifier Worker.

    The service stop comes first and is the only step that may abort:
    remove_user_unit() raises while the unit file survives, so a Worker that
    does not stop keeps its artifact, token and ledger row for a retry. A unit
    systemd has already forgotten (stop exits 5 with the file gone) counts as
    removed and the cleanup continues.
    """
    document = components.load()
    current = next((item for item in document["workers"] if item.get("name") == name), None)
    if current is None:
        raise ValueError("Verifier Worker is not installed: " + name)
    if current.get("mode") == "docker":
        # Leftover row from the removed installer Docker line: the container and
        # its managed directory belong to the operator now, so only the row goes.
        components.remove_worker(name)
        return current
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
