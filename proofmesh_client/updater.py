"""Client self-update from a Host bundle or a pinned release tag.

The Host advertises a bundle manifest next to the legacy ``client.pyz`` paths.
An installed zipapp verifies the archive digest and replaces itself atomically;
a pip installation can still install a pinned ``proofmesh-client`` tag.
"""

import hashlib
from io import BytesIO
import json
import os
from pathlib import PurePosixPath
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request
from zipfile import BadZipFile, ZipFile

from . import __version__
from .http_transport import build_opener
from .service import has_systemctl
from .stdio import NoRedirect
from .validation import validate_host_url

DEFAULT_UPGRADE_REPO = "https://github.com/ProofMesh-org/proofmesh-client.git"
INSTALL_TIMEOUT = 600
VERSION_CHECK_TIMEOUT = 30
SEMVER = re.compile(r"v?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)", re.ASCII)
SHA256 = re.compile(r"[a-f0-9]{64}")


def parse_semver(value):
    match = SEMVER.fullmatch(value) if isinstance(value, str) else None
    if match:
        try:
            return tuple(map(int, match.groups()))
        except ValueError:  # Python limits conversions of extremely long integers.
            pass
    return None


def normalize_version(value):
    parts = parse_semver(value)
    if parts is None:
        raise ValueError("expected a release version such as 2.15.0")
    return ".".join(map(str, parts))


def is_newer_version(current, target):
    current, target = parse_semver(current), parse_semver(target)
    return current is not None and target is not None and target > current


def build_upgrade_spec(target_version, source=None):
    repo = DEFAULT_UPGRADE_REPO if source is None else os.fspath(source)
    if not repo or repo.startswith(("-", "//", "\\\\")) or any(ord(c) < 32 for c in repo):
        raise ValueError("invalid upgrade source")
    if "://" not in repo:
        directory = Path(repo)
        if directory.is_dir():
            if target_version is not None:
                normalize_version(target_version)
            return str(directory.resolve())
        raise ValueError("upgrade source directory does not exist")
    ver = normalize_version(target_version)
    repo = repo.removeprefix("git+").rstrip("/")
    parts = urlsplit(repo)
    if (not repo.startswith("https://") or not parts.hostname
            or not re.fullmatch(r"[A-Za-z0-9.\-:\[\]]+", parts.netloc)
            or not re.fullmatch(r"[A-Za-z0-9_./~+-]*", parts.path)
            or "?" in repo or "#" in repo or parts.port == 0):
        raise ValueError("expected a trusted HTTPS git repository without credentials or a ref")
    return f"git+{repo}@v{ver}"


def _read_temp_output(stream):
    stream.seek(0)
    return stream.read().decode("utf-8", errors="replace")


def _run_bounded(run, cmd, *, timeout, cwd=None, env=None):
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        options = dict(stdout=out, stderr=err, timeout=timeout, check=False)
        if cwd is not None:
            options["cwd"] = cwd
        if env is not None:
            options["env"] = env
        completed = run(cmd, **options)
        stdout = completed.stdout if completed.stdout is not None else _read_temp_output(out)
        stderr = completed.stderr if completed.stderr is not None else _read_temp_output(err)
        if isinstance(stdout, bytes):
            stdout = stdout.decode("utf-8", errors="replace")
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", errors="replace")
        return subprocess.CompletedProcess(cmd, completed.returncode, stdout, stderr)


def perform_upgrade(target_version, *, source=None, python_executable=None, runner=None):
    """Install a pinned pip distribution; retained for source/venv installs."""
    run = runner or subprocess.run
    py = python_executable or sys.executable
    result = dict(ok=False, previous_version=__version__, target_version=None,
                  installed_version=None, spec=None, error=None)
    try:
        target = None if target_version is None else normalize_version(target_version)
        result["target_version"] = target
        spec = result["spec"] = build_upgrade_spec(target, source)
        installed = _run_bounded(run, [py, "-m", "pip", "install", "--quiet", "--upgrade", spec],
                                 timeout=INSTALL_TIMEOUT)
        if installed.returncode:
            result["error"] = installed.stderr.strip() or f"pip exited with {installed.returncode}"
            return result
        env = os.environ.copy()
        env.pop("PYTHONPATH", None)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as cwd:
            checked = _run_bounded(run, [py, "-c", "import proofmesh_client; print(proofmesh_client.__version__)"],
                                   cwd=cwd, env=env, timeout=VERSION_CHECK_TIMEOUT)
        if checked.returncode:
            result["error"] = checked.stderr.strip() or "installed version check failed"
            return result
        version = result["installed_version"] = checked.stdout.strip()
        if not version or (target is not None and version != target):
            result["error"] = f"installed version {version!r}, expected {target or 'a version'}"
            return result
        result["ok"] = True
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        result["error"] = str(exc)
    return result


def _request(url, token, path):
    validate_host_url(url, secure_for="client update")
    headers = {"Authorization": "Bearer " + token} if token else {}
    request = Request(url.rstrip("/") + path, headers=headers)
    with build_opener(NoRedirect).open(request, timeout=30) as response:
        return response.read()


def fetch_runtime(url, token=None):
    """Read the Host capability document; older Hosts return 404."""
    try:
        payload = _request(url, token, "/api/runtime")
    except HTTPError as exc:
        if exc.code == 404:
            return {}
        raise
    try:
        value = json.loads(payload)
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError("Host returned an invalid /api/runtime document") from exc
    return value if isinstance(value, dict) else {}


def fetch_sha256(url, token=None):
    payload = _request(url, token, "/client.pyz.sha256")
    try:
        digest = payload.decode("ascii").strip()
    except UnicodeDecodeError as exc:
        raise ValueError("Host returned a non-ASCII client checksum") from exc
    if not SHA256.fullmatch(digest):
        raise ValueError("Host returned an invalid client.pyz SHA-256")
    return digest


def validate_archive(archive):
    """Reject malformed or path-traversing zipapps before replacing the client."""
    try:
        with ZipFile(BytesIO(archive)) as bundle:
            names = bundle.namelist()
    except BadZipFile as exc:
        raise ValueError("downloaded client.pyz is not a valid zipapp") from exc
    if "__main__.py" not in names:
        raise ValueError("downloaded client.pyz has no __main__.py")
    for name in names:
        path = PurePosixPath(name)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError(f"downloaded client.pyz contains an unsafe path: {name}")
    return archive


def fetch_bundle(url, token=None):
    """Read and validate the Host's client bundle manifest."""
    payload = _request(url, token, "/client-bundle.json")
    try:
        manifest = json.loads(payload)
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError("Host returned an invalid client bundle manifest") from exc
    if not isinstance(manifest, dict) or manifest.get("schema") != 1:
        raise ValueError("unsupported client bundle manifest")
    version = manifest.get("client_version")
    if parse_semver(version) is None:
        raise ValueError("client bundle manifest has no valid client_version")
    files = manifest.get("files")
    if not isinstance(files, dict) or not isinstance(files.get("client.pyz"), dict):
        raise ValueError("client bundle manifest has no client.pyz entry")
    return manifest


def download_bundle(url, manifest, token=None):
    """Download client.pyz and verify the manifest digest before returning it."""
    entry = manifest["files"]["client.pyz"]
    expected = entry.get("sha256")
    if not isinstance(expected, str) or not SHA256.fullmatch(expected):
        raise ValueError("client bundle manifest has an invalid SHA-256")
    archive = _request(url, token, "/client.pyz")
    actual = hashlib.sha256(archive).hexdigest()
    if actual != expected:
        raise ValueError("client.pyz checksum mismatch; refusing to replace the running client")
    if "size" in entry and entry["size"] != len(archive):
        raise ValueError("client.pyz size mismatch; refusing to replace the running client")
    return validate_archive(archive)


def download_archive(url, token, expected):
    archive = _request(url, token, "/client.pyz")
    actual = hashlib.sha256(archive).hexdigest()
    if actual != expected:
        raise ValueError("client.pyz checksum mismatch; refusing to replace the running client")
    return validate_archive(archive)


def restart_service(target):
    """Restart the per-profile user service when systemd can run it."""
    if not has_systemctl():
        # macOS ships no systemd and Windows registers a scheduled task, so
        # there is no unit to restart. Probe the platform (CONTRIBUTING) instead
        # of failing on a missing systemctl binary.
        return False
    name = "proofmesh-" + Path(target).parent.name
    try:
        result = subprocess.run(["systemctl", "--user", "restart", name + ".service"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def install_bundle(archive, target=None):
    """Atomically replace the running zipapp, or write it next to a non-zipapp install."""
    validate_archive(archive)
    target = Path(target) if target is not None else Path(sys.argv[0]).resolve()
    if target.suffix != ".pyz":
        target = Path.cwd() / "client.pyz"
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=target.parent, prefix=".proofmesh-client-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(archive)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return str(target)


def _finish_zipapp_update(result, args):
    """Record restart state; an explicit --restart that fails is an update failure."""
    path = result.get("path")
    if getattr(args, "restart", False):
        restarted = restart_service(path) if path else False
        result["restarted"] = restarted
        result["restart_required"] = not restarted
        if not restarted:
            result["ok"] = False
            result["error"] = (
                "client.pyz was updated but the profile service did not restart; "
                "restart it manually or rerun without --restart")
    else:
        result["restart_required"] = True
    return result


def upgrade(args):
    """Hot-update a zipapp from Host artifacts, or install a pinned pip release."""
    result = dict(ok=True, previous_version=__version__, target_version=None, spec=None,
                  update_available=False)
    if args.url is not None:
        manifest = None
        try:
            manifest = fetch_bundle(args.url, args.token)
        except HTTPError as exc:
            if exc.code != 404:
                raise
        if manifest is None:
            return _upgrade_from_artifacts(args, result)
        bundle_version = normalize_version(manifest["client_version"])
        if args.version is not None and normalize_version(args.version) != bundle_version:
            raise ValueError(
                f"Host serves client bundle {bundle_version}, not requested {args.version}")
        target = bundle_version
        newer = is_newer_version(__version__, target)
        result.update(target_version=target, spec="/client.pyz", update_available=newer)
        if args.check or (not newer and args.version is None):
            return result
        if Path(sys.argv[0]).suffix != ".pyz":
            result.update(perform_upgrade(target))
            return result
        archive = download_bundle(args.url, manifest, args.token)
        result["installed_version"] = target
        result["path"] = install_bundle(archive)
        return _finish_zipapp_update(result, args)
    target = args.version
    if target is not None:
        target = normalize_version(target)
    result.update(target_version=target, update_available=is_newer_version(__version__, target))
    if args.check:
        result["spec"] = build_upgrade_spec(target, args.source)
        return result
    result.update(perform_upgrade(target, source=args.source))
    return result


def _upgrade_from_artifacts(args, result):
    """Dev Hosts expose four static files and no version manifest."""
    if args.version is not None:
        raise ValueError("Host has no client bundle manifest; omit --version or use --source")
    runtime = fetch_runtime(args.url, args.token)
    if runtime.get("client_artifacts_hosted") is False:
        raise ValueError(
            "Host does not host client artifacts; deploy the client release directory "
            "or rerun its install.sh")
    remote_sha = fetch_sha256(args.url, args.token)
    local = Path(sys.argv[0]).resolve()
    if local.suffix != ".pyz":
        raise ValueError(
            "Host serves client.pyz but this is not a zipapp install; "
            "rerun the Host install.sh or pass --version/--source")
    current_sha = hashlib.sha256(local.read_bytes()).hexdigest()
    update = current_sha != remote_sha
    result.update(spec=f"sha256:{remote_sha[:12]}", update_available=update,
                  current_sha256=current_sha, remote_sha256=remote_sha)
    if args.check or not update:
        return result
    archive = download_archive(args.url, args.token, remote_sha)
    result["path"] = install_bundle(archive)
    result["installed_version"] = None
    return _finish_zipapp_update(result, args)
