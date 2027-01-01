"""Planner onboarding and diagnostics through the member CLI."""

from io import BytesIO, StringIO
from pathlib import Path
from urllib.error import HTTPError, URLError

import pytest

from proofmesh_client import cli, device_login


@pytest.fixture
def device_home(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(device_login.time, "sleep", lambda _seconds: None)
    return tmp_path


@pytest.mark.parametrize("selection", [["--install", "planner"], ["--role", "planner"]])
def test_planner_onboarding_can_retry_after_web_application(
    device_home, fake_host, selection, capsys,
):
    fake_host.device_pats = {}
    with fake_host as host:
        args = ["login", "--url", host.origin, "--proxy", "direct", *selection]
        assert cli.main(args) == 1
        denied = capsys.readouterr().err
        assert "一键开通 Planner（先通后审）" in denied
        assert "同一 GitHub 账号" in denied and "重新运行" in denied
        assert f"{host.origin}/account" in denied
        assert not list(device_home.rglob("*.token"))

        # Simulate the same member finishing the browser flow.
        host.device_pats["planner"] = {
            "role": "planner", "member_id": "m1", "token": "pmt_planner_testing_1234",
        }
        assert cli.main(args) == 0
        written = [p for p in device_home.rglob("*") if p.name in ("token", "planner.token")]
        assert len(written) == 1
        assert written[0].read_text().strip() == host.device_pats["planner"]["token"]
        captured = capsys.readouterr()
        assert host.device_pats["planner"]["token"] not in captured.out + captured.err
        assert not any(path == "/api/me/planner/apply" for _, path, _ in host.requests)


def test_planner_login_reports_cooldown(device_home, fake_host, capsys):
    fake_host.device_poll_error = (403, {
        "error": "PLANNER_APPLY_COOLDOWN",
        "cooldown_until": 1800000000,
        "retry_after_seconds": 3600,
        "feedback_url": "https://elsewhere.invalid/pmt_reflected_secret",
        "message": "pmt_reflected_secret",
    })
    with fake_host as host:
        assert cli.main(["login", "--url", host.origin, "--proxy", "direct",
                         "--role", "planner"]) == 1
        output = capsys.readouterr()
        assert "冷却结束时间 2027-01-15 08:00:00 UTC" in output.err
        assert f"{host.origin}/account?tab=feedback" in output.err
        assert "elsewhere.invalid" not in output.err
        assert "pmt_reflected_secret" not in output.out + output.err
        assert not list(device_home.rglob("*token"))


@pytest.mark.parametrize("cooldown", [False, True])
def test_planner_partial_grant_keeps_prover(device_home, fake_host, capsys, cooldown):
    response = {
        "status": "approved",
        "member_id": "m1",
        "issued": {"prover": fake_host.device_pats["prover"]},
    }
    if cooldown:
        response["planner_apply_error"] = {
            "error": "PLANNER_APPLY_COOLDOWN",
            "cooldown_until": 1800000000,
            "retry_after_seconds": 3600,
        }
    fake_host.device_poll_error = (200, response)
    with fake_host as host:
        assert cli.main(["login", "--url", host.origin, "--proxy", "direct",
                         "--install", "planner", "prover"]) == 0
        output = capsys.readouterr().out
        assert "已跳过 Planner" in output
        if cooldown:
            assert "冷却结束时间 2027-01-15 08:00:00 UTC" in output
            assert f"{host.origin}/account?tab=feedback" in output
        else:
            assert "一键开通 Planner（先通后审）" in output
        assert {p.name for p in device_home.rglob("*.token")} == {"prover.token"}
        assert host.device_pats["prover"]["token"] not in output


def test_show_config_has_separate_copyable_planner_prompt(tmp_path, capsys):
    url = "https://host.example"
    device_login.show_config(url, "planner", tmp_path / "planner.token")
    output = capsys.readouterr().out
    assert output.count("复制开始") == output.count("复制结束") == 2
    prompt = output.split("Planner 启动提示词", 1)[1]
    for tool in ("manage_task", "decompose_node", "inspect_task", "list_work",
                 "task_notes", "replan_node", "update_node"):
        assert tool in prompt
    assert "proofmesh-planner" in prompt
    assert "PLANNER_TASK_RATE_LIMITED" in prompt
    assert "retry_after_seconds" in prompt
    assert "k=0" in prompt and "没有定时恢复" in prompt and "站点关闭建题" in prompt
    assert "Lean 黑板" in prompt and "v4 研究台" in prompt
    assert f"{url}/account?tab=feedback" in prompt
    device_login.show_config(url, "prover", tmp_path / "prover.token")
    assert "Planner 启动提示词" not in capsys.readouterr().out


@pytest.mark.parametrize("state", ["provisional", "approved", "revoked"])
def test_doctor_displays_redacted_status_and_recent_feedback(fake_host, state, monkeypatch, capsys):
    monkeypatch.setenv("TEST_TOKEN", fake_host.token)
    fake_host.protected = True
    fake_host.get_results.update({
        "/api/runtime": (200, {"service": "ProofMesh", "capabilities": ["runtime", "planner_flow"]}),
        "/api/me/planner/status": (200, {
            "is_planner": state != "revoked", "audit_status": state, "hourly_task_limit": 3,
            "used_in_last_hour": 1, "remaining_this_hour": 2,
            "cooldown_until": 1800000000 if state == "revoked" else None,
        }),
        "/api/me/feedback": (200, {"tickets": [
            {"status": "approved", "admin_reply": (
                f"配额已提高。\n详情 {fake_host.token} xpmt_reflected123 \x1b[0m"
            ), "body": "不输出用户提交的内容"},
            {"status": "pending"},
        ]}),
    })
    request = device_login.request

    def checked_request(url, path, token=None, data=None):
        if path.startswith("/api/me/"):
            assert token == fake_host.token and data is None
        return request(url, path, token, data)

    monkeypatch.setattr(device_login, "request", checked_request)
    with fake_host as host:
        assert cli.main(["doctor", "--url", host.origin, "--proxy", "direct",
                         "--token-env", "TEST_TOKEN"]) == 0
        captured = capsys.readouterr()
        assert f"后审 {state}" in captured.out
        assert "近 1 小时已用 1 / 上限 3 | 剩余 2" in captured.out
        assert "最近反馈工单：approved | 管理员回复：配额已提高。" in captured.out
        assert "最近反馈工单：pending | 管理员回复：暂无" in captured.out
        assert ("冷却结束时间" in captured.out) == (state == "revoked")
        for secret in (host.token, "pmt_reflected123", "不输出用户提交的内容", "\x1b"):
            assert secret not in captured.out + captured.err
        assert [path for _, path, _ in host.requests if path.startswith("/api/me/")] == [
            "/api/me/planner/status", "/api/me/feedback",
        ]


def test_doctor_keeps_health_diagnostics_on_feedback_error(fake_host, monkeypatch, capsys):
    monkeypatch.setenv("TEST_TOKEN", fake_host.token)
    fake_host.get_results.update({
        "/api/runtime": (200, {"service": "ProofMesh", "capabilities": ["planner_flow"]}),
        "/api/me/planner/status": (200, {
            "is_planner": True, "audit_status": "approved", "hourly_task_limit": 0,
            "used_in_last_hour": 0, "remaining_this_hour": 0,
        }),
        "/api/me/feedback": (403, {"error": "pmt_error_secret"}),
    })
    with fake_host as host:
        assert cli.main(["doctor", "--url", host.origin, "--proxy", "direct",
                         "--token-env", "TEST_TOKEN"]) == 0
        captured = capsys.readouterr()
        assert "/api/health OK" in captured.out
        assert "近 1 小时已用 0 / 上限 0 | 剩余 0" in captured.out
        assert "反馈工单暂不可用（HTTP 403）" in captured.out
        assert "pmt_error_secret" not in captured.out + captured.err


def test_doctor_redacts_host_credential_families_and_bearer(fake_host, monkeypatch, capsys):
    # ProofMesh pm-domain/src/account/tokens.rs plus opaque Authorization headers.
    prefixes = ("pmi_", "pm_device_", "pm_dev_", "pm_setup_", "pm_recovery_",
                "pm_web_", "pm_agent_", "pm_inst_", "pmt_", "pmx_", "pm_",
                "ghp_", "github_pat_")
    placeholder = "X" * 43
    monkeypatch.setenv("TEST_TOKEN", fake_host.token)
    fake_host.get_results.update({
        "/api/runtime": (200, {"service": "ProofMesh", "capabilities": ["planner_flow"]}),
        "/api/me/planner/status": (200, {}),
    })
    with fake_host as host:
        for text in [prefix + placeholder for prefix in prefixes] + [
            "bEaReR\t" + placeholder + ".abc~+/==", "pm_\u200bweb_" + placeholder,
            '{"Authorization":"Basic ' + placeholder + '+/=="}',
            '{"Authorization": "Token ' + placeholder + '"}',
        ]:
            host.get_results["/api/me/feedback"] = (200, {"tickets": [
                {"status": "resolved", "admin_reply": "已处理 " + text + " 请重试 pm_host"},
            ]})
            assert cli.main(["doctor", "--url", host.origin, "--proxy", "direct",
                             "--token-env", "TEST_TOKEN"]) == 0
            captured = capsys.readouterr()
            expected = "{[已隐藏]}" if text.startswith("{") else "[已隐藏]"
            assert f"已处理 {expected} 请重试 pm_host" in captured.out
            assert placeholder not in captured.out + captured.err


@pytest.mark.parametrize("snippet", [
    'Bearer "OPAQUE"',
    "Authorization: token OPAQUE",
    'Authorization: Basic OPAQUE+/==',
    '{"Authorization":"Basic OPAQUE+/=="}',
    '{"Authorization": "Token OPAQUE"}',
    "{'AUTHORIZATION' : 'basic OPAQUE=='}",
    'authorization: "Token OPAQUE"',
    '{"authorization": "Bearer OPAQUE"}',
    r'{"Authorization": "Basic\tOPAQUE"}',
    r'{"Authorization": "Basic abc\/OPAQUE=="}',
    '{"Authorization": "Token abc:OPAQUE"}',
    '{"access_token": "OPAQUE"}',
    'PROOFMESH_TOKEN=OPAQUE',
    r'{"access_token": "example\"OPAQUE"}',
    "token=Bearer OPAQUE",
    "token='Bearer OPAQUE'",
    "token=OPAQUE&next=ok",
])
def test_feedback_masks_tokens_in_pasted_configuration(snippet):
    from proofmesh_client.planner import _reply_summary

    summary = _reply_summary(f"已处理 {snippet} 请重试", "unrelated")
    assert "OPAQUE" not in summary
    assert summary.startswith("已处理 ") and summary.endswith(" 请重试")
    assert "[已隐藏]" in summary


@pytest.mark.parametrize(
    ("capabilities", "member_id"),
    [(["planner"], "m1"), (["planner_flow"], None)],
)
def test_doctor_skips_planner_endpoints_without_capability_or_identity(
    fake_host, capabilities, member_id, monkeypatch, capsys,
):
    monkeypatch.setenv("TEST_TOKEN", fake_host.token)
    fake_host.get_results.update({
        "/api/runtime": (200, {"service": "ProofMesh", "capabilities": capabilities}),
        "/api/health": (200, {"ok": True, "role": "prover", "member_id": member_id}),
    })
    with fake_host as host:
        assert cli.main(["doctor", "--url", host.origin, "--proxy", "direct",
                         "--token-env", "TEST_TOKEN"]) == 0
        assert not any(path.startswith("/api/me/") for _, path, _ in host.requests)
        assert "Planner" not in capsys.readouterr().out


class Terminal(StringIO):
    def isatty(self):
        return True


APPLY = "/api/me/planner/apply"
STATUS = "/api/me/planner/status"
FEEDBACK = "/api/me/feedback"


@pytest.fixture
def application(device_home, fake_host, monkeypatch):
    """An explicit, private Prover credential, separate from new device PATs."""
    fake_host.token = fake_host.device_pats["prover"]["token"]
    fake_host.get_results[STATUS] = (200, {
        "member_id": "m1", "roles": ["prover"], "is_planner": False,
        "audit_status": "none", "cooldown_until": None,
    })
    fake_host.planner_apply_result = (200, {
        "member_id": "m1", "roles": ["planner"], "is_planner": True,
        "audit_status": "provisional", "hourly_task_limit": 2,
    })
    path = device_home / "original"
    path.write_text(fake_host.token, encoding="ascii")
    path.chmod(0o600)
    monkeypatch.setattr("sys.stdin", Terminal("yes\n"))
    with fake_host as host:
        yield host, ["login", "--url", host.origin, "--proxy", "direct", "--apply-planner-with", str(path)]
    assert path.read_text() == fake_host.token


@pytest.mark.parametrize("mode", ["--role", "--install"])
def test_confirmed_application_precedes_bound_device_authorization(application, device_home, capsys, mode):
    host, args = application
    assert cli.main([*args, mode, "planner"]) == 0
    assert host.requests[:4] == [
        ("GET", "/api/health", None), ("GET", STATUS, None), ("POST", APPLY, {}),
        ("POST", "/auth/github/device/start", {"roles": ["planner"]}),
    ]
    assert sum(path == APPLY for _, path, _ in host.requests) == 1
    [new] = list(device_home.rglob("*token"))
    assert new.read_text().strip() == host.device_pats["planner"]["token"]
    out, err = capsys.readouterr()
    assert host.origin in out and "m1" in out and "先通后审" in out and "已开通（provisional）" in out
    assert "pmt_" not in out + err
    if mode == "--install":
        assert host.mcp_auth == ["Bearer " + host.device_pats["planner"]["token"]] * 2
        host.requests.clear()
        assert cli.main([*args, mode, "planner"]) == 0
        assert not any(path == APPLY or path.startswith("/auth/") for _, path, _ in host.requests)


@pytest.mark.parametrize("answer", ["", "\n", "no\n", "maybe\n", None])
def test_application_requires_explicit_terminal_confirmation(application, answer, monkeypatch, capsys):
    host, args = application
    monkeypatch.setattr("sys.stdin", StringIO("yes\n") if answer is None else Terminal(answer))
    assert cli.main([*args, "--role", "planner"]) == 1
    assert all(method == "GET" for method, _, _ in host.requests)
    out, err = capsys.readouterr()
    assert ("交互终端" if answer is None else "已取消") in err
    assert "pmt_" not in out + err


def test_application_requires_planner_selection_and_safe_output(application, device_home, capsys):
    host, args = application
    assert cli.main([*args, "--role", "prover"]) == 1
    assert not host.requests
    # Don't open a new role if a single-role login could only overwrite the old token.
    default = device_home / ".config" / "proofmesh" / "token"
    default.parent.mkdir(parents=True)
    default.write_bytes(b"existing")
    assert cli.main([*args, "--role", "planner"]) == 1
    assert not host.requests and default.read_bytes() == b"existing"
    assert "--token-out" in capsys.readouterr().err


@pytest.mark.parametrize("role", ["draft_verifier", "trusted_verifier", "instance", None])
def test_verifier_or_unnamed_credential_cannot_apply(application, role, capsys):
    host, args = application
    host.get_results["/api/health"] = (200, {
        "ok": True, "role": role or "prover", "member_id": "m1" if role else None,
    })
    assert cli.main([*args, "--install", "planner"]) == 1
    assert host.requests == [("GET", "/api/health", None)]
    assert "具名 Prover" in capsys.readouterr().err


@pytest.mark.parametrize("already", ["approved", "provisional"])
def test_existing_role_does_not_apply_again(application, already, monkeypatch):
    host, args = application
    host.get_results[STATUS][1].update(is_planner=True, audit_status=already)
    monkeypatch.setattr("builtins.input", lambda _: pytest.fail("already a Planner"))
    assert cli.main([*args, "--role", "planner"]) == 0
    assert not any(path == APPLY for _, path, _ in host.requests)


@pytest.mark.parametrize("phase", ["status", "application"])
def test_revoked_planner_cooldown_before_or_during_confirmation(application, phase, capsys):
    host, args = application
    if phase == "status":
        host.get_results[STATUS][1].update(audit_status="revoked", cooldown_until=4102444800)
    else:
        host.planner_apply_result = (403, {
            "error": "PLANNER_APPLY_COOLDOWN", "cooldown_until": 4102444800,
            "feedback_url": "https://unrelated.invalid", "message": host.token,
        })
    assert cli.main([*args, "--role", "planner"]) == 1
    assert sum(method == "POST" for method, _, _ in host.requests) == int(phase == "application")
    out, err = capsys.readouterr()
    assert "2100-01-01 00:00:00 UTC" in err and host.origin + "/account?tab=feedback" in err
    assert "unrelated.invalid" not in out + err and "pmt_" not in out + err


@pytest.mark.parametrize("phase", ["health", "status", "application", "device"])
def test_reject_cross_account_results(application, phase, device_home, capsys):
    host, args = application
    if phase == "health":
        host.get_results["/api/health"] = (200, {"ok": True, "role": "prover", "member_id": host.token})
    elif phase == "status":
        host.get_results[STATUS][1]["member_id"] = "another"
    elif phase == "application":
        host.planner_apply_result[1]["member_id"] = "another"
    else:
        host.device_poll_error = (200, {"status": "approved", "member_id": "another",
                                         "issued": {"planner": dict(host.device_pats["planner"], member_id="another")}})
    assert cli.main([*args, "--install", "planner"]) == 1
    assert not list(device_home.rglob("*token"))
    paths = [p for _, p, _ in host.requests]
    assert paths.count(APPLY) == int(phase in ("application", "device"))
    assert paths.count("/auth/github/device/start") == int(phase == "device")
    out, err = capsys.readouterr()
    assert "pmt_" not in out + err


@pytest.mark.parametrize("status", [400, 401, 403, 404, 429, 503])
def test_application_failure_never_retries_or_echoes_response(application, status, capsys):
    host, args = application
    host.planner_apply_result = (status, {"error": "private text", "message": host.token})
    assert cli.main([*args, "--role", "planner"]) == 1
    assert [p for method, p, _ in host.requests if method == "POST"] == [APPLY]
    out, err = capsys.readouterr()
    assert f"HTTP {status}" in err and "private text" not in out + err and host.token not in out + err


def test_unknown_application_outcome_does_not_replay(application, monkeypatch, capsys):
    host, args = application
    request = device_login.request
    attempts = []

    def disconnected(url, path, token=None, data=None):
        if path == APPLY:
            attempts.append(data)
            raise URLError("private " + token)
        return request(url, path, token, data)

    monkeypatch.setattr(device_login, "request", disconnected)
    assert cli.main([*args, "--role", "planner"]) == 1
    assert attempts == [b"{}"]
    assert all(method == "GET" for method, _, _ in host.requests)
    out, err = capsys.readouterr()
    assert "结果未知" in err and "private" not in out + err and host.token not in out + err


@pytest.mark.parametrize("role", ["draft_verifier", "trusted_verifier"])
@pytest.mark.parametrize("private", [True, False])
def test_named_verifier_can_read_personal_feedback_but_not_apply(fake_host, capsys, role, private):
    with fake_host as host:
        host.get_results["/api/health"] = (200, {"ok": True, "role": role, "member_id": "m1"})
        caps = {"capabilities": ["planner_flow"], "service": "ProofMesh", "recommended_client_version": "4.2.3"}
        host.get_results["/api/runtime"] = (401, {}) if private else (200, caps)
        host.get_results["/api/web/bootstrap"] = (200, caps)
        host.get_results[STATUS] = (200, {"is_planner": False, "audit_status": "none"})
        host.get_results[FEEDBACK] = (200, {"tickets": [{"status": "resolved", "admin_reply": "已核对"}]})
        host.draft_enroll = (200, {"trusted": True, "ready": True})
        assert cli.main(["doctor", "--url", host.origin, "--proxy", "direct", "--token", host.token]) == 0
        paths = [path for _, path, _ in host.requests]
        assert paths.count(STATUS) == paths.count(FEEDBACK) == 1 and APPLY not in paths
        assert "/v1/enroll" in paths
        out = capsys.readouterr().out
        assert "已核对" in out and "不能用于开通 Planner" in out and "verifier enroll OK" in out


@pytest.mark.parametrize(("role", "limit", "reset", "expected"), [
    ("admin", 0, 0, "管理员凭据免建题限额"),
    ("prover", 0, 0, "暂停建题"),
    ("planner", 2, 90, "90 秒后可用"),
])
def test_quota_override_reset_exemption_and_grant(fake_host, capsys, role, limit, reset, expected):
    with fake_host as host:
        host.get_results.update({
            "/api/health": (200, {"ok": True, "role": role, "member_id": "m1"}),
            "/api/runtime": (200, {"service": "ProofMesh", "capabilities": ["planner_flow"]}),
            STATUS: (200, {
                "is_planner": True, "audit_status": "approved", "hourly_task_limit": limit,
                "hourly_task_limit_overridden": True, "remaining_this_hour": 0,
                "used_in_last_hour": 2, "next_reset_in_secs": reset,
            }),
            FEEDBACK: (200, {"tickets": [{"status": "approved", "granted_hourly_limit": 7}]}),
        })
        assert cli.main(["doctor", "--url", host.origin, "--proxy", "direct", "--token", host.token]) == 0
        output = capsys.readouterr().out
        assert expected in output and "批复每小时上限 7" in output
        assert ("个人配额" in output) == (role != "admin")
        assert ("另行签发" in output) == (role == "prover")
        assert " | 0 秒后" not in output
        assert ("暂停建题" in output) == (role == "prover")


@pytest.mark.parametrize(("limit", "seconds", "expected"), [(0, 0, "恢复配额"), (2, 47, "等待 47 秒")])
def test_api_rate_limit_preserves_host_cooldown_and_local_feedback_link(monkeypatch, capsys, limit, seconds, expected):
    calls = []

    def rejected(url, path, token, data):
        calls.append(path)
        payload = (f'{{"error":"PLANNER_TASK_RATE_LIMITED","limit_per_hour":{limit},'
                   f'"retry_after_seconds":{seconds},"ai_hint":"{token}","feedback_url":"https://foreign.invalid"}}')
        raise HTTPError(url + path, 429, "limit", {}, BytesIO(payload.encode()))

    monkeypatch.setattr(device_login, "request", rejected)
    assert cli.main(["api", "/api/tasks", "--data", "{}", "--url", "https://host.example",
                     "--proxy", "direct", "--token", "private-test"]) == 1
    text = capsys.readouterr().err
    assert calls == ["/api/tasks"]
    assert "PLANNER_TASK_RATE_LIMITED" in text and expected in text
    assert "https://host.example/account?tab=feedback" in text
    assert not any(secret in text for secret in ("private-test", "foreign.invalid", "等待 0 秒"))


@pytest.mark.parametrize("site,owner,expected", [
    ("https://other.invalid", "m1", "其他站点"),
    (None, "another", "账号不一致"),
    (None, "m1", None),
])
def test_application_binds_installer_file_to_site_and_member(application, device_home, site, owner, expected, capsys):
    host, args = application
    path = (device_home / ".config/proofmesh" / (site or host.origin).encode().hex()
            / owner.encode().hex() / "prover.token")
    path.parent.mkdir(parents=True)
    path.write_text(host.token, encoding="ascii")
    path.chmod(0o600)
    assert cli.main([*args[:-1], str(path), "--install", "planner"]) == int(expected is not None)
    out, err = capsys.readouterr()
    assert "pmt_" not in out + err
    if expected:
        assert expected in err
        assert all(method == "GET" for method, _, _ in host.requests)
        if site:
            assert not host.requests
    else:
        assert sum(path == APPLY for _, path, _ in host.requests) == 1


def test_application_rejects_symlink(application, device_home):
    host, args = application
    link = device_home / "link"
    try:
        link.symlink_to(args[-1])
    except OSError:
        pytest.skip("creating symlinks requires platform support")
    assert cli.main([*args[:-1], str(link), "--role", "planner"]) == 1
    assert not host.requests


@pytest.mark.parametrize("status,body", [
    (404, {"error": "route_not_taken_over"}),
    (200, {"roles": ["trusted_verifier"]}),
    (200, {"is_planner": True, "audit_status": "revoked"}),
    (200, {"is_planner": 0}),
    (200, {"audit_status": "unknown"}),
])
def test_no_write_when_host_or_role_is_not_eligible(application, status, body, capsys):
    host, args = application
    host.get_results[STATUS] = (status, {**host.get_results[STATUS][1], **body})
    assert cli.main([*args, "--role", "planner"]) == 1
    assert all(method == "GET" for method, _, _ in host.requests)
    out, err = capsys.readouterr()
    assert host.token not in out + err
    if status == 404:
        assert host.origin + "/account" in err


def test_expired_cooldown_allows_explicit_application_for_legacy_member(application):
    host, args = application
    host.get_results[STATUS][1].update(roles=["member"], audit_status="revoked", cooldown_until=1)
    assert cli.main([*args, "--role", "planner"]) == 0
    assert sum(path == APPLY for _, path, _ in host.requests) == 1
