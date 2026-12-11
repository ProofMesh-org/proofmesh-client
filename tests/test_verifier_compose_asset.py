"""The static `deploy/verifier/` asset: structure, render and healthcheck.

The client no longer deploys containers. What replaced that line is three
hand-written files an operator downloads: `compose.yml`, `.env.example` and a
README. These tests keep the asset honest without needing a Verifier image:

* structure — parse compose.yml and check the sandbox/credential shape;
* render — with Docker available, let Compose interpolate a test `.env` and
  inspect the config it would actually create (skipped where Docker is absent);
* healthcheck — run the exact probe Compose runs, against a local HTTP host.

The repo has no YAML dependency (stdlib-only runtime, pytest-only dev deps), so
`_compose()` reads the small subset compose.yml uses. Any structure this parser
does not understand fails loudly instead of silently skipping an assertion.
"""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

ROOT = Path(__file__).resolve().parents[1]
ASSET = ROOT / "deploy" / "verifier"
COMPOSE = ASSET / "compose.yml"
ENV_EXAMPLE = ASSET / ".env.example"
DOCKER = shutil.which("docker")

# Values a test `.env` carries. The token is deliberately identifiable so a test
# can prove it never leaks into `command`.
TOKEN = "verifier-token-for-tests"
URL = "https://host.example"


def _flow_list(text):
    """Split a YAML/JSON flow sequence into strings (`[.env]`, `["ALL"]`)."""
    assert text.startswith("[") and text.endswith("]"), text
    items, buffer, quote = [], "", None
    for character in text[1:-1]:
        if quote:
            if character == quote:
                quote = None
            else:
                buffer += character
        elif character in "\"'":
            quote = character
        elif character == ",":
            items.append(buffer.strip())
            buffer = ""
        else:
            buffer += character
    if buffer.strip():
        items.append(buffer.strip())
    return items


def _value(text):
    text = text.strip()
    if text.startswith("["):
        return _flow_list(text)
    return text


def _compose(text=COMPOSE.read_text(encoding="utf-8")):
    """Parse the mappings, block lists and flow lists compose.yml uses."""
    lines = [line.rstrip() for line in text.splitlines()]
    index = 0

    def parse_mapping(indent):
        nonlocal index
        node = {}
        while index < len(lines):
            line = lines[index]
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                index += 1
                continue
            current = len(line) - len(line.lstrip())
            if current < indent:
                break
            assert current == indent, f"unexpected indentation: {line!r}"
            assert not stripped.startswith("- "), f"unexpected list item: {line!r}"
            key, separator, rest = stripped.partition(":")
            assert separator and key, f"expected a mapping entry: {line!r}"
            rest = rest.strip()
            index += 1
            if rest:
                node[key] = _value(rest)
                continue
            node[key] = parse_block(indent)
        return node

    def parse_block(indent):
        """A value on the following, more-indented line: a list or a mapping."""
        nonlocal index
        while index < len(lines) and (not lines[index].strip()
                                      or lines[index].strip().startswith("#")):
            index += 1
        assert index < len(lines), "dangling key at end of file"
        line = lines[index]
        current = len(line) - len(line.lstrip())
        assert current > indent, f"expected an indented block after {line!r}"
        if line.strip().startswith("- "):
            items = []
            while index < len(lines):
                line = lines[index]
                if not line.strip() or line.strip().startswith("#"):
                    index += 1
                    continue
                if len(line) - len(line.lstrip()) != current:
                    break
                assert line.strip().startswith("- "), f"expected a list item: {line!r}"
                items.append(_value(line.strip()[2:]))
                index += 1
            return items
        return parse_mapping(current)

    model = parse_mapping(0)
    assert index == len(lines), f"trailing content at line {index + 1}"
    return model


def _service():
    model = _compose()
    assert list(model) == ["services"], "compose.yml should only declare services"
    assert list(model["services"]) == ["verifier"]
    return model["services"]["verifier"]


# --- structure (no Docker, no image) -------------------------------------------------


def test_compose_declares_one_sandboxed_service_without_volumes():
    service = _service()
    # Nothing is bind-mounted or named: the image ships worker.pyz and the token
    # arrives through the environment, so there is no host path to get wrong.
    assert "volumes" not in service
    assert service["env_file"] == [".env"]
    assert service["restart"] == "unless-stopped"
    assert service["cap_drop"] == ["ALL"]
    assert service["security_opt"] == ["no-new-privileges:true"]
    assert "ports" not in service and "network_mode" not in service
    assert service["image"].startswith("${PROOFMESH_VERIFIER_IMAGE:-ghcr.io/proofmesh-org/"
                                       "proofmesh-verifier:")
    assert service["environment"]["HOME"] == "/tmp"


def test_compose_command_is_the_worker_argv_contract():
    command = _service()["command"]
    # The image supplies the entrypoint; these are only Worker flags.
    assert command[:2] == ["--url", "${PROOFMESH_URL:?set PROOFMESH_URL in .env}"]
    for flag in ("--tier", "--sandbox-external", "--worker-id"):
        assert flag in command, flag
    assert command[command.index("--tier") + 1] == "${PROOFMESH_IMAGE_TIER:-basic}"
    assert command[command.index("--worker-id") + 1] == "${PROOFMESH_WORKER_ID:-proofmesh-verifier}"
    # `:---only-own` is the `${VAR:-default}` placeholder whose default starts
    # with dashes; if Compose ever parsed it differently the render test below
    # would see an empty argv element instead of --only-own.
    assert command[-1] == "${PROOFMESH_WORKER_FLAGS:---only-own}"
    # No token in argv: it belongs to the environment only.
    assert not any("PROOFMESH_TOKEN" in item for item in command)


def test_healthcheck_is_the_documented_probe():
    healthcheck = _service()["healthcheck"]
    test = healthcheck["test"]
    assert test[:3] == ["CMD", "python3", "-c"]
    script = test[3]
    assert "\n" not in script, "healthcheck must stay a single line inside the YAML"
    for variable in ("PROOFMESH_URL", "PROOFMESH_TOKEN", "PROOFMESH_WORKER_ID"):
        assert variable in script, variable
    assert "/api/verifiers" in script
    assert "Authorization" in script and "Bearer" in script
    assert "timeout=5" in script
    assert "'ONLINE'" in script
    # The probe must not echo the credential it reads.
    assert "print(" not in script
    assert healthcheck["interval"] == "30s"
    assert healthcheck["timeout"] == "10s"
    assert healthcheck["start_period"] == "300s"
    assert healthcheck["retries"] == "3"


def test_env_example_documents_every_interpolated_variable():
    example = {}
    for line in ENV_EXAMPLE.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        example[key.strip()] = value.strip()
    interpolated = set(re.findall(r"\$\{(PROOFMESH_[A-Z_]+)", COMPOSE.read_text(encoding="utf-8")))
    assert interpolated, "compose.yml should interpolate PROOFMESH_* variables"
    assert interpolated <= set(example), sorted(interpolated - set(example))
    assert example["PROOFMESH_TOKEN"] == ""
    assert example["PROOFMESH_WORKER_FLAGS"] == "--only-own"
    assert example["PROOFMESH_IMAGE_TIER"] == "basic"
    assert example["PROOFMESH_WORKER_ID"] == "proofmesh-verifier"
    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    assert "0600" in text and "worker enroll" in text


def test_readme_covers_the_operator_checklist():
    text = (ASSET / "README.md").read_text(encoding="utf-8")
    for needle in ("worker enroll", "chmod 600", "docker compose up -d",
                   "PROOFMESH_WORKER_FLAGS", "--only-own", "--admission",
                   "capability_health.L1_MATHLIB", "docker volume rm",
                   "docker image inspect", "start_period: 300s"):
        assert needle in text, needle


# --- render (needs Docker) -----------------------------------------------------------


def _project(tmp_path, env):
    """compose.yml plus the `.env` it names, in a throw-away project directory.

    `env_file: [.env]` resolves next to the compose file, so a copy is the only
    way to render the real asset without writing into the checkout.
    """
    directory = tmp_path / "project"
    directory.mkdir()
    shutil.copy(COMPOSE, directory / "compose.yml")
    env_file = directory / ".env"
    env_file.write_text("".join(f"{key}={value}\n" for key, value in env.items()),
                        encoding="utf-8")
    return directory, env_file


def _render(directory, env_file):
    return subprocess.run([DOCKER, "compose", "-f", str(directory / "compose.yml"),
                           "--env-file", str(env_file), "config", "--format", "json"],
                          capture_output=True, text=True, timeout=120)


@pytest.mark.skipif(DOCKER is None, reason="docker is not installed")
def test_render_keeps_the_token_out_of_argv_and_volumes_out_of_the_project(tmp_path):
    directory, env_file = _project(tmp_path, {
        "PROOFMESH_TOKEN": TOKEN, "PROOFMESH_URL": URL,
        "PROOFMESH_WORKER_ID": "w1"})
    result = _render(directory, env_file)
    assert result.returncode == 0, result.stderr
    service = json.loads(result.stdout)["services"]["verifier"]
    assert "volumes" not in service
    assert service["environment"]["PROOFMESH_TOKEN"] == TOKEN
    rendered_command = service["command"]
    assert TOKEN not in json.dumps(rendered_command), "token leaked into command"
    assert rendered_command.count("--worker-id") == 1
    assert rendered_command[rendered_command.index("--worker-id") + 1] == "w1"
    assert rendered_command[-1] == "--only-own"
    assert "--sandbox-external" in rendered_command
    assert rendered_command[rendered_command.index("--url") + 1] == URL
    assert service["healthcheck"]["test"][:3] == ["CMD", "python3", "-c"]


@pytest.mark.skipif(DOCKER is None, reason="docker is not installed")
def test_render_refuses_to_start_without_a_token(tmp_path):
    directory, env_file = _project(tmp_path, {"PROOFMESH_URL": URL})
    result = _render(directory, env_file)
    assert result.returncode != 0
    assert "PROOFMESH_TOKEN" in result.stderr
    assert TOKEN not in result.stderr


@pytest.mark.skipif(DOCKER is None, reason="docker is not installed")
def test_render_honours_tier_flags_and_worker_id_overrides(tmp_path):
    directory, env_file = _project(tmp_path, {
        "PROOFMESH_TOKEN": TOKEN, "PROOFMESH_URL": URL, "PROOFMESH_WORKER_ID": "trusted-1",
        "PROOFMESH_IMAGE_TIER": "heavy", "PROOFMESH_WORKER_FLAGS": "--admission",
        "PROOFMESH_VERIFIER_IMAGE": "verifier-image-v1-9"})
    result = _render(directory, env_file)
    assert result.returncode == 0, result.stderr
    service = json.loads(result.stdout)["services"]["verifier"]
    command = service["command"]
    assert service["image"] == "verifier-image-v1-9"
    assert command[command.index("--tier") + 1] == "heavy"
    assert command[command.index("--worker-id") + 1] == "trusted-1"
    assert command[-1] == "--admission"
    assert "--only-own" not in command


# --- the healthcheck probe itself ----------------------------------------------------


class _Host(BaseHTTPRequestHandler):
    """Minimal `/api/verifiers` host; the probe only ever issues one GET."""

    workers = []
    status = 200
    seen = []

    def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler contract
        type(self).seen.append((self.path, self.headers.get("Authorization")))
        if type(self).status != 200:
            self.send_response(type(self).status)
            self.end_headers()
            return
        body = json.dumps({"mode": "remote", "workers": type(self).workers}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def verifier_host():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Host)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)


# A probe that runs against loopback must never be routed through a proxy. The
# variables urllib reads are `*_proxy`, and on Windows `getproxies()` falls back
# to the WinINET *registry* when the environment declares none, so both the
# variables and a `NO_PROXY=*` belt are needed.
PROXY_VARIABLES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                   "http_proxy", "https_proxy", "all_proxy")


def _probe_environment(url):
    """A complete environment, minus proxies, pointed at the local test host.

    Inheriting matters on Windows: a stripped environment drops SYSTEMROOT and
    the rest of what a child process expects there. `NO_PROXY=*` is what keeps
    `127.0.0.1` direct — it makes `getproxies_environment()` return `{'no': '*'}`,
    so Windows never consults the registry proxy and `proxy_bypass()` says skip.
    """
    environment = os.environ.copy()
    for name in PROXY_VARIABLES:
        environment.pop(name, None)
    environment["NO_PROXY"] = "*"
    environment["no_proxy"] = "*"
    environment["PROOFMESH_URL"] = url
    environment["PROOFMESH_TOKEN"] = TOKEN
    environment["PROOFMESH_WORKER_ID"] = "w1"
    return environment


def _healthcheck_argv(*, debug=False):
    """The composed probe as a runnable argv.

    The CMD wrapper is dropped and the script runs on this interpreter: the
    probe is what is under test, and `python3` is not spelled that way on every
    host this suite runs on (the image, where it is, is asserted by shape).
    """
    test = _service()["healthcheck"]["test"]
    assert test[0] == "CMD" and test[1] == "python3", "the image is where python3 is guaranteed"
    script = test[3]
    if debug:
        # The probe silences uncaught exceptions so a container health log never
        # prints anything derived from the token. A failing test wants the
        # opposite: drop the hook so the re-run prints the real traceback.
        assert script.count("sys.excepthook=lambda *a:None;") == 1, script
        script = script.replace("sys.excepthook=lambda *a:None;", "")
    return [sys.executable, test[2], script]


def _probe(server, *, debug=False):
    """Run the composed healthcheck command with `PROOFMESH_URL` pointed locally."""
    url = f"http://127.0.0.1:{server.server_address[1]}"
    return subprocess.run(_healthcheck_argv(debug=debug), capture_output=True, text=True,
                          timeout=60, env=_probe_environment(url))


def test_healthcheck_passes_only_when_this_worker_is_online(verifier_host):
    _Host.workers = [{"worker_id": "w0", "status": "OFFLINE"},
                     {"worker_id": "w1", "status": "ONLINE"}]
    result = _probe(verifier_host)
    if result.returncode != 0:
        # The probe silences its traceback by design, so a failure here would
        # otherwise be a bare exit code. Re-run with diagnostics on.
        debug = _probe(verifier_host, debug=True)
        assert result.returncode == 0, ("probe failed silently; diagnostic re-run:\n"
                                        + (debug.stderr or debug.stdout))
    assert _Host.seen[-1][1] == "Bearer " + TOKEN
    assert _Host.seen[-1][0] == "/api/verifiers"
    assert TOKEN not in result.stdout + result.stderr


@pytest.mark.parametrize("workers", [
    pytest.param([{"worker_id": "w1", "status": "OFFLINE"}], id="offline"),
    pytest.param([{"worker_id": "w0", "status": "ONLINE"}], id="other-worker"),
    pytest.param([], id="no-workers"),
], )
def test_healthcheck_fails_when_this_worker_is_not_online(workers, verifier_host):
    _Host.workers = workers
    result = _probe(verifier_host)
    assert result.returncode == 1
    assert TOKEN not in result.stdout + result.stderr


def test_healthcheck_fails_on_unauthorized(verifier_host):
    _Host.status = 401
    try:
        result = _probe(verifier_host)
    finally:
        _Host.status = 200
    assert result.returncode == 1
    assert TOKEN not in result.stdout + result.stderr


def test_healthcheck_fails_when_the_host_is_unreachable():
    # Nothing listens on the discard port; the probe must fail, not hang.
    result = subprocess.run(_healthcheck_argv(), capture_output=True, text=True, timeout=60,
                            env=_probe_environment("http://127.0.0.1:9"))
    assert result.returncode == 1
    assert TOKEN not in result.stdout + result.stderr


# Non-blocking (PR #27): the container docs named the enroll example
# `verifier-1` while the env template defaulted `PROOFMESH_WORKER_ID` to
# `proofmesh-verifier`. That is not cosmetic: the healthcheck looks the id up in
# /api/verifiers, so a reader who follows the example gets an unhealthy
# container. One name, stated where the id is set.
def test_worker_id_documentation_is_consistent():
    readme = (ASSET / "README.md").read_text(encoding="utf-8")
    example = ENV_EXAMPLE.read_text(encoding="utf-8")
    root_readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for text in (readme, example, root_readme):
        assert "verifier-1" not in text
        assert "proofmesh-verifier" in text
    assert "--name proofmesh-verifier" in readme
    assert "--name proofmesh-verifier" in example
    # The step that writes the env file has to say the id must match --name.
    assert "PROOFMESH_WORKER_ID" in readme
    assert "必须与" in readme and "一致" in readme
