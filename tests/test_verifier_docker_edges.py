"""Docker CLI contracts exercised without a daemon or a shell."""

import json
import subprocess
from unittest.mock import Mock

import pytest

from proofmesh_client import verifier_docker as docker


@pytest.fixture
def run(monkeypatch):
    run = Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
    monkeypatch.setattr(docker.subprocess, "run", run)
    return run


def test_compose_up_preserves_file_order_and_does_not_mutate_base(tmp_path):
    base = tmp_path / "base file.yml"
    override = tmp_path / "$HOME's override.yml"
    dc = docker._compose_cmd("demo", [base, override])
    expected = ["docker", "compose", "-p", "demo", "-f", str(base), "-f", str(override)]
    assert docker._up_cmd(dc) == expected + [
        "up", "-d", "--force-recreate", "--remove-orphans", "--wait",
        "--wait-timeout", str(docker.WAIT_READY_SECS),
    ]
    assert dc == expected


def test_bind_probe_keeps_path_literal_in_one_read_only_mount(run, tmp_path):
    path = tmp_path / "用户 dir" / "it's $HOME;$(echo test).token"
    assert docker._can_bind_secret("image", path) is True
    run.assert_called_once_with(
        [
            "docker", "run", "--rm", "--network=none", "--cap-drop=ALL",
            "--security-opt=no-new-privileges:true", "--mount",
            f"type=bind,source={path},target=/run/secrets/draft_pat,readonly",
            "--entrypoint", "/bin/sh", "image", "-c", "test -r /run/secrets/draft_pat",
        ],
        env=None, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30,
    )


def test_volume_snapshot_round_trips_binary_secret_via_stdin_only(run):
    token = "fake $HOME 'quoted' & 中文"
    previous = b"old\n\xff\x00"
    run.return_value.stdout = b"600:12:34\n" + previous
    snap = docker._write_secret_volume("image", "demo_vol", token, snapshot=True)
    assert snap == (previous, "600", "12:34")
    argv, = run.call_args.args
    assert argv[:-1] == [
        "docker", "run", "--rm", "-i", "--network=none", "--user", "0:0",
        "-v", "demo_vol:/secret", "--entrypoint", "/bin/sh", "image", "-c",
    ]
    assert token not in " ".join(argv)
    assert run.call_args.kwargs == {
        "input": (token + "\n").encode(), "check": True, "stdout": subprocess.PIPE,
        "stderr": subprocess.DEVNULL, "timeout": 30,
    }
    assert docker._restore_secret_volume("image", "demo_vol", snap) is True
    assert run.call_args.kwargs["input"] == previous
    assert run.call_args.kwargs["stdout"] == subprocess.DEVNULL
    script = run.call_args.args[0][-1]
    assert 'chown 12:34 "$tmp" && chmod 600 "$tmp"' in script
    assert "stat " not in script


@pytest.mark.parametrize("raw", [b"400:1:2", b"\xff\nold", b"888:1:2\nold", b"400:1:x\nold"])
def test_volume_rejects_truncated_or_invalid_snapshot_header(run, raw):
    run.return_value.stdout = raw
    with pytest.raises(ValueError, match="旧凭据快照失败"):
        docker._write_secret_volume("image", "vol", "new", snapshot=True)


@pytest.mark.parametrize("raw", [None, b"", ""])
def test_volume_without_previous_secret_needs_no_restore(run, raw):
    run.return_value.stdout = raw
    snap = docker._write_secret_volume("image", "vol", "new", snapshot=True)
    assert snap is None
    assert docker._restore_secret_volume("image", "vol", snap) is True
    run.assert_called_once()


@pytest.mark.parametrize(("code", "output", "expected"), [
    (0, " \n", ""), (0, " abc\n", "abc"), (0, None, None),
    (1, "", None), (125, "abc", None), (-9, "abc", None),
])
def test_query_distinguishes_empty_listing_from_failure(run, code, output, expected):
    run.return_value = subprocess.CompletedProcess([], code, output)
    assert docker._docker_query(["docker", "ps"], {}) == expected


@pytest.mark.parametrize("error", [OSError("unavailable"), subprocess.TimeoutExpired("docker", 10)])
def test_process_errors_are_not_evidence_of_absence(run, error):
    run.side_effect = error
    assert docker._run_quietly(["docker", "info"], {}, 10) is False
    assert docker._docker_query(["docker", "ps"], {}) is None
    with pytest.raises(ValueError, match="Watchtower"):
        docker._stop_watchtower_safely("demo", [], {})


@pytest.mark.parametrize(("version_code", "version", "diagnostic", "message"), [
    (1, "2.17.0", "", "Compose v2"),
    (0, "v2.16.99", "", "Compose v2"),
    (0, "v2.17.0", "Permission Denied", "无权访问"),
    (0, "2.30.1", "offline", "守护进程未启动"),
])
def test_docker_preflight_classifies_version_and_daemon_errors(
    run, monkeypatch, version_code, version, diagnostic, message
):
    monkeypatch.setattr(docker.shutil, "which", lambda name: name)
    run.side_effect = [
        subprocess.CompletedProcess([], version_code, "", version),
        subprocess.CompletedProcess([], 1, diagnostic, ""),
    ]
    with pytest.raises(ValueError, match=message):
        docker.check_docker()
    assert run.call_count == (2 if diagnostic else 1)


@pytest.fixture
def rollback(tmp_path):
    compose = tmp_path / "base.yml"
    overlay = tmp_path / "overlay.yml"
    return {
        "has_prev": True, "project": "demo", "prev_files": [compose, overlay],
        "cand_pairs": [(tmp_path / "base.next", compose), (tmp_path / "overlay.next", overlay)],
        "rb_override": tmp_path / "rollback.yml", "snaps": {compose: None, overlay: None},
        "compose": compose, "overlay": overlay, "prev_used_vol": False, "prev_image": "old",
        "prev_image_id": None, "restart_verifier": True, "target": "new", "vol_name": "vol",
        "vol_mutated": False, "vol_snap": None, "container_touched": True, "commit_started": False,
        "env": {"COMPOSE_DISABLE_ENV_FILE": "1"}, "url": "https://example.invalid/?a=$x&b=2",
        "worker": "worker $name", "token": "fake '$HOME' & value",
    }


@pytest.mark.parametrize("legacy", [False, True])
def test_rollback_only_passes_legacy_values_as_literal_environment(run, rollback, legacy):
    overlay = rollback["overlay"]
    rollback["snaps"][overlay] = (b"PM_DRAFT_PAT" if legacy else b"draft_pat", 0o600)
    assert docker._rollback_verifier(**rollback)[0] == "restored"
    expected = {"COMPOSE_DISABLE_ENV_FILE": "1"}
    assert rollback["env"] == expected
    if legacy:
        expected.update(
            PM_VERIFY_URL=rollback["url"], PM_VERIFY_WORKER_ID=rollback["worker"],
            PM_DRAFT_PAT=rollback["token"], PM_VERIFY_HEARTBEAT_FILE="/tmp/participant-ready",
        )
    assert run.call_args.kwargs["env"] == expected
    assert rollback["token"] not in " ".join(run.call_args.args[0])


@pytest.mark.parametrize("committed", [False, True])
def test_first_cleanup_uses_complete_file_set_or_project_only(run, rollback, committed):
    (first, _), (_, second) = rollback["cand_pairs"]
    first.touch()
    second.touch()
    rollback.update(has_prev=False, commit_started=committed)
    assert docker._rollback_verifier(**rollback) == ("cleaned", "")
    files = ["-f", str(first), "-f", str(second)] if committed else []
    assert run.call_args.args[0] == [
        "docker", "compose", "-p", "demo", *files, "down", "--remove-orphans",
    ]
    assert run.call_args.kwargs["timeout"] == docker.DOWN_TIMEOUT_SECS


def test_rollback_removes_override_even_on_interrupt(run, rollback):
    rollback["prev_image_id"] = "sha256:" + "a" * 64
    override = rollback["rb_override"]

    def interrupt(argv, **kwargs):
        assert argv[argv.index("up") - 2:argv.index("up")] == ["-f", str(override)]
        assert json.loads(override.read_text(encoding="utf-8")) == {
            "services": {"verifier": {"image": rollback["prev_image_id"]}},
        }
        raise KeyboardInterrupt

    run.side_effect = interrupt
    with pytest.raises(KeyboardInterrupt):
        docker._rollback_verifier(**rollback)
    assert not override.exists()


def test_failed_volume_restore_deduplicates_images_and_blocks_restart(run, rollback):
    rollback.update(
        prev_used_vol=True, vol_mutated=True, vol_snap=(b"old", "400", "1:1"),
        prev_image_id="same", target="same",
    )
    run.side_effect = subprocess.CalledProcessError(1, "docker")
    state, message = docker._rollback_verifier(**rollback)
    assert state == "no_cred"
    assert message.endswith(" ps -a")
    assert rollback["token"] not in message
    assert [call.args[0][-3] for call in run.call_args_list] == ["same", "old"]
