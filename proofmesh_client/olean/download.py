"""Separate authenticated Host requests from credential-free GitHub downloads."""

import hashlib
import json
import re
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit
from urllib.request import Request

from .. import network, stdio
from ..http_transport import retry_after

MAX_ASSET = 180 * 1024**2
MAX_METADATA = 4 * 1024**2
REDIRECTS = {301, 302, 303, 307, 308}
SIGNED_HOSTS = {"objects.githubusercontent.com", "release-assets.githubusercontent.com"}
PUBLIC_ASSET = re.compile(
    r"/ProofMesh-org/pmev-packs-pilot/releases/download/[A-Za-z0-9][A-Za-z0-9_.-]{0,127}/([^/]+)"
)


class CacheError(ValueError):
    """Only messages safe for display, never upstream bodies, exceptions or URLs."""


class TicketRejected(CacheError):
    """The CDN rejected the request before any destination file was opened."""


def http_failure(exc, service):
    headers = exc.headers or {}
    limited = headers.get("Retry-After") or headers.get("X-RateLimit-Remaining") == "0"
    if exc.code == 429 or (service == "GitHub" and exc.code == 403 and limited):
        delay = retry_after(exc)
        detail = f"请等待 {delay} 秒后重试" if delay is not None else "请稍后重试"
        return CacheError(f"{service} HTTP {exc.code} 请求受限，{detail}")
    if service == "Host":
        if exc.code == 503:
            message, details = stdio.http_error_details(exc)
            if details.get("error") == "host_maintenance":
                return CacheError(message)
        detail = {
            401: "凭据未授权，请核对站点并重新登录",
            403: "角色或任务权限不足，请核对租约和项目授权",
            404: "未找到缓存接口或快照，请检查 Host 版本和快照编号",
            400: "快照编号或筛选条件无效，请核对任务和项目编号",
            502: "GitHub 换签失败，本次可能已计入配额，请稍后重试",
            503: "缓存服务不可用，请联系管理员检查缓存仓配置",
        }.get(exc.code, "拒绝跟随 Host 重定向" if exc.code in REDIRECTS else "缓存请求失败")
        if exc.code == 503 and stdio.error_json(exc).get("error") == "olean_cache_storage":
            detail = "缓存元数据存储暂不可用，请稍后重试"
    elif exc.code in (401, 403, 410, 618) and not limited:
        # Signed URLs can expire between shards. Host errors, rate limits
        # and interrupted transfers never enter this path.
        return TicketRejected(f"GitHub HTTP {exc.code} 下载链接被拒绝，请核对权限或稍后重试")
    else:
        detail = "下载失败，临时链接可能已过期，请重新执行 pull"
    return CacheError(f"{service} HTTP {exc.code} {detail}")


def host_json(url, token, *, grant=False):
    req = Request(url, b"{}" if grant else None, {"Accept": "application/json"})
    if grant:
        req.add_header("Content-Type", "application/json")
    req.add_unredirected_header("Authorization", "Bearer " + token)
    try:
        with stdio.open_query(req, 30, retryable=False) as reply:
            raw = reply.read(MAX_METADATA + 1)
            if reply.status != 200 or len(raw) > MAX_METADATA:
                raise CacheError("Host 快照响应异常或超过大小限制")
        return json.loads(raw.decode("utf-8"))
    except HTTPError as exc:
        with exc:
            raise http_failure(exc, "Host") from None


def check_url(url, *, public_asset=None):
    """A private grant already contains the Location of GitHub's 302."""
    if (not isinstance(url, str) or len(url) > 8192 or not url.startswith("https://")
            or not url.isascii() or not url.isprintable()
            or any(c in url for c in (" ", "\\", "#"))):
        raise CacheError("拒绝无效的下载链接")
    target = urlsplit(url)
    if public_asset is not None:
        match = PUBLIC_ASSET.fullmatch(target.path)
        if (target.netloc != "github.com" or "?" in url or not match
                or match[1] != public_asset):
            raise CacheError("公共基座必须使用对应的 GitHub Release 资源地址")
    elif (target.netloc not in SIGNED_HOSTS or not target.query or target.path in ("", "/")
          or target.path.startswith("//") or "%" in target.path
          or any(p in (".", "..") for p in target.path.split("/"))):
        raise CacheError("拒绝无效的 GitHub HTTPS 临时下载链接")


def _asset_response(opener, asset):
    url = asset["url"]
    name = asset["asset_name"] if url.startswith("https://github.com/") else None
    for _ in range(5):
        check_url(url, public_asset=name)
        # Always construct a new request. Do not copy any headers across origins.
        try:
            return network.open_request(opener, Request(url), 60)
        except HTTPError as exc:
            with exc:
                location = (exc.headers or {}).get("Location")
                if exc.code not in REDIRECTS or not location:
                    raise http_failure(exc, "GitHub") from None
                if (not location.isprintable() or location != location.strip()
                        or (hasattr(exc.headers, "get_all") and len(exc.headers.get_all("Location")) != 1)):
                    raise CacheError("拒绝无效的下载重定向")
                url = urljoin(url, location)
                name = None  # A public release can only redirect to a signed CDN URL.
    raise CacheError("GitHub 下载重定向过多")


def download(opener, asset, dest):
    size = asset["size_bytes"]
    digest = hashlib.sha256()
    try:
        with _asset_response(opener, asset) as reply, dest.open("xb") as out:
            if reply.status != 200:
                raise CacheError("GitHub 未返回完整文件")
            received = 0
            while chunk := reply.read(min(1024**2, size - received + 1)):
                received += len(chunk)
                if received > size:
                    raise CacheError("分片字节数超过清单")
                digest.update(chunk)
                out.write(chunk)
            if received != size or digest.hexdigest() != asset["sha256"]:
                raise CacheError("分片字节数或 SHA-256 校验失败")
    except (OSError, HTTPException):
        raise CacheError("分片传输或写入失败，请检查网络、代理和磁盘空间") from None
