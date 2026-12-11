"""Exercise the release executable against a loopback fake Host and the public L1 image."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

from tests.fake_host import FakeHost

# The production Compose path connects to a public HTTPS Host. The fixture's OAuth
# and work queue share a loopback listener, accessible to the test container through
# Docker's host network. All image, credential and Worker arguments come from the Client.
def main(executable):
    docker = shutil.which("docker")
    with tempfile.TemporaryDirectory() as tmp, FakeHost(roles=["draft_verifier"]) as host:
        root = Path(tmp)
        overlay = root / "network.json"
        overlay.write_text(json.dumps({"services": {"verifier": {"network_mode": "host"}}}))
        cli = root / "docker"
        cli.write_text('#!/bin/sh\nif [ "$1" = compose ] && [ "$2" = -f ]; then\n'
                       '  file=$3; shift 3\n'
                       '  exec "$REAL_DOCKER" compose -f "$file" -f "$NETWORK_OVERRIDE" "$@"\n'
                       'fi\nexec "$REAL_DOCKER" "$@"\n')
        cli.chmod(0o700)
        env = {**os.environ, "REAL_DOCKER": docker, "NETWORK_OVERRIDE": str(overlay),
               "XDG_DATA_HOME": tmp, "DOCKER_CONFIG": str(root / "anonymous"),
               "PATH": tmp + os.pathsep + os.environ["PATH"]}
        signature = "theorem participant_demo : Nat.Prime 2"
        host.verification_job = {
            "job_id": "participant-fixture", "kind": "L1", "backend": "lean",
            "lease_epoch": 1, "lease_ttl": 180, "target_module": None, "allow_sorry": False,
            "allowed_imports": ["Mathlib"], "expected_signature": signature,
            "source": f"import Mathlib\n{signature} := Nat.prime_two\n",
        }
        try:
            subprocess.run([executable, host.origin], env=env, stdin=subprocess.DEVNULL,
                           check=True, timeout=900)
            deadline = time.monotonic() + 240
            while host.verification_receipt is None and time.monotonic() < deadline:
                time.sleep(1)
            result = host.verification_receipt or {}
            if not (result.get("ok") and result.get("compiler_checked")):
                for config in root.rglob("compose.json"):
                    subprocess.run([docker, "compose", "-f", str(config), "logs", "--tail", "25", "verifier"])
                paths = sorted(set(path for method, path, _ in host.requests if method == "POST"))
                raise RuntimeError(f"Missing checked Lean receipt: {result}; endpoints: {paths}")
            config, = root.rglob("compose.json")
            assert list(json.loads(config.read_text())["services"]) == ["verifier"]
            print("PASS: public image, device enrollment, single verifier, checked Mathlib L1 receipt.")
        finally:
            for config in root.rglob("compose.json"):
                subprocess.run([docker, "compose", "-f", str(config), "down"], check=True)
                volume = json.loads(config.read_text())["volumes"]["identity"]["name"]
                subprocess.run([docker, "volume", "rm", volume], check=True)


if __name__ == "__main__":
    main(sys.argv[1])
