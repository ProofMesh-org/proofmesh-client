"""Standard-library HTTP/1.1 transport for the synchronous MCP proxy and CLI."""

import atexit, gzip, io, json, os, re, select, socket, threading, time, urllib.request, zlib
from collections import deque
from http.client import HTTPException, IncompleteRead, RemoteDisconnected
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.response import addinfourl

MAX_UNCOMPRESSED_REQUEST_BYTES = 32 * 1024 * 1024  # 32 MiB (33,554,432 B)
MAX_COMPRESSED_REQUEST_BYTES = 16 * 1024 * 1024    # 16 MiB (16,777,216 B)
GZIP_REQUEST_THRESHOLD_BYTES = 64 * 1024           # 64 KiB (65,536 B)
LARGE_REQUEST_TIMEOUT = 120
ERROR_BODY_MAX_BYTES = 16384


class RequestPayloadTooLargeError(ValueError):
    """Raised when an outgoing JSON request exceeds the 32 MiB raw or 16 MiB gzip guardrail."""

    def __init__(self, message, *, error_code="request_payload_too_large", actual_bytes=0, limit_bytes=0):
        super().__init__(message)
        self.error_code = error_code
        self.actual_bytes = actual_bytes
        self.limit_bytes = limit_bytes


def error_json(exc):
    # Retry policy and the final diagnostic share a single bounded body read.
    if hasattr(exc, "_proofmesh_json"):
        return exc._proofmesh_json
    try:
        payload = exc.read(ERROR_BODY_MAX_BYTES + 1) if exc.fp else b""
        body = json.loads(payload) if len(payload) <= ERROR_BODY_MAX_BYTES else None
    except (HTTPException, OSError, ValueError, RecursionError):
        body = None
    exc._proofmesh_json = body if isinstance(body, dict) else {}
    return exc._proofmesh_json


def _gzip_requests_enabled(compress):
    if compress is not None:
        return bool(compress)
    raw = os.getenv("PROOFMESH_GZIP_REQUEST", "").strip().lower()
    return raw not in ("0", "false", "no", "off")


def encode_json_request(payload, *, compress=None, threshold=GZIP_REQUEST_THRESHOLD_BYTES):
    """Encode a JSON payload or raw UTF-8 JSON bytes, applying gzip above threshold and dual size limits."""
    raw = bytes(payload) if isinstance(payload, (bytes, bytearray)) else json.dumps(payload, allow_nan=False).encode("utf-8")
    if len(raw) > MAX_UNCOMPRESSED_REQUEST_BYTES:
        raise RequestPayloadTooLargeError(
            f"request_payload_too_large: 未压缩 JSON 请求体 ({len(raw)} B) 超过 32 MiB ({MAX_UNCOMPRESSED_REQUEST_BYTES} B) 上限",
            error_code="request_payload_too_large",
            actual_bytes=len(raw),
            limit_bytes=MAX_UNCOMPRESSED_REQUEST_BYTES,
        )
    if _gzip_requests_enabled(compress) and len(raw) > threshold:
        compressed = gzip.compress(raw, compresslevel=6)
        if len(compressed) > MAX_COMPRESSED_REQUEST_BYTES:
            raise RequestPayloadTooLargeError(
                f"compressed_payload_too_large: gzip 压缩后请求体 ({len(compressed)} B) 超过 16 MiB ({MAX_COMPRESSED_REQUEST_BYTES} B) 上限",
                error_code="compressed_payload_too_large",
                actual_bytes=len(compressed),
                limit_bytes=MAX_COMPRESSED_REQUEST_BYTES,
            )
        return compressed, {"Content-Encoding": "gzip"}
    return raw, {}


def encode_host_request(path, payload, *, compress=None, threshold=GZIP_REQUEST_THRESHOLD_BYTES):
    # Older Hosts don't decode requests. Only PMEV submissions imply support.
    if path not in ("/mcp", "/api/verification-jobs"):
        raw = payload if isinstance(payload, bytes) else json.dumps(payload, allow_nan=False).encode()
        return raw, {}
    if compress is None and os.getenv("PROOFMESH_GZIP_REQUEST", "").strip().lower() not in ("1", "true", "yes", "on"):
        args = payload
        if isinstance(payload, bytes):
            try:
                args = json.loads(payload) if threshold < len(payload) <= MAX_UNCOMPRESSED_REQUEST_BYTES else None
            except (ValueError, RecursionError):
                args = None
        if path == "/mcp" and isinstance(args, dict):
            params = args.get("params")
            args = (params.get("arguments") if isinstance(params, dict)
                    and params.get("name") in ("submit_proof", "verify_draft") else None)
        if not isinstance(args, dict) or (args.get("verifier_channel") != "pmev" and args.get("modules") is None):
            compress = False
    return encode_json_request(payload, compress=compress, threshold=threshold)


def mcp_request(url, token, message, *, compress=None, threshold=GZIP_REQUEST_THRESHOLD_BYTES):
    body, extra_headers = encode_host_request(urlsplit(url).path, message, compress=compress, threshold=threshold)
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        **extra_headers,
    }
    if token:
        headers["Authorization"] = "Bearer " + token
    return urllib.request.Request(url, data=body, headers=headers)


def retry_after(exc):
    delay = (exc.headers or {}).get("Retry-After", "").strip()
    return int(delay) if re.fullmatch(r"[0-9]{1,9}", delay) else None


def _stale(conn):
    if conn.sock is None:
        return True
    try:
        readable, _, errors = select.select([conn.sock], [], [conn.sock], 0)
    except (ValueError, OSError):
        return True
    return bool(readable or errors)


CONNECT_TIMEOUT = 10.0


class ConnectionPool:
    """Bounded idle list, newest matching origin first. Never share in-flight sockets."""

    def __init__(self, *, idle_timeout=20, max_per_host=8, max_total=32):
        self.timeout = idle_timeout
        self.per_host = max_per_host
        self.total = max_total
        self.lock = threading.Lock()
        self.idle = deque()

    def acquire(self, key):
        with self.lock:
            while self.idle and self.idle[0][0] < time.monotonic() - self.timeout:
                self.idle.popleft()[2].close()
            for index in reversed(range(len(self.idle))):
                _, origin, conn = self.idle[index]
                if origin == key:
                    del self.idle[index]
                    if not _stale(conn):
                        return conn
                    conn.close()

    def release(self, key, conn):
        if self.per_host <= 0 or self.total <= 0 or _stale(conn):
            conn.close()
            return
        with self.lock:
            matches = [i for i, (_, origin, _) in enumerate(self.idle) if origin == key]
            if len(matches) >= self.per_host:
                self.idle[matches[0]][2].close()
                del self.idle[matches[0]]
            if len(self.idle) >= self.total:
                self.idle.popleft()[2].close()
            self.idle.append((time.monotonic(), key, conn))

    def close_all(self):
        with self.lock:
            while self.idle:
                self.idle.pop()[2].close()


_DEFAULT_POOL = ConnectionPool()
close_idle_connections = _DEFAULT_POOL.close_all
atexit.register(close_idle_connections)


class _Body(io.RawIOBase):
    """Return a connection only after a complete, correctly decoded response."""

    def __init__(self, response, compressed, pool, key, conn):
        self.response = response
        self.source = gzip.GzipFile(fileobj=response, mode="rb") if compressed else response
        self.pool = pool
        self.key = key
        self.conn = conn

    def readable(self):
        return True

    def readinto(self, target):
        try:
            count = self.source.readinto(target)
        except EOFError as exc:
            raise IncompleteRead(b"") from exc
        except zlib.error as exc:
            raise OSError("invalid gzip response") from exc
        # HTTPResponse.readinto can return EOF before the promised Content-Length.
        if self.response.isclosed() and self.response.length:
            raise IncompleteRead(b"", self.response.length)
        return count

    def close(self):
        if self.closed:
            return
        response = self.response
        complete = response.isclosed() and not response.length and not response.will_close
        self.source.close()
        response.close()
        if self.conn:
            if complete:
                self.pool.release(self.key, self.conn)
            else:
                self.conn.close()
        super().close()


def _wrap(response, url, pool=None, key=None, conn=None):
    headers = response.headers
    compressed = headers.get("Content-Encoding", "").strip().lower() in ("gzip", "x-gzip")
    if compressed:
        del headers["Content-Encoding"]
        del headers["Content-Length"]
    body = _Body(response, compressed, pool, key, conn)
    result = addinfourl(io.BufferedReader(body), headers, url, response.status)
    result.msg = result.reason = response.reason
    return result


class _KeepAlive:
    def do_open(self, http_class, req, **options):
        req.add_unredirected_header("Accept-Encoding", "gzip")
        if req.has_proxy() or req._tunnel_host:
            # urllib owns proxy negotiation and CONNECT sockets.
            return _wrap(super().do_open(http_class, req, **options), req.full_url)
        key = (req.type, req.host, options.get("context"))
        timeout = req.timeout if req.timeout is not socket._GLOBAL_DEFAULT_TIMEOUT else socket.getdefaulttimeout()
        headers = dict(req.header_items())
        headers["Connection"] = "keep-alive"
        method = req.get_method()
        conn = self.pool.acquire(key)
        while True:
            reused = conn is not None
            if not reused:
                connect_timeout = min(timeout, CONNECT_TIMEOUT) if timeout is not None else CONNECT_TIMEOUT
                conn = http_class(req.host, timeout=connect_timeout, **options)
            try:
                if not reused:
                    conn.connect()
                    if conn.sock:
                        try:
                            conn.sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                        except OSError:
                            pass
                conn.timeout = timeout
                if conn.sock:
                    conn.sock.settimeout(timeout)
                conn.request(method, req.selector, req.data, headers)
                return _wrap(conn.getresponse(), req.full_url, self.pool, key, conn)
            except (RemoteDisconnected, BrokenPipeError, ConnectionResetError) as exc:
                conn.close()
                # A POST may already have committed. Never replay it after an uncertain reply.
                if not reused or method not in ("GET", "HEAD"):
                    raise URLError(exc) from exc
                conn = None
            except BaseException:
                conn.close()
                raise


class KeepAliveHTTPHandler(_KeepAlive, urllib.request.HTTPHandler):
    pass


class KeepAliveHTTPSHandler(_KeepAlive, urllib.request.HTTPSHandler):
    pass


class UnsupportedHTTPSProxy(ValueError):
    def __init__(self):
        super().__init__(
            "不支持 HTTPS 代理 (https://)，无法加密到代理的连接。请使用 --proxy direct 或可信的 HTTP 代理端口"
        )


def is_https_proxy(proxy):
    # Inspect only the scheme, even if the authority is malformed or contains secrets.
    return bool(proxy and proxy.lstrip().lower().startswith("https://"))


class _ProxyHandler(urllib.request.ProxyHandler):
    def proxy_open(self, req, proxy, scheme):
        # urllib discards the proxy scheme before CONNECT and only wraps TLS to the Host.
        if is_https_proxy(proxy):
            if req.host and urllib.request.proxy_bypass(req.host):
                return None
            raise UnsupportedHTTPSProxy()
        return super().proxy_open(req, proxy, scheme)


def build_opener(*handlers, pool=None, proxy_handler=None):
    http = KeepAliveHTTPHandler()
    https = KeepAliveHTTPSHandler()
    http.pool = https.pool = pool if pool is not None else _DEFAULT_POOL
    # Guard the captured mapping for both positional and keyword ProxyHandlers.
    chain = [http, https]
    if proxy_handler is not None:
        handlers = (proxy_handler, *handlers)
    for handler in handlers:
        if isinstance(handler, type):
            handler = handler()
        if isinstance(handler, urllib.request.ProxyHandler):
            handler = _ProxyHandler(handler.proxies)
        chain.append(handler)
    if not any(isinstance(handler, _ProxyHandler) for handler in chain):
        chain.append(_ProxyHandler())
    return urllib.request.build_opener(*chain)
