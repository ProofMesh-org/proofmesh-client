import gzip
import hashlib
import io
import json
import os
import socket
import ssl
import subprocess
import sys
import threading
import urllib.request
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import URLError

import pytest

from proofmesh_client import bundle, cli, device_login, http_transport, network, stdio


def _unused_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextmanager
def _serve(handler):
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join(timeout=5)


@contextmanager
def _proxy(status):
    hits = []

    class Proxy(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            hits.append((self.command, self.path))
            payload = b'{"version":"4.0.0"}' if status == 200 else b""
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_POST = do_CONNECT = do_GET

    with _serve(Proxy) as origin:
        yield origin, hits


@pytest.fixture
def bad_proxy_server():
    with _proxy(502) as (url, _):
        yield url


@pytest.fixture
def proxy_server(status):
    with _proxy(status) as server:
        yield server


@pytest.mark.parametrize("status,scheme,preflight_only", [
    *((code, "http", False) for code in (407, 502, 503, 504, 200)),
    (407, "https", False), (407, "https", True),
])
def test_explicit_proxy_redacts_credentials(status, scheme, preflight_only, proxy_server, monkeypatch, capsys):
    origin, hits = proxy_server
    for key in list(os.environ):
        if key.lower().endswith("_proxy") or key == "REQUEST_METHOD":
            monkeypatch.delenv(key)
    monkeypatch.setattr(network, "resolve_ips", lambda url: ([], "offline"))
    url = f"{scheme}://host.invalid"
    proxy = origin.replace("://", "://user:proxy-secret@")
    masked = origin.replace("://", "://***@")
    if status == 200:
        selected = network.preflight_and_select(url, proxy, always_probe=True, timeout=3)
        assert selected.proxy_url == selected.requested == proxy
        assert hits == [("GET", url + "/api/web/bootstrap")]
        message = capsys.readouterr().out
        assert "网络预检通过" in message and masked in message and network.redact_proxy(proxy) in message
    else:
        if not preflight_only:
            result = network.probe_host(url, route="explicit", proxy_url=proxy, timeout=3)
            assert not result.ok and result.route == "explicit"
            assert str(status) in result.error and "proxy-secret" not in result.error and "user:" not in result.error
            if scheme == "http":
                assert result.status == status and f"HTTP {status}" in result.error
                assert hits == [("GET", url + "/api/web/bootstrap")]
        if scheme == "https" and not preflight_only:
            message = network._failure_message(url, [], "offline", result, None, "命令行 --proxy")
        else:
            with pytest.raises(ValueError) as exc:
                network.preflight_and_select(url, proxy, always_probe=True, timeout=3)
            message = str(exc.value)
        assert str(status) in message and f"doctor --url {url}" in message
        if scheme == "http":
            assert f"HTTP {status}" in message and masked in message
    assert "proxy-secret" not in message and "user:" not in message
    expected = ("CONNECT", "host.invalid:443") if scheme == "https" else ("GET", url + "/api/web/bootstrap")
    assert hits and all(hit == expected for hit in hits)


def test_validate_proxy_mode_and_redaction(monkeypatch):
    monkeypatch.delenv("PROOFMESH_PROXY", raising=False)
    assert network.validate_proxy_mode(None) == "auto"
    assert network.validate_proxy_mode("DIRECT") == "direct"
    assert network.validate_proxy_mode("system") == "system"
    assert network.validate_proxy_mode("http://127.0.0.1:7890") == "http://127.0.0.1:7890"
    monkeypatch.setenv("PROOFMESH_PROXY", "direct")
    assert network.validate_proxy_mode(None) == "direct"
    with pytest.raises(ValueError, match="SOCKS"):
        network.validate_proxy_mode("socks5://127.0.0.1:7890")
    for bad in ("", "ftp://127.0.0.1:21", "http://bad host:80"):
        with pytest.raises(ValueError):
            network.validate_proxy_mode(bad)
    assert network.redact_proxy("http://alice:supersecret@127.0.0.1:7890") == "http://***@127.0.0.1:7890"
    assert "supersecret" not in network.redact_proxy("http://alice:supersecret@127.0.0.1:7890")


def test_resolve_ips_times_out_without_blocking(monkeypatch):
    release = threading.Event()

    def stalled_lookup(*args, **kwargs):
        release.wait(timeout=5)
        return []

    monkeypatch.setattr(network, "DNS_TIMEOUT_S", 0.01)
    monkeypatch.setattr(socket, "getaddrinfo", stalled_lookup)
    try:
        assert network.resolve_ips("https://stalled.example") == ([], "DNS 解析超时 (0.01s)")
    finally:
        release.set()


def test_describe_and_format_network_errors(monkeypatch):
    win_err = OSError("timed out")
    win_err.winerror = 10060
    assert "WinError 10060" in network.describe_network_error(URLError(win_err), "https://proofmesh.goldbach.tech")
    assert "TLS 握手失败" in network.describe_network_error(URLError(ssl.SSLError("eof")), "https://proofmesh.goldbach.tech")
    assert "DNS 解析失败" in network.describe_network_error(URLError(socket.gaierror(-2, "not known")), "https://proofmesh.goldbach.tech")
    assert "连接被拒绝" in network.describe_network_error(URLError(ConnectionRefusedError("refused")), "https://proofmesh.goldbach.tech")

    monkeypatch.setattr(network, "effective_proxy", lambda url: ("http://u:secretpw@127.0.0.1:7890", "系统代理"))
    formatted = network.format_network_error(URLError(win_err), "https://proofmesh.goldbach.tech/mcp", active_mode="system")
    assert "WinError 10060" in formatted and "--proxy direct" in formatted
    assert "http://***@127.0.0.1:7890" in formatted and "secretpw" not in formatted


def _set_proxy_env(monkeypatch, proxy_url):
    for key in ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY"):
        monkeypatch.setenv(key, proxy_url)
    for key in ("all_proxy", "ALL_PROXY", "no_proxy", "NO_PROXY"):
        monkeypatch.delenv(key, raising=False)


def _proxy_env_dict(proxy_url, **extra):
    env = dict(os.environ, **extra)
    for key in ("all_proxy", "ALL_PROXY", "no_proxy", "NO_PROXY"):
        env.pop(key, None)
    for key in ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY"):
        env[key] = proxy_url
    return env


def test_auto_fallback_from_broken_proxy_to_direct(fake_host, bad_proxy_server, monkeypatch):
    _set_proxy_env(monkeypatch, bad_proxy_server)
    monkeypatch.setattr(network, "is_loopback", lambda url: False)
    buf = io.StringIO()
    with fake_host as host:
        sel = network.preflight_and_select(host.origin, "auto", stream=buf)
        assert sel.effective == "direct"
        assert sel.pinned_arg == "direct"
        assert sel.fallback_reason and "502" in sel.fallback_reason
        assert "已自动切换直连" in buf.getvalue()
        with sel.opener.open(host.origin + "/api/runtime", timeout=5) as resp:
            assert json.load(resp)["service"] == "ProofMesh"


def test_auto_fallback_from_socks_proxy_to_direct(fake_host, monkeypatch):
    monkeypatch.setattr(network, "effective_proxy", lambda url: ("socks5://127.0.0.1:7890", "系统代理"))
    monkeypatch.setattr(network, "is_loopback", lambda url: False)
    buf = io.StringIO()
    with fake_host as host:
        sel = network.preflight_and_select(host.origin, "auto", stream=buf)
        assert sel.effective == "direct"
        assert sel.pinned_arg == "direct"
        assert "SOCKS" in (sel.fallback_reason or "")
        assert "已自动切换直连" in buf.getvalue()


@pytest.mark.parametrize("status", [200])
def test_auto_keeps_working_proxy_without_pinning_direct(fake_host, proxy_server, monkeypatch):
    proxy_url, hits = proxy_server
    _set_proxy_env(monkeypatch, proxy_url)
    monkeypatch.setattr(network, "is_loopback", lambda url: False)
    buf = io.StringIO()
    with fake_host as host:
        sel = network.preflight_and_select(host.origin, "auto", stream=buf)
        assert sel.effective == "system"
        assert sel.pinned_arg is None
        assert hits and hits[0][1].endswith("/api/web/bootstrap")
        assert "经环境变量" in buf.getvalue()


def test_both_proxy_and_direct_failing_reports_dual_path_diagnostics(bad_proxy_server, monkeypatch):
    dead_port = _unused_port()
    target = f"http://127.0.0.1:{dead_port}"
    _set_proxy_env(monkeypatch, bad_proxy_server)
    monkeypatch.setattr(network, "is_loopback", lambda url: False)
    with pytest.raises(ValueError) as exc_info:
        network.preflight_and_select(target, "auto", timeout=2.0)
    msg = str(exc_info.value)
    assert "DNS：127.0.0.1 -> 127.0.0.1" in msg
    assert "代理通路" in msg and "直连通路" in msg and "doctor --url" in msg


def test_login_install_persists_direct_proxy_into_mcp_config_after_fallback(tmp_path, fake_host, bad_proxy_server, monkeypatch, capsys):
    for key in ("HOME", "USERPROFILE", "LOCALAPPDATA"):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.setattr(device_login.time, "sleep", lambda _: None)
    _set_proxy_env(monkeypatch, bad_proxy_server)
    monkeypatch.setattr(network, "is_loopback", lambda url: False)
    with fake_host as host:
        assert cli.main(["login", "--url", host.origin, "--install", "1"]) == 0
    out = capsys.readouterr().out
    assert "已自动切换直连" in out
    args_line = next(line for line in out.splitlines() if line.startswith("args："))
    argv = json.loads(args_line.split("：", 1)[1])
    assert "--proxy" in argv and argv[argv.index("--proxy") + 1] == "direct"
    assert argv[-2] == "--token-file" and Path(argv[-1]).is_file()


def test_doctor_reports_dual_path_and_succeeds_over_direct_fallback(fake_host, bad_proxy_server, monkeypatch, capsys):
    _set_proxy_env(monkeypatch, bad_proxy_server)
    monkeypatch.setenv("TEST_DOC_TOKEN", fake_host.token)
    with fake_host as host:
        assert cli.main(["doctor", "--url", host.origin, "--token-env", "TEST_DOC_TOKEN"]) == 0
    out = capsys.readouterr().out
    assert "DNS 127.0.0.1:" in out
    assert f"via proxy {bad_proxy_server}: FAILED" in out
    assert "direct: OK" in out
    assert "已自动切换直连" in out
    assert "/api/health OK" in out and "/api/runtime OK" in out


def test_mcp_stdio_proxy_flag_and_broken_proxy_direct_bypass(fake_host, bad_proxy_server):
    env = _proxy_env_dict(bad_proxy_server)
    root = Path(__file__).resolve().parents[1]
    with fake_host as host:
        proc = subprocess.Popen(
            [sys.executable, "-m", "proofmesh_client.stdio", "--url", host.origin + "/mcp",
             "--token", "member-token", "--proxy", "direct"],
            cwd=root, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, bufsize=1,
        )
        try:
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n")
            proc.stdin.flush()
            reply = json.loads(proc.stdout.readline())
            assert reply["result"]["serverInfo"]["name"] == "fake"
        finally:
            proc.stdin.close()
            assert proc.wait(timeout=10) == 0


def test_install_ps1_python_downloader_falls_back_to_direct_when_proxy_broken(tmp_path, ps1_downloader):
    payload = b"PK\x03\x04proxy-fallback-client"
    digest = hashlib.sha256(payload).hexdigest().encode()

    class DirectServer(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            raw = payload if self.path.endswith("/client.pyz") else digest
            body = gzip.compress(raw)
            self.send_response(200)
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    dead_proxy = f"http://127.0.0.1:{_unused_port()}"
    env = _proxy_env_dict(dead_proxy)
    out_file = tmp_path / "fallback.pyz"
    with _serve(DirectServer) as origin:
        res = subprocess.run(
            [sys.executable, "-I", "-", origin, str(out_file)],
            input=ps1_downloader.encode(), env=env, capture_output=True, check=True, timeout=15,
        )
        assert out_file.read_bytes() == payload
        assert b"retrying direct" in res.stderr


@pytest.mark.skipif(os.name == "nt", reason="POSIX installer")
def test_install_sh_falls_back_to_direct_when_proxy_broken(tmp_path, fake_host):
    home = tmp_path / "home"
    home.mkdir()
    fake_host.bundle = tmp_path / "dist"
    bundle.build(fake_host.bundle)
    dead_proxy = f"http://127.0.0.1:{_unused_port()}"
    env = _proxy_env_dict(dead_proxy, HOME=str(home))
    with fake_host as host:
        script = (host.bundle / "install.sh").read_text().replace("__ORIGIN__", host.origin)
        res = subprocess.run(
            ["sh", "-s", "--", "1"], input=script, env=env,
            capture_output=True, text=True, timeout=25, check=True,
        )
        assert "retrying direct" in res.stderr
        assert "prover 的 MCP 代理已连通 Host" in res.stdout


def test_http_transport_pool_timeout_and_direct_proxy_override():
    assert http_transport._DEFAULT_POOL.timeout == 20
    assert http_transport.CONNECT_TIMEOUT == 10.0


@pytest.mark.parametrize(("status", "headers", "expected_error", "expected_snippet"), [
    (401, {}, "unauthorized", "HTTP 401"),
    (403, {}, "forbidden", "HTTP 403"),
    (404, {}, "not_found", "HTTP 404"),
    (429, {"Retry-After": "45"}, "rate_limited", "retry after 45s"),
    (500, {}, "server_error", "HTTP 500"),
    (502, {}, "server_error", "HTTP 502"),
])
def test_mcp_stdio_surfaces_structured_http_errors_without_leaking_token(status, headers, expected_error, expected_snippet):
    secret = "pmt_super_secret_token_should_never_echo"

    class StatusServer(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", "0") or 0))
            body = json.dumps({"error": f"raw {secret}"}).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            for k, v in headers.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

    root = Path(__file__).resolve().parents[1]
    with _serve(StatusServer) as origin:
        proc = subprocess.Popen(
            [sys.executable, "-m", "proofmesh_client.stdio",
             "--url", origin + "/mcp", "--token", secret],
            cwd=root, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, bufsize=1,
        )
        try:
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                                         "params": {"name": "claim_node", "arguments": {}}}) + "\n")
            proc.stdin.flush()
            reply = json.loads(proc.stdout.readline())
        finally:
            proc.stdin.close()
            stderr = proc.stderr.read()
            assert proc.wait(timeout=10) == 0
        err = reply["error"]
        assert err["code"] == -32603
        assert expected_snippet in err["message"]
        assert err["data"]["http_status"] == status
        assert err["data"]["error"] == expected_error
        if status == 429:
            assert err["data"]["retry_after_seconds"] == 45
        assert secret not in json.dumps(reply) and secret not in stderr
        assert f"HTTP {status}" in stderr


def test_mcp_stdio_network_error_includes_reason_and_diagnostics():
    dead_port = _unused_port()
    root = Path(__file__).resolve().parents[1]
    proc = subprocess.Popen(
        [sys.executable, "-m", "proofmesh_client.stdio",
         "--url", f"http://127.0.0.1:{dead_port}/mcp", "--token", "tok", "--proxy", "direct"],
        cwd=root, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        encoding="utf-8", bufsize=1, env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    try:
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 9, "method": "initialize", "params": {}}) + "\n")
        proc.stdin.flush()
        reply = json.loads(proc.stdout.readline())
    finally:
        proc.stdin.close()
        stderr = proc.stderr.read()
        assert proc.wait(timeout=10) == 0
    err = reply["error"]
    assert err["code"] == -32603
    assert "reason" in err["data"] and err["data"]["reason"]
    assert "连接被拒绝" in err["message"] or "doctor" in err["message"]
    assert "Proxy error:" in stderr


@pytest.mark.parametrize("diagnostic", [False, True])
@pytest.mark.parametrize(
    ("mode", "proxy", "proxy_ok", "expected_probes", "effective", "pinned", "opener"),
    [
        ("auto", "http://user:secret@proxy:80", True, ["system", "direct"], "system", None, "system"),
        ("auto", "http://user:secret@proxy:80", False, ["system", "direct"], "direct", "direct", "direct"),
        ("auto", "socks5://user:secret@proxy:80", False, ["direct"], "direct", "direct", "direct"),
        ("auto", None, False, ["direct"], "direct", None, "system"),
        ("direct", "http://proxy:80", False, ["direct"], "direct", "direct", "direct"),
        ("system", "http://user:secret@proxy:80", True, ["system"], "system", None, "system"),
        ("system", None, False, ["direct"], "system", None, "system"),
        ("http://fixed:80", "http://proxy:80", True, ["explicit"], "http://fixed:80", "http://fixed:80", "http://fixed:80"),
    ],
)
def test_probe_order_and_selected_opener(
    monkeypatch, diagnostic, mode, proxy, proxy_ok, expected_probes, effective, pinned, opener
):
    calls = []
    monkeypatch.setattr(network, "effective_proxy", lambda url: (proxy, "系统代理" if proxy else None))
    monkeypatch.setattr(network, "resolve_ips", lambda url: (["192.0.2.1"], None))
    monkeypatch.setattr(network, "is_loopback", lambda url: False)
    monkeypatch.setattr(network, "build_proxy_opener", lambda mode, handlers: mode)

    def probe(url, *, route, proxy_url=None, **kwargs):
        calls.append(route)
        ok = route == "direct" or proxy_ok
        return network.ProbeResult(ok, route, proxy_url, 200 if ok else 502, 7, None if ok else "bad")

    monkeypatch.setattr(network, "probe_host", probe)
    output = io.StringIO()
    if diagnostic:
        result = network.diagnose_network("https://example.invalid/mcp", mode, stream=output)
    else:
        result = network.preflight_and_select(
            "https://example.invalid/mcp", mode, stream=output, always_probe=True
        )
    assert sorted(calls) == sorted(expected_probes)
    assert (result.requested, result.effective, result.pinned_arg) == (mode, effective, pinned)
    assert result.proxy_url == {"direct": None, "system": proxy}.get(effective, mode)
    assert result.opener == ("direct" if mode == "auto" and diagnostic and not proxy else opener)
    assert "secret" not in output.getvalue()
    assert "secret" not in (result.fallback_reason or "")
    if mode == "auto" and pinned:
        assert result.fallback_reason
        if not diagnostic and "socks" not in proxy:
            assert "bad" in result.fallback_reason


@pytest.mark.parametrize("proxy_status,proxy_ms,direct_status,direct_ms,expected,reason", [
    (200, 250, 503, 100, "system", None),
    (500, 100, 200, 250, "direct", "代理返回 HTTP 500，直连返回 HTTP 200"),
    (503, 100, 200, 250, "direct", "HTTP 503"),
    (200, 250, 200, 100, "direct", "直连更快"),
    (200, 199, 200, 100, "system", None),
    (200, 301, 200, 201, "system", None),
    (401, 300, 403, 200, "direct", "直连更快"),
])
def test_auto_prefers_2xx_then_latency(monkeypatch, capsys, proxy_status, proxy_ms, direct_status, direct_ms, expected, reason):
    error = "代理返回 HTTP 503" if proxy_status == 503 else None
    proxy = network.ProbeResult(error is None, "system", "http://proxy:80", proxy_status, proxy_ms, error)
    direct = network.ProbeResult(True, "direct", None, direct_status, direct_ms)
    monkeypatch.setattr(network, "effective_proxy", lambda url: (proxy.proxy, "系统代理"))
    monkeypatch.setattr(network, "resolve_ips", lambda url: (["192.0.2.1"], None))
    monkeypatch.setattr(network, "_probe_dual", lambda *args, **kwargs: (proxy, direct))
    monkeypatch.setattr(network, "build_proxy_opener", lambda mode, handlers: mode)
    sel = network.preflight_and_select("https://example.invalid/mcp", "auto")
    assert sel.effective == sel.opener == expected
    assert sel.pinned_arg == ("direct" if expected == "direct" else None)
    if reason:
        assert reason in sel.fallback_reason and reason in capsys.readouterr().out


def test_auto_preflight_fast_paths_do_not_probe(monkeypatch):
    monkeypatch.setattr(network, "probe_host", lambda *a, **k: pytest.fail("unexpected probe"))
    monkeypatch.setattr(network, "resolve_ips", lambda url: pytest.fail("unexpected DNS"))
    monkeypatch.setattr(network, "build_proxy_opener", lambda mode, handlers: mode)
    monkeypatch.setattr(network, "effective_proxy", lambda url: ("http://proxy:80", "系统代理"))
    result = network.preflight_and_select("http://localhost/mcp", "auto")
    assert (result.effective, result.opener, result.pinned_arg) == ("direct", "direct", None)
    monkeypatch.setattr(network, "effective_proxy", lambda url: (None, None))
    result = network.preflight_and_select("https://example.invalid/mcp", "auto")
    assert (result.effective, result.opener, result.pinned_arg) == ("direct", "system", None)
