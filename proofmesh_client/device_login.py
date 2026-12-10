"""Client half of GitHub device enrollment.

The browser/device flow itself is executed by the Host; the client only derives
its role-scoped device credential from the one-time enrollment bearer. These
derivations are a cross-repo contract, pinned by ``contract/device-token-vectors.json``.
"""

import base64
import hmac
import json

PREFIX = "pm_device_"
SETUP = "pm_setup_"
VERIFIER_DEVICES = {"trusted_verifier", "draft_verifier"}


def available_roles(grants):
    """Return the client roles a member with ``grants`` may install."""
    roles = set(grants)
    if roles & {"planner", "admin"}:
        roles.update(("planner", "prover"))
    return sorted(roles & {"planner", "prover"})


def enrollment_token(setup, role, name):
    """Derive the device secret from the one-time high-entropy enrollment bearer."""
    context = json.dumps(["proofmesh-device-v1", role, name]).encode()
    mac = hmac.digest(setup.encode(), context, "sha256")
    return PREFIX + base64.urlsafe_b64encode(mac).rstrip(b"=").decode()


def worker_roles(grants):
    """Return verifier roles granted to a member account (Host-compatible)."""
    roles = set(grants)
    if roles & {"admin", "trusted_verifier", "verifier"}:
        roles.add("draft_verifier")
    if "admin" in roles:
        roles.add("trusted_verifier")
    return sorted(roles & VERIFIER_DEVICES)


def enroll_device(setup, role, name):
    """Activate one verifier device with the Host and return its derived token."""
    if role not in VERIFIER_DEVICES:
        raise ValueError("unsupported verifier role")
    token = enrollment_token(setup.token, role, name)
    result = setup.request("/auth/github/device/activate", {"name": name, "role": role})
    if not isinstance(result, dict) or result.get("token") != token:
        raise ValueError("Host returned a mismatched verifier device token")
    return token
