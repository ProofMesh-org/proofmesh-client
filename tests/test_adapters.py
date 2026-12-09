import json

from proofmesh_client import CONTRACT_VERSION, __version__
from proofmesh_client.catalog import catalog
from proofmesh_client.clients import CLIENTS, command_line, find, normalize_url, render


def test_registry_is_well_formed():
    ids = [client.id for client in CLIENTS]
    assert len(ids) == len(set(ids))
    assert len(ids) >= 50
    for client in CLIENTS:
        assert client.id and client.label and client.docs
        assert client.transport in ("command", "remote", "stdio")
        assert client.harness_id
        assert client.root


def test_every_client_renders_a_tokenless_registration():
    for client in CLIENTS:
        rendered = render(client, url="https://team.example", token_env="PROOFMESH_TOKEN")
        assert rendered["kind"] in ("argv", "json", "yaml", "text")
        text = json.dumps(rendered["payload"]) if not isinstance(rendered["payload"], str) else rendered["payload"]
        assert ("PROOFMESH_TOKEN" in text or "proofmesh-mcp-stdio" in text
                or "--bearer-token-env-var" in text)


def test_normalize_url_and_command_line():
    assert normalize_url("https://team.example/") == "https://team.example/mcp"
    rendered = render(find("codex"), "stdio", url="https://team.example")
    assert "proofmesh-mcp-stdio" in command_line(rendered["payload"], "posix")


def test_catalog_is_deterministic_and_versioned():
    first, second = catalog(), catalog()
    assert first == second
    assert first["schema"] == 1
    assert first["contract"] == CONTRACT_VERSION
    assert first["client_version"] == __version__
    assert len(first["clients"]) == len(CLIENTS)
    assert len(first["prover_tools"]) == 26
    assert "claim_next_node" in first["prover_tools"]
