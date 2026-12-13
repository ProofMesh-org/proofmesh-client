import json
from pathlib import Path

from proofmesh_client.device_login import available_roles, enrollment_token

VECTORS = json.loads((Path(__file__).resolve().parents[1] / "contract" /
                      "device-token-vectors.json").read_text(encoding="utf-8"))


def test_device_token_vectors_match_the_contract():
    for vector in VECTORS["vectors"]:
        assert enrollment_token(vector["setup"], vector["role"], vector["name"]) == vector["token"]


def test_available_roles_expands_admin_and_verifier_grants():
    assert available_roles({"prover"}) == ["prover"]
    assert available_roles({"planner"}) == ["planner", "prover"]
    assert set(available_roles({"admin"})) == {"planner", "prover"}
    assert available_roles({"verifier"}) == []


def test_invalid_advanced_invite_retries_only_ordinary_roles(monkeypatch, capsys):
    from urllib.error import HTTPError
    import secrets
    from proofmesh_client import device_login
    secret = secrets.token_urlsafe()
    monkeypatch.setattr(device_login.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(device_login.getpass, "getpass", lambda _: secret)
    calls = []

    def join(url, path, token, data):
        payload = json.loads(data)
        calls.append(payload["roles"])
        assert path == "/api/github/join" and payload["member_id"] == "member"
        if len(calls) == 1:
            assert payload["code"] == secret
            raise HTTPError(url, 403, "", {}, None)
        assert not payload["code"]
        return {"member_id": "member", "roles": ["prover", "draft_verifier"]}

    monkeypatch.setattr(device_login, "request", join)
    account = device_login.join_team("https://example.org", "", {"roles": [], "login": "member"},
                                     {"planner", "prover", "draft_verifier"})
    assert calls == [["planner", "prover", "verifier"], ["prover", "verifier"]]
    assert "planner" not in account["roles"] and secret not in capsys.readouterr().out
