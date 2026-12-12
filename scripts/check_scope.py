"""Count all tracked package sources, including installers, against 2849eef."""
import subprocess

paths = subprocess.check_output(["git", "ls-tree", "-r", "--name-only", "-z", "HEAD", "--", "proofmesh_client/"]).decode().split("\0")
sources = [name for name in paths if name]
lines = sum(len(subprocess.check_output(["git", "show", "HEAD:" + name]).splitlines()) for name in sources)
print(f"{len(sources)} files, {lines} lines, {1 - lines / 6256:.2%} reduction")
if not sources or lines > 1251:
    raise SystemExit("v3 package must shrink by at least 80%")
