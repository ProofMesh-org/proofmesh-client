"""Session-local MCP liveness, independent of tool calls and leases."""

import json
from contextlib import suppress
from http.client import HTTPException
from random import uniform
from ssl import SSLCertVerificationError
from threading import Event, Thread
from time import monotonic
from urllib.error import HTTPError

from .http_transport import error_json, mcp_request, retry_after


class Presence:
    def __init__(self):
        self.stop = Event()
        self.defer_until = 0  # Written only by the foreground proxy.
        self.thread = None

    def start(self, opener, url, token):
        self.thread = Thread(target=self.run, args=(opener, url, token), daemon=True)
        with suppress(RuntimeError):  # Thread exhaustion must not disable forwarding.
            self.thread.start()

    def refused(self, details):
        if details.get("http_status") in (401, 403) or details.get("error") == "compression_required":
            self.stop.set()
        elif details.get("http_status") == 429 or details.get("error") == "host_maintenance":
            self.defer_until = max(self.defer_until, monotonic() + details.get("retry_after_seconds", 120))

    def close(self):
        self.stop.set()
        if self.thread is not None and self.thread.is_alive():
            self.thread.join(timeout=0.1)  # Never wait for DNS or a stalled Host.

    def run(self, opener, url, token):
        ping = {"jsonrpc": "2.0", "id": "presence", "method": "ping"}
        expected = {"jsonrpc": "2.0", "id": ping["id"], "result": {}}
        backoff = 0
        while not self.stop.wait(max(uniform(60, 90), backoff)):
            if monotonic() < self.defer_until:
                backoff = 0
                continue
            next_backoff = min(600, backoff * 2 or 120)
            try:
                with opener.open(mcp_request(url, token, ping), timeout=5) as response:
                    body = response.read(4097)
                    if response.status != 200 or len(body) > 4096 or json.loads(body) != expected:
                        return
                backoff = 0
            except HTTPError as exc:
                with exc:
                    if exc.code == 429 and error_json(exc).get("error") == "compression required":
                        return
                    if exc.code < 500 and exc.code not in (408, 429):
                        return
                    backoff = max(retry_after(exc) or 0, next_backoff)
            except (OSError, HTTPException) as exc:
                if isinstance(getattr(exc, "reason", exc), SSLCertVerificationError):
                    return
                backoff = next_backoff
            except (ValueError, RecursionError):
                return
