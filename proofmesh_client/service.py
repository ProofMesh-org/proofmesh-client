"""Small user-service helpers for optional components.

The client itself uses the service registration embedded in client_setup. This
module is for extra components (for example a Verifier Worker) that must be
independent from the client process.
"""

import logging
import os
from pathlib import Path
import subprocess
import sys

LOG = logging.getLogger(__name__)


def systemd_quote(value):
    if not value.isprintable():
        raise ValueError("service path contains control characters")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$") + '"'


def systemd_path(value):
    """Format one systemd path value such as WorkingDirectory=.

    WorkingDirectory= takes a single path and systemd does not strip quotes
    there (systemd.exec(5)); quoting would make the first byte a quote instead
    of ``/`` and the path would no longer be absolute. Only the specifier
    escape applies, because the value is specifier-expanded (``%`` -> ``%%``).
    """
    text = os.fspath(value)
    if not text.isprintable():
        raise ValueError("service path contains control characters")
    if not Path(text).is_absolute():
        raise ValueError("service path must be absolute")
    return text.replace("%", "%%")


def unit_text(description, argv, working_directory=None):
    text = "[Unit]\nDescription=" + description + "\n[Service]\nType=simple\n"
    if working_directory:
        text += "WorkingDirectory=" + systemd_path(working_directory) + "\n"
    return (text + "ExecStart=" + " ".join(systemd_quote(item) for item in argv)
            + "\nRestart=on-failure\nRestartSec=15\n[Install]\nWantedBy=default.target\n")


def unit_dir():
    return Path(os.getenv("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd/user"


def register_user_unit(name, description, argv, *, working_directory=None):
    """Install and start a systemd --user unit; False where unsupported."""
    if os.name == "nt":
        return False
    units = unit_dir()
    units.mkdir(parents=True, exist_ok=True)
    path = units / (name + ".service")
    temporary = path.with_name("." + path.name + ".tmp")
    try:
        temporary.write_text(unit_text(description, argv, working_directory), encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    for args in (["daemon-reload"], ["enable", path.name], ["restart", path.name]):
        try:
            result = subprocess.run(["systemctl", "--user", *args], capture_output=True,
                                    text=True, timeout=30, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            # Log only the action and failure kind: raw systemctl output and
            # exception text can contain paths and must not be logged.
            LOG.debug("systemctl --user %s failed with %s", args[0], type(exc).__name__)
        else:
            if result.returncode == 0:
                continue
            LOG.debug("systemctl --user %s failed with exit code %s", args[0],
                      result.returncode)
        # Never leave an orphan unit behind: the ledger records the worker as
        # manual and --uninstall would otherwise never find this file again.
        path.unlink(missing_ok=True)
        print("未能注册用户服务（无 systemd 用户会话），已改为手动启动方式", file=sys.stderr)
        return False
    return True


def remove_user_unit(name):
    """Stop and remove one user unit; True only when a unit file existed.

    Missing systemctl (for example on macOS) or a broken user session must not
    raise from --uninstall: stop/disable are best effort, the unit file goes.
    """
    if os.name == "nt":
        return False
    path = unit_dir() / (name + ".service")
    existed = path.exists()
    try:
        for args in (["stop", path.name], ["disable", path.name]):
            subprocess.run(["systemctl", "--user", *args], check=False, timeout=30,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        pass
    path.unlink(missing_ok=True)
    try:
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=False, timeout=30,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        pass
    return existed


def restart_user_unit(name):
    if os.name == "nt":
        return False
    try:
        result = subprocess.run(["systemctl", "--user", "restart", name + ".service"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def user_unit_status(name):
    if os.name == "nt":
        return "manual"
    try:
        result = subprocess.run(["systemctl", "--user", "is-active", name + ".service"],
                                capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return result.stdout.strip() or "unknown"
