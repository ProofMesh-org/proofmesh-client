import hashlib
import json
import os
from pathlib import Path
import subprocess

import pytest

from proofmesh_client import cli, components, service, worker


def release(tmp_path, version, payload=b"worker-v1", argv=None):
    directory = tmp_path / ("release-" + version)
    directory.mkdir()
    artifact = directory / "worker.pyz"
    artifact.write_bytes(payload)
    manifest = {
        "schema": 1,
        "worker_version": version,
        "artifact": "worker.pyz",
        "argv": argv or ["{python}", "-I", "{artifact}", "--url", "{host}", "--token-file", "{token_file}"],
        "files": {"worker.pyz": {"sha256": hashlib.sha256(payload).hexdigest(), "size": len(payload)}},
    }
    (directory / "worker-bundle.json").write_text(json.dumps(manifest), encoding="utf-8")
    return directory


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME" if os.name != "nt" else "LOCALAPPDATA", str(tmp_path / "data"))
    monkeypatch.setattr(worker, "register_user_unit", lambda *args: True)
    monkeypatch.setattr(worker, "restart_user_unit", lambda name: True)
    monkeypatch.setattr(worker, "remove_user_unit", lambda name: True)
    return tmp_path


class FakeSystemctl:
    """Record the exact ``systemctl --user`` argv and fail selected verbs.

    It mirrors ``subprocess.run(..., check=True)``: a failing verb raises
    CalledProcessError out of service.register_user_unit(), which is what the
    restore path reacts to. ``active`` is the ``is-active`` answer, so a case can
    model a unit a failed restart already stopped.
    """

    def __init__(self, fail=(), active="active"):
        self.argv = []
        self.fail = set(fail)
        self.active = active

    def __call__(self, argv, *, check=False, **_):
        assert argv[:2] == ["systemctl", "--user"], argv
        self.argv.append(list(argv))
        verb = next((item for item in argv[2:] if not item.startswith("-")), "")
        if verb == "is-active":
            result = subprocess.CompletedProcess(
                argv, 0 if self.active == "active" else 3, self.active + "\n", "")
        else:
            result = subprocess.CompletedProcess(argv, 1 if verb in self.fail else 0, "", "")
        if check:
            result.check_returncode()
        return result

    def verbs(self):
        """The argv after ``--user``; the unit-less commands stay unit-less."""
        return [argv[2:] for argv in self.argv]


def test_worker_install_writes_private_token_and_ledger(root, tmp_path):
    token = tmp_path / "token"
    token.write_text("verifier-token\n")
    token.chmod(0o600)
    source = release(tmp_path, "1.0.0")
    entry = worker.install(source, "https://team.example", "gpu-1", "draft_verifier", token)
    assert entry["service"] == "proofmesh-worker-gpu-1"
    assert Path(entry["artifact"]).read_bytes() == b"worker-v1"
    assert Path(entry["token_file"]).read_text() == "verifier-token"
    if os.name != "nt":
        assert Path(entry["token_file"]).stat().st_mode & 0o777 == 0o600
    rows = components.describe()
    assert any(row["type"] == "worker" and row["name"] == "gpu-1" for row in rows)


@pytest.mark.parametrize("requires_release, message", [
    ({"name": "direct"}, "directly installed Worker"),
    ({"name": "override", "compose_file": "override.yml", "bundle_override": True},
     "custom Worker bundle"),
])
@pytest.mark.parametrize("image_first", [True, False])
def test_worker_update_requires_release_before_any_redeploy(
        root, monkeypatch, requires_release, message, image_first):
    image_worker = {"name": "image", "compose_file": "image.yml"}
    entries = [image_worker, requires_release] if image_first else [requires_release, image_worker]
    for entry in entries:
        components.upsert_worker(entry)
    redeploys = []

    def redeploy(entry, source):
        redeploys.append((entry, source))
        return entry

    monkeypatch.setattr(worker.docker_worker, "update", redeploy)

    with pytest.raises(ValueError, match=f"provide --release to update a {message}"):
        worker.update(None)

    assert redeploys == []
    assert components.load()["workers"] == entries
    assert worker.update(None, name="image") == [image_worker]
    assert redeploys == [(image_worker, None)]


def test_worker_update_retries_a_failed_restart(root, tmp_path, monkeypatch, capsys):
    token = tmp_path / "token"
    token.write_text("verifier-token\n")
    token.chmod(0o600)
    source = release(tmp_path, "1.0.0")
    worker.install(source, "https://team.example", "gpu-1", "draft_verifier", token)
    assert "restart_required" not in components.load()["workers"][0]
    restarts = []

    def restart(name):
        restarts.append((name, components.load()["workers"][0].get("restart_required")))
        return len(restarts) == 3

    monkeypatch.setattr(worker, "restart_user_unit", restart)
    newer = release(tmp_path, "1.1.0", b"worker-v2")
    command = ["worker", "update", "--release", str(newer), "--name", "gpu-1"]

    assert cli.main([*command, "--json"]) == 1
    result = json.loads(capsys.readouterr().out)["workers"][0]
    assert result["updated"] is True
    assert result["ok"] is False
    assert result["restart_required"] is True
    assert "did not restart" in result["error"]
    assert components.load()["workers"][0]["restart_required"] is True
    assert cli.main(["worker", "status", "--name", "gpu-1"]) == 0
    assert "restart required" in capsys.readouterr().out
    artifact = Path(result["artifact"])
    assert artifact.read_bytes() == b"worker-v2"
    mtime = artifact.stat().st_mtime_ns

    assert cli.main(command) == 1
    assert "restart required" in capsys.readouterr().out
    assert cli.main(command) == 0
    assert "gpu-1 restarted 1.1.0" in capsys.readouterr().out
    assert "restart_required" not in components.load()["workers"][0]
    assert artifact.stat().st_mtime_ns == mtime

    assert cli.main(command) == 0
    assert "already current" in capsys.readouterr().out
    assert restarts == [("proofmesh-worker-gpu-1", True)] * 3


def test_worker_update_without_service_suggests_manual_restart(root, tmp_path, monkeypatch, capsys):
    token = tmp_path / "token"
    token.write_text("verifier-token\n")
    token.chmod(0o600)
    source = release(tmp_path, "1.0.0")
    worker.install(source, "https://team.example", "gpu-1", "draft_verifier", token, service=False)

    def unexpected_restart(name):
        pytest.fail(f"attempted to restart an unmanaged service: {name}")

    monkeypatch.setattr(worker, "restart_user_unit", unexpected_restart)
    newer = release(tmp_path, "1.1.0", b"worker-v2")
    command = ["worker", "update", "--release", str(newer), "--name", "gpu-1"]
    assert cli.main(command) == 0
    assert "restart the worker manually if it is running" in capsys.readouterr().out
    assert "restart_required" not in components.load()["workers"][0]


def test_successful_restart_preserves_a_concurrent_worker_removal(root, tmp_path, monkeypatch):
    token = tmp_path / "token"
    token.write_text("verifier-token\n")
    token.chmod(0o600)
    source = release(tmp_path, "1.0.0")
    worker.install(source, "https://team.example", "gpu-1", "draft_verifier", token)

    def restart(name):
        components.remove_worker("gpu-1")
        return True

    monkeypatch.setattr(worker, "restart_user_unit", restart)
    newer = release(tmp_path, "1.1.0", b"worker-v2")
    worker.update(newer, "gpu-1")
    assert components.load()["workers"] == []


def test_worker_remove_deletes_files_and_entry(root, tmp_path):
    token = tmp_path / "token"
    token.write_text("verifier-token\n")
    token.chmod(0o600)
    source = release(tmp_path, "1.0.0")
    entry = worker.install(source, "https://team.example", "gpu-1", "draft_verifier", token)
    worker.remove("gpu-1")
    assert not Path(entry["artifact"]).parent.exists()
    assert components.load()["workers"] == []


def test_worker_remove_keeps_the_worker_when_the_service_does_not_stop(root, tmp_path, monkeypatch):
    """A Worker that does not stop must keep its artifacts and its ledger entry."""
    token = tmp_path / "token"
    token.write_text("verifier-token\n")
    token.chmod(0o600)
    source = release(tmp_path, "1.0.0")
    entry = worker.install(source, "https://team.example", "gpu-1", "draft_verifier", token)
    assert entry["service"]

    def refuse(name):
        raise subprocess.TimeoutExpired(cmd="systemctl", timeout=30)

    monkeypatch.setattr(worker, "remove_user_unit", refuse)
    with pytest.raises(subprocess.TimeoutExpired):
        worker.remove("gpu-1")
    assert Path(entry["artifact"]).exists()
    assert Path(entry["token_file"]).exists()
    assert any(row["type"] == "worker" and row["name"] == "gpu-1" for row in components.describe())


def test_worker_remove_reports_nonzero_stop_without_deleting_registration(root, monkeypatch, capsys):
    token = root / "token"
    token.write_text("verifier-token\n")
    token.chmod(0o600)
    entry = worker.install(release(root, "1.0.0"), "https://team.example", "gpu-1",
                           "draft_verifier", token)
    unit = root / f"{entry['service']}.service"
    unit.write_text("[Service]\n", encoding="utf-8")
    monkeypatch.setattr(worker, "remove_user_unit", service.remove_user_unit)
    monkeypatch.setattr(service, "has_systemctl", lambda: True)
    monkeypatch.setattr(service, "unit_dir", lambda: root)

    def refuse(command, *, check=False, **_):
        result = subprocess.CompletedProcess(command, 1)
        if check:
            result.check_returncode()
        return result

    monkeypatch.setattr(service.subprocess, "run", refuse)
    assert cli.main(["worker", "remove", "--name", "gpu-1"]) == 1
    output = capsys.readouterr()
    assert "stop" in output.err and "exit status 1" in output.err
    assert not output.out
    assert unit.is_file() and Path(entry["artifact"]).is_file() and Path(entry["token_file"]).is_file()
    assert components.load()["workers"] == [entry]


def test_worker_remove_continues_when_the_unit_is_already_gone(root, monkeypatch):
    """stop exit 5 with the unit file deleted means "already gone", not failure."""
    token = root / "token"
    token.write_text("verifier-token\n")
    token.chmod(0o600)
    entry = worker.install(release(root, "1.0.0"), "https://team.example", "gpu-1",
                           "draft_verifier", token)
    assert not (root / f"{entry['service']}.service").exists()
    monkeypatch.setattr(worker, "remove_user_unit", service.remove_user_unit)
    monkeypatch.setattr(service, "has_systemctl", lambda: True)
    monkeypatch.setattr(service, "unit_dir", lambda: root)

    def already_gone(command, *, check=False, **_):
        result = subprocess.CompletedProcess(command, 5 if "stop" in command else 0)
        if check:
            result.check_returncode()
        return result

    monkeypatch.setattr(service.subprocess, "run", already_gone)
    worker.remove("gpu-1")
    assert not Path(entry["artifact"]).parent.exists()
    assert components.load()["workers"] == []


def test_worker_install_accepts_tier_argv_without_image_args(root, tmp_path):
    token = tmp_path / "token"
    token.write_text("verifier-token\n")
    token.chmod(0o600)
    source = release(tmp_path, "2.0.0", argv=[
        "{python}", "-I", "{artifact}", "--url", "{host}", "--token-file", "{token_file}",
        "--backend", "lean", "--tier", "heavy",
    ])
    entry = worker.install(source, "https://team.example", "gpu-tier", "draft_verifier", token)
    assert "--tier" in entry["argv"]
    assert "heavy" in entry["argv"]
    assert not any("--l1-image" == item or "--l2-image" == item for item in entry["argv"])


# Blocking (PR #17 round 3, zhu-chen 2026-12-11): register_user_unit() restores
# the previous unit when an update fails, but install() used to overwrite the
# ledger with service="" / manual=True anyway. worker.remove() then skipped
# remove_user_unit(), deleted this mechanism's artifacts and left the restored
# unit enabled and running. A failed update of a registered service must keep
# the old row and fail visibly instead.
def test_update_of_an_existing_service_that_cannot_restart_keeps_the_old_row(
        root, tmp_path, monkeypatch):
    token = tmp_path / "token"
    token.write_text("verifier-token\n")
    token.chmod(0o600)
    worker.install(release(tmp_path, "1.0.0"), "https://team.example", "gpu-1",
                   "draft_verifier", token)
    before = components.load()["workers"][0]
    assert before["service"] == "proofmesh-worker-gpu-1"

    monkeypatch.setattr(worker, "register_user_unit", lambda *args, **kwargs: False)
    # The restore path probes the unit before deciding whether it may start it;
    # this case models "systemd cannot answer", where it must not restart.
    monkeypatch.setattr(worker, "user_unit_status", lambda name: "unknown")
    with pytest.raises(ValueError) as failure:
        worker.install(release(tmp_path, "1.1.0", b"worker-v2"), "https://team.example",
                       "gpu-1", "draft_verifier", token)
    assert "账本仍保留原来的服务记录" in str(failure.value)

    after = components.load()["workers"][0]
    assert after == before
    assert after["service"] == "proofmesh-worker-gpu-1" and after.get("manual") is not True
    assert after["version"] == "1.0.0"
    # The old bytes are back on disk: the restored unit starts the version the
    # surviving row describes, not the half-installed one.
    assert Path(after["artifact"]).read_bytes() == b"worker-v1"
    assert Path(after["token_file"]).read_text(encoding="utf-8") == "verifier-token"


def test_first_install_that_cannot_register_still_records_a_manual_worker(
        root, tmp_path, monkeypatch):
    """No service row before this run: keep the documented manual fallback.

    The same applies when the existing row was already manual (a retry of a
    fallback install), which is the other half of "first install".
    """
    monkeypatch.setattr(worker, "register_user_unit", lambda *args, **kwargs: False)
    token = tmp_path / "token"
    token.write_text("verifier-token\n")
    token.chmod(0o600)
    source = release(tmp_path, "1.0.0")
    entry = worker.install(source, "https://team.example", "gpu-1", "draft_verifier", token)
    assert entry["service"] == "" and entry["manual"] is True
    assert components.load()["workers"] == [entry]

    retry = worker.install(source, "https://team.example", "gpu-1", "draft_verifier", token)
    assert retry["service"] == "" and retry["manual"] is True
    assert components.load()["workers"] == [retry]


# Blocking (PR #17 round 4, zhu-chen 2026-12-11): a same-name reinstall wrote
# the new artifact to its final path and the new token to the final token path
# before it registered the unit. register_user_unit() restored the old unit
# text on failure, but the bytes under it were the new release with the new
# credential: the surviving ledger row described something else than what the
# old unit would start. The cases below use a different artifact payload and a
# different token on purpose, so "the files still exist" cannot pass.
def _old_unit_path(entry):
    return service.unit_dir() / (entry["service"] + ".service")


@pytest.mark.skipif(os.name == "nt", reason="systemd user units are POSIX-only")
def test_failed_update_restores_the_old_artifact_token_and_unit(root, tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    token_a = tmp_path / "token-a"
    token_a.write_text("verifier-token-a\n")
    token_a.chmod(0o600)
    entry = worker.install(release(tmp_path, "1.0.0", b"worker-v1"), "https://team.example",
                           "gpu-1", "draft_verifier", token_a)
    assert Path(entry["artifact"]).read_bytes() == b"worker-v1"
    # The unit the first install registered, as systemd would have it on disk.
    unit_path = _old_unit_path(entry)
    unit_path.parent.mkdir(parents=True, exist_ok=True)
    unit_path.write_bytes(service.unit_text("ProofMesh Worker gpu-1", entry["argv"]).encode())
    old_unit = unit_path.read_bytes()
    before = components.load()["workers"][0]

    # A failed restart already stopped the old unit, so is-active reports failed.
    fake = FakeSystemctl(fail=("restart",), active="failed")
    monkeypatch.setattr(service, "has_systemctl", lambda: True)
    monkeypatch.setattr(service.subprocess, "run", fake)
    monkeypatch.setattr(worker, "register_user_unit", service.register_user_unit)
    restarts = []
    monkeypatch.setattr(worker, "restart_user_unit",
                        lambda name: restarts.append(name) or True)

    token_b = tmp_path / "token-b"
    token_b.write_text("verifier-token-b\n")
    token_b.chmod(0o600)
    with pytest.raises(ValueError) as failure:
        worker.install(release(tmp_path, "1.1.0", b"worker-v2"), "https://team.example",
                       "gpu-1", "draft_verifier", token_b)
    assert "账本仍保留原来的服务记录" in str(failure.value)

    # The ledger row survives field for field...
    assert components.load()["workers"] == [before]
    # ...and the bytes it points at are the old ones again: old artifact, old
    # token, old unit text, and no rollback staging left behind.
    managed = Path(entry["artifact"]).parent
    assert Path(entry["artifact"]).read_bytes() == b"worker-v1"
    assert Path(entry["token_file"]).read_text(encoding="utf-8") == "verifier-token-a"
    if os.name != "nt":
        assert Path(entry["token_file"]).stat().st_mode & 0o777 == 0o600
    assert unit_path.read_bytes() == old_unit
    assert sorted(item.name for item in managed.iterdir()) == ["token", "worker.pyz"]
    # The failed run asked systemd for exactly these steps: is-enabled, then the
    # three install steps (restart is the last one and it failed), then the
    # restore of the old definition and its autostart link, then the probe that
    # decides whether the stopped old unit has to be started again.
    unit = entry["service"] + ".service"
    assert fake.verbs() == [
        ["is-enabled", unit],
        ["daemon-reload"],
        ["enable", unit],
        ["restart", unit],
        ["daemon-reload"],
        ["disable", unit],
        ["is-active", unit],
    ]
    # The failed restart had stopped the old unit, so it is started again now
    # that the old bytes are back: the restored row is actually running again.
    assert restarts == [entry["service"]]

    # The surviving row is still actionable: remove stops the restored unit,
    # deletes the unit file it names, and cleans the managed directory.
    monkeypatch.setattr(worker, "remove_user_unit", service.remove_user_unit)
    fake.fail = set()
    fake.argv.clear()
    worker.remove("gpu-1")
    assert ["stop", entry["service"] + ".service"] in fake.verbs()
    assert ["daemon-reload"] in fake.verbs()
    assert not unit_path.exists()
    assert not managed.exists()
    assert components.load()["workers"] == []


@pytest.mark.skipif(os.name == "nt", reason="systemd user units are POSIX-only")
def test_first_install_failure_removes_what_this_run_created(root, tmp_path, monkeypatch):
    """No ledger row: a failed run owns no files and no unit, so both are gone."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    fake = FakeSystemctl()
    monkeypatch.setattr(service, "has_systemctl", lambda: True)
    monkeypatch.setattr(service.subprocess, "run", fake)
    monkeypatch.setattr(worker, "register_user_unit", service.register_user_unit)
    monkeypatch.setattr(worker, "remove_user_unit", service.remove_user_unit)

    def cannot_record(entry):
        raise OSError("cannot write the ledger")

    monkeypatch.setattr(worker, "_record", cannot_record)
    token = tmp_path / "token"
    token.write_text("verifier-token\n")
    token.chmod(0o600)
    with pytest.raises(OSError, match="cannot write the ledger"):
        worker.install(release(tmp_path, "1.0.0"), "https://team.example", "gpu-1",
                       "draft_verifier", token)

    # Nothing survives that a later remove could not find: no artifact, no token
    # copy, no managed directory, no enabled unit, no ledger row.
    assert not worker.worker_root("https://team.example", "gpu-1").exists()
    units = service.unit_dir()
    assert not units.exists() or not list(units.glob("proofmesh-worker-*"))
    assert components.load()["workers"] == []
    assert ["stop", "proofmesh-worker-gpu-1.service"] in fake.verbs()


@pytest.mark.skipif(os.name == "nt", reason="systemd user units are POSIX-only")
def test_successful_update_publishes_the_new_bytes_and_cleans_the_backup(
        root, tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    token_a = tmp_path / "token-a"
    token_a.write_text("verifier-token-a\n")
    token_a.chmod(0o600)
    worker.install(release(tmp_path, "1.0.0", b"worker-v1"), "https://team.example",
                   "gpu-1", "draft_verifier", token_a)

    fake = FakeSystemctl()
    monkeypatch.setattr(service, "has_systemctl", lambda: True)
    monkeypatch.setattr(service.subprocess, "run", fake)
    monkeypatch.setattr(worker, "register_user_unit", service.register_user_unit)
    token_b = tmp_path / "token-b"
    token_b.write_text("verifier-token-b\n")
    token_b.chmod(0o600)
    entry = worker.install(release(tmp_path, "1.1.0", b"worker-v2"), "https://team.example",
                           "gpu-1", "draft_verifier", token_b)

    assert Path(entry["artifact"]).read_bytes() == b"worker-v2"
    assert Path(entry["token_file"]).read_text(encoding="utf-8") == "verifier-token-b"
    assert components.load()["workers"] == [entry]
    managed = Path(entry["artifact"]).parent
    # The new bytes are live and the rollback snapshot is gone with the install.
    assert sorted(item.name for item in managed.iterdir()) == ["token", "worker.pyz"]
    # The unit now starts the new argv for the same artifact and token paths.
    assert _old_unit_path(entry).read_bytes() == service.unit_text(
        "ProofMesh Worker gpu-1", entry["argv"]).encode()


# restart is the last install step, so a failed registration never leaves the
# new definition started. The one exception is a failure *after* registration
# (the ledger write): there the live process already runs the new bytes, so the
# byte rollback needs one best-effort restart to bring it back to the old
# release. A failed registration must not restart an old process that is still
# running: systemd just rejected the new definition, and a second restart could
# stop a service it cannot start again. A registration failure that already
# stopped the unit (a failed restart) is the third case: the probe lets the
# rollback start it again on the restored bytes.
@pytest.mark.skipif(os.name == "nt", reason="systemd user units are POSIX-only")
def test_update_that_fails_after_registration_restarts_the_restored_bytes(
        root, tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    token_a = tmp_path / "token-a"
    token_a.write_text("verifier-token-a\n")
    token_a.chmod(0o600)
    entry = worker.install(release(tmp_path, "1.0.0", b"worker-v1"), "https://team.example",
                           "gpu-1", "draft_verifier", token_a)

    fake = FakeSystemctl()
    monkeypatch.setattr(service, "has_systemctl", lambda: True)
    monkeypatch.setattr(service.subprocess, "run", fake)
    monkeypatch.setattr(worker, "register_user_unit", service.register_user_unit)
    restarts = []
    monkeypatch.setattr(worker, "restart_user_unit",
                        lambda name: restarts.append(name) or True)

    def cannot_record(row):
        raise OSError("cannot write the ledger")

    monkeypatch.setattr(worker, "_record", cannot_record)
    token_b = tmp_path / "token-b"
    token_b.write_text("verifier-token-b\n")
    token_b.chmod(0o600)
    with pytest.raises(OSError, match="cannot write the ledger"):
        worker.install(release(tmp_path, "1.1.0", b"worker-v2"), "https://team.example",
                       "gpu-1", "draft_verifier", token_b)

    # The registration had already run enable and restart, so the running
    # process has to be restarted onto the bytes the old row describes.
    assert restarts == [entry["service"]]
    assert (["enable", entry["service"] + ".service"] in fake.verbs()
            and ["restart", entry["service"] + ".service"] in fake.verbs())
    assert Path(entry["artifact"]).read_bytes() == b"worker-v1"
    assert Path(entry["token_file"]).read_text(encoding="utf-8") == "verifier-token-a"
    assert components.load()["workers"] == [entry]


@pytest.mark.skipif(os.name == "nt", reason="systemd user units are POSIX-only")
def test_failed_registration_does_not_restart_the_old_process(root, tmp_path, monkeypatch):
    """A rejected definition is not restarted while the old process still runs."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    token_a = tmp_path / "token-a"
    token_a.write_text("verifier-token-a\n")
    token_a.chmod(0o600)
    entry = worker.install(release(tmp_path, "1.0.0", b"worker-v1"), "https://team.example",
                           "gpu-1", "draft_verifier", token_a)

    restarts = []
    monkeypatch.setattr(worker, "restart_user_unit",
                        lambda name: restarts.append(name) or True)
    # daemon-reload or enable failed: the old process was never stopped.
    monkeypatch.setattr(worker, "user_unit_status", lambda name: "active")
    monkeypatch.setattr(worker, "register_user_unit", lambda *args, **kwargs: False)
    token_b = tmp_path / "token-b"
    token_b.write_text("verifier-token-b\n")
    token_b.chmod(0o600)
    with pytest.raises(ValueError):
        worker.install(release(tmp_path, "1.1.0", b"worker-v2"), "https://team.example",
                       "gpu-1", "draft_verifier", token_b)

    assert restarts == []
    assert Path(entry["artifact"]).read_bytes() == b"worker-v1"
    assert Path(entry["token_file"]).read_text(encoding="utf-8") == "verifier-token-a"
    assert components.load()["workers"] == [entry]
