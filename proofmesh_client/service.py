"""Small user-service helpers for optional components.

The client itself uses the service registration embedded in client_setup. This
module is for extra components (for example a Verifier Worker) that must be
independent from the client process.
"""

import logging
import os
from pathlib import Path
from tempfile import mkdtemp
import shutil
import subprocess
import sys

LOG = logging.getLogger(__name__)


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


_ENABLED_STATES = frozenset({"enabled", "enabled-runtime"})


def _unit_snapshot(path):
    """Remember what replacing ``path`` is about to destroy; None for a new unit.

    A masked user unit is a symlink (to /dev/null), so its "content" is the link
    target: restoring bytes would silently unmask it. Everything else is a
    regular file and is kept byte for byte.
    """
    if path.is_symlink():
        return ("symlink", os.readlink(path))
    if path.exists():
        return ("file", path.read_bytes())
    return None


def _unit_enabled(unit):
    """Return systemd's is-enabled verdict for an existing unit, or None.

    ``systemctl is-enabled`` prints enabled/disabled/static/masked/... and its
    exit code alone does not separate them: systemd 257 exits 0 for ``static``
    too. Only the enabled states mean an autostart link exists. Non-zero exits
    (``disabled``, ``masked``, ``not-found``) all mean "not enabled"; None means
    systemd could not be asked at all, so the restore leaves enablement alone
    instead of guessing.
    """
    try:
        result = subprocess.run(["systemctl", "--user", "is-enabled", unit],
                                capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        LOG.debug("systemctl --user is-enabled failed with %s", type(exc).__name__)
        return None
    return (result.stdout or "").strip() in _ENABLED_STATES


def _systemctl(*args):
    """Run one ``systemctl --user`` subcommand and raise when the step fails.

    Same shape as the ``systemctl()`` helper in remove_user_unit(): check=True
    turns a non-zero exit into CalledProcessError, so register_user_unit() can
    tell which install step failed and restore the previous unit instead of
    guessing from a bool.
    """
    try:
        subprocess.run(["systemctl", "--user", *args], check=True, timeout=30,
                       capture_output=True, text=True)
    except subprocess.CalledProcessError as exc:
        # Log only the action and the exit code: raw systemctl output and
        # exception text can contain paths and must not be logged.
        LOG.debug("systemctl --user %s failed with exit code %s", args[0], exc.returncode)
        raise
    except (OSError, subprocess.SubprocessError) as exc:
        LOG.debug("systemctl --user %s failed with %s", args[0], type(exc).__name__)
        raise


def _try_systemctl(*args):
    """Best-effort ``systemctl --user`` step; True when the step succeeded.

    Only the restore path uses this: putting the old definition and its
    autostart link back must never mask the failure that made it necessary.
    """
    try:
        _systemctl(*args)
    except (OSError, subprocess.SubprocessError):
        return False
    return True


def _restore_unit(path, snapshot):
    """Put the previous unit definition back; best effort and never raises."""
    kind, value = snapshot
    temporary = path.with_name("." + path.name + ".tmp")
    try:
        if kind == "symlink":
            temporary.unlink(missing_ok=True)
            os.symlink(value, temporary)
        else:
            temporary.write_bytes(value)
        os.replace(temporary, path)
    except OSError as exc:
        LOG.debug("restore unit definition failed with %s", type(exc).__name__)
    finally:
        temporary.unlink(missing_ok=True)


def _restore_enablement(unit, enabled, enable_attempted):
    """Return the autostart link to the state it had before this run."""
    if enabled is True:
        # Recreate the link an earlier enable may not have touched; enable is
        # idempotent, and the previous definition is already back on disk.
        _try_systemctl("enable", unit)
    elif enabled is False and enable_attempted:
        # The run had already enabled the new definition; take the link back
        # down for a unit that was disabled. For a static or masked unit
        # disable is a no-op, which is exactly the state to restore.
        _try_systemctl("disable", unit)


def register_user_unit(name, description, argv, *, working_directory=None):
    """Install and start a systemd --user unit; False where unsupported.

    An existing unit of the same name is the user's previous installation (a
    re-run of the installer or a Worker update). Replacing it may only succeed
    or leave it exactly as it was: on a systemctl failure the old definition
    and its autostart link are restored, so the service the user already had
    keeps starting after the next login. Only a first install has no previous
    definition, and only then does a failure remove the file this run added.
    """
    if not has_systemctl():
        # macOS has no systemd user session. Report "unsupported" instead of
        # leaving behind a unit file that nothing can ever read.
        return False
    units = unit_dir()
    units.mkdir(parents=True, exist_ok=True)
    path = units / (name + ".service")
    # Capture the old definition and enablement before the atomic replace
    # below destroys the file they describe.
    previous = _unit_snapshot(path)
    enabled = _unit_enabled(path.name) if previous is not None else False
    temporary = path.with_name("." + path.name + ".tmp")
    try:
        temporary.write_text(unit_text(description, argv, working_directory), encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    enable_attempted = False
    failed_step = ""
    # Only enable and restart take a unit argument. `systemctl --user
    # daemon-reload` rejects one ("too many arguments") and exits non-zero, so
    # passing the unit there made every install fail at the first step and fall
    # back to a manual Worker before enable/restart ever ran.
    steps = (("daemon-reload", ()), ("enable", (path.name,)), ("restart", (path.name,)))
    for step, arguments in steps:
        if step == "enable":
            # Set before the call: a failed enable may still have created part
            # of the autostart link, and a disabled unit must not keep it.
            enable_attempted = True
        try:
            _systemctl(step, *arguments)
        except (OSError, subprocess.SubprocessError):
            # The failing step is known here, and every step needs the same
            # recovery: never trade a working queued service for a half
            # applied update, and never leave an orphan unit behind.
            failed_step = step
            break
    if failed_step:
        if previous is None:
            # Never leave an orphan unit behind: the ledger records the worker
            # as manual and --uninstall would otherwise never find this file.
            if enable_attempted:
                # The failed run may already have created the autostart link;
                # drop it while systemd can still resolve the unit.
                _try_systemctl("disable", path.name)
            path.unlink(missing_ok=True)
        else:
            # An update must not trade a working service definition (and its
            # autostart entry) for a broken one: put the old unit back first,
            # then re-read it and bring its enablement back.
            _restore_unit(path, previous)
            _try_systemctl("daemon-reload")
            _restore_enablement(path.name, enabled, enable_attempted)
        print(f"未能注册用户服务（systemctl --user {failed_step} 失败），已改为手动启动方式",
              file=sys.stderr)
        return False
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
