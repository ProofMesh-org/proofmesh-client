"""Standalone Docker verifier installer. Includes the Client runtime for clean machines."""
import argparse
import sys

from proofmesh_client import __version__
from proofmesh_client.client_setup import main

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Install the standalone ProofMesh Docker verifier")
    parser.add_argument("host")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--worker-role", choices=("auto", "draft_verifier", "trusted_verifier"), default="auto")
    args = parser.parse_args()
    command = ["install", args.host, "--role", "verifier", "--verifier-mode", "docker",
               "--worker-role", args.worker_role]
    if not sys.stdin.isatty():
        command.append("--yes")
    if args.dry_run:
        command.append("--dry-run")
    raise SystemExit(main(command))
