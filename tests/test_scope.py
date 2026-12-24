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


def run_scope(root):
    return subprocess.run(
        [sys.executable, check_scope.__file__], cwd=root, capture_output=True, text=True
    )


def test_counts_all_head_blobs_including_assets(repo):
    package = repo / "proofmesh_client"
    installers = package / "installers"
    installers.mkdir()
    (package / "a.py").write_bytes(b"one\r\n\r\nthree")
    (installers / "install.sh").write_bytes(b"#!/bin/sh\n# line\n")
    (installers / "compose.yml").write_bytes(b"services:\n")
    (repo / "outside.py").write_bytes(b"ignored\n" * 20)
    commit(repo)
    # Both staged and unstaged changes must leave the HEAD measurement intact.
    (package / "a.py").write_bytes(b"changed\n" * 50)
    git(repo, "add", "proofmesh_client/a.py")
    (installers / "install.sh").write_bytes(b"uncommitted\n" * 50)
    (package / "untracked.py").write_bytes(b"untracked\n")
    result = run_scope(repo)
    assert result.returncode == 0
    assert "3 files, 6 lines, delta -6250" in result.stdout
    assert not result.stderr


@pytest.mark.parametrize(
    "lines, delta, warning", [(1800, "-4456", False), (1801, "-4455", True), (6257, "+1", True)]
)
def test_warning_is_informational_and_delta_is_signed(repo, lines, delta, warning):
    (repo / "proofmesh_client/a.py").write_bytes(b"# comment\n" * lines)
    commit(repo)
    result = run_scope(repo)
    assert result.returncode == 0
    assert f"delta {delta} " in result.stdout
    assert ("Warning" in result.stdout) == warning
    assert not result.stderr


@pytest.mark.parametrize("empty_blob", [False, True])
def test_empty_scope_fails(repo, empty_blob):
    if empty_blob:
        (repo / "proofmesh_client/empty.py").write_bytes(b"")
    commit(repo)
    result = run_scope(repo)
    assert result.returncode != 0
    assert "no tracked package files or lines" in result.stderr


def test_missing_head_fails(repo):
    result = run_scope(repo)
    assert result.returncode != 0
    assert "Scope check failed" in result.stderr


def test_blob_read_failure_fails(monkeypatch, capsys):
    def failing_git(*args):
        if args[0] == "ls-tree":
            return b"100644 blob abc123\tproofmesh_client/a.py\0"
        raise subprocess.CalledProcessError(1, ["git", *args])

    monkeypatch.setattr(check_scope, "git_output", failing_git)
    assert check_scope.main() == 1
    assert "Scope check failed" in capsys.readouterr().err
