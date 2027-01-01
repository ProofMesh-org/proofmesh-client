"""Report tracked client size and check runtime boundaries without importing the client."""

import argparse
import ast
from pathlib import Path
import subprocess
import sys
import tomllib

PACKAGE = "proofmesh_client"
DIRECTORIES = (PACKAGE, "proofmesh_build", "scripts", "tests")
BASELINE_LINES = 6256  # All package assets at 2849eef, for comparison only.
COMMANDS = {"mcp", "login", "doctor", "api"}
# Only the cache command may declare these two actions, never as top-level commands.
CACHE_COMMANDS = {"cli.py": {"olean"}, "olean/__init__.py": {"list", "pull"}}
INSTALLERS = {"installers/compose.yml", "installers/install.sh", "installers/install.ps1"}
DOCKER_MODULES = {"verifier_docker.py", "verifier_installer.py"}


def tracked_files(head):
    """Read the same snapshot for both measurement and boundary checks."""
    paths = (*DIRECTORIES, "pyproject.toml")
    listing = ["ls-tree", "-r", "-z", "HEAD"] if head else ["ls-files", "-z", "--stage"]
    entries = subprocess.check_output(["git", *listing, "--", *paths])
    for entry in entries.split(b"\0"):
        if not entry:
            continue
        metadata, name = entry.split(b"\t", 1)
        mode, _, stage_or_oid = metadata.split()
        path = Path(name.decode())
        if not mode.startswith(b"100") or (not head and path.is_symlink()):
            raise ValueError(f"expected a regular file: {path}")
        if head:
            data = subprocess.check_output(["git", "cat-file", "blob", stage_or_oid])
        else:
            if stage_or_oid != b"0":
                raise ValueError(f"unmerged file: {path}")
            data = path.read_bytes()
        yield path.as_posix(), data


def check_call(node, name, aliases, allowed):
    """Check direct calls, including common import aliases."""
    target = node.func
    if isinstance(target, ast.Name):
        function = aliases.get(target.id, target.id)
    elif isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name):
        module = aliases.get(target.value.id, target.value.id)
        function = f"{module}.{target.attr}"
    else:
        return

    first = node.args[0] if node.args else None
    value = first.value if isinstance(first, ast.Constant) else None
    if function in {"__import__", "importlib.import_module"}:
        if not isinstance(value, str) or value.split(".")[0] not in allowed:
            yield f"unreviewed dynamic import {value!r}"
    if function.endswith(".add_parser"):
        if (value not in COMMANDS and value not in CACHE_COMMANDS.get(name, ())) or any(
            k.arg == "aliases" for k in node.keywords
        ):
            yield "unreviewed CLI command"
    if function.endswith(".add_argument") and any(
        isinstance(arg, ast.Constant) and arg.value == "--db" for arg in node.args
    ):
        yield "--db mode is forbidden"
    if function in {"os.system", "os.popen", "subprocess.Popen"} or (
        function in {"subprocess.run", "subprocess.call", "subprocess.check_call", "subprocess.check_output"}
        and name not in DOCKER_MODULES
    ):
        yield "unreviewed process execution outside Verifier installer"


def check_module(name, data):
    """Inspect lazy and conditional imports as well as the CLI and Docker call sites."""
    allowed = sys.stdlib_module_names - {"sqlite3", "_sqlite3"} | {PACKAGE}
    package_depth = len(Path(name).parts)
    if name == "bundle.py":  # Build entry point, excluded from client.pyz.
        allowed |= {"proofmesh_build"}
    tree = ast.parse(data, filename=name)
    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    aliases[alias.asname] = alias.name
                if alias.name.split(".")[0] not in allowed:
                    yield f"line {node.lineno}: forbidden import {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            if node.level > package_depth:
                yield f"line {node.lineno}: import outside client package"
            elif not node.level:
                if node.module.split(".")[0] not in allowed:
                    yield f"line {node.lineno}: forbidden import {node.module}"
                for alias in node.names:
                    aliases[alias.asname or alias.name] = f"{node.module}.{alias.name}"
                    if node.module == "subprocess" and alias.name in {"*", "Popen"}:
                        yield f"line {node.lineno}: process execution outside Verifier installer"

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            for error in check_call(node, name, aliases, allowed):
                yield f"line {node.lineno}: {error}"


def check_file(path, data):
    if path == "pyproject.toml":
        project = tomllib.loads(data.decode())["project"]
        if project.get("dependencies") or "dependencies" in project.get("dynamic", []):
            yield "third-party runtime dependencies are forbidden"
    elif path.startswith(PACKAGE + "/"):
        name = path.removeprefix(PACKAGE + "/")
        if name in INSTALLERS:
            return
        if name.startswith("installers/") or not name.endswith(".py") or Path(name).name in {"worker.py", "pm_worker.py"}:
            yield "unexpected client asset or Worker code"
        else:
            yield from check_module(name, data)


def report(head):
    rows = []
    failures = []
    totals = {directory: [] for directory in DIRECTORIES}
    for path, data in tracked_files(head):
        errors = list(check_file(path, data))
        failures.extend(f"{path}: {error}" for error in errors)
        count = len(data.splitlines())
        directory = path.split("/")[0]
        if directory in totals:
            totals[directory].append(count)
        if directory == PACKAGE or path == "pyproject.toml":
            status = "FAIL" if errors else "OK"
            rows.append(f"| `{path}` | {count} | {status} |")

    package = totals[PACKAGE]
    lines = sum(package)
    if not lines:
        raise ValueError("no tracked package files or lines")
    source = "HEAD" if head else "worktree"
    print(f"### Client scale [{source}]")
    print(f"\n{len(package)} files, {lines} lines, delta {lines - BASELINE_LINES:+d} "
          f"from {BASELINE_LINES} lines (2849eef). Physical lines are informational only.\n")
    print("| Directory | Files | Lines |\n| --- | ---: | ---: |")
    for directory, counts in totals.items():
        print(f"| `{directory}/` | {len(counts)} | {sum(counts)} |")
    print("\n| Module or asset | Lines | Boundary checks |\n| --- | ---: | --- |")
    print("\n".join(rows))
    return failures


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--head", action="store_true", help="read committed HEAD blobs")
    args = parser.parse_args(argv)
    try:
        failures = report(args.head)
    except (OSError, subprocess.CalledProcessError, SyntaxError, ValueError, KeyError) as exc:
        failures = [str(exc)]
    for failure in failures:
        print(f"Scope check failed: {failure}", file=sys.stderr)
    return int(bool(failures))


if __name__ == "__main__":
    sys.exit(main())
