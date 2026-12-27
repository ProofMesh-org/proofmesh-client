import subprocess
import sys

import pytest

from scripts import check_scope


def git(root, *args):
    return subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True
    )


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.name", "Scope Test")
    git(tmp_path, "config", "user.email", "scope@example.invalid")
    git(tmp_path, "config", "core.autocrlf", "false")
    (tmp_path / "proofmesh_client").mkdir()
    return tmp_path


def commit(root):
    git(root, "add", "-A")
    git(root, "commit", "-qm", "fixture", "--allow-empty")


def run_scope(root, *extra_args):
    return subprocess.run(
        [sys.executable, check_scope.__file__, *extra_args],
        cwd=root,
        capture_output=True,
        text=True,
    )


def write_chunked(directory, total_lines, *, chunk=500, prefix="mod"):
    directory.mkdir(parents=True, exist_ok=True)
    remaining = total_lines
    idx = 0
    while remaining > 0:
        n = min(remaining, chunk)
        (directory / f"{prefix}_{idx}.py").write_bytes(b"# line\n" * n)
        remaining -= n
        idx += 1


def test_worktree_counts_tracked_edits_and_assets_while_ignoring_untracked(repo):
    package = repo / "proofmesh_client"
    installers = package / "installers"
    installers.mkdir()
    (package / "a.py").write_bytes(b"one\r\n\r\nthree")
    (installers / "install.sh").write_bytes(b"#!/bin/sh\n# line\n")
    (installers / "compose.yml").write_bytes(b"services:\n")
    (repo / "outside.py").write_bytes(b"ignored\n" * 20)
    commit(repo)

    # Uncommitted edits to tracked files and newly staged files are measured in worktree mode.
    (package / "a.py").write_bytes(b"changed\n" * 10)
    (package / "staged.py").write_bytes(b"staged\n" * 4)
    git(repo, "add", "proofmesh_client/staged.py")
    (package / "untracked.py").write_bytes(b"untracked\n" * 50)

    worktree = run_scope(repo)
    assert worktree.returncode == 0
    assert "4 files, 17 lines, delta -6239" in worktree.stdout
    assert "[worktree]" in worktree.stdout
    assert "| `proofmesh_client/` | 4 | 17 |" in worktree.stdout
    assert not worktree.stderr

    # --head preserves committed HEAD blob counts regardless of working-tree changes.
    head = run_scope(repo, "--head")
    assert head.returncode == 0
    assert "3 files, 6 lines, delta -6250" in head.stdout
    assert "[HEAD]" in head.stdout
    assert not head.stderr


def test_package_budget_is_hard_fail_and_delta_is_signed(repo):
    cap = check_scope.BUDGETS["proofmesh_client/"]
    package = repo / "proofmesh_client"
    write_chunked(package, cap, chunk=500)
    commit(repo)

    at_cap = run_scope(repo)
    assert at_cap.returncode == 0
    assert f"delta {cap - check_scope.BASELINE_LINES:+d} " in at_cap.stdout
    assert not at_cap.stderr

    # Adding 1 line in the working tree immediately hard-fails without needing a commit.
    (package / "extra.py").write_bytes(b"# over\n")
    git(repo, "add", "proofmesh_client/extra.py")
    over_cap = run_scope(repo)
    assert over_cap.returncode == 1
    assert f"delta {cap + 1 - check_scope.BASELINE_LINES:+d} " in over_cap.stdout
    assert "| `proofmesh_client/` |" in over_cap.stdout
    assert "FAIL" in over_cap.stdout
    assert "proofmesh_client/ has" in over_cap.stderr
    assert f"cap {cap}, over by 1" in over_cap.stderr

    # Positive delta above 2849eef baseline also formats signed '+' and hard-fails.
    write_chunked(package, check_scope.BASELINE_LINES + 1 - (cap + 1), chunk=500, prefix="pos")
    commit(repo)
    positive = run_scope(repo)
    assert positive.returncode == 1
    assert "delta +1 " in positive.stdout


@pytest.mark.parametrize("directory", ["proofmesh_build/", "scripts/", "tests/"])
def test_non_package_directory_budgets_hard_fail(repo, directory):
    (repo / "proofmesh_client/a.py").write_bytes(b"ok = True\n")
    cap = check_scope.BUDGETS[directory]
    target_dir = repo / directory.rstrip("/")
    target_dir.mkdir(parents=True, exist_ok=True)
    # Single large file in non-package dirs must NOT trigger MAX_PACKAGE_FILE_LINES.
    (target_dir / "big.py").write_bytes(b"# line\n" * cap)
    commit(repo)

    at_cap = run_scope(repo)
    assert at_cap.returncode == 0
    assert not at_cap.stderr

    (target_dir / "big.py").write_bytes(b"# line\n" * (cap + 1))
    over_cap = run_scope(repo)
    assert over_cap.returncode == 1
    assert f"{directory} has {cap + 1} lines (cap {cap}, over by 1)" in over_cap.stderr


def test_package_per_file_cap_hard_fails(repo):
    cap = check_scope.MAX_PACKAGE_FILE_LINES
    target = repo / "proofmesh_client/single.py"
    target.write_bytes(b"# line\n" * cap)
    commit(repo)

    at_cap = run_scope(repo)
    assert at_cap.returncode == 0
    assert f"({cap}/{cap} lines, OK)" in at_cap.stdout
    assert not at_cap.stderr

    target.write_bytes(b"# line\n" * (cap + 1))
    over_cap = run_scope(repo)
    assert over_cap.returncode == 1
    assert f"({cap + 1}/{cap} lines, FAIL)" in over_cap.stdout
    assert f"proofmesh_client/single.py has {cap + 1} lines (max {cap}, over by 1)" in over_cap.stderr


@pytest.mark.parametrize("empty_blob", [False, True])
def test_empty_scope_fails(repo, empty_blob):
    if empty_blob:
        (repo / "proofmesh_client/empty.py").write_bytes(b"")
    commit(repo)
    for args in ((), ("--head",)):
        result = run_scope(repo, *args)
        assert result.returncode == 1
        assert "no tracked package files or lines" in result.stderr


def test_missing_head_fails(repo):
    result = run_scope(repo, "--head")
    assert result.returncode == 1
    assert "Scope check failed" in result.stderr


def test_missing_worktree_file_fails(repo):
    target = repo / "proofmesh_client/a.py"
    target.write_bytes(b"ok = True\n")
    commit(repo)
    target.unlink()
    result = run_scope(repo)
    assert result.returncode == 1
    assert "Scope check failed" in result.stderr


def test_multiple_breaches_are_all_reported(repo):
    (repo / "proofmesh_client/big.py").write_bytes(
        b"# line\n" * (check_scope.MAX_PACKAGE_FILE_LINES + 2)
    )
    scripts_dir = repo / "scripts"
    scripts_dir.mkdir()
    (scripts_dir / "tool.py").write_bytes(
        b"# line\n" * (check_scope.BUDGETS["scripts/"] + 3)
    )
    commit(repo)
    result = run_scope(repo)
    assert result.returncode == 1
    assert "proofmesh_client/big.py has" in result.stderr
    assert "scripts/ has" in result.stderr


def test_blob_read_failure_fails(monkeypatch, capsys):
    def failing_git(*args):
        if args[0] == "ls-tree":
            return b"100644 blob abc123\tproofmesh_client/a.py\0"
        raise subprocess.CalledProcessError(1, ["git", *args])

    monkeypatch.setattr(check_scope, "git_output", failing_git)
    assert check_scope.main(["--head"]) == 1
    assert "Scope check failed" in capsys.readouterr().err
