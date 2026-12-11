"""Docker deployment mode: the installer must deploy a container, not a host process.

The suite never talks to a Docker daemon. A fake ``docker`` executable is put
first on PATH: it records argv and simulates Compose startup, readiness and cleanup.
"""

import hashlib
import json
import os
from pathlib import Path
import sys
import types

import pytest

from proofmesh_client import client_setup, components, docker_worker, worker
from proofmesh_client.docker_worker import COMPOSE_NAME, TOKEN_NAME
from proofmesh_client.verifier_container import DEFAULT_REPOSITORY, STABLE_TAG, TIER_IMAGE_KEYS, TOKEN_TARGET

IMAGE = "ghcr.io/proofmesh-org/proofmesh-verifier@sha256:" + "a" * 64
HEAVY_IMAGE = "ghcr.io/proofmesh-org/proofmesh-verifier@sha256:" + "b" * 64
TOKEN_VALUE = "pm_worker_" + "s3cr3t" * 5

FAKE_DOCKER = '''#!{python}
import json
import os
from pathlib import Path
import sys

args = sys.argv[1:]
with open(os.environ["FAKE_DOCKER_LOG"], "a", encoding="utf-8") as out:
    out.write(json.dumps(args) + "\\n")

volume_dir = Path(os.environ["FAKE_DOCKER_LOG"]).parent
if args[0] == "run" and "--mount" in args:
    mount = args[args.index("--mount") + 1]
    volume = mount.split(",")[1].removeprefix("src=")
    token_file = volume_dir / (volume + ".token")
    if "cat" in args:
        sys.stdout.buffer.write(token_file.read_bytes())
    else:
        token_file.write_bytes(sys.stdin.buffer.read())
    sys.exit(0)
if args[:2] == ["volume", "rm"]:
    (volume_dir / (args[-1] + ".token")).unlink(missing_ok=True)
    sys.exit(0)
if args[:2] == ["image", "inspect"] or args[0] == "pull":
    sys.exit(0)
if args[0] != "compose":
    sys.exit(2)

rest = args[1:]
sub = rest[2] if rest[0] == "-f" else rest[0]
if sub == "version":
    sys.exit(1 if os.environ.get("FAKE_DOCKER_NO_COMPOSE") == "1" else 0)
if sub == "up":
    config = Path(rest[1]).read_text(encoding="utf-8")
    if config.lstrip().startswith("{"):
        volume = json.loads(config)["volumes"]["identity"]["name"]
        token = (volume_dir / (volume + ".token")).read_text(encoding="utf-8")
        with open(os.environ["FAKE_DOCKER_STATE_LOG"], "a", encoding="utf-8") as out:
            out.write(json.dumps({"args": args, "token": token}) + "\\n")
    failure = os.environ.get("FAKE_DOCKER_UP_FAIL") == "1"
    target = os.environ.get("FAKE_DOCKER_UP_FAIL_FILE")
    failure = failure or (target and rest[1].endswith(target))
    states = os.environ.get("FAKE_DOCKER_PS", "running").split(",")
    healths = os.environ.get("FAKE_DOCKER_HEALTH", "healthy").split(",")
    counter = os.environ["FAKE_DOCKER_PS_COUNT"]
    seen = int(open(counter, encoding="utf-8").read()) if os.path.exists(counter) else 0
    with open(counter, "w", encoding="utf-8") as out:
        out.write(str(seen + 1))
    state = states[min(seen, len(states) - 1)]
    health = healths[min(seen, len(healths) - 1)]
    sys.exit(1 if failure or state != "running" or health == "unhealthy" else 0)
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
    monkeypatch.setattr(docker_worker, "_pull_digest", lambda reference: reference)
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


def compose_service(text):
    return next(iter(json.loads(text)["services"].values()))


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
    assert entry["project"].startswith("proofmesh-")

    managed = Path(entry["compose_dir"])
    compose_file = managed / COMPOSE_NAME
    text = compose_file.read_text(encoding="utf-8")
    config = json.loads(text)
    service = compose_service(text)
    command = service["command"]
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
    assert service["image"] == IMAGE
    assert service["restart"] == "unless-stopped"
    assert service["volumes"] == ["identity:/var/lib/proofmesh-device:ro"]
    assert config["volumes"]["identity"]["external"] is True
    assert "--only-own" in command and "--admission" not in command
    assert "entrypoint" not in service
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
    assert up[up.index("up"):] == ["up", "-d", "--force-recreate", "--wait", "--wait-timeout", "210"]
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
    assert compose_service(text)["image"] == entry["image"]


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


def test_custom_bundle_override_is_removed_with_managed_token(
        home, fake_docker, fake_host, capsys, monkeypatch):
    monkeypatch.setattr(docker_worker, "prepare_image", lambda: IMAGE)
    source = release(home)
    fake_host.roles = ["trusted_verifier"]
    with fake_host as host:
        assert install_verifier(host, "--verifier-mode", "docker",
                                "--worker-role", "trusted_verifier",
                                "--worker-release", str(source), "--worker-name", "gpu-3") == 0
    entry = components.load()["workers"][0]
    managed = Path(entry["compose_dir"])
    assert Path(entry["artifact"]).is_relative_to(managed / "releases")
    command = compose_service(Path(entry["compose_file"]).read_text())["command"]
    assert "--admission" in command and "--only-own" not in command
    assert (managed / TOKEN_NAME).is_file()
    worker.remove(entry["name"])
    assert not managed.exists()
    assert any(call[:2] == ["volume", "rm"] for call in fake_docker.calls())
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
    assert ups[0][ups[0].index("-f") + 1].endswith("compose.next.json")
    assert any("down" in call for call in calls)
    # The failed first install tears down the project and removes its candidate file.
    assert not list(home.rglob("compose.next.json"))
    assert "Verifier did not start" in captured.err
    assert TOKEN_VALUE not in captured.out + captured.err
    assert components.load()["workers"] == []


def test_container_that_never_runs_is_a_failure(home, fake_docker, fake_host, capsys,
                                                monkeypatch):
    monkeypatch.setenv("FAKE_DOCKER_PS", "exited")
    monkeypatch.setenv("FAKE_DOCKER_HEALTH", "none")
    source = release(home, runtime=image_runtime())
    fake_host.roles = ["draft_verifier"]
    with fake_host as host:
        status = install_verifier(host, "--verifier-mode", "docker",
                                  "--worker-release", str(source), "--worker-name", "gpu-5")
    captured = capsys.readouterr()
    assert status == 1
    assert "Verifier did not start" in captured.err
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
    assert "Verifier did not start" in capsys.readouterr().err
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
    """Publish the new Compose configuration only after its container is ready."""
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
    assert ups[0][ups[0].index("-f") + 1].endswith("compose.next.json")
    assert ups[0][ups[0].index("up"):] == ["up", "-d", "--force-recreate", "--wait", "--wait-timeout", "210"]
    assert not any("down" in call for call in calls)

    row = components.load()["workers"][0]
    assert row["mode"] == "docker"
    assert row["version"] == "1.1.0"
    assert row["image"] == newer_image
    compose_file = Path(row["compose_file"])
    text = compose_file.read_text(encoding="utf-8")
    assert json.dumps(newer_image) in text
    # The candidate was published over compose.yml and does not linger.
    assert not compose_file.with_name("compose.next.json").exists()


@pytest.mark.parametrize("legacy_yaml", [False, True])
def test_update_without_release_preserves_installed_worker_config(home, fake_docker, legacy_yaml):
    from proofmesh_client import cli
    from proofmesh_client.paths import verifier_root

    host = "https://team.example"
    name = "heavy-worker"
    role = "draft_verifier"
    version = "1.2.3"
    token = home / "device-token"
    token.write_text(TOKEN_VALUE, encoding="utf-8")
    token.chmod(0o600)
    custom_args = ["--tier", "heavy", "--max-concurrency", "4",
                   "--project-dir", "/project/$workspace"]
    if legacy_yaml:
        directory = verifier_root(name)
        directory.mkdir(parents=True)
        managed_token = directory / TOKEN_NAME
        token.replace(managed_token)
        file = directory / "compose.yml"
        project = "proofmesh-verifier-heavy-worker"
        argv = ["--url", host, "--token-file", "/run/proofmesh/token",
                *custom_args, "--sandbox-external"]
        file.write_text(f"name: {project}\nservices:\n  worker:\n"
                        f"    command: {json.dumps(argv)}\n", encoding="utf-8")
        entry = {"name": name, "mode": "docker", "host": host, "role": role,
                 "image": HEAVY_IMAGE, "version": version, "tier": "heavy", "argv": argv,
                 "project": project, "compose_file": str(file), "token_file": str(managed_token)}
        components.upsert_worker(entry)
    else:
        source = release(home, runtime=image_runtime("heavy"), version=version,
                         argv=["{python}", "-I", "{artifact}", *custom_args])
        entry = docker_worker.install(source, host, name, role, token, image=HEAVY_IMAGE,
                                     override=False)
        file = Path(entry["compose_file"])
        previous_command = compose_service(file.read_text(encoding="utf-8"))["command"]

    assert cli.main(["worker", "update", "--name", name]) == 0
    updated, = components.load()["workers"]
    for key in ("tier", "version", "image", "project", "compose_file"):
        assert updated[key] == entry[key]
    service = compose_service(file.read_text(encoding="utf-8"))
    assert service["image"] == HEAVY_IMAGE
    if legacy_yaml:
        assert service["command"] == [
            "--url", host, "--token-file", TOKEN_TARGET,
            "--tier", "heavy", "--max-concurrency", "4", "--project-dir", "/project/$$workspace",
            "--sandbox-external", "--only-own", "--worker-id", project,
        ]
    else:
        assert service["command"] == previous_command


def newer_release(home):
    """A 1.1.0 hand-off that also changes the image reference."""
    return release(home, runtime={"backend": "lean", "tier": "basic",
                                  "images": {"l1": "ghcr.io/proofmesh/proofmesh-verifier@sha256:"
                                                   + "d" * 64}},
                   version="1.1.0", payload=b"worker-v2", name="worker-release-2")


def assert_failed_update_rolled_back(captured, entry, fake_docker, old_file, old_bytes):
    """A failed update must restore the running revision, not remove it."""
    assert "the previous Compose service was restored" in captured.err
    calls = fake_docker.calls()
    assert [call for call in calls if "down" in call] == []
    assert old_file.read_bytes() == old_bytes
    ups = [call for call in calls if "up" in call]
    assert len(ups) == 2
    assert ups[0][ups[0].index("-f") + 1].endswith("compose.next.json")
    assert ups[1][ups[1].index("-f") + 1].endswith("compose.json")
    assert ups[1][ups[1].index("up"):] == ["up", "-d", "--force-recreate", "--wait", "--wait-timeout", "210"]
    assert components.load()["workers"] == [entry]
    assert not old_file.with_name("compose.next.json").exists()


def test_failed_update_restores_the_old_project_and_never_downs_it(
        home, fake_docker, fake_host, capsys, monkeypatch):
    from proofmesh_client import cli

    monkeypatch.setenv("FAKE_DOCKER_PS", "running")
    entry = deploy_command(home, fake_docker, fake_host)
    old_file = Path(entry["compose_file"])
    old_bytes = old_file.read_bytes()
    fake_docker.log.unlink()
    # Only the candidate's `up` fails; the rollback `up` of the old file works.
    monkeypatch.setenv("FAKE_DOCKER_UP_FAIL_FILE", "compose.next.json")

    status = cli.main(["worker", "update", "--release", str(newer_release(home)),
                       "--name", entry["name"], "--restart"])

    captured = capsys.readouterr()
    assert status == 1
    assert_failed_update_rolled_back(captured, entry, fake_docker, old_file, old_bytes)


# The same rollback applies when `up` itself succeeds but the container never
# becomes healthy: a candidate that exits, reports unhealthy or never appears
# before the timeout must not take the old service down with it.
@pytest.mark.parametrize("states,health", [
    ("running,exited,running", "healthy"),
    ("running,running,running", "healthy,unhealthy,healthy"),
    ("running,empty,running", "healthy"),
])
def test_update_rolls_back_when_the_candidate_never_runs(
        states, health, home, fake_docker, fake_host, capsys, monkeypatch):
    from proofmesh_client import cli

    # The fake advances one readiness state per Compose startup.
    monkeypatch.setenv("FAKE_DOCKER_PS", states)
    monkeypatch.setenv("FAKE_DOCKER_HEALTH", health)
    entry = deploy_command(home, fake_docker, fake_host)
    old_file = Path(entry["compose_file"])
    old_bytes = old_file.read_bytes()
    fake_docker.log.unlink()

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
    fake_host.roles = ["draft_verifier"]
    source = release(home, runtime=image_runtime())
    with fake_host as host:
        assert install_verifier(host, "--verifier-mode", "docker", "--verifier-image", IMAGE,
                                "--worker-release", str(source), "--worker-name", "gpu-1") == 0
        entry = components.load()["workers"][0]
        old_file = Path(entry["compose_file"])
        old_bytes = old_file.read_bytes()
        fake_docker.log.unlink()
        monkeypatch.setenv("FAKE_DOCKER_UP_FAIL_FILE", "compose.next.json")
        source = newer_release(home)
        status = install_verifier(host, "--verifier-mode", "docker", "--verifier-image", IMAGE,
                                  "--worker-release", str(source), "--worker-name", "gpu-1")

    captured = capsys.readouterr()
    assert status == 1
    assert_failed_update_rolled_back(captured, entry, fake_docker, old_file, old_bytes)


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
    fake_host.roles = ["draft_verifier"]
    with fake_host as host:
        assert docker_install(host, token_file=first, release_dir=source) == 0
        entry = components.load()["workers"][0]
        watched = Path(entry["token_file"])
        assert watched.read_text(encoding="utf-8") == TOKEN_A
        old_compose = Path(entry["compose_file"]).read_bytes()
        fake_docker.log.unlink()
        fake_docker.state_log.unlink()
        capsys.readouterr()
        monkeypatch.setenv("FAKE_DOCKER_UP_FAIL_FILE", "compose.next.json")

        status = docker_install(host, token_file=rotated, release_dir=source)

        captured = capsys.readouterr()
        assert status == 1
        # The ledger row is unchanged, field for field.
        assert components.load()["workers"] == [entry]
        # The old compose revision is still the published one and the candidate
        # is gone; the token file holds the credential the old Host issued.
        assert Path(entry["compose_file"]).read_bytes() == old_compose
        assert not Path(entry["compose_file"]).with_name("compose.next.json").exists()
        assert watched.read_text(encoding="utf-8") == TOKEN_A
        if os.name != "nt":
            assert watched.stat().st_mode & 0o777 == 0o600
        # The candidate was built with the rotated token; the rollback rebuilt
        # the old revision only after the old token bytes were back.
        recorded = ups(fake_docker.states())
        assert len(recorded) == 2
        assert recorded[0]["args"][recorded[0]["args"].index("-f") + 1].endswith(
            "compose.next.json")
        assert recorded[0]["token"] == TOKEN_B
        assert recorded[1]["args"][recorded[1]["args"].index("-f") + 1].endswith(
            "compose.json")
        assert recorded[1]["token"] == TOKEN_A
        assert [call for call in fake_docker.calls() if "down" in call] == []
        assert "the previous Compose service was restored" in captured.err


def test_reinstall_publishes_the_new_token_and_leaves_no_backup(
        home, fake_docker, fake_host, capsys, monkeypatch):
    monkeypatch.setenv("FAKE_DOCKER_PS", "running")
    source = release(home, runtime=image_runtime())
    first = device_token(home, "device-token-a", TOKEN_A)
    rotated = device_token(home, "device-token-b", TOKEN_B)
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
    managed = Path(row["compose_dir"])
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
    fake_host.roles = ["draft_verifier"]
    with fake_host as host:
        assert docker_install(host, token_file=first, release_dir=source) == 0
        entry = components.load()["workers"][0]
        fake_docker.log.unlink()
        fake_docker.state_log.unlink()
        capsys.readouterr()
        monkeypatch.setenv("FAKE_DOCKER_UP_FAIL_FILE", "compose.next.json")
        write_volume_token = docker_worker._volume_token

        def fail_restore(image, volume, token):
            if token == TOKEN_A.encode():
                raise OSError("cannot restore the token")
            write_volume_token(image, volume, token)

        monkeypatch.setattr(docker_worker, "_volume_token", fail_restore)
        status = docker_install(host, token_file=rotated, release_dir=source)

    captured = capsys.readouterr()
    assert status == 1
    assert "rollback could not finish" in captured.err
    # Only the failing candidate ran: the old revision was not started over the
    # rotated credential, and nothing was torn down either.
    assert len(ups(fake_docker.states())) == 1
    assert [call for call in fake_docker.calls() if "down" in call] == []
    assert components.load()["workers"] == [entry]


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


@pytest.mark.parametrize("upgrade", [False, True])
def test_legacy_yaml_project_is_reused_or_removed(home, fake_docker, upgrade):
    from proofmesh_client.paths import verifier_root

    name = "legacy"
    managed = verifier_root(name)
    managed.mkdir(parents=True)
    token = managed / TOKEN_NAME
    token.write_text("legacy-fixture", encoding="utf-8")
    token.chmod(0o600)
    config = managed / "compose.yml"
    project = "proofmesh-verifier-legacy"
    config.write_text(f"name: {project}\nservices:\n  worker:\n    image: {IMAGE}\n")
    entry = {"name": name, "mode": "docker", "host": "https://team.example",
             "role": "draft_verifier", "version": "1.0.0", "image": IMAGE,
             "project": project, "compose_file": str(config), "token_file": str(token)}
    components.upsert_worker(entry)
    if upgrade:
        updated, = worker.update(newer_release(home), name)
        assert updated["compose_file"] == str(config)
        document = json.loads(config.read_text())
        assert document["name"] == project
        assert set(document["services"]) == {"worker"}
        assert document["volumes"]["identity"]["name"] == project + "_identity"
    worker.remove(name)
    assert not managed.exists()
    assert not components.load()["workers"]
