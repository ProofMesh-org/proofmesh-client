"""Optional, offline Lean 4.36 checks for single-olean-v1 and existing Lake caches."""

import os
import subprocess

import pytest

from test_olean import MODULE, cache, shard


LEAN = os.getenv("PM_TEST_LEAN")
pytestmark = pytest.mark.skipif(not LEAN, reason="set PM_TEST_LEAN to the Lean 4.36 binary")


@pytest.fixture(scope="module")
def compiled(tmp_path_factory):
    """Build two incompatible versions of the same module away from every consumer."""
    def build(source):
        project = tmp_path_factory.mktemp("producer")
        (project / "Lesson").mkdir()
        (project / "Lesson/A.lean").write_bytes(source)
        subprocess.run([LEAN, "-o", MODULE, "Lesson/A.lean"], cwd=project, check=True, timeout=60)
        return {f.relative_to(project).as_posix(): f.read_bytes()
                for f in (project / "Lesson").iterdir() if f.suffix != ".lean"}

    legacy = build(b"def lessonValue : Nat := 42\n")
    modern = build(b"module\npublic def lessonValue : Nat := 7\n")
    assert set(legacy) == {MODULE}
    assert {MODULE, MODULE + ".server", MODULE + ".private"} <= modern.keys()
    return legacy[MODULE], modern


def check_import(workspace, lib, value):
    assert not (lib / "Lesson/A.lean").exists()
    (workspace / "Use.lean").write_bytes(f"import Lesson.A\nexample : lessonValue = {value} := by rfl\n".encode())
    return subprocess.run([LEAN, "Use.lean"], cwd=workspace, timeout=60, capture_output=True,
                          env={**os.environ, "LEAN_PATH": str(lib)})


def test_legacy_pull_imports_without_source(cache, compiled):
    legacy, _ = compiled
    cache.files(shard((MODULE, legacy)), modules={MODULE: legacy})
    assert cache.pull() == 0
    assert check_import(cache.root, cache.lean, 42).returncode == 0


def test_old_unmarked_module_is_incomplete_and_rejected(cache, compiled, capsys):
    _, modern = compiled
    # Simulate a v1 exporter that kept only the main file of a multipart module.
    partial = cache.root / "partial"
    (partial / "Lesson").mkdir(parents=True)
    (partial / MODULE).write_bytes(modern[MODULE])
    result = check_import(cache.root, partial, 7)
    assert result.returncode and b"A.olean.server" in result.stdout + result.stderr
    cache.files(shard((MODULE, modern[MODULE])), modules={MODULE: modern[MODULE]}, layout=None)
    assert cache.pull() == 1
    assert "single-olean-v1" in capsys.readouterr().err
    assert not cache.lean.exists()


def test_legacy_pull_preserves_existing_module_family(cache, compiled, capsys):
    legacy, modern = compiled
    (cache.lean / "Lesson").mkdir(parents=True)
    for name, data in modern.items():
        (cache.lean / name).write_bytes(data)
    assert check_import(cache.root, cache.lean, 7).returncode == 0
    cache.files(shard((MODULE, legacy)), modules={MODULE: legacy})
    assert cache.pull() == 1
    assert "配套产物" in capsys.readouterr().err
    assert {p.relative_to(cache.lean).as_posix(): p.read_bytes()
            for p in cache.lean.rglob("*") if p.is_file()} == modern
    assert check_import(cache.root, cache.lean, 7).returncode == 0
