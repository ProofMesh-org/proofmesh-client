"""INST-17 regression cases for the interactive installer."""

import ast
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import tomllib
import types

import pytest

from proofmesh_client import client_setup, components
from proofmesh_client.agent_discovery import Agent
from proofmesh_client.clients import find
from proofmesh_client.device_login import enrollment_token
from fake_host import SETUP_TOKEN


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    """Isolate HOME, APPDATA, XDG roots and client time from the real user."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.delenv("PROOFMESH_LEAN_DIR", raising=False)
    monkeypatch.setattr(client_setup.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(client_setup, "copy_to_clipboard", lambda text: True)
    monkeypatch.setattr(client_setup, "open_browser", lambda url: True)
    return types.SimpleNamespace(home=home, data=tmp_path / "data", tmp_path=tmp_path)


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


def _docker_environment():
    return {"docker": "/usr/bin/docker", "compose": True, "lake": None, "lean": None,
            "bwrap": None}


def _patch_install_writes(monkeypatch, capsys=None):
    monkeypatch.setattr(client_setup, "install_runtime", lambda directory: None)
    monkeypatch.setattr(client_setup, "register", lambda directory, config: "proofmesh-test")
    monkeypatch.setattr(client_setup, "protect", lambda token: token)
    monkeypatch.setattr(client_setup, "unprotect", lambda token: token)


def _snapshot(*roots):
    """Map every directory and file under the roots to a stable content digest."""
    state = {}
    for root in roots:
        root = Path(root)
        if not root.exists():
            continue
        for path in sorted(root.rglob("*")):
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
    monkeypatch.setattr(client_setup, "probe_verifier_environment", _docker_environment)
    from proofmesh_client import worker as worker_component
    monkeypatch.setattr(worker_component, "register_user_unit", lambda *args, **kwargs: True)

    release = _release(sandbox.tmp_path)
    host = fake_host
    host.roles = ["draft_verifier"]
    with host:
        status = client_setup.main(["install", host.origin, "--yes", "--role", "verifier",
                                    "--worker-release", str(release), "--worker-name", "gpu-1"])
    assert status == 0
    assert calls == []
    rows = components.load()["workers"]
    assert any(row["name"] == "gpu-1" and row["role"] == "draft_verifier" for row in rows)
    assert list(client_setup.profile_root().glob("*/profile.json")) == []


# INST-17 #1 defence in depth: the zero-Agent-call guarantee is guaranteed by
# module-level handles, so a bare `from .agent_config import ...` or
# `from .agent_discovery import discover` must never creep back in.  An AST
# guard is chosen over a sys.setprofile import counter because it also inspects
# imports on branches the covered flows never execute (errors, other roles).
def test_client_setup_never_imports_agent_helpers_by_name():
    source = Path(__file__).resolve().parents[1] / "proofmesh_client" / "client_setup.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    offenders = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom) or node.level != 1:
            continue
        if node.module == "agent_config":
            offenders.append("from .agent_config import ...")
        elif node.module == "agent_discovery":
            offenders.extend(f"from .agent_discovery import {alias.name}"
                             for alias in node.names if alias.name != "Agent")
    assert offenders == [], offenders


# INST-17 #2: default installer output stays free of paths and protocol noise.
def test_default_output_has_no_paths_or_protocol_noise(sandbox, fake_host, monkeypatch, capsys):
    monkeypatch.setattr(client_setup.agent_discovery, "discover",
                        lambda: [_agent(sandbox.tmp_path)])
    _patch_install_writes(monkeypatch)
    from proofmesh_client import worker as worker_component
    monkeypatch.setattr(worker_component, "register_user_unit", lambda *args, **kwargs: True)
    release = _release(sandbox.tmp_path)
    lean = sandbox.tmp_path / "lean"
    lean.mkdir()
    (lean / "lean-toolchain").write_text("leanprover/lean4:v4.9.0\n", encoding="utf-8")
    (lean / "lakefile.toml").write_text('name = "demo"\n', encoding="utf-8")
    with fake_host as host:
        client = client_setup.main(["install", host.origin, "--yes", "--role",
                                    "interactive-prover"])
        host.roles = ["draft_verifier"]
        monkeypatch.setattr(client_setup, "probe_verifier_environment",
                            lambda: {"docker": None, "compose": False, "lake": "/usr/bin/lake",
                                     "lean": "/usr/bin/lean", "bwrap": "/usr/bin/bwrap"})
        verifier = client_setup.main(["install", host.origin, "--yes", "--role", "verifier",
                                      "--verifier-mode", "direct", "--lean-dir", str(lean),
                                      "--worker-release", str(release),
                                      "--worker-name", "gpu-1"])
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert client == 0, output
    assert verifier == 0, output
    # The direct Verifier path is the one that used to print the Lean directory.
    assert "Lean 项目目录：" in output
    # `MCP 启动依赖固定路径：...` is a deliberate, actionable repair hint merged
    # separately (it tells the operator exactly which files the MCP entry points
    # at).  It must name the real paths, so it is the one documented exception to
    # "no absolute paths in the default output"; the line itself is still asserted
    # below so removing it would fail this test.
    assert "MCP 启动依赖固定路径" in output
    narrative = "\n".join(line for line in output.splitlines()
                          if "MCP 启动依赖固定路径" not in line)
    assert str(sandbox.tmp_path) not in narrative
    for pattern in (r"[A-Za-z]:\\", r"/home/", r"/Users/", r"/root/", r"/tmp/", r"GET /api/"):
        assert not re.search(pattern, narrative), narrative
    assert not re.search(r"(?<![\w:/<>~])/(?:[\w.-]+/)+[\w.-]+", narrative), narrative
    assert "通过：" not in output
    assert "Traceback" not in output


# INST-17 #3: an empty role menu cancels with a non-zero code and no config.
def test_empty_role_menu_exits_nonzero_without_writing(sandbox, fake_host, monkeypatch, capsys):
    monkeypatch.setattr(client_setup, "_stdin_interactive", lambda: True)
    monkeypatch.setattr(client_setup, "_readline", lambda prompt: "")
    roots = (client_setup.profile_root(), Path(os.environ["XDG_CONFIG_HOME"]), sandbox.home)
    before = _snapshot(*roots)

    with fake_host as host:
        status = client_setup.main(["install", host.origin])
    captured = capsys.readouterr()
    assert status != 0
    assert "没有选择任何角色" in captured.err + captured.out
    assert _snapshot(*roots) == before
    assert list(client_setup.profile_root().glob("*/profile.json")) == []
    assert components.load()["clients"] == []


# INST-17 #4: three invalid Lean directories print three ways out and stop asking.
def test_three_invalid_lean_directories_stop_after_three_prompts(tmp_path, monkeypatch, capsys):
    answers = ["bad-one", "bad-two", "bad-three", "would-be-fourth"]
    prompts = []

    def readline(prompt):
        prompts.append(prompt)
        # Always answer: an extra prompt must fail the length assertion instead
        # of escaping the test as StopIteration.
        return answers.pop(0) if answers else "endlessly-bad"

    monkeypatch.setattr(client_setup, "_readline", readline)
    result = client_setup.ask_lean_directory(automatic=False)
    output = capsys.readouterr().out
    assert result is None
    assert len(prompts) == 3
    assert "已停止询问" in output
    assert "Docker" in output
    assert "Lean 安装步骤" in output and "elan" in output
    assert "跳过" in output


def test_verifier_step_is_skipped_after_three_lean_failures(monkeypatch, capsys):
    answers = iter(["bad-one", "bad-two", "bad-three"])
    monkeypatch.setattr(client_setup, "_readline", lambda prompt: next(answers))
    direct_only = {"docker": None, "compose": False, "lake": "/usr/bin/lake",
                   "lean": "/usr/bin/lean", "bwrap": "/usr/bin/bwrap"}
    monkeypatch.setattr(client_setup, "probe_verifier_environment", lambda: direct_only)
    result = client_setup.prepare_verifier(
        automatic=False, grants=["draft_verifier"], mode_preference=None, lean_dir=None,
        release="/tmp/release", name="verifier", role="draft_verifier", token_file=None)
    output = capsys.readouterr().out
    assert result is None
    assert "已停止询问" in output
    assert "跳过 Verifier" in output


def test_verifier_skip_keeps_other_selected_roles(sandbox, fake_host, monkeypatch):
    client_setup.agent_discovery.discover = lambda: [_agent(sandbox.tmp_path)]
    _patch_install_writes(monkeypatch)
    monkeypatch.setattr(client_setup, "_stdin_interactive", lambda: True)
    monkeypatch.setattr(client_setup, "probe_verifier_environment",
                        lambda: {"docker": None, "compose": False, "lake": "/usr/bin/lake",
                                 "lean": "/usr/bin/lean", "bwrap": "/usr/bin/bwrap"})
    monkeypatch.setattr(client_setup, "ask_lean_directory", lambda *, automatic: None)
    answers = iter(["", "2,4", "", "1", "y"])
    monkeypatch.setattr(client_setup, "_readline", lambda prompt: next(answers))
    host = fake_host
    host.roles = ["planner", "draft_verifier"]
    with host:
        status = client_setup.main(["install", host.origin])
    assert status == 0
    root = client_setup.profile_root()
    profiles = [json.loads(path.read_text(encoding="utf-8"))
                for path in root.glob("*/profile.json")]
    assert [profile["role"] for profile in profiles] == ["planner"]
    assert components.load()["workers"] == []


# P1-1: "skip the Verifier" in the wizard must not fall through to the legacy
# --with-verifier installation with the same worker options.
def test_skipping_verifier_does_not_install_worker(sandbox, fake_host, monkeypatch, capsys):
    from proofmesh_client import service

    monkeypatch.setattr(client_setup.agent_discovery, "discover",
                        lambda: [_agent(sandbox.tmp_path)])
    _patch_install_writes(monkeypatch)
    monkeypatch.setattr(client_setup, "_stdin_interactive", lambda: True)
    monkeypatch.setattr(client_setup, "probe_verifier_environment",
                        lambda: {"docker": None, "compose": False, "lake": "/usr/bin/lake",
                                 "lean": "/usr/bin/lean", "bwrap": "/usr/bin/bwrap"})
    monkeypatch.setattr(client_setup, "ask_lean_directory", lambda *, automatic: None)
    # Keep a would-be Worker registration off the real systemd user bus.
    monkeypatch.setattr(service.subprocess, "run",
                        lambda *args, **kwargs: types.SimpleNamespace(
                            returncode=0, stdout="", stderr=""))
    answers = ["", "2,4", "", "1", "y"]
    monkeypatch.setattr(client_setup, "_readline", lambda prompt: answers.pop(0))
    host = fake_host
    host.roles = ["planner", "draft_verifier"]
    with host:
        status = client_setup.main(["install", host.origin, "--with-verifier",
                                    "--worker-release", str(_release(sandbox.tmp_path)),
                                    "--worker-name", "gpu-1"])
    output = capsys.readouterr().out
    assert status == 0, output
    assert "已按跳过处理" in output
    assert "已安装 Verifier Worker" not in output
    assert components.load()["workers"] == []
    units = Path(os.environ["XDG_CONFIG_HOME"]) / "systemd/user"
    assert list(units.glob("proofmesh-worker-*.service")) == []
    profiles = [json.loads(path.read_text(encoding="utf-8"))
                for path in client_setup.profile_root().glob("*/profile.json")]
    assert [profile["role"] for profile in profiles] == ["planner"]


# INST-17 #5: --yes never reads stdin, on every branch that can be selected.
def test_yes_never_reads_stdin(sandbox, fake_host, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("--yes 模式读取了 stdin")

    monkeypatch.setattr("builtins.input", forbidden)
    monkeypatch.setattr(client_setup, "_readline", forbidden)
    monkeypatch.setattr(client_setup, "_password", forbidden)
    _patch_install_writes(monkeypatch)
    # The background Prover path asks systemd for its user environment; keep
    # that probe offline and deterministic.
    monkeypatch.setattr(client_setup.subprocess, "run",
                        lambda *args, **kwargs: types.SimpleNamespace(returncode=0,
                                                                      stdout="", stderr=""))
    monkeypatch.setattr(client_setup, "probe_verifier_environment", _docker_environment)
    from proofmesh_client import worker as worker_component
    monkeypatch.setattr(worker_component, "register_user_unit", lambda *args, **kwargs: True)

    planner_agent = _agent(sandbox.tmp_path, "cursor")
    prover_agent = _agent(sandbox.tmp_path / "prover", "codex",
                          "/usr/bin/codex.exe" if os.name == "nt" else "/usr/bin/codex")
    (sandbox.tmp_path / "prover").mkdir()
    lean = sandbox.tmp_path / "lean"
    lean.mkdir()
    (lean / "lean-toolchain").write_text("leanprover/lean4:v4.9.0\n", encoding="utf-8")
    (lean / "lakefile.toml").write_text('name = "demo"\n', encoding="utf-8")
    release = _release(sandbox.tmp_path)
    host = fake_host
    with host:
        host.roles = ["planner", "prover"]
        monkeypatch.setattr(client_setup.agent_discovery, "discover", lambda: [planner_agent])
        planner = client_setup.main(["install", host.origin, "--yes", "--role", "planner"])
        interactive = client_setup.main(["install", host.origin, "--yes", "--role",
                                         "interactive-prover"])
        monkeypatch.setattr(client_setup.agent_discovery, "discover", lambda: [prover_agent])
        prover = client_setup.main(["install", host.origin, "--yes", "--role", "prover",
                                    "--model", "gpt-5.4", "--slots", "2"])
        preview = client_setup.main(["install", host.origin, "--yes"])
        host.roles = ["draft_verifier"]
        verifier = client_setup.main(["install", host.origin, "--yes", "--role", "verifier"])
        verifier_ok = client_setup.main(["install", host.origin, "--yes", "--role", "verifier",
                                         "--worker-release", str(release),
                                         "--worker-name", "gpu-9"])
        verifier_default_name = client_setup.main(
            ["install", host.origin, "--yes", "--role", "verifier",
             "--worker-release", str(release)])
        # --verifier-mode direct has its own probe and prompt path; keep it in
        # the no-stdin contract as well.
        monkeypatch.setattr(client_setup, "probe_verifier_environment",
                            lambda: {"docker": None, "compose": False, "lake": "/usr/bin/lake",
                                     "lean": "/usr/bin/lean", "bwrap": "/usr/bin/bwrap"})
        verifier_direct = client_setup.main(
            ["install", host.origin, "--yes", "--role", "verifier",
             "--verifier-mode", "direct", "--lean-dir", str(lean),
             "--worker-release", str(release), "--worker-name", "gpu-10"])
        # --uninstall must not fall back to Agent discovery on the real home.
        monkeypatch.setattr(client_setup.agent_discovery, "discover", lambda: [])
        uninstall = client_setup.main(["install", host.origin, "--uninstall", "--yes"])
    assert planner == 0
    assert interactive == 0
    assert prover == 0
    assert preview == 2
    assert verifier == 1  # missing --worker-release is an error, not a prompt
    assert verifier_ok == 0
    assert verifier_default_name == 0
    assert verifier_direct == 0
    assert uninstall == 0


# P2-6 product half: a dbus-less session must not hang the background Prover
# probe; the child process needs a timeout.
@pytest.mark.skipif(os.name == "nt", reason="systemd user probing is POSIX-only")
def test_background_prover_systemd_probe_has_a_timeout(sandbox, monkeypatch):
    calls = []

    def run(*args, **kwargs):
        calls.append(kwargs)
        raise subprocess.TimeoutExpired(args[0], kwargs.get("timeout") or 0)

    monkeypatch.setattr(client_setup.subprocess, "run", run)
    with pytest.raises(ValueError) as excinfo:
        client_setup.prepare_profile("https://team.example", {"member_id": "m1"}, "prover",
                                     agents=None, providers=None, automatic=True)
    assert "systemd" in str(excinfo.value)
    assert calls and calls[0].get("timeout")


# INST-17 #6: --uninstall removes MCP entries and services, keeps the token,
# leaves unrelated MCP entries untouched, and is safe to repeat.
def test_uninstall_removes_mcp_and_service_keeps_token_and_is_idempotent(
        sandbox, fake_host, monkeypatch, capsys):
    from proofmesh_client import service
    from proofmesh_client.agent_config import journal_dir, merge_registration

    host = fake_host
    home = sandbox.home
    target = home / ".codex" / "config.toml"
    target.parent.mkdir(parents=True)
    original = ("# user settings are not ours to rewrite\n"
                'model = "gpt-5.4"\n'
                "\n"
                "[mcp_servers.house-tools]\n"
                'command = "python"\n'
                'args = ["-m", "house_tools"]\n')
    target.write_text(original, encoding="utf-8")
    agent = Agent(find("codex"), "codex", target)
    unit_file = None
    removed_tasks = []
    with host:
        root = client_setup.profile_root() / "agent-backups"
        journal = journal_dir(root, host.origin)
        merge_registration(agent, "proofmesh-test", ["python", "client.pyz"], journal)

        directory = client_setup.profile_dir(host.origin, "m1", "prover")
        directory.mkdir(parents=True)
        token = enrollment_token(SETUP_TOKEN, "prover", "laptop")
        (directory / "profile.json").write_text(json.dumps({
            "host": host.origin, "role": "prover", "name": "laptop", "store": "file",
            "credential": token, "client": "codex", "model": "gpt-5.4", "slots": 1,
            "path": os.environ["PATH"],
        }), encoding="utf-8")
        service_unit = client_setup.service_name(directory) + (
            "" if os.name == "nt" else ".service")
        components.record_client(host.origin, "prover", directory, "2.15.0", service_unit)
        if os.name != "nt":
            unit_file = service.unit_dir() / (client_setup.service_name(directory) + ".service")
            unit_file.parent.mkdir(parents=True, exist_ok=True)
            unit_file.write_text("[Unit]\n", encoding="utf-8")
            monkeypatch.setattr(service.subprocess, "run",
                                lambda *args, **kwargs: types.SimpleNamespace(
                                    returncode=0, stdout="", stderr=""))
        else:
            present = {"task": True}

            def fake_powershell(script, **kwargs):
                removed_tasks.append(kwargs.get("env", {}).get("PM_TASK"))
                found, present["task"] = present["task"], False
                return "True" if found else "False"

            monkeypatch.setattr(client_setup, "powershell", fake_powershell)
        monkeypatch.setattr(client_setup.agent_discovery, "discover", lambda: [agent])

        first = client_setup.main(["install", host.origin, "--uninstall"])
        first_output = capsys.readouterr().out
        second = client_setup.main(["install", host.origin, "--uninstall"])
        second_output = capsys.readouterr().out
    assert first == 0
    assert second == 0
    # Only the proofmesh entry disappears; the other server and the surrounding
    # formatting come back byte for byte.
    assert target.exists()
    assert target.read_text(encoding="utf-8") == original
    document = tomllib.loads(target.read_text(encoding="utf-8"))
    assert document["mcp_servers"]["house-tools"] == {"command": "python",
                                                      "args": ["-m", "house_tools"]}
    saved = json.loads((directory / "profile.json").read_text(encoding="utf-8"))
    assert saved["credential"] == token
    if unit_file is not None:
        assert not unit_file.exists()
    else:
        assert service_unit in removed_tasks
    assert all(item["host"] != host.origin for item in components.load()["clients"])
    assert "设备凭据已保留" in first_output
    # The repeat run must not claim it removed anything it did not.
    assert "已移除" not in second_output
    assert "已撤销" not in second_output
    assert "设备凭据仍保留" in second_output


# P1-2: --uninstall must revoke this Host's Verifier Worker unit and ledger
# entry, while keeping the installed device token and artifacts.
def test_uninstall_removes_worker_unit_and_keeps_token(sandbox, fake_host, monkeypatch, capsys):
    from proofmesh_client import service

    host = fake_host
    host.roles = ["draft_verifier"]
    release = _release(sandbox.tmp_path)
    monkeypatch.setattr(client_setup.agent_discovery, "discover", lambda: [])
    monkeypatch.setattr(client_setup, "probe_verifier_environment", _docker_environment)
    monkeypatch.setattr(service.subprocess, "run",
                        lambda *args, **kwargs: types.SimpleNamespace(
                            returncode=0, stdout="", stderr=""))
    unit_file = service.unit_dir() / "proofmesh-worker-gpu-1.service"
    with host:
        assert client_setup.main(["install", host.origin, "--yes", "--role", "verifier",
                                  "--worker-release", str(release),
                                  "--worker-name", "gpu-1"]) == 0
        rows = components.load()["workers"]
        if os.name == "nt":
            # Windows Workers always start in manual mode: no scheduled task.
            assert [(row["name"], row["service"], row.get("manual")) for row in rows] == [
                ("gpu-1", "", True)]
        else:
            assert [(row["name"], row["service"]) for row in rows] == [
                ("gpu-1", "proofmesh-worker-gpu-1")]
        token = Path(rows[0]["token_file"])
        assert token.exists()
        assert unit_file.exists() == (os.name != "nt")
        capsys.readouterr()

        first = client_setup.main(["install", host.origin, "--uninstall", "--yes"])
        first_output = capsys.readouterr().out
        assert first == 0
        if os.name == "nt":
            assert "未注册服务单元" in first_output
        else:
            assert "已移除 1 个 Verifier Worker 服务单元。" in first_output
        assert "Verifier Worker 的设备凭据与制品目录已保留" in first_output
        assert "没有需要撤销的配置或服务" not in first_output
        assert not unit_file.exists()
        assert components.load()["workers"] == []
        assert token.exists()  # INST-17 #6: uninstall keeps device credentials

        second = client_setup.main(["install", host.origin, "--uninstall", "--yes"])
        second_output = capsys.readouterr().out
    assert second == 0
    assert "已移除" not in second_output
    assert "已撤销" not in second_output
    assert "设备凭据仍保留" in second_output


def test_install_connects_and_authorizes_before_probing_agents(
        sandbox, fake_host, monkeypatch):
    order = []

    def check_host(host):
        order.append("connect")

    def device_login(host, *, interactive=None):
        order.append("authorize")
        from proofmesh_client.provider import Connection
        return Connection(host, SETUP_TOKEN)

    def discover():
        order.append("agents")
        return [_agent(sandbox.tmp_path)]

    monkeypatch.setattr(client_setup, "check_host", check_host)
    monkeypatch.setattr(client_setup, "device_login", device_login)
    monkeypatch.setattr(client_setup.agent_discovery, "discover", discover)
    _patch_install_writes(monkeypatch)
    with fake_host as host:
        status = client_setup.main(["install", host.origin, "--yes", "--role", "planner"])
    assert status == 0
    assert order == ["connect", "authorize", "agents"]


def test_select_supports_help_then_quit(capsys, monkeypatch):
    answers = iter(["?", "q"])
    monkeypatch.setattr(client_setup, "_readline", lambda prompt: next(answers))
    with pytest.raises(client_setup.Cancelled):
        client_setup.select("角色", [("planner", "Planner")], help_text="本步帮助文本")
    assert "本步帮助文本" in capsys.readouterr().out


def test_prompt_question_mark_reprints_help_for_plain_input(monkeypatch, capsys):
    answers = iter(["?", "value"])
    prompts = []

    def readline(prompt):
        prompts.append(prompt)
        return next(answers)

    monkeypatch.setattr(client_setup, "_readline", readline)
    assert client_setup._prompt("模型 ID：", help_text="帮助内容") == "value"
    assert len(prompts) == 2
    assert "帮助内容" in capsys.readouterr().out


def test_slots_prompt_accepts_default_and_rejects_out_of_range(monkeypatch, capsys):
    answers = iter(["99", "?", ""])
    monkeypatch.setattr(client_setup, "_readline", lambda prompt: next(answers))
    assert client_setup._ask_slots(1) == 1
    output = capsys.readouterr().out
    assert "1–32" in output
    assert "并发数决定" in output


# INST-8: paths outside the home directory are shortened instead of printed.
def test_display_path_hides_paths_outside_home(sandbox, tmp_path):
    outside = tmp_path / "external" / "project"
    assert client_setup._display_path(outside) == "<外部路径>/external/project"
    inside = sandbox.home / ".config" / "proofmesh"
    assert client_setup._display_path(inside) == "~/.config/proofmesh"


# INST-8: a failed `systemctl --user` registration prints exactly one line; the
# raw stderr belongs to the debug log.
@pytest.mark.skipif(os.name == "nt", reason="systemd user units are POSIX-only")
def test_failed_user_unit_registration_is_one_line(sandbox, monkeypatch, capsys, caplog):
    from proofmesh_client import service

    detail = "Failed to connect to bus: No medium found"
    monkeypatch.setattr(service.subprocess, "run",
                        lambda *args, **kwargs: types.SimpleNamespace(
                            returncode=1, stdout="", stderr=detail))
    with caplog.at_level(logging.DEBUG, logger="proofmesh_client.service"):
        registered = service.register_user_unit("proofmesh-worker-gpu-1",
                                                 "ProofMesh Worker gpu-1", ["python"])
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert registered is False
    assert output.count("未能注册用户服务（无 systemd 用户会话），已改为手动启动方式") == 1
    assert detail not in output
    assert detail in caplog.text


# --uninstall must reject installer options instead of silently dropping them.
@pytest.mark.parametrize("option", [
    ["--with-verifier"],
    ["--worker-release", "release"],
    ["--worker-name", "gpu-1"],
    ["--worker-token-file", "token"],
    ["--worker-role", "trusted_verifier"],
    ["--verifier-mode", "docker"],
    ["--lean-dir", "lean"],
    ["--model", "gpt-5.4"],
    ["--slots", "4"],
    ["--clients", "all"],
    ["--role", "verifier"],
])
def test_uninstall_rejects_installer_options(option, capsys):
    with pytest.raises(SystemExit) as excinfo:
        client_setup.main(["install", "https://team.example", "--uninstall", *option])
    assert excinfo.value.code == 2
    assert "--uninstall" in capsys.readouterr().err
