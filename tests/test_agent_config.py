import json

from proofmesh_client.agent_config import journal_dir, merge_registration, rollback
from proofmesh_client.agent_discovery import Agent
from proofmesh_client.clients import find


def test_merge_and_rollback_codex_config(tmp_path):
    config = tmp_path / "config.toml"
    original = b'[mcp_servers.other]\ncommand = "other"\n'
    config.write_bytes(original)
    agent = Agent(find("codex"), "codex", config, "/usr/bin/codex")
    journal = journal_dir(tmp_path / "journal", "https://team.example")

    backup = merge_registration(agent, "proofmesh", ["proofmesh-mcp-stdio", "--url", "https://team.example/mcp"], journal)
    assert backup is not None
    updated = config.read_text()
    assert "proofmesh-mcp-stdio" in updated
    assert "mcp_servers.other" in updated

    restored, conflicts = rollback(journal)
    assert not conflicts
    assert config.read_bytes() == original
    assert restored == [config]


def test_refuses_to_overwrite_a_different_entry(tmp_path):
    config = tmp_path / "config.toml"
    config.write_text('[mcp_servers.proofmesh]\ncommand = "something-else"\n', encoding="utf-8")
    agent = Agent(find("codex"), "codex", config, "/usr/bin/codex")
    journal = journal_dir(tmp_path / "journal", "https://team.example")
    try:
        merge_registration(agent, "proofmesh", ["proofmesh-mcp-stdio"], journal)
    except ValueError as exc:
        assert "同名" in str(exc)
    else:
        raise AssertionError("a conflicting MCP entry must be refused")
    assert json.loads(json.dumps({"ok": True}))["ok"]
