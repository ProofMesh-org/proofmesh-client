import json
import sys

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


def test_doctor_accepts_a_valid_mcp_config(capsys, tmp_path):
    config = tmp_path / "mcp.json"
    config.write_text('{"mcpServers": {}}', encoding="utf-8")
    status, output = _run(capsys, ["doctor", "--mcp-config", str(config), "--json"])
    assert status == 0
    assert json.loads(output.out)["checks"]["mcp_config"]["ok"] is True


def test_upgrade_check_reads_host_bundle(capsys, fake_host, tmp_path):
    bundle.build(tmp_path / "dist")
    host = fake_host
    host.bundle = tmp_path / "dist"
    with host:
        status, output = _run(capsys, ["upgrade", "--url", host.origin, "--check", "--json"])
        assert status == 0
        document = json.loads(output.out)
        assert document["target_version"] == "2.15.0"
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
