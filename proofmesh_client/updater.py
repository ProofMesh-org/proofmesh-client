"""Client self-update from a Host bundle or a pinned release tag.

The Host advertises a bundle manifest next to the legacy ``client.pyz`` paths.
An installed zipapp verifies the archive digest and replaces itself atomically;
a pip installation can still install a pinned ``proofmesh-client`` tag.
"""

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request

from . import __version__
from .http_transport import build_opener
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
    return archive


def install_bundle(archive, target=None):
    """Atomically replace the running zipapp, or write it next to a non-zipapp install."""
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


def upgrade(args):
    """Run a bundle update (``--url``) or a pinned pip install (``--version``/``--source``)."""
    result = dict(ok=True, previous_version=__version__, target_version=None, spec=None,
                  update_available=False)
    if args.url is not None:
        manifest = fetch_bundle(args.url, args.token)
        bundle_version = normalize_version(manifest["client_version"])
        if args.version is not None and normalize_version(args.version) != bundle_version:
            raise ValueError(
                f"Host serves client bundle {bundle_version}, not requested {args.version}")
        target = bundle_version
        newer = is_newer_version(__version__, target)
        result.update(target_version=target, spec="/client.pyz", update_available=newer)
        # A Host can advertise a newer client, but only an explicit --version may downgrade.
        if args.check or (not newer and args.version is None):
            return result
        if not newer and target == __version__ and args.version is None:
            return result
        if Path(sys.argv[0]).suffix != ".pyz":
            # A pip/venv install cannot replace itself with a zipapp. Install the
            # matching pinned distribution instead of dropping a stray client.pyz.
            result.update(perform_upgrade(target))
            return result
        archive = download_bundle(args.url, manifest, args.token)
        result["installed_version"] = target
        result["path"] = install_bundle(archive)
        result["restart_required"] = True
        return result
    target = args.version
    if target is not None:
        target = normalize_version(target)
    result.update(target_version=target, update_available=is_newer_version(__version__, target))
    if args.check:
        result["spec"] = build_upgrade_spec(target, args.source)
        return result
    result.update(perform_upgrade(target, source=args.source))
    return result
