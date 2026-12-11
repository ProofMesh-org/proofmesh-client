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


def _release(tmp_path):
    release = tmp_path / "worker-release"
    release.mkdir()
    payload = b"fake-worker"
    (release / "worker.pyz").write_bytes(payload)
    manifest = {"schema": 1, "worker_version": "1.0.0", "artifact": "worker.pyz",
                "argv": ["{python}", "-I", "{artifact}", "--url", "{host}",
                         "--token-file", "{token_file}"],
                "files": {"worker.pyz": {"sha256": hashlib.sha256(payload).hexdigest()}}}
    (release / "worker-bundle.json").write_text(json.dumps(manifest))
    return release


def _environment(*, docker=False, lean=False, bwrap=None):
    if bwrap is None:
        bwrap = lean
    return {"docker": "/usr/bin/docker" if docker else None, "compose": docker,
            "lake": "/usr/bin/lake" if lean else None, "lean": "/usr/bin/lean" if lean else None,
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
    monkeypatch.setattr(client_setup.subprocess, "run",
                        lambda *args, **kwargs: types.SimpleNamespace(
                            returncode=0, stdout="", stderr=""))
    from proofmesh_client import docker_worker
    monkeypatch.setattr(docker_worker, "prepare_image", lambda: "fixture@sha256:" + "a" * 64)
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
                        lambda: _environment(docker=True))
    _patch_install_writes(monkeypatch)
    fake_host.roles = ["draft_verifier"]
    with fake_host as host:
        status = client_setup.main(["install", host.origin, "--yes", "--role", "verifier",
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
    assert "Docker" in output and "Lean 安装步骤" in output and "跳过 Verifier" in output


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
    "verifier-default-image": (["--role", "verifier"], 0, ["draft_verifier"], False),
    "verifier": (["--role", "verifier", "--worker-release", "{release}"], 0,
                 ["draft_verifier"], False),
    "verifier-direct": (["--role", "verifier", "--verifier-mode", "direct", "--lean-dir",
                         "{lean}", "--worker-release", "{release}"], 0, ["draft_verifier"],
                        True),
    # Verifier deployment options are meaningless for other roles; say so instead
    # of silently ignoring them.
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
                        lambda: _environment(docker=not direct, lean=direct))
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
                                lambda: _environment(docker=True))
            assert client_setup.main(
                ["install", host.origin, "--yes", "--role", "verifier", "--worker-release",
                 str(_release(sandbox.tmp_path)), "--worker-name", "gpu-1"]) == 0
            unit_path = service.unit_dir() / "proofmesh-worker-gpu-1.service"
            assert not unit_path.exists()
            assert Path(components.load()["workers"][0]["compose_file"]).is_file()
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
@pytest.mark.parametrize("how", ["flag", "prompt", "none"])
def test_direct_verifier_unit_runs_in_selected_lean_project(how, sandbox, fake_host, monkeypatch):
    project = _lean_project(sandbox.tmp_path / "not-the-cwd")
    seen = []

    def record(name, description, argv, **kwargs):
        seen.append((service.unit_text(description, argv, **kwargs), kwargs))
        return True

    _patch_install_writes(monkeypatch)
    monkeypatch.setattr(worker_component, "register_user_unit", record)
    monkeypatch.setattr(client_setup, "probe_verifier_environment",
                        lambda: _environment(docker=how == "none", lean=how != "none"))
    argv = ["--role", "verifier", "--worker-name", "gpu-1", "--verifier-mode",
            "docker" if how == "none" else "direct",
            "--worker-release", str(_release(sandbox.tmp_path))]
    if how == "flag":
        argv = ["--yes", "--lean-dir", str(project), *argv]
    elif how == "prompt":
        monkeypatch.setattr(client_setup, "_stdin_interactive", lambda: True)
        monkeypatch.setattr(client_setup, "_readline", lambda prompt: (
            str(project) if "Lean 项目目录" in prompt else "y" if "确认" in prompt else ""))
    else:
        argv = ["--yes", *argv]
    fake_host.roles = ["draft_verifier"]
    with fake_host as host:
        assert client_setup.main(["install", host.origin, *argv]) == 0
    if how == "none":
        assert not seen
        entry = components.load()["workers"][0]
        config = json.loads(Path(entry["compose_file"]).read_text())
        assert set(config["services"]) == {"verifier"}
        assert "depends_on" not in config["services"]["verifier"]
        verifier = config["services"]["verifier"]
        assert "--sandbox-external" in verifier["command"] and "--only-own" in verifier["command"]
        assert verifier["image"] == "fixture@sha256:" + "a" * 64
        assert components.load()["workers"][0].get("project_dir") is None
    else:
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
        assert (client_setup.prepare_verifier(**arguments) or {}).get("mode") == expected
    if expected != "direct":
        output = capsys.readouterr().out
        assert "Docker" in output and "Lean 安装步骤" in output and "跳过 Verifier" in output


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
        monkeypatch.setattr(service.subprocess, "run",
                            lambda *args, **kwargs: types.SimpleNamespace(
                                returncode=1, stdout="raw-stdout", stderr="raw-stderr"))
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
# inside remove_user_unit() itself; these pin the callers that used to eat it.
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


def test_docker_probe_uses_pulled_digest_and_checks_mathlib_before_registration(monkeypatch):
    from proofmesh_client import docker_worker

    reference = docker_worker.IMAGE.split(":")[0] + "@sha256:" + "b" * 64
    calls = []
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: json.dumps([reference]))
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: calls.append((cmd, kw)))
    assert docker_worker.prepare_image() == reference
    assert calls[0][0] == ["docker", "pull", docker_worker.IMAGE]
    assert calls[1][0][-4:] == [reference, "env", "lean", "--stdin"]
    assert "import Mathlib" in calls[1][1]["input"] and "Nat.prime_two" in calls[1][1]["input"]


def test_default_docker_install_reuses_local_identity_and_only_runs_verifier(tmp_path, monkeypatch):
    from proofmesh_client import docker_worker

    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: None)
    monkeypatch.setattr(subprocess, "check_output", lambda *args, **kwargs: b"fixture")
    token = tmp_path / "fixture-token"
    token.write_text("fixture")
    def installed(directory):
        directory.mkdir(exist_ok=True)
        file = docker_worker.start("https://team.example", directory, token,
                                   "fixture-image", "draft_verifier")
        return json.loads(file.read_text())

    first = installed(tmp_path / "first")
    assert installed(tmp_path / "first")["name"] == first["name"]
    assert installed(tmp_path / "second")["name"] != first["name"]
    assert set(first["services"]) == {"verifier"}
    service = first["services"]["verifier"]
    assert "depends_on" not in service and "ports" not in service
    assert "--url" in service["command"] and "https://team.example" in service["command"]
    assert "--admission" in service["command"] and "--only-own" in service["command"]
    assert "healthcheck" in service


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
    project = _lean_project(sandbox.tmp_path)
    fake_host.roles = ["draft_verifier"]
    with fake_host as host:
        status = client_setup.main(["install", host.origin, "--yes", "--role", "verifier",
                                    "--lean-dir", str(project), "--worker-release", str(_release(sandbox.tmp_path)),
                                    "--worker-name", "gpu-1"])
    output = capsys.readouterr().out
    assert status == 0, output
    assert "手动启动" in output
    worker = components.load()["workers"][0]
    assert worker["service"] == "" and worker["manual"] is True
    units = Path(os.environ["XDG_CONFIG_HOME"]) / "systemd/user"
    assert not units.exists()


def test_failed_docker_rotation_restarts_previous_image_with_previous_token(sandbox, monkeypatch):
    from proofmesh_client import docker_worker
    host = "https://team.example"
    token = sandbox.tmp_path / "token"
    token.write_text("previous-fixture")
    token.chmod(0o600)
    volume_tokens = {}
    starts = []

    def bootstrap(argv, *, input, check):
        volume = argv[argv.index("--mount") + 1].split(",")[1]
        volume_tokens[volume] = input

    def read_volume(argv):
        volume = argv[argv.index("--mount") + 1].split(",")[1]
        assert argv[argv.index("--mount") + 1].endswith(",readonly")
        return volume_tokens[volume]

    def compose(config, action, *args):
        assert action == "up"
        document = json.loads(config.read_text())
        image = document["services"]["verifier"]["image"]
        volume = "src=" + document["volumes"]["identity"]["name"]
        starts.append((image, volume_tokens[volume]))
        if image == "candidate":
            raise subprocess.CalledProcessError(1, "compose")

    monkeypatch.setattr(subprocess, "run", bootstrap)
    monkeypatch.setattr(subprocess, "check_output", read_volume)
    monkeypatch.setattr(docker_worker, "compose", compose)
    installed = worker_component.install(None, host, "demo", "draft_verifier", token, image="previous")
    file = Path(installed["compose_file"])
    previous = file.read_bytes()
    token.write_text("candidate-fixture")
    with pytest.raises(ValueError, match="previous Compose service was restored"):
        worker_component.install(None, host, "demo", "draft_verifier", token, image="candidate")
    assert starts == [("previous", b"previous-fixture"), ("candidate", b"candidate-fixture"),
                      ("previous", b"previous-fixture")]
    assert file.read_bytes() == previous
    assert Path(installed["token_file"]).read_bytes() == b"previous-fixture"
    assert components.load()["workers"] == [installed]
