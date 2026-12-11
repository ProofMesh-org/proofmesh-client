import json
import sys

import pytest

from proofmesh_client import bundle, cli, updater


def _run(capsys, argv):
    status = cli.main(argv)
    return status, capsys.readouterr()


def test_clients_json(capsys):
    status, output = _run(capsys, ["clients", "--json"])
    assert status == 0
    document = json.loads(output.out)
    assert any(item["id"] == "codex" for item in document["clients"])


def test_connect_codex_json(capsys):
    status, output = _run(capsys, ["connect", "--client", "codex", "--json"])
    assert status == 0
    document = json.loads(output.out)
    assert document["client"] == "codex"
    assert "proofmesh" in json.dumps(document).lower()


def test_status_and_live_against_fake_host(capsys, fake_host):
    with fake_host as host:
        status, output = _run(capsys, ["status", "--url", host.origin, "--json"])
        assert status == 0
        assert json.loads(output.out)[0]["task_id"] == "demo"
        status, output = _run(capsys, ["status", "demo", "--url", host.origin, "--json"])
        assert status == 0
        assert json.loads(output.out)["node_counts"]["OPEN"] == 1
        status, output = _run(capsys, ["live", "--url", host.origin, "--json"])
        assert status == 0
        assert json.loads(output.out)["online"]["provers"]["count"] == 2


@pytest.mark.parametrize(
    ("filename", "contents", "expected_status", "expected_detail"),
    [
        ("mcp.json", b'{"mcpServers": {}}', 0, "is UTF-8 JSON without BOM"),
        (
            "config.toml",
            b'[mcp_servers.proofmesh]\ncommand = "proofmesh-mcp-stdio"\n',
            0,
            "is UTF-8 TOML without BOM",
        ),
        ("mcp.json", b'{"mcpServers":', 1, "is not valid UTF-8 JSON"),
        ("config.toml", b"[mcp_servers.proofmesh\n", 1, "is not valid UTF-8 TOML"),
        ("config.toml", b"\xff", 1, "is not valid UTF-8 TOML"),
        ("mcp.json", b'\xef\xbb\xbf{"mcpServers": {}}', 1, "starts with a UTF-8 BOM"),
        ("config.toml", b"\xef\xbb\xbf[mcp_servers.proofmesh]\n", 1, "starts with a UTF-8 BOM"),
    ],
    ids=["json", "toml", "bad-json", "bad-toml", "bad-utf8", "json-bom", "toml-bom"],
)
def test_doctor_mcp_config(
    capsys, tmp_path, monkeypatch, filename, contents, expected_status, expected_detail
):
    monkeypatch.delenv("PROOFMESH_URL", raising=False)
    config = tmp_path / filename
    config.write_bytes(contents)
    status, output = _run(capsys, ["doctor", "--mcp-config", str(config), "--json"])
    assert status == expected_status
    check = json.loads(output.out)["checks"]["mcp_config"]
    assert check["ok"] is (expected_status == 0)
    assert expected_detail in check["detail"]


def test_upgrade_check_reads_host_bundle(capsys, fake_host, tmp_path):
    bundle.build(tmp_path / "dist")
    host = fake_host
    host.bundle = tmp_path / "dist"
    with host:
        status, output = _run(capsys, ["upgrade", "--url", host.origin, "--check", "--json"])
        assert status == 0
        document = json.loads(output.out)
        assert document["target_version"] == bundle.__version__
        assert document["update_available"] is False


def test_upgrade_installs_a_newer_bundle(capsys, fake_host, tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    bundle.build(dist)
    manifest = json.loads((dist / "client-bundle.json").read_text())
    manifest["client_version"] = "9.9.9"
    (dist / "client-bundle.json").write_text(json.dumps(manifest))
    host = fake_host
    host.bundle = dist
    work = tmp_path / "work"
    work.mkdir()
    installed = work / "client.pyz"
    installed.write_bytes(b"old")
    monkeypatch.setattr(sys, "argv", [str(installed)])
    with host:
        status, output = _run(capsys, ["upgrade", "--url", host.origin, "--json"])
        assert status == 0
        document = json.loads(output.out)
        assert document["installed_version"] == "9.9.9"
        assert installed.read_bytes() == (dist / "client.pyz").read_bytes()


def test_additional_read_commands(capsys, fake_host, tmp_path):
    with fake_host as host:
        status, output = _run(capsys, ["credits", "--task-id", "demo", "--url", host.origin])
        assert status == 0 and output.out.strip() == "credits-md"
        status, output = _run(capsys, ["leaderboard", "--url", host.origin])
        assert status == 0 and output.out.strip() == "board-md"
        status, output = _run(capsys, ["verifiers", "--url", host.origin, "--json"])
        assert status == 0 and json.loads(output.out)["mode"] == "remote"
        merged = tmp_path / "Merged.lean"
        status, output = _run(capsys, ["export-merged", "--task-id", "demo", "--url", host.origin,
                                       "--out", str(merged)])
        assert status == 0
        assert "theorem demo" in merged.read_text(encoding="utf-8")
        status, output = _run(capsys, ["metacognition", "--task-id", "demo", "--url", host.origin])
        assert status == 0 and json.loads(output.out)["enabled"] is True
        status, output = _run(capsys, ["reflect", "--task-id", "demo", "--url", host.origin])
        assert status == 0 and json.loads(output.out)["task_id"] == "demo"
        status, output = _run(capsys, ["red-team", "--task-id", "demo", "--url", host.origin])
        assert status == 0 and "Red team demo" in output.out


def test_upgrade_hash_only_when_host_has_no_manifest(capsys, fake_host, tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    bundle.build(dist)
    host = fake_host
    host.bundle = dist
    host.manifest_available = False
    installed = tmp_path / "client.pyz"
    installed.write_bytes(b"old-client")
    monkeypatch.setattr(sys, "argv", [str(installed)])
    with host:
        status, output = _run(capsys, ["upgrade", "--url", host.origin, "--check", "--json"])
        assert status == 0
        document = json.loads(output.out)
        assert document["update_available"] is True
        assert document["current_sha256"] != document["remote_sha256"]
        status, output = _run(capsys, ["upgrade", "--url", host.origin, "--json"])
        assert status == 0
        assert installed.read_bytes() == (dist / "client.pyz").read_bytes()


def test_upgrade_requires_hosted_artifacts(capsys, fake_host):
    with fake_host as host:
        status, output = _run(capsys, ["upgrade", "--url", host.origin, "--json"])
    assert status == 1
    assert "does not host client artifacts" in output.err


def test_upgrade_restart_failure_is_not_success(capsys, fake_host, tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    bundle.build(dist)
    manifest = json.loads((dist / "client-bundle.json").read_text())
    manifest["client_version"] = "9.9.9"
    (dist / "client-bundle.json").write_text(json.dumps(manifest))
    host = fake_host
    host.bundle = dist
    installed = tmp_path / "client.pyz"
    installed.write_bytes(b"old")
    monkeypatch.setattr(sys, "argv", [str(installed)])
    monkeypatch.setattr(updater, "restart_service", lambda path: False)
    with host:
        status, output = _run(capsys, ["upgrade", "--url", host.origin, "--restart", "--json"])
    assert status == 1
    document = json.loads(output.out)
    assert document["ok"] is False
    assert document["restart_required"] is True
    assert "did not restart" in document["error"]


def test_worker_and_components_cli(capsys, tmp_path, monkeypatch):
    import hashlib
    from proofmesh_client import worker as worker_component

    monkeypatch.setenv("XDG_DATA_HOME" if __import__("os").name != "nt" else "LOCALAPPDATA",
                       str(tmp_path / "data"))
    monkeypatch.setattr(worker_component, "register_user_unit", lambda *args: True)
    token = tmp_path / "token"
    token.write_text("verifier-token\n")
    __import__("os").chmod(token, 0o600)
    release = tmp_path / "release"
    release.mkdir()
    payload = b"fake-worker"
    (release / "worker.pyz").write_bytes(payload)
    manifest = {"schema": 1, "worker_version": "1.0.0", "artifact": "worker.pyz",
                "argv": ["{python}", "-I", "{artifact}", "--url", "{host}", "--token-file", "{token_file}"],
                "files": {"worker.pyz": {"sha256": hashlib.sha256(payload).hexdigest()}}}
    (release / "worker-bundle.json").write_text(json.dumps(manifest))
    status, output = _run(capsys, ["worker", "install", "--release", str(release),
                                   "--host", "https://team.example", "--name", "gpu-1",
                                   "--token-file", str(token), "--json"])
    assert status == 0, output.err
    status, output = _run(capsys, ["components", "--json"])
    assert status == 0
    rows = json.loads(output.out)["components"]
    assert any(row["type"] == "worker" and row["name"] == "gpu-1" for row in rows)
    status, output = _run(capsys, ["worker", "status", "--json"])
    assert status == 0
    assert json.loads(output.out)["workers"][0]["version"] == "1.0.0"


def test_hash_upgrade_restart_failure_is_not_success(capsys, fake_host, tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    bundle.build(dist)
    host = fake_host
    host.bundle = dist
    host.manifest_available = False
    installed = tmp_path / "client.pyz"
    installed.write_bytes(b"old")
    monkeypatch.setattr(sys, "argv", [str(installed)])
    monkeypatch.setattr(updater, "restart_service", lambda path: False)
    with host:
        status, output = _run(capsys, ["upgrade", "--url", host.origin, "--restart", "--json"])
    assert status == 1
    document = json.loads(output.out)
    assert document["ok"] is False
    assert document["restart_required"] is True
    assert "did not restart" in document["error"]


def test_ready_catalogue_and_live_fallback(fake_host, capsys, monkeypatch):
    monkeypatch.delenv("PROOFMESH_TOKEN", raising=False)
    fake_host.get_results["/api/tasks?ready_only=true"] = (200, [])
    fake_host.get_results["/api/cluster/live?public=0"] = (200, {"public": False})
    with fake_host as host:
        assert _run(capsys, ["status", "--ready-only", "--url", host.origin])[1].out.strip() == "No tasks"
        status, output = _run(capsys, ["status", "demo", "--ready-only", "--url", host.origin])
        assert status == 1 and "omit task_id" in output.err
        argv = ["live", "--json", "--url", host.origin]
        assert json.loads(_run(capsys, argv)[1].out) == {"public": False}
        host.get_results["/api/cluster/live?public=0"] = (401, {"error": "credential required"})
        assert "online" in json.loads(_run(capsys, argv)[1].out)


def test_watch_changes_and_event_command(fake_host, capsys, monkeypatch):
    overview = {"nodes": [{"node_id": "n", "status": "NEEDS_REPLAN", "version": 1}],
                "pending_proposals": [{"task_id": "demo", "target_node_id": "n", "proposal_id": "p"}]}
    fake_host.get_results["/api/tasks/demo"] = (200, overview)
    events = []

    def record(command, *, env, check):
        assert command == ["notify", "--demo"]
        events.append(json.loads(env["PROOFMESH_WATCH_EVENT_JSON"]))

    polls = iter(range(3))

    def tick(_):
        poll = next(polls)
        if poll == 1:
            overview["nodes"][0]["version"] = 2
        if poll == 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(cli.time, "sleep", tick)
    monkeypatch.setattr(cli.subprocess, "run", record)
    with fake_host as host:
        status, output = _run(capsys, ["planner-watch", "--changes-only", "--url", host.origin,
                                       "--on-event-cmd", "notify --demo"])
    assert status == 0 and events == [json.loads(line) for line in output.out.splitlines()]
    assert [e["needs_replan_nodes"][0]["version"] for e in events] == [1, 2]
    assert [e["pending_replan_proposals"] for e in events] == [overview["pending_proposals"], []]


def test_member_command_spellings(fake_host, capsys):
    fake_host.get_results.update({"/api/tasks/demo/notes": (200, {"notes": []}),
                                  "/api/tasks/demo/proposals": (200, {"proposals": []})})
    with fake_host as host:
        for group in ("notes", "proposals"):
            args = ["--task-id", "demo", "--url", host.origin, "--json"]
            for command in ([group, "list"], [group + "-list"]):
                status, output = _run(capsys, command + args)
                assert status == 0 and json.loads(output.out) == {group: []}
        for task in (["demo"], ["--task-id", "demo"]):
            status, output = _run(capsys, ["credits", *task, "--url", host.origin])
            assert status == 0 and output.out.strip() == "credits-md"


def test_worker_enroll_writes_a_derived_device_token(capsys, fake_host, tmp_path, monkeypatch):
    from proofmesh_client import client_setup
    from proofmesh_client.device_login import enrollment_token
    from fake_host import SETUP_TOKEN

    host = fake_host
    host.roles = ["planner", "prover", "draft_verifier"]
    monkeypatch.setattr(client_setup.time, "sleep", lambda seconds: None)
    token = tmp_path / "verifier.token"
    with host:
        status, output = _run(capsys, ["worker", "enroll", "--host", host.origin,
                                       "--name", "gpu-1", "--role", "draft_verifier",
                                       "--token-out", str(token)])
    assert status == 0, output.err
    assert token.read_text().strip() == enrollment_token(SETUP_TOKEN, "draft_verifier", "gpu-1")
    if __import__("os").name != "nt":
        assert token.stat().st_mode & 0o777 == 0o600


def test_certificate_validates_digests_and_magic(capsys, fake_host, tmp_path):
    import base64
    import hashlib

    lean_text = "theorem demo : True := by trivial\n"
    kproof_bytes = cli.KPROOF_MAGIC + b"payload"
    valid = {
        "status": "READY",
        "lean": lean_text,
        "kproof": base64.b64encode(kproof_bytes).decode("ascii"),
        "statement": "True",
        "source_sha256": hashlib.sha256(lean_text.encode("utf-8")).hexdigest(),
        "kproof_sha256": hashlib.sha256(kproof_bytes).hexdigest(),
    }

    with fake_host as host:
        fake_host.get_results["/api/tasks/demo/certificate?download=1"] = (200, dict(valid))
        out_ok = tmp_path / "cert-ok"
        status, output = _run(capsys, ["certificate", "demo", "--url", host.origin, "--out-dir", str(out_ok)])
        assert status == 0, output.err
        assert (out_ok / "proof.lean").read_text(encoding="utf-8") == lean_text
        assert (out_ok / "proof.kproof").read_bytes() == kproof_bytes
        assert (out_ok / "statement.txt").read_text(encoding="utf-8") == "True"
        assert (out_ok / "manifest.json").is_file()

        bad_source = dict(valid, source_sha256="0" * 64)
        fake_host.get_results["/api/tasks/demo/certificate?download=1"] = (200, bad_source)
        out_bad_src = tmp_path / "cert-bad-src"
        status, output = _run(capsys, ["certificate", "demo", "--url", host.origin, "--out-dir", str(out_bad_src)])
        assert status == 1 and "certificate bundle digest or format mismatch" in output.err
        assert not out_bad_src.exists()

        bad_kproof = dict(valid, kproof_sha256="f" * 64)
        fake_host.get_results["/api/tasks/demo/certificate?download=1"] = (200, bad_kproof)
        out_bad_kp = tmp_path / "cert-bad-kp"
        status, output = _run(capsys, ["certificate", "demo", "--url", host.origin, "--out-dir", str(out_bad_kp)])
        assert status == 1 and "certificate bundle digest or format mismatch" in output.err
        assert not out_bad_kp.exists()

        no_magic = b"NOTKPRFpayload"
        bad_magic = dict(valid, kproof=base64.b64encode(no_magic).decode("ascii"),
                         kproof_sha256=hashlib.sha256(no_magic).hexdigest())
        fake_host.get_results["/api/tasks/demo/certificate?download=1"] = (200, bad_magic)
        out_bad_magic = tmp_path / "cert-bad-magic"
        status, output = _run(capsys, ["certificate", "demo", "--url", host.origin, "--out-dir", str(out_bad_magic)])
        assert status == 1 and "certificate bundle digest or format mismatch" in output.err
        assert not out_bad_magic.exists()
