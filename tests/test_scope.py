import subprocess
from pathlib import Path

import pytest

from scripts import check_scope


def git(*args):
    subprocess.run(["git", *args], check=True, capture_output=True)


@pytest.fixture
def package(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    git("init", "-q")
    root = Path("proofmesh_client")
    root.mkdir()
    return root


def test_advisory_scale_includes_assets_and_distinguishes_head(package, capsys):
    module = package / "login.py"
    module.write_bytes(b"import sys\r\n\r\n# comment")
    assets = package / "installers"
    assets.mkdir()
    (assets / "compose.yml").write_bytes(b"services:\n")
    (assets / "install.sh").write_bytes(b"#!/bin/sh\n")
    git("add", ".")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "base")

    module.write_bytes(b"# extra comment\n\n" * 4000 + b"import sys\n")
    assert check_scope.main([]) == 0
    report = capsys.readouterr().out
    assert "3 files, 8003 lines, delta +1747" in report
    assert "| `proofmesh_client/` | 3 | 8003 |" in report
    assert "| `proofmesh_client/login.py` | 8001 | OK |" in report
    assert "| `proofmesh_client/installers/compose.yml` | 1 | OK |" in report
    assert check_scope.main(["--head"]) == 0
    assert "3 files, 5 lines, delta -6251" in capsys.readouterr().out


@pytest.mark.parametrize("source, error", [
    ("def lazy():\n    import os, proofmesh.engine as engine", "forbidden import proofmesh.engine"),
    ("if False:\n    from requests import get", "forbidden import requests"),
    ("import proofmesh_build", "forbidden import proofmesh_build"),
    ("from .. import engine", "outside client package"),
    ("import sqlite3", "forbidden import sqlite3"),
    ("commands.add_parser('worker')", "unreviewed CLI command"),
    ("commands.add_parser('pull')", "unreviewed CLI command"),
    ("commands.add_parser('olean')", "unreviewed CLI command"),
    ("parser.add_argument('--db')", "--db mode"),
    ("import subprocess as sp\nsp.run(['docker', 'info'])", "outside Verifier installer"),
    ("from subprocess import Popen", "outside Verifier installer"),
    ("from importlib import import_module as load\nload('proofmesh')", "dynamic import"),
    ("if (", "never closed"),
])
def test_rejects_boundary_violations_without_executing_code(package, capsys, source, error):
    (package / "bad.py").write_text(source, encoding="utf-8")
    git("add", ".")
    assert check_scope.main([]) == 1
    assert error in capsys.readouterr().err


def test_accepts_nested_client_package(package, capsys):
    nested = package / "nested"
    nested.mkdir()
    (package / "__init__.py").write_text("version = 1\n")
    (nested / "__init__.py").write_text("from .module import version\n")
    module = nested / "module.py"
    module.write_text("from .. import version\n")
    git("add", ".")
    assert check_scope.main([]) == 0
    capsys.readouterr()
    module.write_text("from ... import engine\n")
    assert check_scope.main([]) == 1
    assert "outside client package" in capsys.readouterr().err


def test_rejects_worker_and_declared_dependencies_together(package, capsys):
    (package / "installers").mkdir()
    (package / "installers/pm-worker").write_bytes(b"binary")
    Path("pyproject.toml").write_text('[project]\ndependencies = ["requests"]\n')
    git("add", ".")
    assert check_scope.main([]) == 1
    result = capsys.readouterr()
    assert "pm-worker" in result.err
    assert "runtime dependencies" in result.err
    assert "| FAIL |" in result.out


def test_empty_package_and_missing_tracked_file_fail(package, capsys):
    path = package / "empty.py"
    path.touch()
    git("add", ".")
    assert check_scope.main([]) == 1
    assert "no tracked package files or lines" in capsys.readouterr().err
    path.unlink()
    assert check_scope.main([]) == 1
    assert "empty.py" in capsys.readouterr().err
