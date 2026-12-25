import json
from pathlib import Path

import pytest

from fake_host import FakeHost
from proofmesh_client import device_login
from proofmesh_client.device_login import available_roles, enrollment_token, valid_device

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


def _device_token_file(tmp_path, token, name="planner.token"):
    path = tmp_path / name
    device_login.atomic_write(path, token + "\n")
    return path


def test_valid_device_accepts_http_200_matching_role(tmp_path):
    with FakeHost(roles=["planner"]) as host:
        path = _device_token_file(tmp_path, host.device_pats["planner"]["token"])
        expired = {}
        assert valid_device(host.origin, path, "m1", "planner", expired) is True
        assert expired == {}
        assert [(method, route) for method, route, _ in host.requests] == [("GET", "/api/health")]


def test_valid_device_accepts_http_200_role_from_roles_list(tmp_path):
    fake_host = FakeHost(roles=["prover"])
    fake_host.device_pats["prover"]["roles"] = ["planner", "prover"]
    with fake_host as host:
        path = _device_token_file(tmp_path, host.device_pats["prover"]["token"])
        assert valid_device(host.origin, path, "m1", "planner") is True


def test_valid_device_rejects_http_200_role_mismatch(tmp_path):
    with FakeHost(roles=["planner", "prover"]) as host:
        path = _device_token_file(tmp_path, host.device_pats["prover"]["token"])
        with pytest.raises(ValueError, match="与当前身份不匹配"):
            valid_device(host.origin, path, "m1", "planner")
        assert [(method, route) for method, route, _ in host.requests] == [("GET", "/api/health")]


def test_valid_device_rejects_http_200_member_mismatch(tmp_path):
    fake_host = FakeHost(roles=["planner"])
    fake_host.device_pats["planner"]["member_id"] = "m2"
    with fake_host as host:
        path = _device_token_file(tmp_path, host.device_pats["planner"]["token"])
        with pytest.raises(ValueError, match="与当前身份不匹配"):
            valid_device(host.origin, path, "m1", "planner")


def test_valid_device_rejects_http_200_not_ok(tmp_path):
    fake_host = FakeHost(roles=["planner"])
    fake_host.get_results["/api/health"] = (200, {"ok": False, "member_id": "m1", "role": "planner"})
    with fake_host as host:
        path = _device_token_file(tmp_path, host.device_pats["planner"]["token"])
        with pytest.raises(ValueError, match="与当前身份不匹配"):
            valid_device(host.origin, path, "m1", "planner")


def test_valid_device_accepts_promoted_trusted_verifier_for_draft_role(tmp_path):
    with FakeHost(roles=["trusted_verifier"]) as host:
        path = _device_token_file(tmp_path, host.device_pats["trusted_verifier"]["token"],
                                  "draft_verifier.token")
        assert valid_device(host.origin, path, "m1", "draft_verifier") is True


def test_valid_device_rejects_draft_verifier_token_for_trusted_role(tmp_path):
    with FakeHost(roles=["draft_verifier"]) as host:
        path = _device_token_file(tmp_path, host.device_pats["draft_verifier"]["token"],
                                  "trusted_verifier.token")
        with pytest.raises(ValueError, match="与当前身份不匹配"):
            valid_device(host.origin, path, "m1", "trusted_verifier")


@pytest.mark.parametrize("status", [401, 403])
def test_valid_device_records_expired_token_on_auth_errors(status, tmp_path):
    fake_host = FakeHost(roles=["planner"])
    fake_host.get_results["/api/health"] = (status, {"error": "credential required"})
    with fake_host as host:
        token = host.device_pats["planner"]["token"]
        path = _device_token_file(tmp_path, token)
        expired = {}
        assert valid_device(host.origin, path, "m1", "planner", expired) is False
        assert expired == {"planner": token}
