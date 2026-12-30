"""Verifier enrollment protocol shared by preflight, doctor and installation."""

import json
import re
from urllib.error import HTTPError

_WORKER_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def worker_enroll(url, token=None, *, request):
    """Probe without a token, or enroll with one. Only missing routes allow fallback."""
    last_code = None
    for ep in ("/v1/enroll", "/v1/draft/enroll"):
        try:
            return request(url, ep, token, b"{}")
        except HTTPError as exc:
            code = exc.code
            if token is None and code == 401:
                exc.close()
                return None
            if code in (404, 405):
                exc.close()
                last_code = code
                continue
            if code in (502, 503):
                exc.close()
                raise ValueError(f"当前站点尚未启用独立验证服务（HTTP {code}）") from None
            raise
        except json.JSONDecodeError:
            raise ValueError(
                "当前站点尚未启用独立验证服务（返回非 JSON 响应，请检查反向代理 /v1/* 配置）"
            ) from None
    raise ValueError(f"当前站点尚未启用独立草稿验证服务（HTTP {last_code}）")


def worker_alias(enroll):
    """Reject incompatible or quarantined registrations before staging files."""
    if enroll.get("quarantined") is True:
        raise ValueError("该验证节点已被熔断隔离，请联系管理员核查后再试。")
    worker = enroll.get("worker_alias")
    if not worker:
        raise ValueError(
            "当前站点尚未升级至统一验证协议，已保留现有 Verifier 容器；请待站点升级后再重装。"
        )
    if not isinstance(worker, str) or not _WORKER_RE.fullmatch(worker):
        raise ValueError("无效的验证节点编号")
    return worker


def wait_ready(url, token, *, enroll_fn, sleep_fn):
    """Wait for the Worker's self-check, stopping immediately on quarantine."""
    for attempt in range(10):
        status = enroll_fn(url, token)
        if status.get("quarantined") is True:
            raise ValueError("验证节点未通过安全自检并已被隔离，请检查本地镜像完整性。")
        if status.get("ready") is True:
            return
        if attempt < 9:
            sleep_fn(3)
    raise ValueError("验证服务尚未确认 Lean 自检，请稍后重试。")
