"""Start independent participants using the Engine's published Goldbach image."""

from pathlib import Path
import json
import subprocess
import uuid

IMAGE = "ghcr.io/proofmesh-org/proofmesh-verifier:participant-v1"


MATHLIB_PROBE = "import Mathlib\nexample : Nat.Prime 2 := Nat.prime_two\n"


def compose(file, *args, **kwargs):
    return subprocess.run(["docker", "compose", "-f", str(file), *args], check=True, **kwargs)


def prepare_image():
    try:
        subprocess.run(["docker", "pull", IMAGE], check=True)
        refs = json.loads(subprocess.check_output(
            ["docker", "image", "inspect", "--format", "{{json .RepoDigests}}", IMAGE], text=True))
        repository = IMAGE.rsplit(":", 1)[0]
        pinned = next((ref for ref in refs if ref.startswith(repository + "@sha256:")), None)
        if not pinned:
            raise ValueError(f"No registry digest found for {IMAGE}")
        # Exercise the actual container library before enrolling or rotating a device.
        subprocess.run(["docker", "run", "--rm", "-i", "--network", "none", "--entrypoint", "lake",
                        pinned, "env", "lean", "--stdin"], input=MATHLIB_PROBE,
                       text=True, check=True)
        return pinned
    except subprocess.CalledProcessError as exc:
        raise ValueError(f"Docker verifier image pull or Mathlib preflight failed: {IMAGE}") from exc


def start(host, directory, token_path, image, role, artifact=None):
    # Compose interpolates dollar signs even inside JSON strings.
    def mount(path, target):
        return {"type": "bind", "source": str(path.resolve()).replace("$", "$$"),
                "target": target, "read_only": True}

    volumes = ["identity:/var/lib/proofmesh-device:ro"]
    file = directory / "compose.json"
    # Preserve this machine's identity across reinstalls and image updates.
    if file.exists():
        project = json.loads(file.read_text(encoding="utf-8"))["name"]
    else:
        project = "proofmesh-" + uuid.uuid4().hex
    command = ["--url", host.replace("$", "$$"), "--token-file", "/var/lib/proofmesh-device/token",
               "--worker-id", project, "--tier", "basic", "--sandbox-external"]
    if role == "trusted_verifier":
        command.append("--admission")
    else:
        command.append("--only-own")
    service = {"image": image, "restart": "unless-stopped", "command": command,
               "volumes": volumes, "environment": {"HOME": "/tmp"}}
    if artifact is None:
        service["environment"]["PROOFMESH_CONTAINER_READINESS"] = "1"
        service["healthcheck"] = {
            "test": ["CMD", "python3", "-c", "import os,time; assert time.time()-os.stat('/tmp/proofmesh-heartbeat').st_mtime < 120"],
            "interval": "5s", "timeout": "3s", "start_period": "180s", "retries": 3,
        }
    service["cap_drop"] = ["ALL"]
    service["security_opt"] = ["no-new-privileges:true"]
    if artifact is not None:
        volumes.append(mount(artifact, "/run/proofmesh/worker.pyz"))
        service["entrypoint"] = ["python3", "-I", "/run/proofmesh/worker.pyz"]
    temp = directory / "compose.next.json"
    document = {"name": project, "services": {"verifier": service},
                "volumes": {"identity": {"name": project + "_identity", "external": True}}}
    temp.write_text(json.dumps(document), encoding="utf-8")
    # Docker Desktop and rootless Linux do not preserve POSIX permissions on all
    # host bind mounts. Initialize the private token as the image's unprivileged
    # user; only the bootstrap container mounts this volume read-write.
    identity = project + "_identity"
    write_token = ("import os, sys, tempfile; "
                   "fd, path = tempfile.mkstemp(dir='/var/lib/proofmesh-device'); "
                   "f = os.fdopen(fd, 'wb'); f.write(sys.stdin.buffer.read()); f.close(); "
                   "os.replace(path, '/var/lib/proofmesh-device/token')")
    subprocess.run(["docker", "run", "--rm", "-i", "--network", "none", "--mount",
                    f"type=volume,src={identity},dst=/var/lib/proofmesh-device",
                    "--entrypoint", "python3", image, "-c", write_token],
                   input=token_path.read_bytes(), check=True)
    try:
        compose(temp, "up", "-d", "--force-recreate", "--wait", "--wait-timeout", "210")
        temp.replace(file)
    except (OSError, subprocess.CalledProcessError) as exc:
        if file.exists():
            compose(file, "up", "-d", "--force-recreate", "--wait", "--wait-timeout", "210")
            raise ValueError("Verifier update failed; the previous Compose service was restored") from exc
        compose(temp, "down")
        raise ValueError("Verifier did not start or the Host did not acknowledge its heartbeat; "
                         "check the team URL, network and device role before retrying") from exc
    finally:
        temp.unlink(missing_ok=True)
    return file


def status(file):
    try:
        result = compose(file, "ps", "--status", "running", "-q", "verifier",
                         capture_output=True, text=True)
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return "running" if result.stdout.strip() else "stopped"


def host_status(entry):
    """Report the Host's own probe result for this device, never pool-wide capacity."""
    from .provider import Connection

    scope = "仅本人草稿" if entry["role"] == "draft_verifier" else "团队 L1 · 等待 Host 准入"
    try:
        worker_id = json.loads(Path(entry["compose_file"]).read_text(encoding="utf-8"))["name"]
        token = Path(entry["token_file"]).read_text(encoding="utf-8").strip()
        snapshot = Connection(entry["host"], token).request("/api/verifiers")
        worker = next((row for row in snapshot.get("workers", []) if row.get("worker_id") == worker_id), None)
        if worker is None:
            return scope + " · Host 尚未列出本设备"
        if worker.get("status") != "ONLINE":
            return scope + " · Host 未报告在线"
        probe = (worker.get("capability_health") or {}).get("L1_MATHLIB", "等待自检")
        if entry["role"] == "trusted_verifier" and worker.get("trusted") and probe == "HEALTHY":
            scope = "团队 L1 · Host 已确认可信身份和 Mathlib 自检"
        return f"{scope} · Mathlib: {probe} · Host 累计完成 {worker.get('jobs_completed', 0)} 项"
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return scope + " · Host 状态暂不可读"
