"""Child process diagnostics and stdio MCP exchanges for the Engine smoke."""

import json
import os
import queue
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager, suppress
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def log_tail(path):
    with Path(path).open("rb") as log:
        end = log.seek(0, os.SEEK_END)
        log.seek(max(0, end - 2000))
        return log.read(2000).decode("utf-8", errors="replace")


@contextmanager
def process_log(path):
    """Capture child output in a new scratch file and remove it on exit."""
    log = path.open("xb")
    try:
        with log:
            yield log
    finally:
        # On Windows a venv launcher can exit before its child closes its
        # inherited log handle. Retry only this transient sharing violation.
        deadline = time.monotonic() + 1
        while True:
            try:
                path.unlink(missing_ok=True)
                break
            except PermissionError as error:
                if getattr(error, "winerror", None) != 32 or time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)


def wait_for_exit(process):
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def read_responses(stdout, responses):
    try:
        for line in stdout:
            responses.put(line)
    except (OSError, UnicodeError) as error:
        responses.put(error)
    finally:
        responses.put(None)


@contextmanager
def start_proxy(command):
    # Windows select() only supports sockets. A reader thread can wait on the
    # pipe while the test enforces its deadline, even for an unfinished line.
    with (
        tempfile.TemporaryDirectory(prefix="proofmesh-proxy-") as directory,
        process_log(log_path := Path(directory) / "proxy.log") as log,
        subprocess.Popen(
            command, cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=log, encoding="utf-8", bufsize=1, start_new_session=True,
        ) as proxy,
    ):
        responses = queue.Queue()
        reader = threading.Thread(target=read_responses, args=(proxy.stdout, responses), daemon=True)
        reader.start()

        def exchange(message, timeout=15):
            try:
                proxy.stdin.write(json.dumps(message) + "\n")
                proxy.stdin.flush()
            except OSError as error:
                raise RuntimeError("could not send client proxy request:\n" + log_tail(log_path)) from error
            deadline = time.monotonic() + timeout
            try:
                line = responses.get(timeout=timeout)
            except queue.Empty:
                raise RuntimeError("client proxy timed out:\n" + log_tail(log_path)) from None
            if line is None:
                # stdout may close just before the process flushes stderr.
                # Give it a short chance to exit within the request deadline.
                with suppress(subprocess.TimeoutExpired):
                    proxy.wait(timeout=max(0, min(1, deadline - time.monotonic())))
                raise RuntimeError("client proxy closed:\n" + log_tail(log_path))
            if isinstance(line, Exception):
                raise RuntimeError("could not read client proxy response:\n" + log_tail(log_path)) from line
            try:
                return json.loads(line)
            except json.JSONDecodeError as error:
                raise RuntimeError("invalid JSON from client proxy:\n" + log_tail(log_path)) from error

        try:
            yield exchange
        except BaseException:
            proxy.kill()
            raise
        finally:
            with suppress(OSError):
                proxy.stdin.close()
            wait_for_exit(proxy)
            reader.join()


def smoke_proxy(exchange):
    initialized = exchange({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert initialized["result"]["serverInfo"]["name"] == "ProofMesh", initialized
    tools = exchange({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    names = {tool["name"] for tool in tools["result"]["tools"]}
    assert {"list_work", "claim_node", "submit_proof", "save_checkpoint"} <= names, sorted(names)

    def call(request_id, name, **arguments):
        reply = exchange({"jsonrpc": "2.0", "id": request_id, "method": "tools/call",
                          "params": {"name": name, "arguments": arguments}})
        assert "result" in reply and not reply["result"].get("isError"), reply
        return reply["result"]["content"][0]["text"]

    tasks = call(3, "list_work", view="tasks")
    assert "even_sum_bound" in tasks, tasks[:200]
    claim = json.loads(call(4, "claim_node", agent_id="m1", node_id="demo_root",
                            model_id="gpt-6.2-sol", harness="codex"))
    assert claim["node_id"] == "demo_root" and claim["task_id"] == "even_sum_bound", claim
    released = json.loads(call(5, "save_checkpoint", agent_id="m1", node_id=claim["node_id"],
                               lease_epoch=claim["lease_epoch"], submission_id="smoke-release",
                               release=True, note="Smoke test"))
    assert released["released"] is True, released
    return len(names)
