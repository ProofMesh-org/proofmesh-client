"""Docker deployment mode: the installer must deploy a container, not a host process.

The suite never talks to a Docker daemon. A fake ``docker`` executable is put
first on PATH: it records every argv it receives and answers ``compose version``,
``compose ps``, ``up`` and ``down`` from environment-controlled scenes.
"""

import hashlib
import json
import os
from pathlib import Path
import sys
import types

import pytest

from proofmesh_client import client_setup, components, verifier_container
from proofmesh_client.verifier_container import (
    CANDIDATE_NAME, COMPOSE_NAME, DEFAULT_REPOSITORY, STABLE_TAG, TIER_IMAGE_KEYS, TOKEN_NAME,
    TOKEN_TARGET)

IMAGE = "ghcr.io/proofmesh-org/proofmesh-verifier@sha256:" + "a" * 64
HEAVY_IMAGE = "ghcr.io/proofmesh-org/proofmesh-verifier@sha256:" + "b" * 64
TOKEN_VALUE = "pm_worker_" + "s3cr3t" * 5

FAKE_DOCKER = '''#!{python}
import json
import os
import sys

args = sys.argv[1:]
with open(os.environ["FAKE_DOCKER_LOG"], "a", encoding="utf-8") as out:
    out.write(json.dumps(args) + "\\n")

# What the container would read at start: recorded per call so a test can prove
# which credential a given `up` was built from.
watch = os.environ.get("FAKE_DOCKER_TOKEN_WATCH")
state_log = os.environ.get("FAKE_DOCKER_STATE_LOG")
if watch and state_log:
    try:
        with open(watch, encoding="utf-8") as stream:
            token = stream.read()
    except OSError:
        token = None
    with open(state_log, "a", encoding="utf-8") as out:
        out.write(json.dumps({"args": args, "token": token}) + "\\n")

if args[:1] != ["compose"]:
    sys.exit(2)

rest = args[1:]
sub = None
index = 0
while index < len(rest):
    if rest[index] in ("-f", "-p"):
        index += 2
        continue
    sub = rest[index]
    break

if sub == "version":
    sys.exit(1 if os.environ.get("FAKE_DOCKER_NO_COMPOSE") == "1" else 0)
if sub == "ps":
    states = [item for item in os.environ.get("FAKE_DOCKER_PS", "running").split(",") if item]
    counter = os.environ["FAKE_DOCKER_PS_COUNT"]
    seen = int(open(counter, encoding="utf-8").read()) if os.path.exists(counter) else 0
    with open(counter, "w", encoding="utf-8") as out:
        out.write(str(seen + 1))
    state = states[min(seen, len(states) - 1)]
    if state in ("empty", "none"):
        print("[]")
        sys.exit(0)
    healths = [item for item in os.environ.get("FAKE_DOCKER_HEALTH", "healthy").split(",") if item]
    health = healths[min(seen, len(healths) - 1)] if healths else "none"
    row = {"Name": "fake-1", "State": state}
    if health != "none":
        row["Health"] = health
    print(json.dumps([row]))
    sys.exit(0)
if sub == "up":
    failure = os.environ.get("FAKE_DOCKER_UP_FAIL") == "1"
    target = os.environ.get("FAKE_DOCKER_UP_FAIL_FILE")
    if target:
        files = [rest[index + 1] for index, item in enumerate(rest) if item == "-f"]
        failure = failure or any(str(path).endswith(target) for path in files)
    sys.exit(1 if failure else 0)
if sub == "down":
    sys.exit(1 if os.environ.get("FAKE_DOCKER_DOWN_FAIL") == "1" else 0)
sys.exit(0)
'''


@pytest.fixture
def fake_docker(tmp_path, monkeypatch):
    if os.name == "nt":
        pytest.skip("假 docker 是 POSIX 脚本；Windows 主机没有这条路径")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    script = bindir / "docker"
    script.write_text(FAKE_DOCKER.replace("{python}", sys.executable), encoding="utf-8")
    script.chmod(0o755)
    log = tmp_path / "docker.log"
    state_log = tmp_path / "docker-state.log"
    monkeypatch.setenv("FAKE_DOCKER_LOG", str(log))
    monkeypatch.setenv("FAKE_DOCKER_STATE_LOG", str(state_log))
    monkeypatch.setenv("FAKE_DOCKER_PS_COUNT", str(tmp_path / "ps.count"))
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setattr(verifier_container, "POLL_INTERVAL", 0)
    return types.SimpleNamespace(binary=script, log=log, state_log=state_log,
                                 calls=lambda: _calls(log),
                                 states=lambda: _calls(state_log))


def _calls(log):
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line]


@pytest.fixture
def home(tmp_path, monkeypatch):
    """Isolate the config, data and home roots from the real user."""
    for name, value in {"HOME": tmp_path / "home", "USERPROFILE": tmp_path / "home",
                        "XDG_CONFIG_HOME": tmp_path / "config",
                        "XDG_DATA_HOME": tmp_path / "data",
                        "APPDATA": tmp_path / "appdata",
                        "LOCALAPPDATA": tmp_path / "localappdata"}.items():
        Path(value).mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv(name, str(value))
    # The enrollment flow and the run-state poll both sleep between attempts.
    monkeypatch.setattr(client_setup.time, "sleep", lambda seconds: None)
    # Never scan the real machine for agent clients: these cases are about Docker.
    monkeypatch.setattr(client_setup, "discover", lambda: [])
    return tmp_path


def release(root, *, runtime=None, argv=None, version="1.0.0", payload=b"fake-worker",
            name="worker-release"):
    directory = root / name
    directory.mkdir()
    (directory / "worker.pyz").write_bytes(payload)
    manifest = {
        "schema": 1,
        "worker_version": version,
        "artifact": "worker.pyz",
        "argv": argv or ["{python}", "-I", "{artifact}", "--url", "{host}",
                         "--token-file", "{token_file}"],
        "files": {"worker.pyz": {"sha256": hashlib.sha256(payload).hexdigest(),
                                 "size": len(payload)}},
    }
    if runtime is not None:
        manifest["runtime"] = runtime
    (directory / "worker-bundle.json").write_text(json.dumps(manifest), encoding="utf-8")
    return directory


def image_runtime(tier="basic"):
    return {"backend": "lean", "tier": tier,
            "images": {"l1": IMAGE, "l2": HEAVY_IMAGE}}


def install_verifier(host, *extra):
    return client_setup.main(["install", host.origin, "--yes", "--role", "verifier", *extra])


def compose_command(text):
    """The rendered container command, read back as JSON (compose writes one)."""
    for line in text.splitlines():
        if line.strip().startswith("command: "):
            return json.loads(line.split("command: ", 1)[1])
    raise AssertionError("compose.yml has no command:")


# Blocking (PR #17 review): choosing Docker used to install a host worker.pyz
# process. Docker mode must build a Compose project, start it and verify a
# running container, and the ledger must say so.
def test_docker_mode_deploys_a_compose_project(home, fake_docker, fake_host, capsys, monkeypatch):
    monkeypatch.setenv("FAKE_DOCKER_PS", "running")
    source = release(home, runtime=image_runtime("basic"))
    device_token = home / "device-token"
    device_token.write_text(TOKEN_VALUE + "\n", encoding="utf-8")
    device_token.chmod(0o600)
    fake_host.roles = ["draft_verifier"]
    with fake_host as host:
        status = install_verifier(host, "--verifier-mode", "docker",
                                  "--verifier-image", IMAGE,
                                  "--worker-release", str(source), "--worker-name", "gpu-1",
                                  "--worker-token-file", str(device_token))
    captured = capsys.readouterr()
    assert status == 0, captured.out + captured.err

    entry = components.load()["workers"][0]
    assert entry["mode"] == "docker"
    assert entry["image"] == IMAGE and entry["tier"] == "basic"
    # No host unit: _registered_worker_unit() keeps meaning "unit file".
    assert entry["service"] == ""
    assert entry["project"] == "proofmesh-verifier-gpu-1"

    managed = Path(entry["compose_dir"])
    compose_file = managed / COMPOSE_NAME
    text = compose_file.read_text(encoding="utf-8")
    command = compose_command(text)
    # The published image carries both the Worker and its entrypoint
    # (`ENTRYPOINT python3 -I /opt/proofmesh/worker.pyz`), so the installer only
    # appends Worker flags and never mounts an artifact or restates the entrypoint.
    assert "entrypoint:" not in text
    assert command[0] == "--url"
    assert command[1] == host.origin
    assert "--url" in command and command[command.index("--url") + 1] == host.origin
    assert "--tier" in command and command[command.index("--tier") + 1] == "basic"
    assert "--sandbox-external" in command
    assert "--token-file" in command
    assert command[command.index("--token-file") + 1] == TOKEN_TARGET
    assert "-I" not in command  # the entrypoint owns the interpreter flags
    assert "worker.pyz" not in text
    mounts = [line.strip() for line in text.splitlines()
              if line.strip().startswith(("source:", "target:"))]
    assert len(mounts) == 2 and all("token" in line for line in mounts)
    assert 'image: ' + json.dumps(IMAGE) in text
    assert "restart: unless-stopped" in text
    # Only the token is mounted, read-only, and never through environment.
    assert f'target: "{TOKEN_TARGET}"' in text and "read_only: true" in text
    assert text.count("- type: bind") == 1
    assert "\n    environment:" not in text
    assert TOKEN_VALUE not in text

    # Credentials are private and there is no artifact copy to worry about.
    token_file = managed / TOKEN_NAME
    assert token_file.read_text(encoding="utf-8") == TOKEN_VALUE
    assert not (managed / "worker.pyz").exists()
    if os.name != "nt":
        assert managed.stat().st_mode & 0o777 == 0o700
        assert token_file.stat().st_mode & 0o777 == 0o600
        assert compose_file.stat().st_mode & 0o777 == 0o600

    calls = fake_docker.calls()
    assert any(call[:1] == ["compose"] and "up" in call for call in calls)
    up = next(call for call in calls if "up" in call)
    assert up[up.index("up"):] == ["up", "-d", "--pull", "always"]
    assert any("ps" in call for call in calls)
    # No credential reaches the console.
    assert TOKEN_VALUE not in captured.out + captured.err


def test_docker_mode_uses_the_manifest_image_for_the_tier(home, fake_docker, fake_host, monkeypatch):
    """--verifier-image is optional: runtime.images carries the reference."""
    monkeypatch.setenv("FAKE_DOCKER_PS", "running")
    source = release(home, runtime=image_runtime("heavy"))
    fake_host.roles = ["draft_verifier"]
    with fake_host as host:
        status = install_verifier(host, "--verifier-mode", "docker",
                                  "--worker-release", str(source), "--worker-name", "gpu-2")
    assert status == 0
    entry = components.load()["workers"][0]
    assert entry["image"] == HEAVY_IMAGE and entry["tier"] == "heavy"
    # heavy maps to the l2 hand-off key, basic to l1.
    assert TIER_IMAGE_KEYS == {"basic": "l1", "heavy": "l2"}
    assert '"--tier", "heavy"' in Path(entry["compose_file"]).read_text(encoding="utf-8")


def test_a_bare_tag_expands_to_the_published_participant_repository(
        home, fake_docker, fake_host, monkeypatch):
    """The published image has no `lean4-...` tag; the stable tag must just work."""
    monkeypatch.setenv("FAKE_DOCKER_PS", "running")
    source = release(home)  # the manifest declares no image at all
    fake_host.roles = ["draft_verifier"]
    with fake_host as host:
        status = install_verifier(host, "--verifier-mode", "docker",
                                  "--verifier-image", STABLE_TAG,
                                  "--worker-release", str(source), "--worker-name", "gpu-9")
    assert status == 0
    entry = components.load()["workers"][0]
    assert entry["image"] == DEFAULT_REPOSITORY + ":" + STABLE_TAG
    assert entry["image"] == "ghcr.io/proofmesh-org/proofmesh-verifier:participant-v1"
    text = Path(entry["compose_file"]).read_text(encoding="utf-8")
    assert 'image: "' + DEFAULT_REPOSITORY + ':' + STABLE_TAG + '"' in text


def test_qualified_tag_and_digest_references_are_kept_verbatim(home, fake_docker, fake_host,
                                                               monkeypatch):
    monkeypatch.setenv("FAKE_DOCKER_PS", "running")
    for index, reference in enumerate([
            "ghcr.io/proofmesh-org/proofmesh-verifier:verifier-image-v1-20261211.4",
            "ghcr.io/proofmesh-org/proofmesh-verifier@sha256:" + "e" * 64,
            "localhost:5000/proofmesh-verifier:test"]):
        source = release(home, name=f"release-{index}")
        fake_host.roles = ["draft_verifier"]
        with fake_host as host:
            assert install_verifier(host, "--verifier-mode", "docker",
                                    "--verifier-image", reference,
                                    "--worker-release", str(source),
                                    "--worker-name", f"gpu-x{index}") == 0
        row = next(item for item in components.load()["workers"]
                   if item["name"] == f"gpu-x{index}")
        assert row["image"] == reference


def test_docker_mode_without_a_declared_image_stops_before_up(home, fake_docker, fake_host,
                                                              capsys):
    source = release(home)  # no runtime.images at all
    fake_host.roles = ["draft_verifier"]
    with fake_host as host:
        status = install_verifier(host, "--verifier-mode", "docker",
                                  "--worker-release", str(source), "--worker-name", "gpu-3")
    captured = capsys.readouterr()
    assert status == 1
    assert "runtime.images" in captured.err and "--verifier-image" in captured.err
    assert "direct" in captured.err
    assert [call for call in fake_docker.calls() if "up" in call] == []
    assert components.load()["workers"] == []


def test_failed_up_cleans_the_project_and_keeps_credentials_out_of_output(
        home, fake_docker, fake_host, capsys, monkeypatch):
    monkeypatch.setenv("FAKE_DOCKER_UP_FAIL", "1")
    source = release(home, runtime=image_runtime())
    fake_host.roles = ["draft_verifier"]
    with fake_host as host:
        status = install_verifier(host, "--verifier-mode", "docker",
                                  "--worker-release", str(source), "--worker-name", "gpu-4")
    captured = capsys.readouterr()
    assert status == 1
    calls = fake_docker.calls()
    ups = [call for call in calls if "up" in call]
    assert len(ups) == 1
    assert ups[0][ups[0].index("-f") + 1].endswith("compose.yml")
    assert any("down" in call for call in calls)
    # A first install has no previous revision to fall back to: no candidate
    # file is created and the failed project is torn down, not "restored".
    assert not list(home.rglob("compose.next.yml"))
    assert "docker compose" in captured.err and "logs" in captured.err
    assert TOKEN_VALUE not in captured.out + captured.err
    assert components.load()["workers"] == []


def test_container_that_never_runs_is_a_failure(home, fake_docker, fake_host, capsys,
                                                monkeypatch):
    monkeypatch.setenv("FAKE_DOCKER_PS", "exited")
    monkeypatch.setenv("FAKE_DOCKER_HEALTH", "none")
    monkeypatch.setattr(verifier_container, "POLL_TIMEOUT", 0)
    source = release(home, runtime=image_runtime())
    fake_host.roles = ["draft_verifier"]
    with fake_host as host:
        status = install_verifier(host, "--verifier-mode", "docker",
                                  "--worker-release", str(source), "--worker-name", "gpu-5")
    captured = capsys.readouterr()
    assert status == 1
    assert "exited" in captured.err
    assert any("down" in call for call in fake_docker.calls())
    assert TOKEN_VALUE not in captured.out + captured.err
    assert components.load()["workers"] == []


def test_unhealthy_container_is_not_a_success(home, fake_docker, fake_host, capsys, monkeypatch):
    monkeypatch.setenv("FAKE_DOCKER_PS", "running")
    monkeypatch.setenv("FAKE_DOCKER_HEALTH", "unhealthy")
    source = release(home, runtime=image_runtime())
    fake_host.roles = ["draft_verifier"]
    with fake_host as host:
        status = install_verifier(host, "--verifier-mode", "docker",
                                  "--worker-release", str(source), "--worker-name", "gpu-6")
    assert status == 1
    assert "unhealthy" in capsys.readouterr().err
    assert any("down" in call for call in fake_docker.calls())


def test_docker_mode_without_compose_keeps_the_existing_error(home, fake_docker, fake_host,
                                                              capsys, monkeypatch):
    """Docker present but no `docker compose`: the probe refuses, no container path."""
    monkeypatch.setenv("FAKE_DOCKER_NO_COMPOSE", "1")
    source = release(home, runtime=image_runtime())
    fake_host.roles = ["draft_verifier"]
    with fake_host as host:
        status = install_verifier(host, "--verifier-mode", "docker",
                                  "--worker-release", str(source), "--worker-name", "gpu-7")
    captured = capsys.readouterr()
    assert status == 1
    assert "Docker Compose" in captured.err or "Docker Compose" in captured.out
    assert [call for call in fake_docker.calls() if "up" in call] == []
    assert components.load()["workers"] == []


def test_direct_mode_still_installs_a_host_unit(home, fake_docker, fake_host, monkeypatch):
    """The systemd/plan-task path must not start a container."""
    if os.name == "nt":
        pytest.skip("直接部署的用户服务断言依赖 POSIX 单元目录")
    directory = home / "lean"
    directory.mkdir()
    (directory / "lean-toolchain").write_text("leanprover/lean4:v4.36.0\n", encoding="utf-8")
    (directory / "lakefile.toml").write_text('name = "demo"\n', encoding="utf-8")
    monkeypatch.setattr(client_setup, "probe_verifier_environment",
                        lambda: {"docker": "/usr/bin/docker", "compose": True,
                                 "lake": "/usr/bin/lake", "lean": "/usr/bin/lean",
                                 "bwrap": "/usr/bin/bwrap"})
    monkeypatch.setattr("proofmesh_client.worker.register_user_unit", lambda *args, **kwargs: True)
    source = release(home, runtime=image_runtime())
    fake_host.roles = ["draft_verifier"]
    with fake_host as host:
        status = install_verifier(host, "--verifier-mode", "direct", "--lean-dir", str(directory),
                                  "--worker-release", str(source), "--worker-name", "gpu-8")
    assert status == 0
    entry = components.load()["workers"][0]
    assert entry.get("mode") is None or entry["mode"] == "direct"
    assert entry["service"] == "proofmesh-worker-gpu-8"
    assert fake_docker.calls() == []


def deploy_command(home, fake_docker, fake_host, *, name="gpu-1", image=IMAGE):
    """Install one Docker-mode Worker and return its ledger entry."""
    fake_host.roles = ["draft_verifier"]
    with fake_host as host:
        status = install_verifier(host, "--verifier-mode", "docker", "--verifier-image", image,
                                  "--worker-release", str(release(home, runtime=image_runtime())),
                                  "--worker-name", name)
    assert status == 0
    return components.load()["workers"][0]


def install_and_uninstall(home, fake_docker, fake_host, capsys, monkeypatch, *, after):
    """Install one Docker Worker, then run --uninstall against the same Host."""
    monkeypatch.setenv("FAKE_DOCKER_PS", "running")
    fake_host.roles = ["draft_verifier"]
    source = release(home, runtime=image_runtime())
    with fake_host as host:
        assert install_verifier(host, "--verifier-mode", "docker", "--verifier-image", IMAGE,
                                "--worker-release", str(source), "--worker-name", "gpu-1") == 0
        entry = components.load()["workers"][0]
        managed = Path(entry["compose_dir"])
        fake_docker.log.unlink()
        capsys.readouterr()
        after(entry)
        status = client_setup.main(["install", host.origin, "--uninstall"])
    return status, entry, managed, capsys.readouterr()


# Blocking (PR #17 review): Docker mode must manage a container, not a unit. An
# uninstall has to stop the project and delete the token copy it wrote.
def test_uninstall_stops_the_project_and_deletes_the_managed_directory(
        home, fake_docker, fake_host, capsys, monkeypatch):
    status, entry, managed, captured = install_and_uninstall(
        home, fake_docker, fake_host, capsys, monkeypatch, after=lambda entry: None)
    assert status == 0, captured.out + captured.err
    assert any("down" in call for call in fake_docker.calls())
    assert not managed.exists()
    assert components.load()["workers"] == []
    assert "已停止 1 个 Docker 部署的 Verifier 容器" in captured.out
    # The device credential itself is the enrollment, not the local copy.
    assert "Compose 受管目录（含 token 副本）已删除" in captured.out


def test_uninstall_keeps_the_project_when_it_will_not_stop(
        home, fake_docker, fake_host, capsys, monkeypatch):
    """#20 semantics: no stop, so the directory, token copy and record stay."""

    def refuse(entry):
        monkeypatch.setenv("FAKE_DOCKER_DOWN_FAIL", "1")

    status, entry, managed, captured = install_and_uninstall(
        home, fake_docker, fake_host, capsys, monkeypatch, after=refuse)
    assert status == 1
    assert managed.is_dir() and (managed / TOKEN_NAME).exists()
    assert [row["name"] for row in components.load()["workers"]] == [entry["name"]]
    assert "未能停止" in captured.err


def test_worker_remove_stops_the_container(home, fake_docker, fake_host, monkeypatch):
    from proofmesh_client import cli

    monkeypatch.setenv("FAKE_DOCKER_PS", "running")
    entry = deploy_command(home, fake_docker, fake_host)
    managed = Path(entry["compose_dir"])
    fake_docker.log.unlink()
    assert cli.main(["worker", "remove", "--name", entry["name"]]) == 0
    assert any("down" in call for call in fake_docker.calls())
    assert not managed.exists()
    assert components.load()["workers"] == []


def test_worker_update_redeploys_the_compose_project(home, fake_docker, fake_host, capsys,
                                                     monkeypatch):
    """Docker update = candidate `up -d --pull always`, never `systemctl restart`.

    The new revision starts from compose.next.yml and only replaces compose.yml
    once its container is running (the old file is what a failure falls back to).
    """
    from proofmesh_client import cli, worker

    monkeypatch.setenv("FAKE_DOCKER_PS", "running")
    entry = deploy_command(home, fake_docker, fake_host)
    restarts = []
    monkeypatch.setattr(worker, "restart_user_unit", lambda name: restarts.append(name) or True)
    fake_docker.log.unlink()

    newer_image = "ghcr.io/proofmesh/proofmesh-verifier@sha256:" + "d" * 64
    newer = release(home, runtime={"backend": "lean", "tier": "basic",
                                   "images": {"l1": newer_image}},
                    version="1.1.0", payload=b"worker-v2", name="worker-release-2")
    assert cli.main(["worker", "update", "--release", str(newer), "--name", entry["name"],
                     "--restart"]) == 0
    output = capsys.readouterr().out
    assert "compose project redeployed" in output
    assert restarts == []
    calls = fake_docker.calls()
    ups = [call for call in calls if "up" in call]
    assert len(ups) == 1
    assert ups[0][ups[0].index("-f") + 1].endswith("compose.next.yml")
    assert ups[0][ups[0].index("up"):] == ["up", "-d", "--pull", "always", "--force-recreate"]
    assert not any("down" in call for call in calls)

    row = components.load()["workers"][0]
    assert row["mode"] == "docker"
    assert row["version"] == "1.1.0"
    assert row["image"] == newer_image
    compose_file = Path(row["compose_file"])
    text = compose_file.read_text(encoding="utf-8")
    assert json.dumps(newer_image) in text
    # The candidate was published over compose.yml and does not linger.
    assert not compose_file.with_name("compose.next.yml").exists()


def newer_release(home):
    """A 1.1.0 hand-off that also changes the image reference."""
    return release(home, runtime={"backend": "lean", "tier": "basic",
                                  "images": {"l1": "ghcr.io/proofmesh/proofmesh-verifier@sha256:"
                                                   + "d" * 64}},
                   version="1.1.0", payload=b"worker-v2", name="worker-release-2")


def assert_failed_update_rolled_back(captured, entry, fake_docker, old_file, old_bytes):
    """A failed update must restore the running revision, not remove it."""
    assert "更新 Verifier Worker 失败" in captured.err
    assert "已用上一个 compose.yml 重新启动旧服务" in captured.err
    calls = fake_docker.calls()
    assert [call for call in calls if "down" in call] == []
    assert old_file.read_bytes() == old_bytes
    ups = [call for call in calls if "up" in call]
    assert len(ups) == 2
    assert ups[0][ups[0].index("-f") + 1].endswith("compose.next.yml")
    assert ups[1][ups[1].index("-f") + 1].endswith("compose.yml")
    assert ups[1][ups[1].index("up"):] == ["up", "-d", "--force-recreate"]
    assert components.load()["workers"] == [entry]
    assert not old_file.with_name("compose.next.yml").exists()


# Blocking (PR #17 round 3, zhu-chen 2026-12-11): update() used to overwrite the
# project's compose.yml and then `down` the same project when the new `up`
# failed. The running old instance was destroyed while the ledger still named
# the old version and the disk held the candidate. The candidate now starts
# from compose.next.yml; a failure re-raises the untouched compose.yml with
# `up -d` and never runs `down`.
def test_failed_update_restores_the_old_project_and_never_downs_it(
        home, fake_docker, fake_host, capsys, monkeypatch):
    from proofmesh_client import cli

    monkeypatch.setenv("FAKE_DOCKER_PS", "running")
    entry = deploy_command(home, fake_docker, fake_host)
    old_file = Path(entry["compose_file"])
    old_bytes = old_file.read_bytes()
    fake_docker.log.unlink()
    # Only the candidate's `up` fails; the rollback `up` of the old file works.
    monkeypatch.setenv("FAKE_DOCKER_UP_FAIL_FILE", "compose.next.yml")

    status = cli.main(["worker", "update", "--release", str(newer_release(home)),
                       "--name", entry["name"], "--restart"])

    captured = capsys.readouterr()
    assert status == 1
    assert_failed_update_rolled_back(captured, entry, fake_docker, old_file, old_bytes)


# The same rollback applies when `up` itself succeeds but the container never
# becomes healthy: a candidate that exits, reports unhealthy or never appears
# before the timeout must not take the old service down with it.
@pytest.mark.parametrize("states,health,timeout", [
    ("running,exited,running", "healthy", 0),
    ("running,running,running", "healthy,unhealthy,healthy", None),
    ("running,empty,running", "healthy", 0),
])
def test_update_rolls_back_when_the_candidate_never_runs(
        states, health, timeout, home, fake_docker, fake_host, capsys, monkeypatch):
    from proofmesh_client import cli

    # Index 0 is the first install's probe; the candidate sees index 1 and the
    # rollback sees index 2 (the fake advances one step per `ps`).
    monkeypatch.setenv("FAKE_DOCKER_PS", states)
    monkeypatch.setenv("FAKE_DOCKER_HEALTH", health)
    entry = deploy_command(home, fake_docker, fake_host)
    old_file = Path(entry["compose_file"])
    old_bytes = old_file.read_bytes()
    fake_docker.log.unlink()
    if timeout is not None:
        monkeypatch.setattr(verifier_container, "POLL_TIMEOUT", timeout)

    status = cli.main(["worker", "update", "--release", str(newer_release(home)),
                       "--name", entry["name"], "--restart"])

    captured = capsys.readouterr()
    assert status == 1
    assert_failed_update_rolled_back(captured, entry, fake_docker, old_file, old_bytes)


# The installer's re-run over an installed project reaches install(), not
# update(); it is the same replacement and must not tear the running revision
# down either.
def test_reinstall_over_a_running_project_rolls_back_the_same_way(
        home, fake_docker, fake_host, capsys, monkeypatch):
    entry = deploy_command(home, fake_docker, fake_host)
    old_file = Path(entry["compose_file"])
    old_bytes = old_file.read_bytes()
    fake_docker.log.unlink()
    monkeypatch.setenv("FAKE_DOCKER_UP_FAIL_FILE", "compose.next.yml")
    source = release(home, runtime=image_runtime(), version="1.1.0", payload=b"worker-v2",
                     name="worker-release-2")
    fake_host.roles = ["draft_verifier"]
    with fake_host as host:
        status = install_verifier(host, "--verifier-mode", "docker", "--verifier-image", IMAGE,
                                  "--worker-release", str(source), "--worker-name", "gpu-1")

    captured = capsys.readouterr()
    assert status == 1
    assert_failed_update_rolled_back(captured, entry, fake_docker, old_file, old_bytes)


# Blocking (PR #17 round 4, zhu-chen 2026-12-11): a same-name Compose reinstall
# replaced the managed token file before starting the candidate. The old and the
# candidate Compose files bind the same host path, so the rollback `up` rebuilt
# the *old* project with the *new* token: the old Host never issued it, so the
# restored container could lose its ability to verify. The cases below install
# with two different tokens and read the credential the fake docker would see at
# each `up`, so an unchanged file cannot pass.
TOKEN_A = "pm_worker_" + "a" * 24
TOKEN_B = "pm_worker_" + "b" * 24


def device_token(root, filename, value):
    path = root / filename
    path.write_text(value + "\n", encoding="utf-8")
    path.chmod(0o600)
    return path


def docker_install(host, *, name="gpu-1", token_file, release_dir, image=IMAGE):
    return install_verifier(host, "--verifier-mode", "docker", "--verifier-image", image,
                            "--worker-release", str(release_dir), "--worker-name", name,
                            "--worker-token-file", str(token_file))


def ups(states):
    """The `up` calls of the recorded docker invocations, in order."""
    return [row for row in states if "up" in row["args"]]


def test_failed_reinstall_restores_the_old_token_before_rebuilding_the_old_project(
        home, fake_docker, fake_host, capsys, monkeypatch):
    monkeypatch.setenv("FAKE_DOCKER_PS", "running")
    source = release(home, runtime=image_runtime())
    first = device_token(home, "device-token-a", TOKEN_A)
    rotated = device_token(home, "device-token-b", TOKEN_B)
    watched = verifier_container.directory("gpu-1") / TOKEN_NAME
    monkeypatch.setenv("FAKE_DOCKER_TOKEN_WATCH", str(watched))
    fake_host.roles = ["draft_verifier"]
    with fake_host as host:
        assert docker_install(host, token_file=first, release_dir=source) == 0
        entry = components.load()["workers"][0]
        assert watched.read_text(encoding="utf-8") == TOKEN_A
        old_compose = Path(entry["compose_file"]).read_bytes()
        fake_docker.log.unlink()
        fake_docker.state_log.unlink()
        capsys.readouterr()
        monkeypatch.setenv("FAKE_DOCKER_UP_FAIL_FILE", "compose.next.yml")

        status = docker_install(host, token_file=rotated, release_dir=source)

        captured = capsys.readouterr()
        assert status == 1
        # The ledger row is unchanged, field for field.
        assert components.load()["workers"] == [entry]
        # The old compose revision is still the published one and the candidate
        # is gone; the token file holds the credential the old Host issued.
        assert Path(entry["compose_file"]).read_bytes() == old_compose
        assert not Path(entry["compose_file"]).with_name("compose.next.yml").exists()
        assert watched.read_text(encoding="utf-8") == TOKEN_A
        if os.name != "nt":
            assert watched.stat().st_mode & 0o777 == 0o600
        # The candidate was built with the rotated token; the rollback rebuilt
        # the old revision only after the old token bytes were back.
        recorded = ups(fake_docker.states())
        assert len(recorded) == 2
        assert recorded[0]["args"][recorded[0]["args"].index("-f") + 1].endswith(
            "compose.next.yml")
        assert recorded[0]["token"] == TOKEN_B
        assert recorded[1]["args"][recorded[1]["args"].index("-f") + 1].endswith(
            "compose.yml")
        assert recorded[1]["token"] == TOKEN_A
        assert [call for call in fake_docker.calls() if "down" in call] == []
        assert "更新 Verifier Worker 失败" in captured.err
        assert "已恢复受管 token" in captured.err
        assert "已用上一个 compose.yml 重新启动旧服务" in captured.err


def test_reinstall_publishes_the_new_token_and_leaves_no_backup(
        home, fake_docker, fake_host, capsys, monkeypatch):
    monkeypatch.setenv("FAKE_DOCKER_PS", "running")
    source = release(home, runtime=image_runtime())
    first = device_token(home, "device-token-a", TOKEN_A)
    rotated = device_token(home, "device-token-b", TOKEN_B)
    managed = verifier_container.directory("gpu-1")
    fake_host.roles = ["draft_verifier"]
    with fake_host as host:
        assert docker_install(host, token_file=first, release_dir=source) == 0
        before = components.load()["workers"][0]
        capsys.readouterr()

        status = docker_install(host, token_file=rotated, release_dir=source, image=HEAVY_IMAGE)

    assert status == 0
    row = components.load()["workers"][0]
    assert row["token_file"] == before["token_file"]
    assert row["image"] == HEAVY_IMAGE and row["updated_at"] != before["updated_at"]
    assert (managed / TOKEN_NAME).read_text(encoding="utf-8") == TOKEN_B
    text = Path(row["compose_file"]).read_text(encoding="utf-8")
    assert json.dumps(HEAVY_IMAGE) in text and json.dumps(IMAGE) not in text
    # Neither the candidate nor any rollback staging survives a committed update.
    assert sorted(item.name for item in managed.iterdir()) == [COMPOSE_NAME, TOKEN_NAME]


def test_rollback_never_rebuilds_the_old_project_with_a_token_it_could_not_restore(
        home, fake_docker, fake_host, capsys, monkeypatch):
    """If the old bytes cannot be written back, do not up the old revision.

    Starting it would hand the old Host a credential it never issued, which is
    exactly the state this fix removes; a manual step is the honest answer.
    """
    monkeypatch.setenv("FAKE_DOCKER_PS", "running")
    source = release(home, runtime=image_runtime())
    first = device_token(home, "device-token-a", TOKEN_A)
    rotated = device_token(home, "device-token-b", TOKEN_B)
    monkeypatch.setenv("FAKE_DOCKER_TOKEN_WATCH",
                       str(verifier_container.directory("gpu-1") / TOKEN_NAME))
    fake_host.roles = ["draft_verifier"]
    with fake_host as host:
        assert docker_install(host, token_file=first, release_dir=source) == 0
        entry = components.load()["workers"][0]
        fake_docker.log.unlink()
        fake_docker.state_log.unlink()
        capsys.readouterr()
        monkeypatch.setenv("FAKE_DOCKER_UP_FAIL_FILE", "compose.next.yml")
        real = verifier_container.write_private
        writes = []

        def flaky(path, data):
            writes.append(Path(path).name)
            if len(writes) == 2:  # the candidate token, then the restore attempt
                raise OSError("cannot restore the token")
            return real(path, data)

        monkeypatch.setattr(verifier_container, "write_private", flaky)
        status = docker_install(host, token_file=rotated, release_dir=source)

    captured = capsys.readouterr()
    assert status == 1
    assert "没能恢复旧内容" in captured.err and "旧服务未重建" in captured.err
    # Only the failing candidate ran: the old revision was not started over the
    # rotated credential, and nothing was torn down either.
    assert len(ups(fake_docker.states())) == 1
    assert [call for call in fake_docker.calls() if "down" in call] == []
    assert components.load()["workers"] == [entry]


# Blocking (PR #17 round 5, zhu-chen 2026-12-11): a same-name reinstall (and
# update()) published the rotated token *before* the candidate compose file was
# written; the candidate write lived inside the redeploy's try, so an OSError
# from it left the old compose.yml and the ledger in place while the shared
# token file already held the new credential. Rebuilding the old container then
# mounted a token the old Host never issued. The candidate is now prepared
# first: a failure there never touches the token, and nothing is started or torn
# down. The cases below fail both preparation steps (the atomic write and the
# chmod) with two different tokens.
def _refuse_candidate_write(monkeypatch):
    """Make writing the candidate fail; returns a callable that restores it."""
    real = verifier_container.atomic_write

    def refuse(path, content, **kwargs):
        if Path(path).name == CANDIDATE_NAME:
            raise OSError("cannot write the candidate compose file")
        return real(path, content, **kwargs)

    monkeypatch.setattr(verifier_container, "atomic_write", refuse)
    return lambda: monkeypatch.setattr(verifier_container, "atomic_write", real)


def _refuse_candidate_chmod(monkeypatch):
    """Make the candidate's chmod fail; returns a callable that restores it."""
    real = verifier_container.os.chmod

    def refuse(path, mode, **kwargs):
        if Path(path).name == CANDIDATE_NAME:
            raise OSError("cannot chmod the candidate compose file")
        return real(path, mode, **kwargs)

    monkeypatch.setattr(verifier_container.os, "chmod", refuse)
    return lambda: monkeypatch.setattr(verifier_container.os, "chmod", real)


FAILURE_MODES = {
    "write": _refuse_candidate_write,
    "chmod": _refuse_candidate_chmod,
}


@pytest.mark.parametrize("failure", sorted(FAILURE_MODES))
def test_candidate_preparation_failure_leaves_the_token_and_old_project_alone(
        failure, home, fake_docker, fake_host, capsys, monkeypatch):
    monkeypatch.setenv("FAKE_DOCKER_PS", "running")
    source = release(home, runtime=image_runtime())
    first = device_token(home, "device-token-a", TOKEN_A)
    rotated = device_token(home, "device-token-b", TOKEN_B)
    managed = verifier_container.directory("gpu-1")
    watched = managed / TOKEN_NAME
    fake_host.roles = ["draft_verifier"]
    with fake_host as host:
        assert docker_install(host, token_file=first, release_dir=source) == 0
        entry = components.load()["workers"][0]
        old_compose = Path(entry["compose_file"]).read_bytes()
        fake_docker.log.unlink()
        capsys.readouterr()

        restore = FAILURE_MODES[failure](monkeypatch)
        status = docker_install(host, token_file=rotated, release_dir=source,
                                image=HEAVY_IMAGE)

        captured = capsys.readouterr()
        assert status == 1
        # The credential the old container mounts is still the old one, private:
        # failing to prepare the candidate must never replace it.
        assert watched.read_text(encoding="utf-8") == TOKEN_A
        if os.name != "nt":
            assert watched.stat().st_mode & 0o777 == 0o600
        assert "无法准备更新用的候选 Compose 文件" in captured.err
        assert "受管 token 还没有被替换" in captured.err
        # The published revision and the ledger are untouched, and the candidate
        # this run wrote (write mode) or chmodded (chmod mode) is gone again.
        assert Path(entry["compose_file"]).read_bytes() == old_compose
        assert components.load()["workers"] == [entry]
        assert not (managed / CANDIDATE_NAME).exists()
        # A failed preparation never reaches the old project.
        calls = fake_docker.calls()
        assert [call for call in calls if "up" in call or "down" in call] == []

        # The token was not poisoned: the same reinstall succeeds once the
        # candidate can be written, and the rotated credential lands then.
        restore()
        assert docker_install(host, token_file=rotated, release_dir=source,
                              image=HEAVY_IMAGE) == 0
        row = components.load()["workers"][0]
        assert row["image"] == HEAVY_IMAGE and row["updated_at"] != entry["updated_at"]
        assert watched.read_text(encoding="utf-8") == TOKEN_B
        assert not (managed / CANDIDATE_NAME).exists()


@pytest.mark.parametrize("failure", sorted(FAILURE_MODES))
def test_update_candidate_preparation_failure_keeps_the_managed_token(
        failure, home, fake_docker, fake_host, capsys, monkeypatch):
    """`worker update` prepares the candidate before publishing the token too."""
    from proofmesh_client import cli, worker

    monkeypatch.setenv("FAKE_DOCKER_PS", "running")
    source = release(home, runtime=image_runtime())
    first = device_token(home, "device-token-a", TOKEN_A)
    managed = verifier_container.directory("gpu-1")
    watched = managed / TOKEN_NAME
    fake_host.roles = ["draft_verifier"]
    with fake_host as host:
        assert docker_install(host, token_file=first, release_dir=source) == 0
        entry = components.load()["workers"][0]
        old_compose = Path(entry["compose_file"]).read_bytes()
        fake_docker.log.unlink()
        capsys.readouterr()
        newer = newer_release(home)
        # update() reads the token from the managed copy; model this run being
        # handed the rotated device credential.
        monkeypatch.setattr(worker, "read_token_file", lambda path: TOKEN_B)
        restore = FAILURE_MODES[failure](monkeypatch)

        status = cli.main(["worker", "update", "--release", str(newer),
                           "--name", entry["name"], "--restart"])

        captured = capsys.readouterr()
        assert status == 1
        # update() read a rotated credential for this run; it must not be on disk
        # after a candidate that never got written.
        assert watched.read_text(encoding="utf-8") == TOKEN_A
        if os.name != "nt":
            assert watched.stat().st_mode & 0o777 == 0o600
        assert "无法准备更新用的候选 Compose 文件" in captured.err
        assert "受管 token 还没有被替换" in captured.err
        assert Path(entry["compose_file"]).read_bytes() == old_compose
        assert components.load()["workers"] == [entry]
        assert not (managed / CANDIDATE_NAME).exists()
        calls = fake_docker.calls()
        assert [call for call in calls if "up" in call or "down" in call] == []

        # A retry with the same rotated credential works: the token change was
        # never applied, so it is applied now instead of being half-written.
        restore()
        assert cli.main(["worker", "update", "--release", str(newer),
                         "--name", entry["name"], "--restart"]) == 0
        row = components.load()["workers"][0]
        assert row["version"] == "1.1.0" and row["image"] != entry["image"]
        assert watched.read_text(encoding="utf-8") == TOKEN_B


def test_components_describe_names_the_compose_supervisor(home, fake_docker, fake_host,
                                                          monkeypatch):
    monkeypatch.setenv("FAKE_DOCKER_PS", "running")
    deploy_command(home, fake_docker, fake_host)
    row = next(item for item in components.describe() if item["type"] == "worker")
    assert row["mode"] == "docker" and row["status"] == "compose"


def test_image_option_is_rejected_outside_docker_mode(home, fake_docker, fake_host, monkeypatch,
                                                       capsys):
    """--verifier-image must not be silently ignored by a direct deployment."""
    directory = home / "lean"
    directory.mkdir()
    (directory / "lean-toolchain").write_text("leanprover/lean4:v4.36.0\n", encoding="utf-8")
    (directory / "lakefile.toml").write_text('name = "demo"\n', encoding="utf-8")
    monkeypatch.setattr(client_setup, "probe_verifier_environment",
                        lambda: {"docker": "/usr/bin/docker", "compose": True,
                                 "lake": "/usr/bin/lake", "lean": "/usr/bin/lean",
                                 "bwrap": "/usr/bin/bwrap"})
    source = release(home)
    fake_host.roles = ["draft_verifier"]
    with fake_host as host:
        status = install_verifier(host, "--verifier-mode", "direct", "--lean-dir", str(directory),
                                  "--verifier-image", STABLE_TAG,
                                  "--worker-release", str(source), "--worker-name", "gpu-10")
    assert status == 1
    assert "--verifier-image 只用于 Docker 部署" in capsys.readouterr().err
    assert components.load()["workers"] == []
    assert fake_docker.calls() == []


def test_uninstall_rejects_verifier_image_instead_of_dropping_it(home, fake_docker, fake_host):
    with fake_host as host:
        with pytest.raises(SystemExit) as excinfo:
            client_setup.main(["install", host.origin, "--uninstall",
                               "--verifier-image", STABLE_TAG])
    assert excinfo.value.code == 2
