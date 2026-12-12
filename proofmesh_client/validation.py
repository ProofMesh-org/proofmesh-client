"""Host origin validation for device login and authenticated JSON requests."""

from urllib.parse import urlsplit


def validate_host_url(url, *, secure_for):
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None:
        raise ValueError("expected an HTTP(S) Host URL without credentials")
    if parts.scheme == "http" and parts.hostname not in ("localhost", "127.0.0.1", "::1"):
        raise ValueError(f"{secure_for} requires an HTTPS Host or local loopback")
    if parts.path not in ("", "/") or any(c in url for c in "?#\\") or not url.isprintable():
        raise ValueError("expected the Host root URL without a path, query or fragment")
