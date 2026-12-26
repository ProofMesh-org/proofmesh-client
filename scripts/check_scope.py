"""Enforce tracked line-count ratchets across proofmesh-client directories."""

import argparse
import os
from pathlib import Path
import subprocess
import sys

BASELINE_LINES = 6256
PACKAGE_DIR = "proofmesh_client/"
# Hard-fail ratchets calibrated strictly to post-Wave-2/4/5 + PR #69 actual LOC.
# Lower these caps as code shrinks; never raise without explicit review.
BUDGETS: dict[str, int] = {
    "proofmesh_client/": 3200,   # calibrated for doctor/404/UTF-8/auto-proxy/upgrade fixes: 3,193
    "proofmesh_build/": 130,     # post-Wave-2/4 actual: 116
    "scripts/": 680,             # post-Wave-4/5 actual: 676
    "tests/": 5580,              # calibrated for #82/#83 install/auth/proxy/retry regression tests: 5,574
}
MAX_PACKAGE_FILE_LINES = 570     # post-Wave-2/4 + PR #69 max: stdio.py (570L)


def git_output(*args: str) -> bytes:
    return subprocess.check_output(["git", *args], stderr=subprocess.PIPE)


def measure_directory(
    directory: str, *, use_head: bool = False, repo_root: Path | None = None
) -> list[tuple[str, int]]:
    entries: list[tuple[str, int]] = []
    if use_head:
        tree = git_output("ls-tree", "-r", "-z", "HEAD", "--", directory)
        for entry in tree.split(b"\0"):
            if not entry:
                continue
            metadata, raw_path = entry.split(b"\t", 1)
            _mode, kind, oid = metadata.split()
            if kind != b"blob":
                continue
            blob = git_output("cat-file", "blob", oid.decode("ascii"))
            entries.append((raw_path.decode("utf-8"), len(blob.splitlines())))
        return entries

    if repo_root is None:
        repo_root = Path(git_output("rev-parse", "--show-toplevel").decode("utf-8").strip())
    listing = git_output("ls-files", "-s", "-z", "--", directory)
    seen: set[str] = set()
    for entry in listing.split(b"\0"):
        if not entry:
            continue
        metadata, raw_path = entry.split(b"\t", 1)
        mode = metadata.split()[0]
        if mode == b"160000":
            continue
        rel_path = raw_path.decode("utf-8")
        if rel_path in seen:
            continue
        seen.add(rel_path)
        file_path = repo_root.joinpath(*rel_path.split("/"))
        if mode == b"120000" and file_path.is_symlink():
            data = os.readlink(file_path).encode("utf-8")
        else:
            data = file_path.read_bytes()
        entries.append((rel_path, len(data.splitlines())))
    return entries


def measure_scope(*, use_head: bool = False) -> dict[str, list[tuple[str, int]]]:
    repo_root = None
    if not use_head:
        repo_root = Path(git_output("rev-parse", "--show-toplevel").decode("utf-8").strip())
    return {
        directory: measure_directory(directory, use_head=use_head, repo_root=repo_root)
        for directory in BUDGETS
    }


def evaluate_scope(measurements: dict[str, list[tuple[str, int]]]) -> list[str]:
    failures: list[str] = []
    for directory, cap in BUDGETS.items():
        lines = sum(count for _, count in measurements.get(directory, ()))
        if lines > cap:
            failures.append(
                f"{directory} has {lines} lines (cap {cap}, over by {lines - cap})"
            )
    for path, count in measurements.get(PACKAGE_DIR, ()):
        if count > MAX_PACKAGE_FILE_LINES:
            failures.append(
                f"{path} has {count} lines (max {MAX_PACKAGE_FILE_LINES}, "
                f"over by {count - MAX_PACKAGE_FILE_LINES})"
            )
    return failures


def format_report(
    measurements: dict[str, list[tuple[str, int]]],
    *,
    use_head: bool = False,
    failures: list[str] | None = None,
) -> str:
    pkg_entries = measurements[PACKAGE_DIR]
    pkg_files = len(pkg_entries)
    pkg_lines = sum(count for _, count in pkg_entries)
    delta = pkg_lines - BASELINE_LINES
    source = "HEAD" if use_head else "worktree"
    lines = [
        f"{pkg_files} files, {pkg_lines} lines, delta {delta:+d} "
        f"from {BASELINE_LINES} lines (2849eef) [{source}]",
        "",
        "| Directory | Files | Lines | Cap | Headroom | Status |",
        "| --- | ---: | ---: | ---: | ---: | --- |",
    ]
    total_files = 0
    total_lines = 0
    total_cap = 0
    for directory, cap in BUDGETS.items():
        entries = measurements.get(directory, [])
        dir_files = len(entries)
        dir_lines = sum(count for _, count in entries)
        headroom = cap - dir_lines
        status = "OK" if dir_lines <= cap else "FAIL"
        total_files += dir_files
        total_lines += dir_lines
        total_cap += cap
        lines.append(
            f"| `{directory}` | {dir_files} | {dir_lines} | {cap} | {headroom:+d} | {status} |"
        )
    total_headroom = total_cap - total_lines
    breaches = evaluate_scope(measurements) if failures is None else failures
    overall = "OK" if not breaches else "FAIL"
    lines.append(
        f"| **Total** | **{total_files}** | **{total_lines}** | **{total_cap}** "
        f"| **{total_headroom:+d}** | **{overall}** |"
    )
    max_path, max_lines = max(pkg_entries, key=lambda item: (item[1], item[0]))
    file_status = "OK" if max_lines <= MAX_PACKAGE_FILE_LINES else "FAIL"
    lines.append("")
    lines.append(
        f"Max package file: `{max_path}` ({max_lines}/{MAX_PACKAGE_FILE_LINES} lines, {file_status})"
    )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--head",
        action="store_true",
        help="measure committed HEAD git blobs instead of tracked working-tree files",
    )
    args = parser.parse_args(argv)
    try:
        measurements = measure_scope(use_head=args.head)
    except (OSError, subprocess.CalledProcessError, ValueError) as exc:
        print(f"Scope check failed: {exc}", file=sys.stderr)
        return 1

    pkg_entries = measurements.get(PACKAGE_DIR, [])
    pkg_files = len(pkg_entries)
    pkg_lines = sum(count for _, count in pkg_entries)
    if not pkg_files or not pkg_lines:
        print("Scope check failed: no tracked package files or lines", file=sys.stderr)
        return 1

    failures = evaluate_scope(measurements)
    print(format_report(measurements, use_head=args.head, failures=failures))
    if failures:
        for msg in failures:
            print(f"Scope check failed: {msg}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
