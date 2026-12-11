"""Small user-service helpers for optional components.

The client itself uses the service registration embedded in client_setup. This
module is for extra components (for example a Verifier Worker) that must be
independent from the client process.
"""

import os
from pathlib import Path
from tempfile import mkdtemp
import shutil
import subprocess


def has_systemctl():
    """Report whether this machine can drive a systemd user service.

    macOS ships no systemd at all, so every systemctl call there raises
    FileNotFoundError. Probing the binary keeps the callers from reading an
    unsupported platform as a broken install.
    """
    return os.name != "nt" and shutil.which("systemctl") is not None


def systemd_quote(value):
    if not value.isprintable():
        raise ValueError("service path contains control characters")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$") + '"'


def unit_text(description, argv):
    return ("[Unit]\nDescription=" + description + "\n[Service]\nType=simple\nExecStart="
            + " ".join(systemd_quote(item) for item in argv)
            + "\nRestart=on-failure\nRestartSec=15\n[Install]\nWantedBy=default.target\n")


def unit_dir():
    return Path(os.getenv("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd/user"


def register_user_unit(name, description, argv):
    """Install and start a systemd --user unit; False where unsupported."""
    if not has_systemctl():
        # macOS has no systemd user session. Report "unsupported" instead of
        # leaving behind a unit file that nothing can ever read.
        return False
    units = unit_dir()
    units.mkdir(parents=True, exist_ok=True)
    path = units / (name + ".service")
    temporary = path.with_name("." + path.name + ".tmp")
    temporary.write_text(unit_text(description, argv), encoding="utf-8")
    os.replace(temporary, path)
    for args in (["daemon-reload"], ["enable", path.name], ["restart", path.name]):
        subprocess.run(["systemctl", "--user", *args], check=True, timeout=30)
    return True


def remove_user_unit(name):
    """Stop and delete a systemd --user unit; raise if removal must be retried."""
    path = unit_dir() / (name + ".service")
    if not has_systemctl():
        # macOS has no systemd user session: drop a leftover unit file that
        # nothing can run, without asking systemctl to do it.
        path.unlink(missing_ok=True)
        return True

    if path.exists() and not (path.is_file() or path.is_symlink()):
        raise OSError(f"unexpected systemd unit file type: {path}")

    def systemctl(*args):
        subprocess.run(["systemctl", "--user", *args], check=True, timeout=30,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    try:
        systemctl("stop", path.name)
    except subprocess.CalledProcessError as error:
        # systemctl stop returns 5 when the unit is not installed. Accept it
        # only if the local unit has already been removed.
        if error.returncode != 5 or os.path.lexists(path):
            raise
    else:
        systemctl("--no-reload", "disable", path.name)

    if not os.path.lexists(path):
        systemctl("daemon-reload")
        return True

    # Keep the original file until the manager has reloaded the new state,
    # so another invocation can retry if the reload fails.
    directory = Path(mkdtemp(prefix=".proofmesh-remove-", dir=path.parent))
    backup = directory / path.name
    try:
        path.rename(backup)
        try:
            systemctl("daemon-reload")
        except (OSError, subprocess.SubprocessError, KeyboardInterrupt):
            backup.replace(path)
            raise
        else:
            backup.unlink()
    finally:
        # If restoring the file failed, leave the backup available.
        if not os.path.lexists(backup):
            directory.rmdir()
    return True


def restart_user_unit(name):
    if not has_systemctl():
        return False
    try:
        result = subprocess.run(["systemctl", "--user", "restart", name + ".service"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def user_unit_status(name):
    if not has_systemctl():
        return "manual"
    try:
        result = subprocess.run(["systemctl", "--user", "is-active", name + ".service"],
                                capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return result.stdout.strip() or "unknown"
