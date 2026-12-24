"""Issue #82 regression guards: real local proxies, credential modes/symlinks,
role-mismatched token reuse, retry boundaries, and install.sh failure exit codes.
"""

import io
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request
from unittest.mock import Mock

import pytest

from proofmesh_client import bundle, cli, device_login, network, stdio
from fake_host import FakeHost


@pytest.fixture
def home(monkeypatch, tmp_path):
    path = tmp_path / "home"
    path.mkdir()
    for key in ("HOME", "USERPROFILE", "LOCALAPPDATA"):
        monkeypatch.setenv(key, str(path))
    monkeypatch.setattr(device_login.time, "sleep", lambda _: None)
    return path


@pytest.fixture
def clean_proxy_env(monkeypatch):
    for key in (
        "http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY",
        "all_proxy", "ALL_PROXY", "no_proxy", "NO_PROXY", "PROOFMESH_PROXY",
        "REQUEST_METHOD",
    ):
        monkeypatch.delenv(key, raising=False)


def _serve(handler_cls):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    srv.daemon_threads = True
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, thread


def _stop_server(srv, thread):
    srv.shutdown()
    srv.server_close()
    thread.join(timeout=5)


# ---------------------------------------------------------------------------
# 1. Real local proxy guards (no mocked probe_host)
# ---------------------------------------------------------------------------

@pytest.fixture
def http_status_proxy():
    servers = []

    def make(status):
        requests_seen = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                requests_seen.append(self.path)
                body = b"proxy failure"
                self.send_response(status)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv, thread = _serve(Handler)
        servers.append((srv, thread))
        proxy_url = f"http://user:proxy-secret@127.0.0.1:{srv.server_port}"
        return proxy_url, requests_seen

    yield make
    for srv, thread in servers:
        _stop_server(srv, thread)


@pytest.mark.parametrize("status", [407, 502, 503, 504])
def test_real_http_proxy_error_statuses_fail_probe_and_preflight_without_leaking_credentials(
    status, http_status_proxy, clean_proxy_env, monkeypatch
):
    # Avoid external DNS lookups while exercising the real urllib proxy chain.
    monkeypatch.setattr(network, "resolve_ips", lambda url: ([], "DNS 解析失败 (offline test)"))
    proxy_url, requests_seen = http_status_proxy(status)

    result = network.probe_host("http://host.invalid", route="explicit", proxy_url=proxy_url, timeout=3)
    assert not result.ok
    assert result.route == "explicit"
    assert result.status == status
    assert f"HTTP {status}" in result.error
    assert "proxy-secret" not in result.error and "user:" not in result.error
    # Absolute-form request proves urllib sent the probe through the local proxy.
    assert requests_seen == ["http://host.invalid/api/web/bootstrap"]

    with pytest.raises(ValueError) as excinfo:
        network.preflight_and_select("http://host.invalid", proxy_url, always_probe=True, timeout=3)
    message = str(excinfo.value)
    assert f"HTTP {status}" in message
    assert "doctor --url http://host.invalid" in message
    assert f"http://***@127.0.0.1:{proxy_url.rsplit(':', 1)[1]}" in message
    assert "proxy-secret" not in message and "user:" not in message


@pytest.mark.parametrize("via_preflight", [False, True])
def test_real_https_proxy_connect_407_fails_and_redacts_credentials(via_preflight, clean_proxy_env, monkeypatch):
    monkeypatch.setattr(network, "resolve_ips", lambda url: ([], "DNS 解析失败 (offline test)"))
    requests_seen = []

    class ConnectProxy(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_CONNECT(self):
            requests_seen.append(self.path)
            self.send_response(407, "Proxy Authentication Required")
            self.send_header("Content-Length", "0")
            self.end_headers()

    srv, thread = _serve(ConnectProxy)
    try:
        proxy_url = f"http://user:proxy-secret@127.0.0.1:{srv.server_port}"
        if not via_preflight:
            result = network.probe_host("https://host.invalid", route="explicit", proxy_url=proxy_url, timeout=3)
            assert not result.ok
            assert "407" in result.error
            assert "proxy-secret" not in result.error and "user:" not in result.error
            message = network._failure_message(
                "https://host.invalid", [], "DNS 解析失败", result, None, "命令行 --proxy"
            )
            assert "407" in message
            assert "proxy-secret" not in message and "user:" not in message
            assert "doctor --url https://host.invalid" in message
        else:
            with pytest.raises(ValueError) as excinfo:
                network.preflight_and_select("https://host.invalid", proxy_url, always_probe=True, timeout=3)
            message = str(excinfo.value)
            assert "407" in message
            assert "proxy-secret" not in message and "user:" not in message
            assert "doctor --url https://host.invalid" in message
        assert requests_seen and all("host.invalid:443" == entry for entry in requests_seen)
    finally:
        _stop_server(srv, thread)


def test_explicit_proxy_success_preflight_output_is_redacted(clean_proxy_env, monkeypatch, capsys):
    monkeypatch.setattr(network, "resolve_ips", lambda url: ([], "DNS 解析失败 (offline test)"))
    requests_seen = []

    class OkProxy(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            requests_seen.append(self.path)
            payload = b'{"version":"4.0.0"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    srv, thread = _serve(OkProxy)
    try:
        proxy_url = f"http://user:secretpw@127.0.0.1:{srv.server_port}"
        sel = network.preflight_and_select(
            "http://host.invalid", proxy_url, always_probe=True, timeout=3
        )
        assert sel.proxy_url == proxy_url
        assert sel.requested == proxy_url
        assert requests_seen == ["http://host.invalid/api/web/bootstrap"]
        out = capsys.readouterr().out
        assert "网络预检通过" in out
        assert f"http://***@127.0.0.1:{srv.server_port}" in out
        assert network.redact_proxy(proxy_url) in out
        assert "secretpw" not in out and "user:" not in out
    finally:
        _stop_server(srv, thread)


# ---------------------------------------------------------------------------
# 2. Credential directory permissions & symlink rejection
# ---------------------------------------------------------------------------

def test_login_install_creates_leaf_dir_0700_and_token_0600_under_umask_022(home, monkeypatch, capsys):
    # POSIX mode bits are only meaningful on POSIX (Windows st_mode is always 0o40777).
    if os.name != "posix":
        pytest.skip("POSIX umask and mode-bit semantics")
    old_umask = os.umask(0o022)
    try:
        with FakeHost() as host:
            rc = cli.main(["login", "--url", host.origin, "--install", "prover"])
    finally:
        os.umask(old_umask)
    assert rc == 0
    tokens = list(home.rglob("prover.token"))
    assert len(tokens) == 1
    token_path = tokens[0]
    assert token_path.parent.stat().st_mode & 0o777 == 0o700
    assert token_path.stat().st_mode & 0o777 == 0o600


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink and permission semantics")
@pytest.mark.parametrize("link_kind", ["token_file", "host_dir", "member_dir"])
def test_login_install_rejects_symlinked_credential_paths_without_touching_target(
    link_kind, home, tmp_path, capsys
):
    outside = tmp_path / f"outside_{link_kind}"
    outside_file = outside / "sentinel.txt"
    member_hex = "m1".encode().hex()

    with FakeHost(roles=["prover"]) as host:
        url_hex = host.origin.encode().hex()
        config_root = home / ".config/proofmesh"
        host_dir = config_root / url_hex
        member_dir = host_dir / member_hex
        token_path = member_dir / "prover.token"

        if link_kind == "token_file":
            # Real prior install gives a valid existing layout; replace leaf token by symlink.
            assert cli.main(["login", "--url", host.origin, "--install", "prover"]) == 0
            capsys.readouterr()
            token = token_path.read_text(encoding="utf-8").strip()
            outside.write_bytes(token.encode() + b"\n")
            token_path.unlink()
            token_path.symlink_to(outside)
            original_target = outside.read_bytes()
        elif link_kind == "host_dir":
            config_root.mkdir(parents=True)
            outside.mkdir()
            outside_file.write_text("keep-me", encoding="utf-8")
            host_dir.symlink_to(outside, target_is_directory=True)
            original_target = outside_file.read_bytes()
        else:
            host_dir.mkdir(parents=True)
            outside.mkdir()
            outside_file.write_text("keep-me", encoding="utf-8")
            member_dir.symlink_to(outside, target_is_directory=True)
            original_target = outside_file.read_bytes()

        rc = cli.main(["login", "--url", host.origin, "--install", "prover"])

    captured = capsys.readouterr()
    assert rc == 1
    if link_kind == "token_file":
        assert token not in (captured.out + captured.err)
        assert outside.is_file()
        assert outside.read_bytes() == original_target
        assert token_path.is_symlink()
    else:
        assert outside_file.read_bytes() == original_target
        # Nothing may be written through the symlinked directory into the outside target.
        assert sorted(p.name for p in outside.iterdir()) == ["sentinel.txt"]


# ---------------------------------------------------------------------------
# 3. Mismatched-role existing token is not reused as success (M7 guard)
# ---------------------------------------------------------------------------

def test_install_with_role_mismatched_existing_token_does_not_reuse_or_reach_mcp(home, capsys):
    # Menu option "1" = prover, "3" = planner (device_login.MODES).
    with FakeHost(roles=["planner", "prover"]) as host:
        assert cli.main(["login", "--url", host.origin, "--install", "1", "3"]) == 0
        tokens = {p.name: p for p in home.rglob("*.token")}
        planner_path, prover_path = tokens["planner.token"], tokens["prover.token"]
        prover_pat = prover_path.read_text(encoding="utf-8").strip()
        planner_path.write_text(prover_pat + "\n", encoding="utf-8")

        host.requests.clear()
        host.mcp_calls.clear()
        rc = cli.main(["login", "--url", host.origin, "--install", "3"])
        captured = capsys.readouterr()

        assert rc == 1
        assert prover_pat not in (captured.out + captured.err)
        assert not [r for r in host.requests if r[1] == "/mcp"]
        assert host.mcp_calls == []
        # It still never overwrote the file with a newly issued planner PAT behind the user's back.
        assert planner_path.read_text(encoding="utf-8").strip() == prover_pat


# ---------------------------------------------------------------------------
# 4. Retry boundaries (open_query)
# ---------------------------------------------------------------------------

def _http_failure(code, retry_after):
    headers = {} if retry_after is None else {"Retry-After": retry_after}
    return HTTPError("https://example.test/api", code, "error", headers, io.BytesIO(b"{}"))


@pytest.mark.parametrize("delay", ["0", "-1", " 3", "+1", "00"])
def test_retry_rejects_zero_negative_or_out_of_window_retry_after(monkeypatch, delay):
    sleep = Mock()
    opener = Mock()
    opener.open.side_effect = lambda *a, **kw: (_ for _ in ()).throw(_http_failure(429, delay))
    monkeypatch.setattr(stdio, "opener", opener)
    monkeypatch.setattr(stdio.time, "sleep", sleep)
    req = Request("https://example.test/api/tasks")

    with pytest.raises(HTTPError):
        stdio.open_query(req, timeout=10, retryable=True)

    assert opener.open.call_count == 1
    sleep.assert_not_called()


def test_retry_strips_surrounding_whitespace_on_valid_short_retry_after(monkeypatch):
    """Confirm .strip() semantics explicitly so whitespace handling is intentional."""
    opener = Mock()
    ok_reply = io.BytesIO(b"{}")
    opener.open.side_effect = [_http_failure(429, " 1 "), ok_reply]
    monkeypatch.setattr(stdio, "opener", opener)
    sleep = Mock()
    monkeypatch.setattr(stdio.time, "sleep", sleep)

    assert stdio.open_query(Request("https://example.test/api/tasks"), timeout=10, retryable=True) is ok_reply
    assert opener.open.call_count == 2
    sleep.assert_called_once_with(1)


@pytest.mark.parametrize("status", [500, 502, 503])
def test_non_429_with_short_retry_after_is_never_replayed(monkeypatch, status):
    opener = Mock()
    opener.open.side_effect = lambda *a, **kw: (_ for _ in ()).throw(_http_failure(status, "1"))
    monkeypatch.setattr(stdio, "opener", opener)
    sleep = Mock()
    monkeypatch.setattr(stdio.time, "sleep", sleep)

    with pytest.raises(HTTPError) as excinfo:
        stdio.open_query(Request("https://example.test/api/tasks"), timeout=10, retryable=True)

    assert excinfo.value.code == status
    assert opener.open.call_count == 1
    sleep.assert_not_called()


def test_429_without_retryable_flag_is_never_replayed(monkeypatch):
    opener = Mock()
    opener.open.side_effect = lambda *a, **kw: (_ for _ in ()).throw(_http_failure(429, "1"))
    monkeypatch.setattr(stdio, "opener", opener)
    sleep = Mock()
    monkeypatch.setattr(stdio.time, "sleep", sleep)

    with pytest.raises(HTTPError):
        stdio.open_query(Request("https://example.test/api/tasks"), timeout=10, retryable=False)

    assert opener.open.call_count == 1
    sleep.assert_not_called()


def test_retry_does_not_send_second_request_when_sleep_exhausts_budget(monkeypatch):
    clock = [0.0]
    opener = Mock()
    opener.open.side_effect = lambda *a, **kw: (_ for _ in ()).throw(_http_failure(429, "1"))
    monkeypatch.setattr(stdio, "opener", opener)
    monkeypatch.setattr(stdio.time, "monotonic", lambda: clock[0])

    def fake_sleep(seconds):
        # Passes the pre-sleep budget check (timeout=2 > delay=1), then stalls past deadline.
        clock[0] += seconds + 4.0

    monkeypatch.setattr(stdio.time, "sleep", fake_sleep)

    with pytest.raises(HTTPError):
        stdio.open_query(Request("https://example.test/api/tasks"), timeout=2, retryable=True)

    assert opener.open.call_count == 1


# ---------------------------------------------------------------------------
# 5. install.sh artifact download failure exit codes (POSIX)
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def built_bundle(tmp_path_factory):
    outdir = tmp_path_factory.mktemp("bundle-dist")
    bundle.build(outdir)
    return outdir


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell installer")
@pytest.mark.parametrize("mode", ["missing_pyz_404", "sha256_mismatch"])
def test_install_sh_download_failures_exit_nonzero_and_leave_no_partial_artifacts(
    mode, built_bundle, tmp_path
):
    real_sha = (built_bundle / "client.pyz.sha256").read_text(encoding="utf-8")

    class OriginServer(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path == "/client.pyz" and mode == "sha256_mismatch":
                data = b"corrupted client bundle"
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            elif self.path == "/client.pyz.sha256":
                body = real_sha.encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                body = b"not found"
                self.send_response(404)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

    srv, thread = _serve(OriginServer)
    try:
        origin = f"http://127.0.0.1:{srv.server_port}"
        script = (built_bundle / "install.sh").read_text(encoding="utf-8").replace("__ORIGIN__", origin)
        fake_home = tmp_path / "home"
        fake_home.mkdir()
        env = {
            k: v for k, v in os.environ.items()
            if k.lower() not in ("http_proxy", "https_proxy", "all_proxy", "no_proxy")
        }
        env["HOME"] = str(fake_home)
        result = subprocess.run(
            ["sh", "-s", "--", "prover"],
            input=script, text=True, capture_output=True,
            env=env, cwd=str(tmp_path), timeout=30,
        )
        assert result.returncode != 0
        if mode == "missing_pyz_404":
            assert result.returncode == 22, result.stderr
        else:
            assert result.returncode == 1, result.stderr
        data_dir = fake_home / ".local/share/ProofMesh/v3"
        leftovers = list(data_dir.glob(".client-*")) if data_dir.is_dir() else []
        assert leftovers == []
        assert not (data_dir / "client.pyz").exists()
    finally:
        _stop_server(srv, thread)
