"""Standalone Docker verifier installer. Includes the Client runtime for clean machines."""
import argparse
import sys

from proofmesh_client import __version__, components, docker_worker
from proofmesh_client.validation import validate_host_url
from proofmesh_client.client_setup import main

if __name__ == "__main__":
    if sys.platform == "win32":
        for stream in (sys.stdout, sys.stderr):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Install the standalone ProofMesh Docker verifier")
    parser.add_argument("host")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--status", action="store_true", help="read this team's Docker verifier status")
    parser.add_argument("--worker-role", choices=("auto", "draft_verifier", "trusted_verifier"), default="auto")
    args = parser.parse_args()
    if args.status:
        validate_host_url(args.host, secure_for="Verifier status")
        workers = [w for w in components.load()["workers"]
                   if w.get("compose_file") and w["host"] == args.host.rstrip("/")]
        for worker in workers:
            print(worker["name"], docker_worker.host_status(worker))
        if not workers:
            print("此团队尚未安装 Docker Verifier。")
        raise SystemExit(0 if workers else 1)
    command = ["install", args.host, "--role", "verifier", "--verifier-mode", "docker",
               "--worker-role", args.worker_role]
    if not sys.stdin.isatty():
        command.append("--yes")
    if args.dry_run:
        command.append("--dry-run")
    raise SystemExit(main(command))
