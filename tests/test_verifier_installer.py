import io
import json
import os
import secrets
import subprocess
import sys
from pathlib import Path
from urllib.error import HTTPError, URLError

import pytest

from proofmesh_client import cli, device_login, util
from proofmesh_client import verifier_installer as vi


def _make_token():
    return "pmt_" + secrets.token_urlsafe(24)


def _enroll_ok(worker="draft-1234567890ab", ready=True, quarantined=False):
    return lambda _url, _token: {
        "worker_id": "a" * 64,
        "worker_alias": worker,
        "ready": ready,
        "quarantined": quarantined,
    }


def _seed_prev(home, token, *, auto=False, secret_mode="file", mode=0o640, legacy=False):
    tok_path = home / "draft_verifier.token"
    util.atomic_write(tok_path, token + "\n")
    compose = home / "participant.yml"
    overlay = home / "participant.override.yml"
    auto_file = home / "participant.auto-upgrade.yml"
    meta_file = home / "participant.json"
    project = vi.project_name(tok_path)

    if legacy:
        util.atomic_write(
            compose,
            "services:\n  verifier:\n    image: example/old:v1\n"
            "    environment:\n      PM_VERIFY_URL: ${PM_VERIFY_URL:?}\n",
        )
        util.atomic_write(
            overlay,
            json.dumps(
                {
                    "services": {"verifier": {"secrets": ["draft_pat"]}},
                    "secrets": {"draft_pat": {"environment": "PM_DRAFT_PAT"}},
                }
            ),
        )
    else:
        util.atomic_write(compose, vi.render_base_compose(vi.COMPOSE))
        util.atomic_write(
            overlay,
            json.dumps(
                vi.build_override_config(
                    "https://example.org",
                    "draft-prev",
                    project,
                    token_file=tok_path.resolve(),
                    use_file=(secret_mode == "file"),
                )
            ),
        )

    files = [compose, overlay]
    if auto:
        util.atomic_write(auto_file, json.dumps(vi.build_auto_upgrade_config(project)))
        files.append(auto_file)
    meta = vi.build_metadata(
        "https://example.org",
        "draft-prev",
        project,
        auto_upgrade=auto,
        image=vi.AUTO_IMAGE if auto else vi.base_image(vi.COMPOSE),
        use_file=(secret_mode == "file"),
        compose_files=files,
    )
    util.atomic_write(meta_file, json.dumps(meta))
    if os.name != "nt":
        for p in files + [meta_file]:
            os.chmod(p, mode)
    return {
        "token_path": tok_path,
        "compose": compose,
        "overlay": overlay,
        "auto_file": auto_file,
        "meta_file": meta_file,
        "project": project,
        "vol_name": f"{project}_pm_draft_pat",
    }


def _assert_no_next_files(home):
    assert not list(home.glob("*.next.yml")), list(home.glob("*.next.yml"))


# ---------------------------------------------------------------------------
# Pure config rendering and mode resolution tests
# ---------------------------------------------------------------------------


def test_render_base_compose_drops_legacy_keys_and_preserves_drain():
    rendered = vi.render_base_compose(vi.COMPOSE)
    assert "stop_grace_period: 780s" in rendered
    assert "PM_VERIFY_DRAIN_TIMEOUT_SECS:-750" in rendered
    for dropped in ("PM_VERIFY_URL:", "PM_VERIFY_WORKER_TOKEN:", "PM_VERIFY_WORKER_ID:"):
        assert dropped not in rendered


def test_build_override_config_file_and_volume_modes(tmp_path):
    token_file = tmp_path / "draft_verifier.token"
    file_cfg = vi.build_override_config(
        "https://example.org",
        "draft-w1",
        "pm-draft-abc",
        token_file=token_file,
        use_file=True,
    )
    assert file_cfg["services"]["verifier"]["secrets"] == ["draft_pat"]
    assert file_cfg["secrets"] == {"draft_pat": {"file": str(token_file)}}
    assert file_cfg["services"]["verifier"]["ulimits"]["core"] == {"soft": 0, "hard": 0}
    assert file_cfg["services"]["verifier"]["labels"] == {
        "com.centurylinklabs.watchtower.enable": "false",
        "com.centurylinklabs.watchtower.scope": "pm-draft-abc",
    }

    vol_cfg = vi.build_override_config(
        "https://example.org",
        "draft-w1",
        "pm-draft-abc",
        token_file=token_file,
        use_file=False,
    )
    assert "secrets" not in vol_cfg
    assert vol_cfg["services"]["verifier"]["volumes"] == [
        {
            "type": "volume",
            "source": "pm_draft_pat",
            "target": "/run/secrets",
            "read_only": True,
        }
    ]
    assert vol_cfg["volumes"] == {
        "pm_draft_pat": {"name": "pm-draft-abc_pm_draft_pat", "external": True}
    }


def test_build_auto_upgrade_config_and_metadata():
    cfg = vi.build_auto_upgrade_config("pm-draft-xyz")
    assert cfg["services"]["verifier"]["image"] == vi.AUTO_IMAGE
    assert cfg["services"]["verifier"]["labels"] == {
        "com.centurylinklabs.watchtower.enable": "true",
        "com.centurylinklabs.watchtower.scope": "pm-draft-xyz",
    }
    wt = cfg["services"]["watchtower"]
    assert wt["image"] == vi.WATCHTOWER_IMAGE
    assert "@sha256:" in wt["image"]
    assert wt["restart"] == "unless-stopped"
    assert wt["volumes"] == ["/var/run/docker.sock:/var/run/docker.sock"]
    assert "ports" not in wt
    assert wt["environment"] == {
        "WATCHTOWER_LABEL_ENABLE": "true",
        "WATCHTOWER_SCOPE": "pm-draft-xyz",
        "WATCHTOWER_POLL_INTERVAL": "3600",
        "WATCHTOWER_TIMEOUT": "780s",
        "WATCHTOWER_CLEANUP": "true",
    }
    assert wt["labels"] == {
        "com.centurylinklabs.watchtower.enable": "false",
        "com.centurylinklabs.watchtower.scope": "pm-draft-xyz",
    }

    compose_path = Path("/a/participant.yml")
    meta = vi.build_metadata(
        "https://example.org",
        "draft-w1",
        "pm-draft-xyz",
        auto_upgrade=True,
        image=vi.AUTO_IMAGE,
        use_file=False,
        compose_files=[compose_path],
    )
    assert meta == {
        "schema": 1,
        "url": "https://example.org",
        "worker_id": "draft-w1",
        "project": "pm-draft-xyz",
        "auto_upgrade": True,
        "image": vi.AUTO_IMAGE,
        "secret_mode": "volume",
        "compose_files": [str(compose_path)],
    }


def test_format_maintenance_commands_posix_and_windows():
    dc = ["docker", "compose", "-p", "pm-draft-1", "-f", "/dir with space/participant.yml"]
    posix_out = vi.format_maintenance_commands(dc, auto_upgrade=False, is_windows=False)
    win_out = vi.format_maintenance_commands(dc, auto_upgrade=True, is_windows=True)
    assert "固定版本" in posix_out and "'/dir with space/participant.yml'" in posix_out
    assert "自动升级" in win_out and '"/dir with space/participant.yml"' in win_out
    for text in (posix_out, win_out):
        for verb in (" ps", " logs -f", " up -d --force-recreate", " down"):
            assert verb in text


@pytest.mark.parametrize(
    "requested,existing,is_dev,is_tty,answer,expected,expect_notice",
    [
        (True, False, False, False, "", True, True),
        (False, True, False, True, "", False, False),
        (False, False, True, False, "", False, False),
        (None, True, True, True, "y", False, False),
        (None, False, False, False, "", False, False),
        (None, True, False, False, "", True, True),
        (None, False, False, True, "", False, True),
        (None, False, False, True, "yes", True, True),
        (None, True, False, True, "", True, False),
        (None, True, False, True, "n", False, False),
    ],
)
def test_resolve_auto_upgrade_mode_matrix(
    requested, existing, is_dev, is_tty, answer, expected, expect_notice
):
    notices = []
    prompts = []
    result = vi.resolve_auto_upgrade_mode(
        requested,
        existing_auto=existing,
        is_dev=is_dev,
        is_tty=is_tty,
        prompt_fn=lambda q: (prompts.append(q), answer)[1],
        notice_fn=notices.append,
    )
    assert result is expected
    assert bool(notices) is expect_notice
    if requested is None and not is_dev and is_tty:
        assert len(prompts) == 1
        assert ("[Y/n]" if existing else "[y/N]") in prompts[0]
    else:
        assert not prompts


def test_resolve_auto_upgrade_mode_rejects_dev_and_handles_eof():
    with pytest.raises(ValueError, match="DEV"):
        vi.resolve_auto_upgrade_mode(True, existing_auto=False, is_dev=True, is_tty=False)

    def raise_eof(_prompt):
        raise EOFError

    assert (
        vi.resolve_auto_upgrade_mode(
            None, existing_auto=True, is_dev=False, is_tty=True, prompt_fn=raise_eof
        )
        is True
    )
    assert (
        vi.resolve_auto_upgrade_mode(
            None, existing_auto=False, is_dev=False, is_tty=True, prompt_fn=raise_eof
        )
        is False
    )


# ---------------------------------------------------------------------------
# util.py atomic_write / snapshot_file / restore_file tests
# ---------------------------------------------------------------------------


def test_util_atomic_write_fsync_and_bytes(tmp_path, monkeypatch):
    synced = []
    real_fsync = os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: (synced.append(fd), real_fsync(fd))[1])

    txt = tmp_path / "a.txt"
    util.atomic_write(txt, "hello\n", newline="\n")
    assert txt.read_bytes() == b"hello\n"

    raw = tmp_path / "b.bin"
    util.atomic_write(raw, b"\x00\xff\n")
    assert raw.read_bytes() == b"\x00\xff\n"
    assert len(synced) == 2

    with pytest.raises(FileExistsError):
        util.atomic_write(raw, b"other", replace=False)


def test_util_snapshot_and_restore_file(tmp_path, monkeypatch):
    missing = tmp_path / "missing.yml"
    assert util.snapshot_file(missing) is None
    assert util.restore_file(missing, None) is True

    target = tmp_path / "cfg.yml"
    util.atomic_write(target, b"old-data\n")
    if os.name != "nt":
        os.chmod(target, 0o640)
    snap = util.snapshot_file(target)
    assert snap[0] == b"old-data\n"
    if os.name != "nt":
        assert snap[1] == 0o640

    target.write_bytes(b"corrupted")
    assert util.restore_file(target, snap) is True
    assert target.read_bytes() == b"old-data\n"
    if os.name != "nt":
        assert target.stat().st_mode & 0o777 == 0o640

    if os.name != "nt":
        outside = tmp_path / "outside.txt"
        outside.write_text("secret")
        link = tmp_path / "link.yml"
        link.symlink_to(outside)
        with pytest.raises(ValueError, match="符号链接"):
            util.snapshot_file(link)
        assert util.restore_file(link, snap) is False

    # Simulated write failure returns False rather than claiming success.
    monkeypatch.setattr(
        util,
        "atomic_write",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError("disk full")),
    )
    assert util.restore_file(target, snap) is False


# ---------------------------------------------------------------------------
# Secret volume helper tests
# ---------------------------------------------------------------------------


def test_write_secret_volume_validates_and_parses_snapshot(monkeypatch):
    with pytest.raises(ValueError, match="权限"):
        vi._write_secret_volume("img", "vol", "tok", mode="bad")
    with pytest.raises(ValueError, match="属主"):
        vi._write_secret_volume("img", "vol", "tok", owner="root:root")

    seen = []

    def fake_run(argv, **kwargs):
        seen.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, b"400:1000:1000\nold-tok\n", b"")

    monkeypatch.setattr(subprocess, "run", fake_run)
    snap = vi._write_secret_volume("img", "vol", "new-tok", snapshot=True)
    assert snap == (b"old-tok\n", "400", "1000:1000")
    argv, kwargs = seen[0]
    assert kwargs["input"] == b"new-tok\n"
    assert "text" not in kwargs
    assert "trap 'rm -f \"$tmp\"' EXIT" in argv[-1]
    assert "stat -c '%a:%u:%g' /secret/draft_pat && cat /secret/draft_pat || exit 1" in argv[-1]

    # Restore passes raw bytes unchanged (no duplicate trailing newline).
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda argv, **kw: (seen.append((argv, kw)), subprocess.CompletedProcess(argv, 0, b"", b""))[1],
    )
    assert vi._restore_secret_volume("img", "vol", snap) is True
    assert seen[1][1]["input"] == b"old-tok\n"

    # Malformed snapshot header raises ValueError.
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, b"not-a-header", b""),
    )
    with pytest.raises(ValueError, match="旧凭据快照"):
        vi._write_secret_volume("img", "vol", "tok", snapshot=True)


# ---------------------------------------------------------------------------
# Watchtower fail-closed shutdown tests (@yanshiqwq medium-priority)
# ---------------------------------------------------------------------------


def test_disable_watchtower_aborts_when_rm_fails_and_ps_shows_container(tmp_path, monkeypatch):
    tok = _make_token()
    s = _seed_prev(tmp_path, tok, auto=True)
    auto_before = s["auto_file"].read_bytes()
    meta_before = s["meta_file"].read_bytes()
    cmds = []

    def fake_run(argv, **kwargs):
        cmds.append(argv)
        if argv[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[:2] == ["docker", "run"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[-3:] == ["rm", "-sf", "watchtower"]:
            return subprocess.CompletedProcess(argv, 1, "", "permission denied")
        if argv[-4:] == ["ps", "-a", "-q", "watchtower"]:
            return subprocess.CompletedProcess(argv, 0, "abc123def456\n", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(ValueError, match="未能确认停用旧 Watchtower"):
        vi.install_verifier(
            "https://example.org",
            s["token_path"],
            auto_upgrade=False,
            enroll_fn=_enroll_ok(),
            sleep_fn=lambda _: None,
        )
    assert not any("up" in c for c in cmds)
    assert not any("down" in c for c in cmds)
    assert s["auto_file"].read_bytes() == auto_before
    assert s["meta_file"].read_bytes() == meta_before
    _assert_no_next_files(tmp_path)


def test_disable_watchtower_fail_closed_on_daemon_error_and_restores_mode_b_volume(
    tmp_path, monkeypatch
):
    old_tok = _make_token()
    new_tok = _make_token()
    s = _seed_prev(tmp_path, new_tok, auto=True, secret_mode="volume")
    auto_before = s["auto_file"].read_bytes()
    meta_before = s["meta_file"].read_bytes()
    vol_state = {"bytes": (old_tok + "\n").encode("utf-8")}
    cmds = []

    def fake_run(argv, **kwargs):
        cmds.append(argv)
        if argv[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[:2] == ["docker", "run"] and "-i" not in argv:
            return subprocess.CompletedProcess(argv, 1, "", "")
        if argv[:2] == ["docker", "run"] and "-i" in argv:
            prev = vol_state["bytes"]
            vol_state["bytes"] = kwargs["input"]
            if "stat -c" in argv[-1]:
                return subprocess.CompletedProcess(argv, 0, b"400:1000:1000\n" + prev, b"")
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        if argv[-3:] == ["rm", "-sf", "watchtower"]:
            raise OSError("docker daemon unreachable")
        if argv[-4:] == ["ps", "-a", "-q", "watchtower"]:
            return subprocess.CompletedProcess(argv, 1, "", "Cannot connect")
        raise AssertionError(f"unexpected command: {argv}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(ValueError, match="未能确认停用旧 Watchtower"):
        vi.install_verifier(
            "https://example.org",
            s["token_path"],
            auto_upgrade=False,
            enroll_fn=_enroll_ok(),
            sleep_fn=lambda _: None,
        )
    assert vol_state["bytes"] == (old_tok + "\n").encode("utf-8")
    assert s["auto_file"].read_bytes() == auto_before
    assert s["meta_file"].read_bytes() == meta_before
    _assert_no_next_files(tmp_path)


def test_disable_watchtower_continues_when_rm_fails_but_ps_empty(tmp_path, monkeypatch):
    tok = _make_token()
    s = _seed_prev(tmp_path, tok, auto=True)
    cmds = []

    def fake_run(argv, **kwargs):
        cmds.append(argv)
        if argv[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[:2] == ["docker", "run"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[-3:] == ["rm", "-sf", "watchtower"]:
            return subprocess.CompletedProcess(argv, 1, "", "no such container")
        if argv[-4:] == ["ps", "-a", "-q", "watchtower"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    vi.install_verifier(
        "https://example.org",
        s["token_path"],
        auto_upgrade=False,
        enroll_fn=_enroll_ok(),
        sleep_fn=lambda _: None,
    )
    assert any("up" in c for c in cmds)
    assert not s["auto_file"].exists()
    assert json.loads(s["meta_file"].read_text())["auto_upgrade"] is False
    _assert_no_next_files(tmp_path)


# ---------------------------------------------------------------------------
# login CLI auto-upgrade switch validation (@yanshiqwq low-priority)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv,stdin_text",
    [
        (["--role", "draft_verifier", "--no-auto-upgrade"], ""),
        (["--auto-upgrade"], ""),
        (["--install", "prover", "--auto-upgrade"], ""),
        (["--install", "researcher", "planner", "--no-auto-upgrade"], ""),
        (["--install", "mcp", "--auto-upgrade"], ""),
        (["--install", "--auto-upgrade"], "1\n"),
    ],
)
def test_login_rejects_auto_upgrade_switches_without_verifier_install(
    tmp_path, fake_host, monkeypatch, capsys, argv, stdin_text
):
    for key in ("HOME", "USERPROFILE", "LOCALAPPDATA"):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin_text))
    with fake_host as host:
        assert cli.main(["login", "--url", host.origin, *argv]) == 1
        assert host.requests == []
    err = capsys.readouterr().err
    assert ("--auto-upgrade" in err) or ("请选择 1 到 4" in err)


# ---------------------------------------------------------------------------
# Full bigver/inst transactional rollback matrix (14 scenarios)
# ---------------------------------------------------------------------------


def test_01_first_install_up_failure_downs_and_cleans_next_files(tmp_path, monkeypatch):
    tok = _make_token()
    tok_path = tmp_path / "draft_verifier.token"
    util.atomic_write(tok_path, tok + "\n")
    cmds = []

    def fake_run(argv, **kwargs):
        cmds.append(argv)
        if argv[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[:2] == ["docker", "run"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if "up" in argv:
            raise subprocess.CalledProcessError(1, argv)
        if "logs" in argv:
            return subprocess.CompletedProcess(argv, 0, f"err {tok}", "")
        if "down" in argv:
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(f"unexpected: {argv}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(ValueError, match="Docker 日志"):
        vi.install_verifier(
            "https://example.org", tok_path, enroll_fn=_enroll_ok(), sleep_fn=lambda _: None
        )
    assert any("down" in c for c in cmds)
    assert not (tmp_path / "participant.yml").exists()
    assert not (tmp_path / "participant.override.yml").exists()
    assert not (tmp_path / "participant.json").exists()
    assert tok_path.exists()
    _assert_no_next_files(tmp_path)


def test_02_reinstall_pull_failure_t3_keeps_files_and_watchtower_untouched(tmp_path, monkeypatch):
    tok = _make_token()
    s = _seed_prev(tmp_path, tok, auto=True)
    before = {
        p: (p.read_bytes(), p.stat().st_mode)
        for p in (s["compose"], s["overlay"], s["auto_file"], s["meta_file"])
    }
    cmds = []

    def fake_run(argv, **kwargs):
        cmds.append(argv)
        if argv[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(argv, 1, "", "")
        if "pull" in argv:
            raise subprocess.CalledProcessError(1, argv)
        raise AssertionError(f"unexpected: {argv}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(ValueError, match="拉取 Verifier 镜像失败"):
        vi.install_verifier(
            "https://example.org",
            s["token_path"],
            auto_upgrade=False,
            enroll_fn=_enroll_ok(),
            sleep_fn=lambda _: None,
        )
    assert not any("rm" in c for c in cmds)
    assert not any("up" in c for c in cmds)
    assert not any("down" in c for c in cmds)
    for p, (data, mode) in before.items():
        assert p.read_bytes() == data and p.stat().st_mode == mode
    _assert_no_next_files(tmp_path)


@pytest.mark.parametrize(
    "prev_auto,new_auto",
    [(False, False), (False, True), (True, False), (True, True)],
)
def test_03_05_06_reinstall_up_failure_matrix_never_downs(
    tmp_path, monkeypatch, prev_auto, new_auto
):
    tok = _make_token()
    s = _seed_prev(tmp_path, tok, auto=prev_auto)
    up_cmds = []
    all_cmds = []

    def fake_run(argv, **kwargs):
        all_cmds.append(argv)
        if argv[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[:2] == ["docker", "run"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if "up" in argv:
            up_cmds.append(argv)
            if len(up_cmds) == 1:
                raise subprocess.CalledProcessError(1, argv)
            return subprocess.CompletedProcess(argv, 0, "", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(ValueError, match="已恢复旧配置并重新启动旧 Verifier 服务"):
        vi.install_verifier(
            "https://example.org",
            s["token_path"],
            auto_upgrade=new_auto,
            enroll_fn=_enroll_ok(),
            sleep_fn=lambda _: None,
        )
    assert not any("down" in c for c in all_cmds)
    assert len(up_cmds) == 2
    assert str(tmp_path / "participant.next.yml") in up_cmds[0]
    rb_up = up_cmds[1]
    assert str(s["compose"]) in rb_up
    assert "--pull" not in rb_up
    assert "--remove-orphans" in rb_up
    assert (str(s["auto_file"]) in rb_up) is prev_auto
    assert s["auto_file"].exists() is prev_auto
    assert json.loads(s["meta_file"].read_text())["auto_upgrade"] is prev_auto
    _assert_no_next_files(tmp_path)


@pytest.mark.parametrize("quarantined", [True, False])
def test_04_reinstall_enroll_quarantined_or_timeout_rolls_back(
    tmp_path, monkeypatch, quarantined
):
    tok = _make_token()
    s = _seed_prev(tmp_path, tok, auto=False)
    calls = {"n": 0}
    up_cmds = []
    all_cmds = []

    def enroll(_url, _token):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"worker_id": "a" * 64, "worker_alias": "draft-new", "ready": True}
        return {
            "worker_id": "a" * 64,
            "worker_alias": "draft-new",
            "ready": False,
            "quarantined": quarantined,
        }

    def fake_run(argv, **kwargs):
        all_cmds.append(argv)
        if argv[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[:2] == ["docker", "run"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if "up" in argv:
            up_cmds.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(ValueError, match="已恢复旧配置并重新启动旧 Verifier 服务"):
        vi.install_verifier(
            "https://example.org", s["token_path"], enroll_fn=enroll, sleep_fn=lambda _: None
        )
    assert not any("down" in c for c in all_cmds)
    assert len(up_cmds) == 2
    assert json.loads(s["meta_file"].read_text())["worker_id"] == "draft-prev"
    _assert_no_next_files(tmp_path)


def test_07_mode_b_reinstall_failure_restores_old_volume_token_before_rebuild(
    tmp_path, monkeypatch
):
    old_tok = _make_token()
    new_tok = _make_token()
    s = _seed_prev(tmp_path, new_tok, auto=False, secret_mode="volume")
    vol_state = {"bytes": (old_tok + "\n").encode("utf-8"), "mode": "400", "owner": "1000:1000"}
    observed_ups = []
    all_cmds = []

    def fake_run(argv, **kwargs):
        all_cmds.append(argv)
        if argv[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[:2] == ["docker", "run"] and "-i" not in argv:
            return subprocess.CompletedProcess(argv, 1, "", "")
        if argv[:2] == ["docker", "run"] and "-i" in argv:
            prev = vol_state["bytes"]
            vol_state["bytes"] = kwargs["input"]
            if "chown 1000:1000" in argv[-1] and "chmod 400" in argv[-1]:
                vol_state["mode"] = "400"
                vol_state["owner"] = "1000:1000"
            if "stat -c" in argv[-1]:
                return subprocess.CompletedProcess(argv, 0, b"400:1000:1000\n" + prev, b"")
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        if "up" in argv:
            observed_ups.append((argv, vol_state["bytes"]))
            if len(observed_ups) == 1:
                raise subprocess.CalledProcessError(1, argv)
            return subprocess.CompletedProcess(argv, 0, "", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(ValueError, match="已恢复旧配置并重新启动旧 Verifier 服务"):
        vi.install_verifier(
            "https://example.org", s["token_path"], enroll_fn=_enroll_ok(), sleep_fn=lambda _: None
        )
    assert not any("down" in c for c in all_cmds)
    assert len(observed_ups) == 2
    assert observed_ups[0][1] == (new_tok + "\n").encode("utf-8")
    assert observed_ups[1][1] == (old_tok + "\n").encode("utf-8")
    _assert_no_next_files(tmp_path)


def test_08_mode_b_rollback_refuses_rebuild_when_volume_restore_fails(tmp_path, monkeypatch):
    old_tok = _make_token()
    new_tok = _make_token()
    s = _seed_prev(tmp_path, new_tok, auto=False, secret_mode="volume")
    up_cmds = []
    all_cmds = []
    run_writes = 0

    def fake_run(argv, **kwargs):
        nonlocal run_writes
        all_cmds.append(argv)
        if argv[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[:2] == ["docker", "run"] and "-i" not in argv:
            return subprocess.CompletedProcess(argv, 1, "", "")
        if argv[:2] == ["docker", "run"] and "-i" in argv:
            run_writes += 1
            if run_writes == 1:
                return subprocess.CompletedProcess(
                    argv, 0, b"400:1000:1000\n" + (old_tok + "\n").encode(), b""
                )
            raise subprocess.CalledProcessError(1, argv)
        if "up" in argv:
            up_cmds.append(argv)
            raise subprocess.CalledProcessError(1, argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(ValueError) as exc_info:
        vi.install_verifier(
            "https://example.org", s["token_path"], enroll_fn=_enroll_ok(), sleep_fn=lambda _: None
        )
    msg = str(exc_info.value)
    assert "无法恢复旧凭据" in msg and "停止自动重建" in msg and "up -d" in msg
    assert old_tok not in msg and new_tok not in msg
    assert len(up_cmds) == 1
    assert not any("down" in c for c in all_cmds)
    _assert_no_next_files(tmp_path)


def test_09_reinstall_commit_leaves_no_staging_files(tmp_path, monkeypatch):
    tok = _make_token()
    s = _seed_prev(tmp_path, tok, auto=False)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "", ""),
    )
    vi.install_verifier(
        "https://example.org",
        s["token_path"],
        enroll_fn=_enroll_ok("draft-new"),
        sleep_fn=lambda _: None,
    )
    assert json.loads(s["meta_file"].read_text())["worker_id"] == "draft-new"
    _assert_no_next_files(tmp_path)


def test_10_keyboard_interrupt_rolls_back_and_cli_exits_130(tmp_path, monkeypatch):
    tok = _make_token()
    s = _seed_prev(tmp_path, tok, auto=False)
    up_cmds = []

    def fake_run(argv, **kwargs):
        if argv[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[:2] == ["docker", "run"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if "up" in argv:
            up_cmds.append(argv)
            if len(up_cmds) == 1:
                raise KeyboardInterrupt()
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(KeyboardInterrupt):
        vi.install_verifier(
            "https://example.org", s["token_path"], enroll_fn=_enroll_ok(), sleep_fn=lambda _: None
        )
    assert len(up_cmds) == 2
    _assert_no_next_files(tmp_path)

    # Also verify cli.main returns 130 on KeyboardInterrupt.
    monkeypatch.setattr(
        device_login, "login", lambda _args: (_ for _ in ()).throw(KeyboardInterrupt())
    )
    assert cli.main(["login", "--url", "https://example.org"]) == 130


def test_11_legacy_pre_1143_upgrade_failure_injects_legacy_env(tmp_path, monkeypatch):
    tok = _make_token()
    s = _seed_prev(tmp_path, tok, auto=False, legacy=True)
    compose_before = s["compose"].read_bytes()
    overlay_before = s["overlay"].read_bytes()
    up_calls = []

    def fake_run(argv, **kwargs):
        if argv[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[:2] == ["docker", "run"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if "up" in argv:
            up_calls.append((argv, kwargs["env"]))
            if len(up_calls) == 1:
                raise subprocess.CalledProcessError(1, argv)
            return subprocess.CompletedProcess(argv, 0, "", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(ValueError, match="已恢复旧配置并重新启动旧 Verifier 服务"):
        vi.install_verifier(
            "https://example.org",
            s["token_path"],
            enroll_fn=_enroll_ok("draft-new"),
            sleep_fn=lambda _: None,
        )
    assert s["compose"].read_bytes() == compose_before
    assert s["overlay"].read_bytes() == overlay_before
    assert "PM_DRAFT_PAT" not in up_calls[0][1]
    rb_env = up_calls[1][1]
    assert rb_env["PM_DRAFT_PAT"] == tok
    assert rb_env["PM_VERIFY_URL"] == "https://example.org"
    assert rb_env["PM_VERIFY_WORKER_ID"] == "draft-new"
    assert rb_env["PM_VERIFY_HEARTBEAT_FILE"] == "/tmp/participant-ready"


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
def test_12_rejects_symlinked_managed_files_before_docker(tmp_path, monkeypatch):
    tok_path = tmp_path / "draft_verifier.token"
    util.atomic_write(tok_path, _make_token() + "\n")
    outside = tmp_path / "outside.yml"
    outside.write_text("do-not-touch")
    (tmp_path / "participant.yml").symlink_to(outside)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("docker called")),
    )
    with pytest.raises(ValueError, match="符号链接"):
        vi.install_verifier(
            "https://example.org", tok_path, enroll_fn=_enroll_ok(), sleep_fn=lambda _: None
        )
    assert outside.read_text() == "do-not-touch"


def test_13_commit_oserror_restores_mode_and_gates_if_restore_fails(tmp_path, monkeypatch):
    tok = _make_token()
    s = _seed_prev(tmp_path, tok, auto=False, mode=0o640)
    before = s["compose"].read_bytes()
    real_replace = os.replace
    up_cmds = []

    def fail_replace(src, dst):
        if Path(src).name == "participant.override.next.yml" and Path(dst) == s["overlay"]:
            raise OSError("rename failed")
        return real_replace(src, dst)

    def fake_run(argv, **kwargs):
        if argv[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[:2] == ["docker", "run"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if "up" in argv:
            up_cmds.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(os, "replace", fail_replace)
    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(ValueError) as exc_info:
        vi.install_verifier(
            "https://example.org", s["token_path"], enroll_fn=_enroll_ok(), sleep_fn=lambda _: None
        )
    msg = str(exc_info.value)
    assert "写入 Verifier 配置文件失败" in msg
    assert "rename failed" in msg
    assert "已恢复旧配置并重新启动旧 Verifier 服务" in msg
    assert s["compose"].read_bytes() == before
    if os.name != "nt":
        assert s["compose"].stat().st_mode & 0o777 == 0o640
    assert len(up_cmds) == 2
    _assert_no_next_files(tmp_path)

    # When restore_file fails during commit rollback, hard gate must block rebuild up.
    up_cmds.clear()
    monkeypatch.setattr(vi, "restore_file", lambda _p, _s: False)
    with pytest.raises(ValueError) as exc_info2:
        vi.install_verifier(
            "https://example.org", s["token_path"], enroll_fn=_enroll_ok(), sleep_fn=lambda _: None
        )
    msg2 = str(exc_info2.value)
    assert "写入 Verifier 配置文件失败" in msg2
    assert "rename failed" in msg2
    assert "停止自动重建" in msg2
    assert len(up_cmds) == 1


def test_14_rollback_failure_reports_manual_command_without_secrets(tmp_path, monkeypatch):
    tok = _make_token()
    s = _seed_prev(tmp_path, tok, auto=False)

    def fake_run(argv, **kwargs):
        if argv[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[:2] == ["docker", "run"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if "up" in argv:
            if kwargs.get("check"):
                raise subprocess.CalledProcessError(1, argv)
            return subprocess.CompletedProcess(argv, 1, "", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(ValueError) as exc_info:
        vi.install_verifier(
            "https://example.org", s["token_path"], enroll_fn=_enroll_ok(), sleep_fn=lambda _: None
        )
    msg = str(exc_info.value)
    assert "自动重启旧服务失败" in msg and "docker compose -p" in msg and "up -d" in msg
    assert tok not in msg and "pmt_" not in msg


@pytest.mark.parametrize("kind", ["url_error", "http_error"])
def test_15_enroll_network_and_http_errors_rollback_and_reraise_unchanged(
    tmp_path, monkeypatch, capsys, kind
):
    tok = _make_token()
    s = _seed_prev(tmp_path, tok, auto=False)
    up_cmds = []
    calls = {"n": 0}
    if kind == "url_error":
        boom = URLError("dns lookup failed")
    else:
        boom = HTTPError(
            "https://example.org/api/v1/verifier/enroll",
            503,
            "Service Unavailable",
            {},
            io.BytesIO(b"unavailable"),
        )

    def enroll(_url, _token):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"worker_id": "a" * 64, "worker_alias": "draft-new", "ready": True}
        raise boom

    def fake_run(argv, **kwargs):
        if argv[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[:2] == ["docker", "run"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if "up" in argv:
            up_cmds.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    try:
        with pytest.raises(type(boom)) as exc_info:
            vi.install_verifier(
                "https://example.org", s["token_path"], enroll_fn=enroll, sleep_fn=lambda _: None
            )
        assert exc_info.value is boom
        assert "写入 Verifier 配置文件失败" not in str(exc_info.value)
        err = capsys.readouterr().err
        assert "已恢复旧配置并重新启动旧 Verifier 服务" in err
        assert len(up_cmds) == 2
        _assert_no_next_files(tmp_path)
    finally:
        if isinstance(boom, HTTPError):
            boom.close()


def test_16_mode_b_rollback_prefers_target_image_then_falls_back_to_prev(tmp_path, monkeypatch):
    old_tok = _make_token()
    new_tok = _make_token()
    s = _seed_prev(tmp_path, new_tok, auto=False, secret_mode="volume")
    meta = json.loads(s["meta_file"].read_text(encoding="utf-8"))
    meta["image"] = "example/old-missing:v0"
    util.atomic_write(s["meta_file"], json.dumps(meta))
    target = vi.base_image(vi.COMPOSE)
    vol_state = {"bytes": (old_tok + "\n").encode("utf-8")}
    restore_images = []

    def fake_run(argv, **kwargs):
        if argv[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[:2] == ["docker", "run"] and "-i" not in argv:
            return subprocess.CompletedProcess(argv, 1, "", "")
        if argv[:2] == ["docker", "run"] and "-i" in argv:
            img = argv[-3]
            if "stat -c" in argv[-1]:
                prev = vol_state["bytes"]
                vol_state["bytes"] = kwargs["input"]
                return subprocess.CompletedProcess(argv, 0, b"400:1000:1000\n" + prev, b"")
            restore_images.append(img)
            if img == "example/old-missing:v0":
                raise subprocess.CalledProcessError(125, argv)
            vol_state["bytes"] = kwargs["input"]
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        if "up" in argv:
            if kwargs.get("check"):
                raise subprocess.CalledProcessError(1, argv)
            return subprocess.CompletedProcess(argv, 0, "", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(ValueError, match="已恢复旧配置并重新启动旧 Verifier 服务"):
        vi.install_verifier(
            "https://example.org", s["token_path"], enroll_fn=_enroll_ok(), sleep_fn=lambda _: None
        )
    assert restore_images == [target]
    assert vol_state["bytes"] == (old_tok + "\n").encode("utf-8")

    # If restoring with target fails, fall back to prev_image when it differs.
    restore_images.clear()
    vol_state["bytes"] = (old_tok + "\n").encode("utf-8")

    def fake_run_fallback(argv, **kwargs):
        if argv[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[:2] == ["docker", "run"] and "-i" not in argv:
            return subprocess.CompletedProcess(argv, 1, "", "")
        if argv[:2] == ["docker", "run"] and "-i" in argv:
            img = argv[-3]
            if "stat -c" in argv[-1]:
                prev = vol_state["bytes"]
                vol_state["bytes"] = kwargs["input"]
                return subprocess.CompletedProcess(argv, 0, b"400:1000:1000\n" + prev, b"")
            restore_images.append(img)
            if img == target:
                raise subprocess.CalledProcessError(1, argv)
            vol_state["bytes"] = kwargs["input"]
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        if "up" in argv:
            if kwargs.get("check"):
                raise subprocess.CalledProcessError(1, argv)
            return subprocess.CompletedProcess(argv, 0, "", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run_fallback)
    with pytest.raises(ValueError, match="已恢复旧配置并重新启动旧 Verifier 服务"):
        vi.install_verifier(
            "https://example.org", s["token_path"], enroll_fn=_enroll_ok(), sleep_fn=lambda _: None
        )
    assert restore_images == [target, "example/old-missing:v0"]
    assert vol_state["bytes"] == (old_tok + "\n").encode("utf-8")


def test_17_subprocess_encoding_and_inspect_timeout(tmp_path, monkeypatch):
    seen_kwargs = []

    def fake_helper_run(argv, **kwargs):
        seen_kwargs.append((argv, kwargs))
        if "rm" in argv:
            return subprocess.CompletedProcess(argv, 1, "", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_helper_run)
    vi._redact_logs(["docker", "compose"], {}, "pmt_secret")
    vi._stop_watchtower_safely("pm-draft-x", [tmp_path / "a.yml"], {})
    logs_kw = [kw for argv, kw in seen_kwargs if "logs" in argv][0]
    ps_kw = [kw for argv, kw in seen_kwargs if "ps" in argv][0]
    for kw in (logs_kw, ps_kw):
        assert kw["text"] is True
        assert kw["encoding"] == "utf-8"
        assert kw["errors"] == "replace"

    tok = _make_token()
    tok_path = tmp_path / "draft_verifier.token"
    util.atomic_write(tok_path, tok + "\n")
    inspect_calls = []
    pulled = {"yes": False}

    def fake_inspect_timeout(argv, **kwargs):
        if argv[:3] == ["docker", "image", "inspect"]:
            inspect_calls.append(kwargs)
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        if "pull" in argv:
            pulled["yes"] = True
            raise subprocess.CalledProcessError(1, argv)
        raise AssertionError(f"unexpected: {argv}")

    monkeypatch.setattr(subprocess, "run", fake_inspect_timeout)
    with pytest.raises(ValueError, match="拉取 Verifier 镜像失败"):
        vi.install_verifier(
            "https://example.org", tok_path, enroll_fn=_enroll_ok(), sleep_fn=lambda _: None
        )
    assert len(inspect_calls) == 1
    assert inspect_calls[0]["timeout"] == 15
    assert pulled["yes"] is True
