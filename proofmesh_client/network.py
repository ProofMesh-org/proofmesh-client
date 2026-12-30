"""Network preflight, proxy auto-fallback, and actionable diagnostics (stdlib-only)."""

import errno
import os
import queue
import re
import socket
import ssl
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from http.client import HTTPException, InvalidURL
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit

from .http_transport import UnsupportedHTTPSProxy, build_opener, is_https_proxy

PROXY_MODES = ("auto", "direct", "system")
REDACTED_PROXY = "<redacted-proxy>"
INVALID_PROXY = f"代理配置无效 ({REDACTED_PROXY})"
PROBE_TIMEOUT = 6.0
DNS_TIMEOUT_S = 10
SOCKS_SCHEMES = ("socks", "socks4", "socks4a", "socks5", "socks5h")
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


@dataclass(frozen=True)
class ProbeResult:
    ok: bool
    route: str
    proxy: str | None
    status: int | None
    elapsed_ms: int
    error: str | None = None


@dataclass(frozen=True)
class NetworkSelection:
    requested: str
    effective: str
    proxy_url: str | None
    pinned_arg: str | None
    opener: object
    fallback_reason: str | None = None


def is_loopback(url):
    host = (urlsplit(url).hostname or "").lower()
    return host in LOOPBACK_HOSTS


def origin_of(url):
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def is_socks_proxy(proxy_url):
    # Avoid parsing an untrusted authority just to inspect the SOCKS prefix.
    return bool(proxy_url and proxy_url.lstrip().lower().startswith("socks"))


def redact_proxy(proxy_url):
    """Display only the endpoint of a proxy URL or a bare urllib authority."""
    if proxy_url is None:
        return ""
    raw = proxy_url.strip()
    if not proxy_url.isprintable() or " " in raw:
        return REDACTED_PROXY
    has_scheme = "://" in raw
    try:
        parts = urlsplit(raw if has_scheme else "//" + raw)
        host, port = parts.hostname, parts.port
    except ValueError:
        return REDACTED_PROXY
    if not host or (has_scheme and not parts.scheme):
        return REDACTED_PROXY
    # A delimiter in userinfo can make urlsplit mistake credentials for a host.
    if raw.count("@") != parts.netloc.count("@"):
        return REDACTED_PROXY
    endpoint = parts.netloc.rpartition("@")[2]
    if ".." in host or not re.fullmatch(
        r"(?:[a-zA-Z0-9_][a-zA-Z0-9._-]*|\[[0-9a-fA-F:.]+\])(?::[0-9]+)?", endpoint
    ):
        return REDACTED_PROXY
    if ":" in host:
        host = f"[{host}]"
    scheme = f"{parts.scheme}://" if has_scheme else ""
    mask = "***@" if "@" in parts.netloc else ""
    return f"{scheme}{mask}{host}" + (f":{port}" if port is not None else "")


def validate_proxy_mode(value):
    if value is None:
        raw = os.environ.get("PROOFMESH_PROXY", "").strip()
        return validate_proxy_mode(raw) if raw else "auto"
    mode = value.strip()
    if is_https_proxy(mode):
        raise UnsupportedHTTPSProxy()
    if not mode or any(ch.isspace() for ch in mode) or not mode.isprintable():
        raise ValueError("--proxy must be auto, direct, system, or an http:// proxy URL")
    lower = mode.lower()
    if lower in PROXY_MODES:
        return lower
    try:
        parts = urlsplit(mode)
    except ValueError:
        raise ValueError(f"Invalid proxy URL ({REDACTED_PROXY})") from None
    if parts.scheme.lower() in SOCKS_SCHEMES:
        raise ValueError(
            f"不支持 SOCKS 代理 ({redact_proxy(mode)})：Python 标准库仅支持 HTTP 代理；"
            "请改用 HTTP 代理端口或传 --proxy direct"
        )
    if parts.scheme != "http" or not parts.hostname:
        raise ValueError("--proxy must be auto, direct, system, or an http://host:port URL")
    return mode


def effective_proxy(url):
    """Return (proxy_url, source_label) that stdlib urllib would use for url."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    scheme = parts.scheme.lower()
    if not host or not scheme:
        return None, None
    try:
        if urllib.request.proxy_bypass(parts.netloc):
            return None, None
    except OSError:
        pass
    proxies = urllib.request.getproxies()
    proxy_url = proxies.get(scheme)
    if not proxy_url:
        for alt in ("all", "socks", "socks5", "socks5h"):
            if proxies.get(alt) and is_socks_proxy(proxies[alt]):
                proxy_url = proxies[alt]
                break
    if not proxy_url:
        return None, None
    env_keys = (f"{scheme}_proxy", f"{scheme.upper()}_PROXY", "all_proxy", "ALL_PROXY")
    source = "环境变量" if any(os.environ.get(k) for k in env_keys) else "系统代理"
    return proxy_url, source


def _selected_proxy(url, requested):
    if requested == "direct":
        return None, None
    if requested not in PROXY_MODES:
        return requested, "命令行 --proxy"
    proxy, source = effective_proxy(url)
    # Reject before DNS and before auto can start a parallel direct probe.
    if is_https_proxy(proxy):
        raise UnsupportedHTTPSProxy()
    return proxy, source


def resolve_ips(url):
    parts = urlsplit(url)
    host = parts.hostname or ""
    port = parts.port or (443 if parts.scheme == "https" else 80)
    if not host:
        return [], "missing host"
    result = queue.SimpleQueue()

    def lookup():
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            ips = list(dict.fromkeys(info[4][0] for info in infos))
            result.put((ips[:4], None))
        except (OSError, UnicodeError) as exc:
            result.put(([], f"DNS 解析失败 ({exc})"))

    # A stuck system resolver must not hold up client shutdown.
    threading.Thread(target=lookup, daemon=True).start()
    try:
        return result.get(timeout=DNS_TIMEOUT_S)
    except queue.Empty:
        return [], f"DNS 解析超时 ({DNS_TIMEOUT_S}s)"


def describe_network_error(exc, url, proxy=None):
    reason = exc.reason if isinstance(exc, URLError) else exc
    if isinstance(reason, UnsupportedHTTPSProxy):
        return str(reason)
    # ProxyHandler parses before NO_PROXY, and InvalidURL may quote a URL suffix.
    # Keep response decoding errors (ValueError subclasses) distinct.
    if type(reason) is ValueError or isinstance(reason, InvalidURL):
        return INVALID_PROXY
    # urllib exceptions can quote an entire malformed proxy, including userinfo.
    if proxy and redact_proxy(proxy) == REDACTED_PROXY:
        return f"代理连接失败 ({type(reason).__name__})"
    winerr = getattr(reason, "winerror", None)
    errnum = getattr(reason, "errno", None)
    text = str(reason)
    if isinstance(reason, socket.gaierror):
        detail = f"DNS 解析失败 ({text})"
    elif isinstance(reason, ssl.SSLError):
        detail = f"TLS 握手失败 ({text})"
    elif isinstance(reason, TimeoutError) or winerr == 10060 or errnum == errno.ETIMEDOUT or "timed out" in text.lower():
        code = "WinError 10060" if winerr == 10060 else "timed out"
        detail = f"连接超时 ({code})"
    elif isinstance(reason, ConnectionRefusedError) or winerr == 10061 or errnum == errno.ECONNREFUSED:
        detail = f"连接被拒绝 ({text})"
    elif isinstance(reason, ConnectionResetError) or isinstance(reason, HTTPException):
        detail = f"连接中断 ({type(reason).__name__}: {text})" if text else f"连接中断 ({type(reason).__name__})"
    elif "unknown url type: socks" in text.lower() or is_socks_proxy(proxy):
        detail = "不支持 SOCKS 代理协议"
    else:
        detail = f"{type(reason).__name__}: {text}" if text else type(reason).__name__
    return detail


def build_proxy_opener(mode, extra_handlers=()):
    if mode == "direct":
        handler = urllib.request.ProxyHandler({})
    elif mode in ("auto", "system"):
        handler = None
    else:
        if is_https_proxy(mode):
            raise UnsupportedHTTPSProxy()
        handler = urllib.request.ProxyHandler({"http": mode, "https": mode})
    return build_opener(*extra_handlers, proxy_handler=handler)


def open_request(opener, request, timeout):
    """Sanitize opener errors before CLI callers can print a raw ValueError."""
    try:
        return opener.open(request, timeout=timeout)
    except UnsupportedHTTPSProxy:
        raise
    except ValueError:
        raise ValueError(INVALID_PROXY) from None


def probe_host(url, *, route, proxy_url=None, extra_handlers=(), timeout=PROBE_TIMEOUT):
    """Run an idempotent GET /api/web/bootstrap probe to verify Host reachability."""
    origin = origin_of(url)
    target = origin + "/api/web/bootstrap"
    mode = route if route in ("direct", "system") else proxy_url
    started = time.monotonic()
    try:
        if route == "system" and is_https_proxy(proxy_url):
            raise UnsupportedHTTPSProxy()
        opener = build_proxy_opener(mode, extra_handlers)
        with open_request(opener, urllib.request.Request(target), timeout) as resp:
            resp.read(1024)
            return ProbeResult(True, route, proxy_url, resp.status, int((time.monotonic() - started) * 1000))
    except UnsupportedHTTPSProxy as exc:
        return ProbeResult(False, route, None, None, 0, str(exc))
    except HTTPError as exc:
        code = exc.code
        exc.close()
        elapsed = int((time.monotonic() - started) * 1000)
        if route != "direct" and code in (407, 502, 503, 504):
            return ProbeResult(False, route, proxy_url, code, elapsed, f"代理返回 HTTP {code}")
        return ProbeResult(True, route, proxy_url, code, elapsed)
    except (URLError, TimeoutError, OSError, HTTPException, ValueError) as exc:
        elapsed = int((time.monotonic() - started) * 1000)
        return ProbeResult(False, route, proxy_url, None, elapsed, describe_network_error(exc, url, proxy_url))


def _failure_message(url, ips, dns_err, proxy_res, direct_res, proxy_source=None):
    host = urlsplit(url).hostname or url
    lines = [f"无法连接 Host ({origin_of(url)})："]
    lines.append(f"  DNS：{dns_err}" if dns_err else f"  DNS：{host} -> {', '.join(ips)}")
    if proxy_res is not None:
        src = f"（{proxy_source}）" if proxy_source else ""
        lines.append(f"  代理通路 {redact_proxy(proxy_res.proxy)}{src}：{proxy_res.error}（{proxy_res.elapsed_ms} ms）")
    if direct_res is not None:
        lines.append(f"  直连通路：{direct_res.error}（{direct_res.elapsed_ms} ms）")
    lines.append(f"  排查建议：运行 proofmesh-client doctor --url {origin_of(url)}；"
                 f"若本机开有代理请将 {host} 加入直连规则或加 --proxy direct / --proxy http://127.0.0.1:<端口>")
    return "\n".join(lines)


def _probe_proxy(url, proxy_url, *, route, extra_handlers, timeout):
    if is_socks_proxy(proxy_url):
        return ProbeResult(False, "system", proxy_url, None, 0, "不支持 SOCKS 代理协议")
    return probe_host(url, route=route, proxy_url=proxy_url,
                      extra_handlers=extra_handlers, timeout=timeout)


def _probe_dual(url, proxy_url, *, route, extra_handlers, timeout):
    if is_socks_proxy(proxy_url):
        proxy_res = _probe_proxy(url, proxy_url, route=route, extra_handlers=extra_handlers, timeout=timeout)
        direct_res = probe_host(url, route="direct", extra_handlers=extra_handlers, timeout=timeout)
        return proxy_res, direct_res
    with ThreadPoolExecutor(max_workers=2) as pool:
        f_proxy = pool.submit(_probe_proxy, url, proxy_url, route=route, extra_handlers=extra_handlers, timeout=timeout)
        f_direct = pool.submit(probe_host, url, route="direct", extra_handlers=extra_handlers, timeout=timeout)
        return f_proxy.result(), f_direct.result()


def _select_auto(proxy_res, direct_res, proxy_source, extra_handlers, *, diagnostic=False):
    """Prefer a 2xx response, then use latency to break ties between reachable routes."""
    if proxy_res and proxy_res.ok and direct_res and direct_res.ok:
        proxy_2xx = proxy_res.status is not None and 200 <= proxy_res.status < 300
        direct_2xx = direct_res.status is not None and 200 <= direct_res.status < 300
        reason = None
        if direct_2xx and not proxy_2xx:
            reason = f"代理返回 HTTP {proxy_res.status}，直连返回 HTTP {direct_res.status}"
        elif proxy_2xx == direct_2xx and (
            proxy_res.elapsed_ms - direct_res.elapsed_ms >= 100
            and direct_res.elapsed_ms * 1.5 <= proxy_res.elapsed_ms
        ):
            reason = f"直连更快（直连 {direct_res.elapsed_ms} ms < 代理 {proxy_res.elapsed_ms} ms）"
        if reason:
            return NetworkSelection("auto", "direct", None, "direct",
                                    build_proxy_opener("direct", extra_handlers), reason)
    if proxy_res and proxy_res.ok:
        return NetworkSelection("auto", "system", proxy_res.proxy, None,
                                build_proxy_opener("system", extra_handlers))
    if direct_res and direct_res.ok:
        reason = None
        if proxy_res:
            reason = f"{proxy_source} {redact_proxy(proxy_res.proxy)} 不可达"
            if not diagnostic:
                reason += f"（{proxy_res.error}）"
        # Without a proxy, preflight retains the system opener.
        opener_mode = "direct" if proxy_res or diagnostic else "system"
        return NetworkSelection("auto", "direct", None, "direct" if proxy_res else None,
                                build_proxy_opener(opener_mode, extra_handlers), reason)
    return None


def preflight_and_select(url, mode=None, *, extra_handlers=(), quiet=False, always_probe=False, timeout=PROBE_TIMEOUT, stream=None):
    """Select the working transport route and optionally print preflight status."""
    out = stream if stream is not None else sys.stdout
    requested = validate_proxy_mode(mode)
    proxy_url, proxy_source = _selected_proxy(url, requested)
    host = urlsplit(url).hostname or url

    if requested != "auto":
        if is_socks_proxy(proxy_url):
            raise ValueError(
                f"检测到 SOCKS 代理 ({redact_proxy(proxy_url)}，{proxy_source})，Python 标准库不支持 SOCKS；"
                "请改用 --proxy direct 或 HTTP 代理端口"
            )
        opener = build_proxy_opener(requested, extra_handlers)
        if always_probe:
            ips, dns_err = resolve_ips(url)
            route = ("system" if requested == "system" else "explicit") if proxy_url else "direct"
            res = probe_host(url, route=route, proxy_url=proxy_url, extra_handlers=extra_handlers, timeout=timeout)
            if not res.ok:
                raise ValueError(_failure_message(url, ips, dns_err, res if proxy_url else None, None if proxy_url else res, proxy_source))
            if not quiet:
                if requested == "direct":
                    ip_note = f" -> {ips[0]}" if ips else ""
                    via = f"直连 {host}{ip_note}"
                elif requested == "system":
                    via = f"经{proxy_source} {redact_proxy(proxy_url)}" if proxy_url else "直连"
                else:
                    via = f"经代理 {redact_proxy(requested)}"
                print(f"  网络预检通过（{via}，{res.elapsed_ms} ms）", flush=True, file=out)
        pinned = None if requested == "system" else requested
        return NetworkSelection(requested, requested, proxy_url, pinned, opener)

    # requested == "auto"
    if is_loopback(url) and not always_probe:
        return NetworkSelection("auto", "direct", None, None, build_proxy_opener("direct", extra_handlers))
    if not proxy_url and not always_probe:
        return NetworkSelection("auto", "direct", None, None, build_proxy_opener("system", extra_handlers))

    ips, dns_err = resolve_ips(url)
    if proxy_url:
        proxy_res, direct_res = _probe_dual(url, proxy_url, route="system",
                                            extra_handlers=extra_handlers, timeout=timeout)
    else:
        proxy_res = None
        direct_res = probe_host(url, route="direct", extra_handlers=extra_handlers, timeout=timeout)
    selection = _select_auto(proxy_res, direct_res, proxy_source, extra_handlers)
    if selection is None:
        raise ValueError(_failure_message(url, ips, dns_err, proxy_res, direct_res, proxy_source))
    if not quiet:
        if selection.effective == "system":
            print(f"  网络预检通过（经{proxy_source} {redact_proxy(proxy_url)}，{proxy_res.elapsed_ms} ms）",
                  flush=True, file=out)
        elif proxy_res:
            print(f"  网络预检：{selection.fallback_reason}，已自动切换直连 {host}（{direct_res.elapsed_ms} ms）",
                  flush=True, file=out)
        else:
            ip_note = f" -> {ips[0]}" if ips else ""
            print(f"  网络预检通过（直连 {host}{ip_note}，{direct_res.elapsed_ms} ms）", flush=True, file=out)
    return selection


def diagnose_network(url, mode=None, *, extra_handlers=(), timeout=PROBE_TIMEOUT, stream=None):
    """Run dual-path (proxy vs direct) diagnostics for doctor and return chosen NetworkSelection."""
    out = stream if stream is not None else sys.stdout
    requested = validate_proxy_mode(mode)
    proxy_url, proxy_source = _selected_proxy(url, requested)
    host = urlsplit(url).hostname or url
    ips, dns_err = resolve_ips(url)
    print(f"DNS {host}: {dns_err or ', '.join(ips)}", file=out)

    print(f"Proxy: {redact_proxy(proxy_url)} ({proxy_source})" if proxy_url else "Proxy: none (direct)", file=out)

    proxy_res = None
    if proxy_url and requested != "direct":
        route = "system" if requested in ("auto", "system") else "explicit"
        proxy_res = _probe_proxy(url, proxy_url, route=route,
                                 extra_handlers=extra_handlers, timeout=timeout)
        status = f"OK (HTTP {proxy_res.status}, {proxy_res.elapsed_ms} ms)" if proxy_res.ok else f"FAILED ({proxy_res.error}, {proxy_res.elapsed_ms} ms)"
        print(f"  via proxy {redact_proxy(proxy_url)}: {status}", file=out)

    direct_res = None
    if requested in ("auto", "direct") or not proxy_url:
        direct_res = probe_host(url, route="direct", extra_handlers=extra_handlers, timeout=timeout)
        status = f"OK (HTTP {direct_res.status}, {direct_res.elapsed_ms} ms)" if direct_res.ok else f"FAILED ({direct_res.error}, {direct_res.elapsed_ms} ms)"
        print(f"  direct: {status}", file=out)

    if requested != "auto":
        if not (proxy_res or direct_res).ok:
            raise ValueError(_failure_message(url, ips, dns_err, proxy_res, direct_res, proxy_source))
        pinned = None if requested == "system" else requested
        return NetworkSelection(requested, requested, proxy_url if proxy_res else None, pinned,
                                build_proxy_opener(requested, extra_handlers))

    selection = _select_auto(proxy_res, direct_res, proxy_source, extra_handlers, diagnostic=True)
    if selection is None:
        raise ValueError(_failure_message(url, ips, dns_err, proxy_res, direct_res, proxy_source))
    if selection.pinned_arg:
        why = f"{selection.fallback_reason}，" if selection.fallback_reason else ""
        print(f"  -> {why}已自动切换直连；建议在 MCP 中加 --proxy direct 或将 {host} 加入代理直连规则", file=out)
    return selection


def format_network_error(exc, url, *, active_mode=None):
    reason = exc.reason if isinstance(exc, URLError) else exc
    if isinstance(reason, UnsupportedHTTPSProxy):
        return str(reason)
    proxy_url, proxy_source = effective_proxy(url)
    effective_proxy_url = None if active_mode == "direct" else (active_mode if active_mode and active_mode not in PROXY_MODES else proxy_url)
    detail = describe_network_error(exc, url, effective_proxy_url)
    if detail == INVALID_PROXY:
        return detail
    origin = origin_of(url)
    if effective_proxy_url:
        src = f"({proxy_source})" if active_mode in (None, "auto", "system") and proxy_source else ""
        return (
            f"{detail} [经代理 {redact_proxy(effective_proxy_url)}{src}]；"
            f"可重试加 --proxy direct，或运行 doctor --url {origin} 诊断"
        )
    return f"{detail} [直连 {origin}]；可运行 doctor --url {origin} 诊断网络或指定 --proxy http://127.0.0.1:<端口>"
