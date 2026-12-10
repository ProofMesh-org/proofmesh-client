"""Small user-service helpers for optional components.

The client itself uses the service registration embedded in client_setup. This
module is for extra components (for example a Verifier Worker) that must be
independent from the client process.
"""

import os
from pathlib import Path
import subprocess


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
    if os.name == "nt":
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
    """Stop and remove one user unit; True only when a unit file existed."""
    if os.name == "nt":
        return False
    path = unit_dir() / (name + ".service")
    existed = path.exists()
    for args in (["stop", path.name], ["disable", path.name]):
        subprocess.run(["systemctl", "--user", *args], check=False, timeout=30,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    path.unlink(missing_ok=True)
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=False, timeout=30,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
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
