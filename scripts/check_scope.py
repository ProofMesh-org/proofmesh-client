"""Count all tracked package sources, including installers, against 2849eef."""
import subprocess

MAX_LINES = 1800  # Budget covers stdlib transport, network preflight & proxy fallback.
paths = subprocess.check_output(["git", "ls-tree", "-r", "--name-only", "-z", "HEAD", "--", "proofmesh_client/"]).decode().split("\0")
sources = [name for name in paths if name]
lines = sum(len(subprocess.check_output(["git", "show", "HEAD:" + name]).splitlines()) for name in sources)
print(f"{len(sources)} files, {lines} lines, {1 - lines / 6256:.2%} reduction (limit {MAX_LINES})")
if not sources or lines > MAX_LINES:
    raise SystemExit(f"client package exceeds {MAX_LINES}-line scope budget ({lines})")
