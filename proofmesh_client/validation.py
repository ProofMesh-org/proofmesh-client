"""Input validation shared by onboarding, adapters and the stdio proxy."""

import re
from urllib.parse import urlsplit

WORKER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}")
IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")


def validate_host_url(url, *, secure_for=None):
    """Accept an HTTP(S) Host base URL without embedded credentials."""
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None:
        raise ValueError("expected an HTTP(S) Host URL")
    if secure_for and parsed.scheme == "http" and parsed.hostname not in ("localhost", "127.0.0.1", "::1"):
        raise ValueError(f"{secure_for} requires an HTTPS Host or local loopback")
    if parsed.query or parsed.fragment or parsed.path not in ("", "/"):
        raise ValueError("expected the Host root URL without a path, query or fragment")


def host_origin(url):
    """Return the canonical scheme://host[:port] origin for a validated URL."""
    validate_host_url(url)
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"
