import json
from pathlib import Path

from proofmesh_client.device_login import (VERIFIER_DEVICES, available_roles,
                                           enrollment_token)

VECTORS = json.loads((Path(__file__).resolve().parents[1] / "contract" /
                      "device-token-vectors.json").read_text(encoding="utf-8"))


def test_device_token_vectors_match_the_contract():
    for vector in VECTORS["vectors"]:
        assert enrollment_token(vector["setup"], vector["role"], vector["name"]) == vector["token"]


def test_available_roles_expands_admin_and_verifier_grants():
    assert available_roles({"prover"}) == ["prover"]
    assert available_roles({"planner"}) == ["planner", "prover"]
    assert set(available_roles({"admin"})) == {"planner", "prover", "draft_verifier", "trusted_verifier"}
    assert set(available_roles({"verifier"})) == {"draft_verifier"}
    assert VERIFIER_DEVICES == {"trusted_verifier", "draft_verifier"}
