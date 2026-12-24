"""Count tracked package blobs at HEAD against the 2849eef baseline."""

import subprocess
import sys

BASELINE_LINES = 6256
WARNING_LINES = 1800


def git_output(*args: str) -> bytes:
    return subprocess.check_output(["git", *args], stderr=subprocess.PIPE)


def measure_scope() -> tuple[int, int]:
    tree = git_output("ls-tree", "-r", "-z", "HEAD", "--", "proofmesh_client/")
    files = 0
    lines = 0
    for entry in tree.split(b"\0"):
        if not entry:
            continue
        metadata, _path = entry.split(b"\t", 1)
        _mode, kind, oid = metadata.split()
        if kind != b"blob":
            continue
        blob = git_output("cat-file", "blob", oid.decode("ascii"))
        files += 1
        lines += len(blob.splitlines())
    return files, lines


def main() -> int:
    try:
        files, lines = measure_scope()
    except (OSError, subprocess.CalledProcessError, ValueError) as exc:
        print(f"Scope check failed: {exc}", file=sys.stderr)
        return 1
    if not files or not lines:
        print("Scope check failed: no tracked package files or lines", file=sys.stderr)
        return 1

    delta = lines - BASELINE_LINES
    print(f"{files} files, {lines} lines, delta {delta:+d} "
          f"from {BASELINE_LINES} lines (2849eef)")
    if lines > WARNING_LINES:
        print(f"Warning: package exceeds {WARNING_LINES} lines", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
