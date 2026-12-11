"""INST-17 regression cases for the interactive installer."""

import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import types
from pathlib import Path

import pytest

from proofmesh_client import client_setup, components, service
from proofmesh_client import worker as worker_component
from proofmesh_client.agent_discovery import Agent
from proofmesh_client.clients import find


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    """Isolate HOME, APPDATA, XDG roots and client time from the real user."""
    home = tmp_path / "home"
    home.mkdir()
    for name, value in {"HOME": home, "USERPROFILE": home, "XDG_DATA_HOME": tmp_path / "data",
                        "XDG_CONFIG_HOME": tmp_path / "config", "APPDATA": tmp_path / "appdata",
                        "LOCALAPPDATA": tmp_path / "localappdata"}.items():
        monkeypatch.setenv(name, str(value))
    monkeypatch.delenv("PROOFMESH_LEAN_DIR", raising=False)
    monkeypatch.setattr(client_setup.time, "sleep", lambda seconds: None)
    return types.SimpleNamespace(home=home, tmp_path=tmp_path)


def _agent(tmp_path, client_id="cursor", executable=None):
    return Agent(find(client_id), client_id, tmp_path / (client_id + ".json"), executable)


def _release(tmp_path, *, name="worker-release", version="1.0.0", payload=b"fake-worker"):
    release = tmp_path / name
    release.mkdir()
    (release / "worker.pyz").write_bytes(payload)
    manifest = {"schema": 1, "worker_version": version, "artifact": "worker.pyz",
                "argv": ["{python}", "-I", "{artifact}", "--url", "{host}",
                         "--token-file", "{token_file}"],
                "files": {"worker.pyz": {"sha256": hashlib.sha256(payload).hexdigest()}}}
    (release / "worker-bundle.json").write_text(json.dumps(manifest))
    return release


def _environment(*, lean=False, bwrap=None):
    if bwrap is None:
        bwrap = lean
    return {"lake": "/usr/bin/lake" if lean else None,
            "lean": "/usr/bin/lean" if lean else None,
            "bwrap": "/usr/bin/bwrap" if bwrap else None}


def _lean_project(root):
    project = root / "lean"
    project.mkdir(parents=True)
    (project / "lean-toolchain").write_text("leanprover/lean4:v4.9.0\n", encoding="utf-8")
    (project / "lakefile.toml").write_text('name = "demo"\n', encoding="utf-8")
    return project


def _patch_install_writes(monkeypatch, *, fake_services=True):
    """Stub runtime copies, the systemd user bus and (optionally) registration."""
    monkeypatch.setattr(client_setup, "install_runtime", lambda directory: None)
    monkeypatch.setattr(client_setup, "protect", lambda token: token)
    monkeypatch.setattr(client_setup, "unprotect", lambda token: token)
    def ok_run(command, *, check=False, **_kwargs):
        # Mirror subprocess.run(..., check=True): the client now asks systemctl
        # to raise, so a stand-in that ignores check would hide failures.
        result = subprocess.CompletedProcess(command, 0, "", "")
        if check:
            result.check_returncode()
        return result

    monkeypatch.setattr(client_setup.subprocess, "run", ok_run)
    if fake_services:
        monkeypatch.setattr(client_setup, "register",
                            lambda directory, config: "proofmesh-test")
        monkeypatch.setattr(worker_component, "register_user_unit", lambda *args, **kwargs: True)


def _snapshot(*roots):
    state = {}
    for root in map(Path, roots):
        for path in sorted(root.rglob("*")) if root.exists() else []:
            state[str(path)] = ("<dir>" if path.is_dir()
                                else hashlib.sha256(path.read_bytes()).hexdigest())
    return state


# INST-17 #1: --role verifier must never probe or write Agent configuration.
def test_verifier_role_makes_zero_agent_calls(sandbox, fake_host, monkeypatch):
    calls = []

    def forbidden(*args, **kwargs):
        calls.append(args)
        raise AssertionError("Verifier 分支调用了 Agent 探测或写入函数")

    monkeypatch.setattr(client_setup.agent_discovery, "discover", forbidden)
    for name in ("availability", "journal_dir", "journal_entries", "legacy_uninstall",
                 "merge_registration", "rollback"):
        monkeypatch.setattr(client_setup.agent_config, name, forbidden)
    monkeypatch.setattr(client_setup, "probe_verifier_environment",
                        lambda: _environment(lean=True))
    _patch_install_writes(monkeypatch)
    fake_host.roles = ["draft_verifier"]
    with fake_host as host:
        status = client_setup.main(["install", host.origin, "--yes", "--role", "verifier",
                                    "--verifier-mode", "direct",
                                    "--lean-dir", str(_lean_project(sandbox.tmp_path)),
                                    "--worker-release", str(_release(sandbox.tmp_path)),
                                    "--worker-name", "gpu-1"])
    assert status == 0 and calls == []
    assert list(client_setup.profile_root().glob("*/profile.json")) == []
    assert any(row["name"] == "gpu-1" and row["role"] == "draft_verifier"
               for row in components.load()["workers"])


# INST-17 #2: default installer output stays free of paths and protocol noise.
def test_default_output_has_no_paths_or_protocol_noise(sandbox, fake_host, monkeypatch, capsys):
    monkeypatch.setattr(client_setup.agent_discovery, "discover",
                        lambda: [_agent(sandbox.tmp_path)])
    monkeypatch.setattr(client_setup, "probe_verifier_environment",
                        lambda: _environment(lean=True))
    _patch_install_writes(monkeypatch)
    with fake_host as host:
        client = client_setup.main(["install", host.origin, "--yes", "--role",
                                    "interactive-prover"])
        host.roles = ["draft_verifier"]
        verifier = client_setup.main(
            ["install", host.origin, "--yes", "--role", "verifier", "--verifier-mode", "direct",
             "--lean-dir", str(_lean_project(sandbox.tmp_path)),
             "--worker-release", str(_release(sandbox.tmp_path)), "--worker-name", "gpu-1"])
    output = "".join(capsys.readouterr())
    assert (client, verifier) == (0, 0), output
    # The direct Verifier path is the one that used to print the Lean directory.
    assert "Lean 项目目录：" in output
    # `MCP 启动依赖固定路径：...` is the one documented exception: it must name the real
    # Python and client.pyz paths so the operator can repair the registration.
    assert "MCP 启动依赖固定路径" in output
    narrative = "\n".join(line for line in output.splitlines()
                          if "MCP 启动依赖固定路径" not in line)
    assert str(sandbox.tmp_path) not in narrative
    for pattern in (r"[A-Za-z]:\\", r"/home/", r"/Users/", r"/root/", r"/tmp/", r"GET /api/",
                    r"(?<![\w:/<>~])/(?:[\w.-]+/)+[\w.-]+"):
        assert not re.search(pattern, narrative), narrative
    assert "通过：" not in output and "Traceback" not in output


# INST-17 #3: an empty role menu cancels with a non-zero code and no config.
def test_empty_role_menu_cancels_without_writing(sandbox, fake_host, monkeypatch, capsys):
    monkeypatch.setattr(client_setup, "_stdin_interactive", lambda: True)
    monkeypatch.setattr(client_setup, "_readline", lambda prompt: "")
    roots = (client_setup.profile_root(), Path(os.environ["XDG_CONFIG_HOME"]), sandbox.home)
    before = _snapshot(*roots)
    with fake_host as host:
        status = client_setup.main(["install", host.origin])
    assert status != 0
    assert "没有选择任何角色" in "".join(capsys.readouterr())
    assert _snapshot(*roots) == before
    assert list(client_setup.profile_root().glob("*/profile.json")) == []
    assert components.load()["clients"] == []


# INST-17 #4: three invalid Lean directories print three ways out and stop asking.
@pytest.mark.parametrize("entry", ["ask_lean_directory", "prepare_verifier"])
def test_three_invalid_lean_directories_then_three_ways_out(entry, monkeypatch, capsys):
    prompts = []

    monkeypatch.setattr(client_setup, "_readline",
                        lambda prompt: prompts.append(prompt) or "not-a-lean-project")
    monkeypatch.setattr(client_setup, "probe_verifier_environment",
                        lambda: _environment(lean=True))
    ask = {
        "ask_lean_directory": lambda: client_setup.ask_lean_directory(automatic=False),
        "prepare_verifier": lambda: client_setup.prepare_verifier(
            automatic=False, grants=["draft_verifier"], mode_preference=None, lean_dir=None,
            release="/tmp/release", name="verifier", role="draft_verifier", token_file=None),
    }
    result = ask[entry]()
    output = capsys.readouterr().out
    assert result is None
    assert len(prompts) == 3
    assert "已停止询问" in output
    assert "容器部署" in output and "compose.yml" in output
    assert "Lean 安装步骤" in output and "跳过 Verifier" in output


# The container deployment line is gone from the client: --verifier-mode docker
# must send the operator to the static compose asset instead of silently
# skipping, probing Docker, or trying to render a Compose project itself.
def test_docker_verifier_mode_points_at_the_compose_asset(sandbox, fake_host, monkeypatch,
                                                         capsys):
    monkeypatch.setattr(client_setup, "probe_verifier_environment",
                        lambda: _environment(lean=True))
    _patch_install_writes(monkeypatch)
    fake_host.roles = ["draft_verifier"]
    with fake_host as host:
        status = client_setup.main(["install", host.origin, "--yes", "--role", "verifier",
                                    "--verifier-mode", "docker"])
    captured = capsys.readouterr()
    assert status == 1, captured.out
    assert "deploy/verifier/compose.yml" in captured.err
    assert "PROOFMESH_TOKEN" in captured.err
    assert components.load()["workers"] == []


# P1-1: "skip the Verifier" in the wizard must not fall through to the legacy
# --with-verifier installation with the same worker options.
@pytest.mark.parametrize("worker_flags", [False, True], ids=["plain", "worker-options"])
def test_skipping_verifier_installs_no_worker(worker_flags, sandbox, fake_host, monkeypatch,
                                              capsys):
    monkeypatch.setattr(client_setup.agent_discovery, "discover",
                        lambda: [_agent(sandbox.tmp_path)])
    _patch_install_writes(monkeypatch)
    monkeypatch.setattr(client_setup, "_stdin_interactive", lambda: True)
    monkeypatch.setattr(client_setup, "probe_verifier_environment",
                        lambda: _environment(lean=True))
    monkeypatch.setattr(client_setup, "ask_lean_directory", lambda *, automatic: None)
    # The wizard numbers the roles this platform offers. Without a background
    # Prover service (macOS) the Prover entry is gone, so every later number
    # shifts down by one: pick Planner and Verifier by their real position.
    picks = "2,4" if client_setup.background_supported() else "1,3"
    answers = ["", picks, "", "1", "y"]
    monkeypatch.setattr(client_setup, "_readline", lambda prompt: answers.pop(0))
    argv = (["--with-verifier", "--worker-release", str(_release(sandbox.tmp_path)),
             "--worker-name", "gpu-1"] if worker_flags else [])
    fake_host.roles = ["planner", "draft_verifier"]
    with fake_host as host:
        status = client_setup.main(["install", host.origin, *argv])
    output = capsys.readouterr().out
    assert status == 0, output
    assert "已按跳过处理" in output
    roles = [json.loads(path.read_text(encoding="utf-8"))["role"]
             for path in client_setup.profile_root().glob("*/profile.json")]
    assert roles == ["planner"]
    assert components.load()["workers"] == []
    units = Path(os.environ["XDG_CONFIG_HOME"]) / "systemd/user"
    assert list(units.glob("proofmesh-worker-*.service")) == []


# INST-17 #5: --yes never reads stdin, on every branch that can be selected.
# Exit codes are the installer's two documented outcomes: 2 means "installed
# nothing, on purpose" (preview) and 1 means "refused or failed".
_YES_BRANCHES = {
    "planner": (["--role", "planner"], 0, ["planner", "prover"], False),
    "prover": (["--role", "prover", "--model", "gpt-5.4", "--slots", "2"], 0,
               ["planner", "prover"], False),
    "preview": ([], 2, ["planner", "prover"], False),
    # No direct deployment prerequisites on this host: the installer has nothing
    # to deploy and skips the Verifier (exit 2, "installed nothing on purpose"),
    # which is what it did before the container path moved out of the installer.
    "verifier-skip": (["--role", "verifier"], 2, ["draft_verifier"], False),
    "verifier": (["--role", "verifier", "--lean-dir", "{lean}", "--worker-release",
                  "{release}"], 0, ["draft_verifier"], True),
    "verifier-direct": (["--role", "verifier", "--verifier-mode", "direct", "--lean-dir",
                         "{lean}", "--worker-release", "{release}"], 0, ["draft_verifier"],
                        True),
    # Verifier deployment options are meaningless for other roles; say so instead
    # of silently ignoring them. `docker` is refused with the compose asset path.
    "verifier-mode-with-planner": (["--role", "planner", "--verifier-mode", "docker"], 1,
                                   ["planner", "prover"], False),
    "lean-dir-with-prover": (["--role", "prover", "--model", "gpt-5.4", "--lean-dir",
                              "{lean}"], 1, ["planner", "prover"], False),
    "uninstall": (["--uninstall"], 0, [], False),
}


@pytest.mark.parametrize("branch", list(_YES_BRANCHES))
def test_yes_never_reads_stdin(branch, sandbox, fake_host, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("--yes 模式读取了 stdin")

    monkeypatch.setattr("builtins.input", forbidden)
    monkeypatch.setattr(client_setup, "_readline", forbidden)
    monkeypatch.setattr(client_setup, "_password", forbidden)
    monkeypatch.setattr(client_setup, "_stdin_interactive", lambda: True)
    _patch_install_writes(monkeypatch)
    argv, expected, roles, direct = _YES_BRANCHES[branch]
    if branch == "prover" and not client_setup.background_supported():
        # No background service on this platform: #20 refuses the Prover role
        # with a ValueError, so main() exits 1 ("refused") instead of 0 and
        # never degrades to a foreground process.
        expected = 1
    monkeypatch.setattr(client_setup, "probe_verifier_environment",
                        lambda: _environment(lean=direct))
    paths = {"release": _release(sandbox.tmp_path), "lean": _lean_project(sandbox.tmp_path)}
    argv = [item.format(**paths) if "{" in item else item for item in argv]
    agent = (_agent(sandbox.tmp_path / "prover", "codex",
                    "/usr/bin/codex.exe" if os.name == "nt" else "/usr/bin/codex")
             if branch == "prover" else _agent(sandbox.tmp_path))
    monkeypatch.setattr(client_setup.agent_discovery, "discover", lambda: [agent])
    fake_host.roles = roles
    with fake_host as host:
        status = client_setup.main(["install", host.origin, "--yes", *argv])
    assert status == expected


# INST-17 #6 + P1-2: --uninstall removes MCP registration and services, keeps
# device tokens, and is safe to repeat (including this Host's Worker unit).
@pytest.mark.parametrize("kind", ["mcp", "worker", "interactive"])
def test_uninstall_removes_registration_keeps_token_and_is_idempotent(
        kind, sandbox, fake_host, monkeypatch, capsys):
    host = fake_host
    _patch_install_writes(monkeypatch, fake_services=False)
    target = sandbox.home / ".codex" / "config.toml"
    target.parent.mkdir(parents=True)
    original = ('# user settings are not ours to rewrite\nmodel = "gpt-5.4"\n'
                '\n[mcp_servers.house-tools]\ncommand = "python"\n'
                'args = ["-m", "house_tools"]\n')
    target.write_text(original, encoding="utf-8")
    agent = Agent(find("codex"), "codex", target)
    monkeypatch.setattr(client_setup.agent_discovery, "discover", lambda: [agent])
    service_calls = []

    def no_service(*args, **kwargs):
        service_calls.append(args)
        pytest.fail("interactive profile 没有服务，不应触发任何服务操作")

    if kind == "interactive":
        monkeypatch.setattr(client_setup, "unregister_service", no_service)
        monkeypatch.setattr(client_setup, "remove_user_unit", no_service)
    with host:
        role = "interactive-prover" if kind == "interactive" else "planner"
        assert client_setup.main(["install", host.origin, "--yes", "--role", role]) == 0
        assert "proofmesh-" in target.read_text(encoding="utf-8")
        if kind == "worker":
            host.roles = ["draft_verifier"]
            monkeypatch.setattr(client_setup, "probe_verifier_environment",
                                lambda: _environment(lean=True))
            assert client_setup.main(
                ["install", host.origin, "--yes", "--role", "verifier", "--verifier-mode",
                 "direct", "--lean-dir", str(_lean_project(sandbox.tmp_path)),
                 "--worker-release", str(_release(sandbox.tmp_path)),
                 "--worker-name", "gpu-1"]) == 0
            unit_path = service.unit_dir() / "proofmesh-worker-gpu-1.service"
            # A unit file exists only where systemctl can run it: Windows
            # registers a scheduled task instead and macOS is POSIX without
            # systemd (#20), so the probe decides and not os.name.
            assert unit_path.exists() == service.has_systemctl()
            token_file = Path(components.load()["workers"][0]["token_file"])
        else:
            token_file = next(client_setup.profile_root().glob("*/profile.json"))
        token = token_file.read_text(encoding="utf-8")
        capsys.readouterr()
        first = client_setup.main(["install", host.origin, "--uninstall"])
        first_output = capsys.readouterr().out
        second = client_setup.main(["install", host.origin, "--uninstall"])
        second_output = capsys.readouterr().out
    assert first == 0, first_output
    assert second == 0, second_output
    # Only the proofmesh entry disappears; the other server and its formatting return.
    assert target.read_text(encoding="utf-8") == original
    assert token_file.read_text(encoding="utf-8") == token
    if kind == "worker":
        assert components.load()["workers"] == [] and components.load()["clients"] == []
        assert "Verifier Worker 的设备凭据与制品目录已保留" in first_output
        if not service.has_systemctl():
            assert "未注册服务单元" in first_output
        else:
            assert "已移除 1 个 Verifier Worker 服务单元。" in first_output
            assert not unit_path.exists()
    else:
        assert components.load()["clients"] == []
        assert "设备凭据已保留" in first_output
        assert "已撤销 Agent 配置：~/.codex/config.toml" in first_output  # home-relative path
    if kind == "interactive":
        # installed_profiles() may only use the recorded service (none here);
        # guessing a unit name would call unregister_service() for nothing.
        assert service_calls == []
        assert components.load()["workers"] == [] and "服务单元" not in first_output
    # The repeat run must not claim it removed anything it did not.
    assert "已移除" not in second_output
    assert "已撤销" not in second_output
    assert "设备凭据仍保留" in second_output
    # --uninstall must reject installer options instead of silently dropping them.
    for option in (["--role", "verifier"], ["--worker-release", "release"]):
        with pytest.raises(SystemExit) as excinfo:
            client_setup.main(["install", host.origin, "--uninstall", *option])
        assert excinfo.value.code == 2


# Interactive order is fixed: connection, authorization, role, then probes.
def test_install_connects_and_authorizes_before_probing_agents(sandbox, fake_host, monkeypatch,
                                                               capsys):
    order = []
    check_host, device_login = client_setup.check_host, client_setup.device_login
    monkeypatch.setattr(client_setup, "check_host",
                        lambda host: order.append("connect") or check_host(host))
    monkeypatch.setattr(client_setup, "device_login",
                        lambda *args, **kwargs: order.append("authorize")
                        or device_login(*args, **kwargs))
    monkeypatch.setattr(client_setup.agent_discovery, "discover",
                        lambda: order.append("probe") or [_agent(sandbox.tmp_path)])
    _patch_install_writes(monkeypatch)
    with fake_host as host:
        status = client_setup.main(["install", host.origin, "--yes", "--role", "planner"])
    output = capsys.readouterr().out
    assert status == 0
    assert order == ["connect", "authorize", "probe"]
    stages = [output.index(marker) for marker in
              ("[1/4] Host 连接", "[2/4] GitHub 授权", "[3/4] 角色与本地探测")]
    assert stages == sorted(stages)


# `?` reprints the step help and `q` cancels, on every input point.
@pytest.mark.parametrize("point, help_text, replies, expected", [
    pytest.param("select", "本步帮助文本", ("1",), "planner", id="select"),
    pytest.param("confirm", "确认帮助文本", ("y",), True, id="confirm"),
    pytest.param("pause", "暂停帮助文本", ("",), None, id="pause"),
    pytest.param("prompt", "帮助内容", ("value",), "value", id="prompt"),
    pytest.param("slots", "并发数决定", ("33", ""), 1, id="slots"),
])
def test_help_and_quit_protocol_on_every_input_point(point, help_text, replies, expected,
                                                     monkeypatch, capsys):
    calls = {
        "select": lambda: client_setup.select("角色", [("planner", "Planner")],
                                             help_text=help_text),
        "confirm": lambda: client_setup.confirm("继续？", help_text=help_text),
        "pause": lambda: client_setup.pause("继续？", help_text=help_text),
        "prompt": lambda: client_setup._prompt("模型 ID：", help_text=help_text),
        "slots": lambda: client_setup._ask_slots(1),
    }
    reader = iter(["?", *replies])
    monkeypatch.setattr(client_setup, "_readline", lambda prompt: next(reader))
    assert calls[point]() == expected
    output = capsys.readouterr().out
    assert help_text in output
    if point == "slots":
        assert "请输入 1–32 之间的整数" in output  # out-of-range input is rejected, then defaulted
    reader = iter(["q"])
    with pytest.raises(client_setup.Cancelled):
        calls[point]()


# Blocking: direct mode runs the Worker in the Lean project the user picked
# (--lean-dir or the interactive prompt); no project means no WorkingDirectory.
# Container deployment is now the static deploy/verifier/compose.yml asset, so
# the installer has no container branch to cover here.
@pytest.mark.parametrize("how", ["flag", "prompt"])
def test_direct_verifier_unit_runs_in_selected_lean_project(how, sandbox, fake_host, monkeypatch):
    project = _lean_project(sandbox.tmp_path / "not-the-cwd")
    seen = []

    def record(name, description, argv, **kwargs):
        seen.append((service.unit_text(description, argv, **kwargs), kwargs))
        return True

    _patch_install_writes(monkeypatch)
    monkeypatch.setattr(worker_component, "register_user_unit", record)
    monkeypatch.setattr(client_setup, "probe_verifier_environment",
                        lambda: _environment(lean=True))
    argv = ["--role", "verifier", "--worker-name", "gpu-1", "--verifier-mode", "direct",
            "--worker-release", str(_release(sandbox.tmp_path))]
    if how == "flag":
        argv = ["--yes", "--lean-dir", str(project), *argv]
    else:
        monkeypatch.setattr(client_setup, "_stdin_interactive", lambda: True)
        monkeypatch.setattr(client_setup, "_readline", lambda prompt: (
            str(project) if "Lean 项目目录" in prompt else "y" if "确认" in prompt else ""))
    fake_host.roles = ["draft_verifier"]
    with fake_host as host:
        assert client_setup.main(["install", host.origin, *argv]) == 0
    assert seen[0][1]["working_directory"] == str(project)
    # WorkingDirectory= is a single unquoted path value (systemd.exec(5)).
    assert "WorkingDirectory=" + str(project) + "\n" in seen[0][0]
    assert 'WorkingDirectory="' not in seen[0][0]


# Blocking: direct mode needs bwrap as well as lake; a lake-only host must not pick it.
@pytest.mark.parametrize("bwrap, preference, expected", [
    pytest.param(False, None, None, id="auto-no-bwrap"),
    pytest.param(False, "direct", ValueError, id="explicit-no-bwrap"),
    pytest.param(True, None, "direct", id="auto-with-bwrap"),
])
def test_direct_mode_requires_bwrap_as_well_as_lake(bwrap, preference, expected, sandbox,
                                                    monkeypatch, capsys):
    monkeypatch.setattr(client_setup, "probe_verifier_environment",
                        lambda: _environment(lean=True, bwrap=bwrap))
    arguments = dict(automatic=True, grants=["draft_verifier"], mode_preference=preference,
                     lean_dir=str(_lean_project(sandbox.tmp_path)),
                     release=str(_release(sandbox.tmp_path)), name="gpu-1",
                     role="draft_verifier", token_file=None)
    if expected is ValueError:
        with pytest.raises(ValueError) as excinfo:
            client_setup.prepare_verifier(**arguments)
        assert "bwrap" in str(excinfo.value)
    else:
        prepared = client_setup.prepare_verifier(**arguments)
        assert (prepared is not None) == (expected == "direct")
        if prepared is not None:
            assert prepared["name"] == "gpu-1"
    if expected != "direct":
        output = capsys.readouterr().out
        assert "容器部署" in output and "Lean 安装步骤" in output and "跳过 Verifier" in output


# Blocking: the default_all hint promises "Enter selects all, 0 skips"; 0 must
# return an empty selection instead of falling into the 1..N validation loop.
# Single-select menus keep 0 invalid (only the multiple form documents a skip).
@pytest.mark.parametrize("multiple, default_all, replies, expected", [
    pytest.param(True, True, ["0", "1"], [], id="multi-default-all-zero"),
    pytest.param(True, True, [""], ["prover", "planner"], id="multi-default-all-enter"),
    pytest.param(True, True, ["2,1"], ["planner", "prover"], id="multi-ordered-picks"),
    pytest.param(False, False, ["0", "2"], "planner", id="single-zero-is-not-a-skip"),
    pytest.param(False, False, [""], "prover", id="single-enter-defaults-to-one"),
])
def test_select_default_all_keeps_zero_as_skip(multiple, default_all, replies, expected,
                                               monkeypatch):
    options = [("prover", "Prover"), ("planner", "Planner")]
    reader = iter(replies)
    monkeypatch.setattr(client_setup, "_readline", lambda prompt: next(reader))
    assert client_setup.select("角色", options, multiple=multiple,
                               default_all=default_all) == expected


# Blocking: answering 0 at the MCP-client menu must reach the branch that drops
# the MCP roles; with only MCP roles selected the wizard installs nothing.
def test_zero_at_mcp_client_menu_skips_registration_without_writes(
        sandbox, fake_host, monkeypatch, capsys):
    monkeypatch.setattr(client_setup, "_stdin_interactive", lambda: True)
    monkeypatch.setattr(client_setup, "copy_to_clipboard", lambda text: False)
    monkeypatch.setattr(client_setup, "open_browser", lambda url: False)
    monkeypatch.setattr(client_setup.agent_discovery, "discover",
                        lambda: [_agent(sandbox.tmp_path)])
    _patch_install_writes(monkeypatch)
    answers = iter(["", "0"])  # Enter on the device-flow pause, then 0 on the MCP menu
    monkeypatch.setattr(client_setup, "_readline", lambda prompt: next(answers))
    roots = (client_setup.profile_root(), Path(os.environ["XDG_CONFIG_HOME"]), sandbox.home)
    before = _snapshot(*roots)
    with fake_host as host:
        status = client_setup.main(["install", host.origin, "--role", "planner"])
    assert status == 2
    assert "没有选择任何安装项" in capsys.readouterr().out
    assert _snapshot(*roots) == before
    assert components.load()["clients"] == []


# Blocking: WorkingDirectory= takes one path and systemd does not strip quotes
# (systemd.exec(5)); the value must be unquoted, unescaped and absolute, with
# only the specifier escape (% -> %%) applied.
@pytest.mark.parametrize("name, absolute", [
    pytest.param("lean project", True, id="absolute"),
    pytest.param("100%lean", True, id="percent-escaped"),
    pytest.param('lean "quoted"', True, id="no-quote-escaping"),
    pytest.param("relative/project", False, id="relative-rejected"),
])
def test_working_directory_is_a_single_unquoted_absolute_path(name, absolute, tmp_path):
    project = tmp_path / name if absolute else Path(name)
    if not absolute:
        with pytest.raises(ValueError):
            service.systemd_path(str(project))
        return
    text = str(project)
    unit = service.unit_text("probe", ["/usr/bin/probe"], working_directory=text)
    assert "WorkingDirectory=" + text.replace("%", "%%") + "\n" in unit
    assert 'WorkingDirectory="' not in unit


# Blocking: a failed registration must not leave an orphan unit behind and must
# not log raw systemctl output (CodeQL clear-text logging); --uninstall on a
# host without systemctl (macOS) must not raise, it must drop the leftover unit.
@pytest.mark.parametrize("mode", ["register-fails", "systemctl-missing"])
@pytest.mark.skipif(os.name == "nt", reason="systemd user units are POSIX-only")
def test_broken_systemctl_leaves_no_orphan_unit_and_never_raises(
        mode, sandbox, fake_host, monkeypatch, caplog):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(sandbox.tmp_path / "config"))
    unit = service.unit_dir() / "proofmesh-worker-gpu-1.service"
    if mode == "register-fails":
        # This mode models a POSIX host whose systemctl exists but fails; the
        # "systemctl-missing" mode below covers macOS. Pin the probe so both
        # this and a runner without systemd exercise the same product branch.
        monkeypatch.setattr(service, "has_systemctl", lambda: True)

        def failing_run(command, *, check=False, **_kwargs):
            result = subprocess.CompletedProcess(command, 1, "raw-stdout", "raw-stderr")
            if check:
                result.check_returncode()
            return result

        monkeypatch.setattr(service.subprocess, "run", failing_run)
        with caplog.at_level(logging.DEBUG, logger=service.LOG.name):
            assert service.register_user_unit("proofmesh-worker-gpu-1", "probe",
                                              ["/usr/bin/probe"]) is False
        assert not unit.exists()
        assert list(service.unit_dir().iterdir()) == []
        assert "failed with exit code 1" in caplog.text
        assert "raw-stdout" not in caplog.text and "raw-stderr" not in caplog.text
        return
    monkeypatch.setattr(worker_component, "register_user_unit", lambda *args, **kwargs: True)
    token = sandbox.tmp_path / "worker-token"
    token.write_text("verifier-token\n")
    token.chmod(0o600)
    fake_host.roles = ["draft_verifier"]
    with fake_host as host:
        entry = worker_component.install(_release(sandbox.tmp_path), host.origin, "gpu-1",
                                         "draft_verifier", token)
        assert entry["service"] == "proofmesh-worker-gpu-1"

        # macOS really has no systemctl binary, it does not have a broken one.
        # #20 owns this semantic: remove_user_unit() returns True once the unit
        # file is gone (it used to return False for "there was no file"), and a
        # host without systemd never calls systemctl at all.
        monkeypatch.setattr(service, "has_systemctl", lambda: False)

        def no_systemctl(*args, **kwargs):
            raise AssertionError("没有 systemctl 时不应调用 systemd")

        monkeypatch.setattr(service.subprocess, "run", no_systemctl)
        assert service.remove_user_unit("proofmesh-worker-gpu-1") is True
        assert client_setup.install(host.origin, uninstall=True) == 0
    assert [row.get("name") for row in components.load()["workers"]] == []


# Blocking: 83773c1 swallowed the `systemctl --user stop` timeout in
# remove_user_unit(), so a live Worker still lost its unit file, its artifacts
# and its ledger row while --uninstall reported success. #20 restores the raise
# for a stop that cannot run and #23 extends it to a non-zero stop that leaves
# the unit file behind; these pin the callers that used to eat it.
@pytest.mark.skipif(os.name == "nt", reason="systemd user units are POSIX-only")
def test_unregister_service_does_not_swallow_a_stop_timeout(sandbox, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(sandbox.tmp_path / "config"))
    monkeypatch.setattr(service, "has_systemctl", lambda: True)

    def refuse(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="systemctl", timeout=30)

    monkeypatch.setattr(service.subprocess, "run", refuse)
    with pytest.raises(subprocess.TimeoutExpired):
        client_setup.unregister_service("proofmesh-test")


@pytest.mark.skipif(os.name == "nt", reason="systemd user units are POSIX-only")
def test_unregister_service_drops_the_leftover_unit_without_systemctl(sandbox, monkeypatch):
    """macOS: no systemd at all still removes the file it can never run."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(sandbox.tmp_path / "config"))
    unit = service.unit_dir() / "proofmesh-leftover.service"
    unit.parent.mkdir(parents=True)
    unit.write_text("[Unit]\n", encoding="utf-8")
    monkeypatch.setattr(service, "has_systemctl", lambda: False)
    assert client_setup.unregister_service("proofmesh-leftover") is True
    assert not unit.exists()


@pytest.mark.skipif(os.name == "nt", reason="systemd user units are POSIX-only")
def test_uninstall_keeps_the_worker_when_the_stop_times_out(sandbox, fake_host, monkeypatch,
                                                            capsys):
    """--uninstall must abort on a stop timeout, not claim the Worker is gone."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(sandbox.tmp_path / "config"))
    monkeypatch.setattr(worker_component, "register_user_unit", lambda *args, **kwargs: True)
    token = sandbox.tmp_path / "worker-token"
    token.write_text("verifier-token\n")
    token.chmod(0o600)
    fake_host.roles = ["draft_verifier"]
    with fake_host as host:
        entry = worker_component.install(_release(sandbox.tmp_path), host.origin, "gpu-1",
                                         "draft_verifier", token)
        assert entry["service"] == "proofmesh-worker-gpu-1"

        def refuse(*args, **kwargs):
            raise subprocess.TimeoutExpired(cmd="systemctl", timeout=30)

        monkeypatch.setattr(service, "has_systemctl", lambda: True)
        monkeypatch.setattr(service.subprocess, "run", refuse)
        capsys.readouterr()
        assert client_setup.main(["install", host.origin, "--uninstall"]) == 1
    captured = capsys.readouterr()
    assert "timed out" in captured.err
    assert "已移除" not in captured.out
    # Artifacts, token and ledger row all survive for a retry.
    assert Path(entry["artifact"]).exists()
    assert Path(entry["token_file"]).read_text(encoding="utf-8") == "verifier-token"
    assert [row.get("name") for row in components.load()["workers"]] == ["gpu-1"]


# #23: remove_user_unit() raises on a non-zero stop instead of deleting a unit
# the manager still runs, so --uninstall has to abort with the Worker intact.
# Only "stop exited 5 and the file is already gone" means "already removed".
@pytest.mark.skipif(os.name == "nt", reason="systemd user units are POSIX-only")
def test_uninstall_keeps_the_worker_when_the_stop_exits_nonzero(sandbox, fake_host, monkeypatch,
                                                               capsys):
    """A non-zero stop aborts --uninstall; it never claims the unit is gone."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(sandbox.tmp_path / "config"))
    monkeypatch.setattr(worker_component, "register_user_unit", lambda *args, **kwargs: True)
    token = sandbox.tmp_path / "worker-token"
    token.write_text("verifier-token\n")
    token.chmod(0o600)
    fake_host.roles = ["draft_verifier"]
    with fake_host as host:
        entry = worker_component.install(_release(sandbox.tmp_path), host.origin, "gpu-1",
                                         "draft_verifier", token)
        unit = service.unit_dir() / (entry["service"] + ".service")
        unit.parent.mkdir(parents=True, exist_ok=True)
        unit.write_text("[Service]\n", encoding="utf-8")

        def refuse(command, *, check=False, **_kwargs):
            result = subprocess.CompletedProcess(command, 1)
            if check:
                result.check_returncode()
            return result

        monkeypatch.setattr(service, "has_systemctl", lambda: True)
        monkeypatch.setattr(service.subprocess, "run", refuse)
        capsys.readouterr()
        assert client_setup.main(["install", host.origin, "--uninstall"]) == 1
    captured = capsys.readouterr()
    assert "exit status 1" in captured.err
    assert "已移除" not in captured.out
    assert unit.is_file()
    assert Path(entry["artifact"]).exists()
    assert Path(entry["token_file"]).read_text(encoding="utf-8") == "verifier-token"
    assert [row.get("name") for row in components.load()["workers"]] == ["gpu-1"]


@pytest.mark.skipif(os.name == "nt", reason="systemd user units are POSIX-only")
def test_uninstall_treats_an_already_removed_unit_as_removed(sandbox, fake_host, monkeypatch,
                                                             capsys):
    """systemd already forgot the unit (stop exits 5, no file): removal succeeds."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(sandbox.tmp_path / "config"))
    monkeypatch.setattr(worker_component, "register_user_unit", lambda *args, **kwargs: True)
    token = sandbox.tmp_path / "worker-token"
    token.write_text("verifier-token\n")
    token.chmod(0o600)
    fake_host.roles = ["draft_verifier"]
    with fake_host as host:
        entry = worker_component.install(_release(sandbox.tmp_path), host.origin, "gpu-1",
                                         "draft_verifier", token)
        unit = service.unit_dir() / (entry["service"] + ".service")
        assert not unit.exists()
        commands = []

        def already_gone(command, *, check=False, **_kwargs):
            commands.append(command)
            result = subprocess.CompletedProcess(command, 5 if "stop" in command else 0)
            if check:
                result.check_returncode()
            return result

        monkeypatch.setattr(service, "has_systemctl", lambda: True)
        monkeypatch.setattr(service.subprocess, "run", already_gone)
        capsys.readouterr()
        assert client_setup.main(["install", host.origin, "--uninstall"]) == 0
    captured = capsys.readouterr()
    assert "已移除 1 个 Verifier Worker 服务单元。" in captured.out
    assert commands[0][2:] == ["stop", entry["service"] + ".service"]
    assert components.load()["workers"] == []


# Blocking: --worker-release documents "directory or HTTPS base"; argparse must
# keep the HTTPS base a string, otherwise it becomes the local path https:/base
# and worker._source_is_url() no longer matches.
@pytest.mark.parametrize("value, is_url", [
    pytest.param("https://engine.example/releases/worker", True, id="https-base"),
    pytest.param("worker-release", False, id="local-directory"),
])
def test_worker_release_keeps_https_base_and_local_directory(value, is_url, monkeypatch):
    parsed = {}
    monkeypatch.setattr(client_setup, "install",
                        lambda host, **options: parsed.update(options) or 0)
    assert client_setup.main(["install", "https://team.example", "--role", "verifier",
                              "--worker-name", "gpu-1", "--worker-release", value]) == 0
    assert parsed["worker_release"] == value
    assert worker_component._source_is_url(parsed["worker_release"]) is is_url
    source = client_setup.release_source(value)
    if is_url:
        assert source == value and isinstance(source, str)
    else:
        assert source == Path(value)


# The CI matrix runs this suite on macos-latest too: POSIX without systemd.
# These cases model that host on every runner by overriding the probe
# (CONTRIBUTING.md), so the Linux legs exercise the macOS branch as well
# instead of skipping it.
@pytest.fixture
def macos(monkeypatch):
    """Model macOS: sys.platform is darwin and no systemctl binary exists."""
    if os.name == "nt":
        # A Windows host cannot stand in for POSIX: there os.name selects the
        # DPAPI store and msvcrt locks, so these cases would run another product
        # branch. The macOS leg runs them natively instead.
        pytest.skip("Windows 的 os.name 会改走 DPAPI/msvcrt 分支，无法模拟 POSIX 主机")
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(service, "has_systemctl", lambda: False)
    monkeypatch.setattr(client_setup, "has_systemctl", lambda: False)


def test_macos_wizard_skips_the_verifier_and_still_installs_planner(
        macos, sandbox, fake_host, monkeypatch, capsys):
    """macOS offers Planner, interactive Prover and Verifier: no Prover entry."""
    monkeypatch.setattr(client_setup.agent_discovery, "discover",
                        lambda: [_agent(sandbox.tmp_path)])
    _patch_install_writes(monkeypatch)
    monkeypatch.setattr(client_setup, "_stdin_interactive", lambda: True)
    monkeypatch.setattr(client_setup, "probe_verifier_environment",
                        lambda: _environment(lean=True))
    monkeypatch.setattr(client_setup, "ask_lean_directory", lambda *, automatic: None)
    # No Prover entry, so 1 is Planner and 3 is Verifier.
    answers = ["", "1,3", "", "1", "y"]
    monkeypatch.setattr(client_setup, "_readline", lambda prompt: answers.pop(0))
    fake_host.roles = ["planner", "draft_verifier"]
    with fake_host as host:
        status = client_setup.main(["install", host.origin, "--with-verifier",
                                    "--worker-release", str(_release(sandbox.tmp_path)),
                                    "--worker-name", "gpu-1"])
    output = capsys.readouterr().out
    assert status == 0, output
    assert "当前平台仅支持交互式 MCP" in output  # the platform limit is stated
    assert "已按跳过处理" in output
    roles = [json.loads(path.read_text(encoding="utf-8"))["role"]
             for path in client_setup.profile_root().glob("*/profile.json")]
    assert roles == ["planner"]
    assert components.load()["workers"] == []
    units = Path(os.environ["XDG_CONFIG_HOME"]) / "systemd/user"
    assert list(units.glob("proofmesh-worker-*.service")) == []


def test_macos_yes_refuses_the_background_prover(macos, sandbox, fake_host, monkeypatch,
                                                 capsys):
    """#20: no background service, so the Prover role is refused, not degraded."""
    monkeypatch.setattr(client_setup.agent_discovery, "discover",
                        lambda: [_agent(sandbox.tmp_path)])
    _patch_install_writes(monkeypatch)
    fake_host.roles = ["planner", "prover"]
    with fake_host as host:
        status = client_setup.main(["install", host.origin, "--yes", "--role", "prover",
                                    "--model", "gpt-5.4"])
    captured = capsys.readouterr()
    # 1 is "refused or failed"; 2 would claim the installer did nothing on
    # purpose, which is the preview branch, not a platform rejection.
    assert status == 1, captured.out + captured.err
    assert "当前平台仅支持交互式 MCP" in captured.out
    assert "当前平台不支持后台 Prover 服务" in captured.err
    assert list(client_setup.profile_root().glob("*/profile.json")) == []
    assert components.load()["clients"] == []


def test_macos_verifier_worker_reports_a_manual_service(macos, sandbox, fake_host,
                                                        monkeypatch, capsys):
    """A Worker install without a service unit says "manual", never silently."""
    _patch_install_writes(monkeypatch, fake_services=False)
    monkeypatch.setattr(client_setup, "probe_verifier_environment",
                        lambda: _environment(lean=True))
    fake_host.roles = ["draft_verifier"]
    with fake_host as host:
        status = client_setup.main(["install", host.origin, "--yes", "--role", "verifier",
                                    "--verifier-mode", "direct", "--lean-dir",
                                    str(_lean_project(sandbox.tmp_path)),
                                    "--worker-release", str(_release(sandbox.tmp_path)),
                                    "--worker-name", "gpu-1"])
    output = capsys.readouterr().out
    assert status == 0, output
    assert "手动启动" in output
    worker = components.load()["workers"][0]
    assert worker["service"] == "" and worker["manual"] is True
    units = Path(os.environ["XDG_CONFIG_HOME"]) / "systemd/user"
    assert not units.exists()


# Blocking (PR #17 review): replacing an existing systemd unit must not delete
# the service definition the user already had. register_user_unit() snapshots
# the old content and the is-enabled verdict before the atomic replace,
# restores both after a failed daemon-reload/enable/restart, and only a first
# install removes the unit it added. Since #23 the install steps run systemctl
# with check=True (the same shape as remove_user_unit()), so the fake below
# raises CalledProcessError like the real call and the failure names the step
# that broke. worker.install() alone decides what a False means: a first
# install keeps the manual fallback below, while a failed update of a service
# already in the ledger raises and keeps the old row (the last cases here).
UNIT_NAME = "proofmesh-worker-gpu-1"
OLD_UNIT = (b"[Unit]\nDescription=old worker \xe4\xb8\xad\xe6\x96\x87\n"
            b"[Service]\nExecStart=/usr/bin/old-worker\n"
            b"[Install]\nWantedBy=default.target\n")
STATIC_UNIT = OLD_UNIT.replace(b"[Install]\nWantedBy=default.target\n", b"")


class FakeSystemctl:
    """Minimal systemctl --user stand-in that derives state like systemd does.

    A symlinked unit is masked, a unit without [Install] is static, and the
    default.target.wants link decides enabled vs disabled. enable/disable add
    and remove that link, and is-enabled mirrors systemd 257's output and exit
    codes (0 for enabled and static, 1 for disabled/masked, 4 for not-found).

    The fake mirrors subprocess.run(..., check=True) as well: a failing verb
    raises CalledProcessError out of the call, exactly like the real helper in
    the client, so the restore path is exercised instead of bypassed.
    """

    def __init__(self, units, *, fail=()):
        self.units = units
        self.wants = units / "default.target.wants"
        self.fail = set(fail)
        self.calls = []
        # Raw argv per call: the unit argument is part of the contract with
        # real systemd, so the assertions below read the exact command line.
        self.argv = []

    def state(self, unit):
        path = self.units / unit
        if path.is_symlink():
            return "masked"
        if not path.exists():
            return "not-found"
        if b"[Install]" not in path.read_bytes():
            return "static"
        return "enabled" if (self.wants / unit).exists() else "disabled"

    def __call__(self, argv, *, check=False, **_kwargs):
        assert argv[:2] == ["systemctl", "--user"], argv
        self.argv.append(list(argv))
        action, *rest = argv[2:]
        unit = rest[0] if rest else ""
        self.calls.append((action, unit))
        if action in self.fail:
            result = subprocess.CompletedProcess(argv, 1, "raw-stdout", "raw-stderr")
            if check:
                result.check_returncode()
            return result
        if action == "is-enabled":
            state = self.state(unit)
            code = 0 if state in ("enabled", "static") else (4 if state == "not-found" else 1)
            result = subprocess.CompletedProcess(argv, code, state + "\n", "")
            if check:
                result.check_returncode()
            return result
        if action == "enable":
            self.wants.mkdir(parents=True, exist_ok=True)
            link = self.wants / unit
            link.unlink(missing_ok=True)
            os.symlink(self.units / unit, link)
        elif action == "disable":
            # systemd 257 ignores disable for a masked unit.
            if not (self.units / unit).is_symlink():
                (self.wants / unit).unlink(missing_ok=True)
        return subprocess.CompletedProcess(argv, 0, "", "")


def _unit_harness(sandbox, monkeypatch, *, enabled=False, fail=(), existing=OLD_UNIT):
    """Put an old unit on disk and let the fake systemctl drive the update."""
    monkeypatch.setattr(service, "has_systemctl", lambda: True)
    units = service.unit_dir()
    path = units / (UNIT_NAME + ".service")
    if existing is not None:
        units.mkdir(parents=True, exist_ok=True)
        path.write_bytes(existing)
    if enabled:
        (units / "default.target.wants").mkdir(parents=True, exist_ok=True)
        os.symlink(path, units / "default.target.wants" / path.name)
    fake = FakeSystemctl(units, fail=fail)
    monkeypatch.setattr(service.subprocess, "run", fake)
    return path, fake


def _unit_tree(units):
    """Top-level unit file names; default.target.wants is a directory."""
    return sorted(item.name for item in units.iterdir() if not item.is_dir())


@pytest.mark.skipif(os.name == "nt", reason="systemd user units are POSIX-only")
def test_first_install_failure_removes_only_the_unit_this_run_added(sandbox, monkeypatch,
                                                                    capsys):
    """A first install keeps #20's promise: a failed run leaves no orphan unit."""
    path, fake = _unit_harness(sandbox, monkeypatch, fail=("restart",), existing=None)
    assert service.register_user_unit(UNIT_NAME, "probe", ["/usr/bin/probe"]) is False
    assert not path.exists()
    # The atomic write leaves no temporary unit behind either, and the
    # autostart link enable created goes with the unit it pointed at.
    assert _unit_tree(service.unit_dir()) == []
    assert fake.state(UNIT_NAME + ".service") == "not-found"
    assert ("restart", UNIT_NAME + ".service") in fake.calls
    # The message names the failing step (check=True tells the steps apart)
    # so a bug report points at the daemon-reload/enable/restart that broke.
    captured = capsys.readouterr()
    assert "systemctl --user restart" in captured.err and "手动启动" in captured.err


@pytest.mark.skipif(os.name == "nt", reason="systemd user units are POSIX-only")
def test_update_failure_restores_the_old_definition_and_enablement(sandbox, monkeypatch):
    unit = UNIT_NAME + ".service"
    path, fake = _unit_harness(sandbox, monkeypatch, enabled=True, fail=("restart",))
    assert service.register_user_unit(UNIT_NAME, "new worker", ["/usr/bin/new"]) is False
    assert path.read_bytes() == OLD_UNIT           # byte for byte, not rewritten
    assert fake.state(unit) == "enabled"           # the autostart link is back
    assert sum(1 for action, target in fake.calls
               if action == "enable" and target == unit) == 2  # install + restore
    assert _unit_tree(service.unit_dir()) == [unit]


@pytest.mark.skipif(os.name == "nt", reason="systemd user units are POSIX-only")
def test_update_failure_keeps_a_disabled_unit_disabled(sandbox, monkeypatch):
    """The failed update enabled the new definition; the old one stays disabled."""
    unit = UNIT_NAME + ".service"
    path, fake = _unit_harness(sandbox, monkeypatch, fail=("restart",))
    assert service.register_user_unit(UNIT_NAME, "new worker", ["/usr/bin/new"]) is False
    assert path.read_bytes() == OLD_UNIT
    assert fake.state(unit) == "disabled"
    assert ("disable", unit) in fake.calls
    # The verdict comes from systemd before the definition is replaced.
    assert fake.calls[0] == ("is-enabled", unit)


@pytest.mark.skipif(os.name == "nt", reason="systemd user units are POSIX-only")
def test_update_failure_at_daemon_reload_still_restores_the_old_unit(sandbox, monkeypatch):
    unit = UNIT_NAME + ".service"
    path, fake = _unit_harness(sandbox, monkeypatch, enabled=True,
                               fail=("daemon-reload",))
    assert service.register_user_unit(UNIT_NAME, "new worker", ["/usr/bin/new"]) is False
    assert path.read_bytes() == OLD_UNIT
    assert fake.state(unit) == "enabled"


@pytest.mark.skipif(os.name == "nt", reason="systemd user units are POSIX-only")
def test_static_unit_is_not_treated_as_enabled(sandbox, monkeypatch):
    """systemd 257 exits 0 for is-enabled=static; only enabled means enabled."""
    unit = UNIT_NAME + ".service"
    path, fake = _unit_harness(sandbox, monkeypatch, existing=STATIC_UNIT,
                               fail=("restart",))
    assert service.register_user_unit(UNIT_NAME, "new worker", ["/usr/bin/new"]) is False
    assert path.read_bytes() == STATIC_UNIT
    assert fake.state(unit) == "static"


@pytest.mark.skipif(os.name == "nt", reason="systemd user units are POSIX-only")
def test_update_success_replaces_the_definition_and_restarts(sandbox, monkeypatch):
    unit = UNIT_NAME + ".service"
    path, fake = _unit_harness(sandbox, monkeypatch)
    assert service.register_user_unit(UNIT_NAME, "new worker", ["/usr/bin/new"]) is True
    assert path.read_bytes() == service.unit_text("new worker", ["/usr/bin/new"]).encode()
    assert fake.state(unit) == "enabled"
    assert ("restart", unit) in fake.calls
    assert _unit_tree(service.unit_dir()) == [unit]


# Blocking (PR #17 round 4, zhu-chen 2026-12-11): the install loop passed
# path.name to every step, so it ran `systemctl --user daemon-reload
# proofmesh-worker-x.service`. Real systemd takes no unit for daemon-reload and
# exits non-zero ("too many arguments"), which made every ordinary Linux Worker
# install fall back to manual mode before enable/restart ever ran. The fake
# below used to accept the extra argument, so nothing failed here.
@pytest.mark.skipif(os.name == "nt", reason="systemd user units are POSIX-only")
def test_install_commands_pass_the_unit_only_to_enable_and_restart(sandbox, monkeypatch):
    unit = UNIT_NAME + ".service"
    path, fake = _unit_harness(sandbox, monkeypatch, existing=None)
    assert service.register_user_unit(UNIT_NAME, "probe", ["/usr/bin/probe"]) is True
    # A first install has no is-enabled probe, so these are exactly the three
    # steps: daemon-reload without a unit, then enable and restart with one.
    assert fake.argv == [
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", unit],
        ["systemctl", "--user", "restart", unit],
    ]
    assert path.read_bytes() == service.unit_text("probe", ["/usr/bin/probe"]).encode()


@pytest.mark.skipif(os.name == "nt", reason="systemd user units are POSIX-only")
def test_update_commands_pass_the_unit_only_to_enable_and_restart(sandbox, monkeypatch):
    """The same argv contract on the update path, after the is-enabled probe."""
    unit = UNIT_NAME + ".service"
    path, fake = _unit_harness(sandbox, monkeypatch, enabled=True)
    assert service.register_user_unit(UNIT_NAME, "new worker", ["/usr/bin/new"]) is True
    assert fake.argv == [
        ["systemctl", "--user", "is-enabled", unit],
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", unit],
        ["systemctl", "--user", "restart", unit],
    ]


@pytest.mark.skipif(os.name == "nt", reason="systemd user units are POSIX-only")
def test_failed_enable_still_reloads_without_a_unit_argument(sandbox, monkeypatch, capsys):
    """The failing enable must not hide a daemon-reload that real systemd rejects."""
    path, fake = _unit_harness(sandbox, monkeypatch, fail=("enable",))
    assert service.register_user_unit(UNIT_NAME, "probe", ["/usr/bin/probe"]) is False
    reloads = [argv for argv in fake.argv if "daemon-reload" in argv]
    # The install step and the restore that follows it both stay unit-free.
    assert len(reloads) == 2
    assert all(argv == ["systemctl", "--user", "daemon-reload"] for argv in reloads)
    assert not any(argv[:3] == ["systemctl", "--user", "daemon-reload"] and len(argv) > 3
                   for argv in fake.argv)
    assert "systemctl --user enable" in capsys.readouterr().err


@pytest.mark.skipif(os.name == "nt", reason="systemd user units are POSIX-only")
def test_update_failure_restores_a_masked_unit_as_a_mask(sandbox, monkeypatch):
    """A mask is a symlink, not file content: restoring bytes would unmask it."""
    monkeypatch.setattr(service, "has_systemctl", lambda: True)
    units = service.unit_dir()
    units.mkdir(parents=True)
    path = units / (UNIT_NAME + ".service")
    os.symlink("/dev/null", path)
    unit = UNIT_NAME + ".service"
    fake = FakeSystemctl(units, fail=("restart",))
    monkeypatch.setattr(service.subprocess, "run", fake)
    assert service.register_user_unit(UNIT_NAME, "new worker", ["/usr/bin/new"]) is False
    assert path.is_symlink() and os.readlink(path) == "/dev/null"
    assert fake.state(unit) == "masked"


@pytest.mark.skipif(os.name == "nt", reason="systemd user units are POSIX-only")
def test_failed_restore_is_best_effort_and_never_logs_paths(sandbox, monkeypatch, caplog):
    """A restore that itself fails logs the action and kind, never the path."""
    path, fake = _unit_harness(sandbox, monkeypatch, enabled=True, fail=("restart",))
    real_replace = os.replace
    replacements = []

    def flaky_replace(source, target):
        replacements.append(target)
        if len(replacements) == 2:  # the install write, then the restore attempt
            raise OSError("raw restore output " + str(target))
        return real_replace(source, target)

    monkeypatch.setattr(service.os, "replace", flaky_replace)
    with caplog.at_level(logging.DEBUG, logger=service.LOG.name):
        assert service.register_user_unit(UNIT_NAME, "new worker", ["/usr/bin/new"]) is False
    assert len(replacements) == 2
    assert "restore unit definition failed with OSError" in caplog.text
    assert str(path) not in caplog.text and "raw restore output" not in caplog.text
    # The new definition stays because the old bytes could not be written back;
    # the caller still learns the registration failed (False above).
    assert path.read_bytes() == service.unit_text("new worker", ["/usr/bin/new"]).encode()


@pytest.mark.skipif(os.name == "nt", reason="systemd user units are POSIX-only")
def test_unanswerable_is_enabled_restores_the_definition_without_guessing(
        sandbox, monkeypatch, caplog):
    """If systemd cannot answer is-enabled, restore the file but not a guess."""
    unit = UNIT_NAME + ".service"
    path, fake = _unit_harness(sandbox, monkeypatch, enabled=True, fail=("restart",))

    def no_is_enabled(argv, **kwargs):
        if argv[2] == "is-enabled":
            raise subprocess.TimeoutExpired(cmd="systemctl", timeout=10)
        return fake(argv, **kwargs)

    monkeypatch.setattr(service.subprocess, "run", no_is_enabled)
    with caplog.at_level(logging.DEBUG, logger=service.LOG.name):
        assert service.register_user_unit(UNIT_NAME, "new worker", ["/usr/bin/new"]) is False
    assert path.read_bytes() == OLD_UNIT
    # Which enablement the old unit had is unknown, so the restore changes
    # nothing there instead of guessing (and possibly killing autostart).
    assert ("disable", unit) not in fake.calls
    assert "systemctl --user is-enabled failed with TimeoutExpired" in caplog.text


@pytest.mark.skipif(os.name == "nt", reason="systemd user units are POSIX-only")
def test_first_install_failure_with_a_stale_unit_stays_manual(sandbox, monkeypatch):
    """No ledger row means a first install: keep the manual fallback, not an error.

    The unit file that happens to share the name is not this run's registration
    (it may be a leftover), so register_user_unit() restores it and install()
    records a manual Worker instead of failing the whole install.
    """
    unit = UNIT_NAME + ".service"
    path, fake = _unit_harness(sandbox, monkeypatch, enabled=True, fail=("restart",))
    token = sandbox.tmp_path / "worker-token"
    token.write_text("verifier-token\n")
    token.chmod(0o600)
    entry = worker_component.install(_release(sandbox.tmp_path), "https://team.example",
                                     "gpu-1", "draft_verifier", token)
    # register_user_unit() returned False, so nothing claims a service...
    assert entry["service"] == "" and entry["manual"] is True
    assert [row.get("service") for row in components.load()["workers"]] == [""]
    # ...while the unit the user had is still there, enabled.
    assert path.read_bytes() == OLD_UNIT
    assert fake.state(unit) == "enabled"


@pytest.mark.skipif(os.name == "nt", reason="systemd user units are POSIX-only")
def test_installer_reports_the_restored_unit_as_manual(sandbox, fake_host, monkeypatch,
                                                       capsys):
    """A first install (no ledger row) reports the restored unit as manual.

    The installer message follows the ledger, not the restored file on disk.
    """
    unit = UNIT_NAME + ".service"
    path, fake = _unit_harness(sandbox, monkeypatch, enabled=True, fail=("restart",))
    monkeypatch.setattr(client_setup, "has_systemctl", lambda: True)
    monkeypatch.setattr(client_setup, "install_runtime", lambda directory: None)
    monkeypatch.setattr(client_setup, "protect", lambda value: value)
    monkeypatch.setattr(client_setup, "unprotect", lambda value: value)
    # 本用例考的是 systemd 单元恢复路径，所以显式要求直接部署，并给直接部署
    # 一个可用的 Lean 环境。
    project = _lean_project(sandbox.tmp_path / "lean")
    monkeypatch.setattr(client_setup, "probe_verifier_environment",
                        lambda: _environment(lean=True))
    fake_host.roles = ["draft_verifier"]
    with fake_host as host:
        status = client_setup.main(["install", host.origin, "--yes", "--role", "verifier",
                                    "--verifier-mode", "direct", "--lean-dir", str(project),
                                    "--worker-release", str(_release(sandbox.tmp_path)),
                                    "--worker-name", "gpu-1"])
    captured = capsys.readouterr()
    assert status == 0, captured.out + captured.err
    worker = components.load()["workers"][0]
    assert worker["service"] == "" and worker["manual"] is True
    assert "手动启动" in captured.out
    assert UNIT_NAME not in captured.out   # only the ledger decides the message
    assert path.read_bytes() == OLD_UNIT
    assert fake.state(unit) == "enabled"


def _install_worker_service(host, sandbox, monkeypatch, *, name="gpu-1"):
    """Install one direct-mode Worker through the installer over a stale unit.

    ``_unit_harness`` leaves an enabled unit that does not belong to the ledger,
    so the first installer run replaces it and records the service row. Returns
    the harness pieces the update-failure cases below break on purpose.
    """
    unit = "proofmesh-worker-" + name
    path, fake = _unit_harness(sandbox, monkeypatch, enabled=True)
    monkeypatch.setattr(client_setup, "has_systemctl", lambda: True)
    monkeypatch.setattr(client_setup, "install_runtime", lambda directory: None)
    monkeypatch.setattr(client_setup, "protect", lambda value: value)
    monkeypatch.setattr(client_setup, "unprotect", lambda value: value)
    project = _lean_project(sandbox.tmp_path)
    monkeypatch.setattr(client_setup, "probe_verifier_environment",
                        lambda: _environment(lean=True))
    token = sandbox.tmp_path / "worker-token"
    token.write_text("verifier-token\n")
    token.chmod(0o600)
    assert client_setup.main([
        "install", host.origin, "--yes", "--role", "verifier", "--verifier-mode", "direct",
        "--lean-dir", str(project), "--worker-release", str(_release(sandbox.tmp_path)),
        "--worker-name", name, "--worker-token-file", str(token)]) == 0
    row = components.load()["workers"][0]
    assert row["service"] == unit
    return types.SimpleNamespace(unit=unit, unit_file=path, fake=fake, project=project,
                                 token=token, row=row)


def _reinstall_command(host, sandbox, state, *, name="gpu-1", release=None, token=None):
    """The same install again, from a newer release, for the failure cases.

    ``token`` lets a case rotate the device credential: the managed token copy
    then differs from the one the surviving ledger row describes.
    """
    if release is None:
        release = _release(sandbox.tmp_path, name="worker-release-2", version="1.1.0",
                           payload=b"worker-v2")
    return ["install", host.origin, "--yes", "--role", "verifier", "--verifier-mode", "direct",
            "--lean-dir", str(state.project), "--worker-release", str(release),
            "--worker-name", name, "--worker-token-file", str(token or state.token)]


# Blocking (PR #17 round 3, zhu-chen 2026-12-11): a failed update of an
# existing service must not rewrite the ledger as manual. install() used to
# record service="" after register_user_unit() had already restored the old
# unit, so a later `worker remove` skipped remove_user_unit(), deleted the
# artifacts and left the restored unit enabled and running. The update now
# fails loudly and the previous row survives byte for byte.
@pytest.mark.skipif(os.name == "nt", reason="systemd user units are POSIX-only")
def test_installer_fails_an_update_that_cannot_register_and_keeps_the_service_row(
        sandbox, fake_host, monkeypatch, capsys):
    fake_host.roles = ["draft_verifier"]
    with fake_host as host:
        state = _install_worker_service(host, sandbox, monkeypatch)
        capsys.readouterr()
        old_unit_bytes = state.unit_file.read_bytes()
        old_artifact = Path(state.row["artifact"]).read_bytes()
        # A rotated device credential: the managed token copy must be the old
        # one again, because the restored unit still starts against the old Host.
        rotated = sandbox.tmp_path / "worker-token-rotated"
        rotated.write_text("verifier-token-rotated\n")
        rotated.chmod(0o600)
        state.fake.fail = {"restart"}

        status = client_setup.main(_reinstall_command(host, sandbox, state, token=rotated))

        captured = capsys.readouterr()
        assert status == 1
        assert "账本仍保留原来的服务记录" in captured.err
        # The restored unit is exactly the one the surviving row points at.
        assert state.unit_file.read_bytes() == old_unit_bytes
        assert state.fake.state(state.unit_file.name) == "enabled"
        row = components.load()["workers"][0]
        assert row == state.row
        assert row["service"] == state.unit and row.get("manual") is not True
        assert row["version"] == "1.0.0"
        # The bytes under the restored unit are the ones the row describes: old
        # artifact payload (the retry ships b"worker-v2") and old token, not the
        # half-installed release.
        assert old_artifact == b"fake-worker"
        assert Path(row["artifact"]).read_bytes() == old_artifact
        assert Path(row["token_file"]).read_text(encoding="utf-8") == "verifier-token"


# The preserved row must stay actionable: this is the half the old rewrite
# broke, because worker.remove() only calls remove_user_unit() when the row
# still names a service.
@pytest.mark.skipif(os.name == "nt", reason="systemd user units are POSIX-only")
def test_worker_remove_after_a_failed_update_stops_the_restored_unit(
        sandbox, fake_host, monkeypatch, capsys):
    fake_host.roles = ["draft_verifier"]
    with fake_host as host:
        state = _install_worker_service(host, sandbox, monkeypatch)
        capsys.readouterr()
        state.fake.fail = {"restart"}
        assert client_setup.main(_reinstall_command(host, sandbox, state)) == 1
        capsys.readouterr()
        state.fake.calls.clear()

        worker_component.remove("gpu-1")

        assert ("stop", state.unit_file.name) in state.fake.calls
        assert not state.unit_file.exists()
        assert components.load()["workers"] == []
        assert not Path(state.row["artifact"]).parent.exists()


# Blocking (PR #27 round 6, 2026-12-12): the Windows branch of
# unregister_service() swallowed a failing Stop-/Unregister-ScheduledTask and
# returned False, so --uninstall deleted the profile and the ledger row while the
# planned task kept running outside them. It raises like remove_user_unit() now,
# and only "the task is not there" stays a quiet False.
def test_windows_task_unregister_raises_when_powershell_fails(monkeypatch):
    def refuse(script, *, env=None, stdin=None):
        raise subprocess.CalledProcessError(1, "powershell.exe")

    monkeypatch.setattr(client_setup, "powershell", refuse)
    with pytest.raises(subprocess.CalledProcessError):
        client_setup._unregister_windows_task("ProofMesh-planner")


def test_windows_task_unregister_only_reports_absence_as_false(monkeypatch):
    calls = []

    def fake(script, *, env=None, stdin=None):
        calls.append((script, env))
        return "False\n" if len(calls) == 1 else "True\n"

    monkeypatch.setattr(client_setup, "powershell", fake)
    assert client_setup._unregister_windows_task("ProofMesh-planner") is False
    assert client_setup._unregister_windows_task("ProofMesh-planner") is True
    script, env = calls[0]
    assert env["PM_TASK"] == "ProofMesh-planner"
    assert "Stop-ScheduledTask" in script and "Unregister-ScheduledTask" in script
    # The existence probe stays quiet; the two mutating cmdlets must stop on error,
    # which $ErrorActionPreference alone does not enforce for cmdlet error streams.
    assert "-ErrorAction SilentlyContinue" in script
    assert script.count("-ErrorAction Stop") == 2


def test_windows_task_failure_aborts_the_uninstall_and_keeps_the_ledger(sandbox, monkeypatch):
    """A failing planned-task stop aborts --uninstall before any row is deleted.

    This drives the real Windows implementation through the real caller: the
    swallow-and-return-False version this replaced deleted the profile and the
    ledger row while the task kept running, so both the raise and the surviving
    row are pinned here.
    """
    def refuse(script, *, env=None, stdin=None):
        raise subprocess.CalledProcessError(1, "powershell.exe")

    monkeypatch.setattr(client_setup, "powershell", refuse)
    monkeypatch.setattr(client_setup, "unregister_service",
                        client_setup._unregister_windows_task)
    components.upsert_client({"host": "https://team.example", "role": "planner",
                              "profile": str(sandbox.tmp_path / "profile" / "planner"),
                              "version": "1.0.0", "service": "ProofMesh-planner"})
    with pytest.raises(subprocess.CalledProcessError):
        client_setup.install("https://team.example", uninstall=True)
    assert [row.get("service") for row in components.load()["clients"]] == ["ProofMesh-planner"]


# Blocking (PR #27 round 6): a legacy `mode: docker` ledger row (from the removed
# installer Docker line) names a container, not a user unit. --uninstall must skip
# it, exactly like worker.remove() and components.describe() do, even if a stale
# service field survived on the row.
def test_uninstall_skips_a_legacy_container_row(sandbox, monkeypatch, capsys):
    def unexpected(*args, **kwargs):
        pytest.fail("旧 Docker 账本行没有 user unit，不应调用 remove_user_unit")

    monkeypatch.setattr(client_setup, "remove_user_unit", unexpected)
    components.upsert_worker({"name": "gpu-1", "role": "draft_verifier",
                              "host": "https://team.example", "version": "1.0.0",
                              "mode": "docker", "service": "proofmesh-worker-gpu-1",
                              "compose_dir": str(sandbox.tmp_path / "compose"),
                              "token_file": str(sandbox.tmp_path / "token"),
                              "updated_at": "2026-12-11T00:00:00+00:00"})
    assert client_setup.install("https://team.example", uninstall=True) == 0
    output = capsys.readouterr().out
    assert components.load()["workers"] == []
    assert "Verifier Worker 服务单元" not in output
    assert "组件记录" not in output


# Non-blocking (PR #27): the --with-verifier compatibility entry installed the
# Worker without the Lean directory it was given, so the service ran in the
# caller's cwd. --lean-dir now reaches worker.install() as project_dir (ledger
# field and systemd WorkingDirectory).
def test_with_verifier_forwards_lean_dir_as_the_worker_cwd(sandbox, fake_host, monkeypatch):
    monkeypatch.setattr(client_setup.agent_discovery, "discover",
                        lambda: [_agent(sandbox.tmp_path)])
    _patch_install_writes(monkeypatch)
    project = _lean_project(sandbox.tmp_path)
    seen = []

    def record(name, description, argv, **kwargs):
        seen.append(kwargs)
        return True

    monkeypatch.setattr(worker_component, "register_user_unit", record)
    fake_host.roles = ["planner", "draft_verifier"]
    with fake_host as host:
        status = client_setup.main(["install", host.origin, "--yes", "--role", "planner",
                                    "--with-verifier",
                                    "--worker-release", str(_release(sandbox.tmp_path)),
                                    "--worker-name", "gpu-1", "--lean-dir", str(project)])
    assert status == 0
    worker_row = components.load()["workers"][0]
    assert worker_row["name"] == "gpu-1"
    assert worker_row["project_dir"] == str(project)
    assert seen[0]["working_directory"] == str(project)


# Non-blocking (PR #27): install.ps1 is the Windows entry point but forwarded
# only --clients/--yes/--dry-run/--uninstall/--role, so `install.ps1 -Yes
# -Role prover -Model ...` could not work. install.sh passes "$@" through, so
# this pins the parameter list against the options the CLI actually documents.
def test_windows_installer_forwards_every_headless_option(capsys):
    script = (Path(client_setup.__file__).parent / "installers"
              / "install.ps1").read_text(encoding="utf-8")
    with pytest.raises(SystemExit):
        client_setup.main(["--help"])
    help_text = capsys.readouterr().out
    for option in ("--model", "--slots", "--with-verifier", "--worker-release",
                   "--worker-name", "--worker-role", "--worker-token-file",
                   "--verifier-mode", "--lean-dir"):
        assert option in help_text, option
        assert "'" + option + "'" in script, option
    # Parameters are referenced as $Name in PowerShell, so check the variables
    # the forwarding block reads rather than a dash spelling that never appears.
    for parameter in ("Model", "Slots", "WithVerifier", "WorkerRelease",
                      "WorkerName", "WorkerRole", "WorkerTokenFile",
                      "VerifierMode", "LeanDir"):
        assert "$" + parameter in script, parameter
    # 0 means "not given"; the CLI default is 1 and rejects 0.
    assert "$Slots -gt 0" in script
