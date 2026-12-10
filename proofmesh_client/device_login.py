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
    """Return the roles a member with ``grants`` may install on this device."""
    roles = set(grants)
    if roles & {"planner", "admin"}:
        roles.update(("planner", "prover"))
    if roles & {"admin", "trusted_verifier", "verifier"}:
        roles.add("draft_verifier")
    if "admin" in roles:
        roles.add("trusted_verifier")
    return sorted(roles & {"planner", "prover", *VERIFIER_DEVICES})


def enrollment_token(setup, role, name):
    """Derive the device secret from the one-time high-entropy enrollment bearer."""
    context = json.dumps(["proofmesh-device-v1", role, name]).encode()
    mac = hmac.digest(setup.encode(), context, "sha256")
    return PREFIX + base64.urlsafe_b64encode(mac).rstrip(b"=").decode()
