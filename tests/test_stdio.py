import json
import os
import subprocess
import sys
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from proofmesh_client import stdio
from proofmesh_client.stdio import (
    BUDGETED_TOOLS,
    POLL_TOOLS,
    LeaseTracker,
    claim_window,
    mcp_url,
    read_token_file,
)

ROOT = Path(__file__).resolve().parents[1]


def _proxy(origin, *extra):
    return subprocess.Popen(
        [sys.executable, "-m", "proofmesh_client.stdio", "--url", origin + "/mcp",
         "--token", "member-token", *extra],
        cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, bufsize=1,
    )


def _call(proc, message):
    proc.stdin.write(json.dumps(message) + "\n")
    proc.stdin.flush()
    line = proc.stdout.readline()
    assert line, proc.stderr.read()
    return json.loads(line)


def ok_json(payload):
    return {"result": {"content": [{"type": "text", "text": json.dumps(payload)}]}}


def test_claim_window_and_lease_tracker():
    response = ok_json({"node_id": "n1", "lease_epoch": 4, "dispatched": True})
    claim = claim_window("claim_node", {"agent_id": "a1"}, response)
    assert claim == {"node_id": "n1", "lease_epoch": 4, "agent_id": "a1"}
    tracker = LeaseTracker()
    tracker.observe("claim_node", {"agent_id": "a1"}, response)
    assert tracker.claims[("a1", "n1")]["lease_epoch"] == 4


def test_mcp_url_accepts_root_or_full_endpoint():
    assert mcp_url("https://team.example") == "https://team.example/mcp"
    assert mcp_url("https://team.example/") == "https://team.example/mcp"
    assert mcp_url("https://team.example/mcp") == "https://team.example/mcp"
    assert mcp_url("https://team.example/mcp/") == "https://team.example/mcp"
    assert mcp_url("http://localhost:8788") == "http://localhost:8788/mcp"
    assert mcp_url("http://localhost:8788/mcp") == "http://localhost:8788/mcp"
    assert mcp_url("http://127.0.0.1:8788") == "http://127.0.0.1:8788/mcp"
    assert mcp_url("http://127.0.0.1:8788/mcp") == "http://127.0.0.1:8788/mcp"
    assert mcp_url("http://[::1]:8788") == "http://[::1]:8788/mcp"
    assert mcp_url("http://[::1]:8788/mcp") == "http://[::1]:8788/mcp"
    for bad in (
        "file:///tmp/host",
        "http://team.example",
        "http://team.example/mcp",
        "http://172.17.0.1:8788/mcp",
        "http://10.0.0.1:8788",
        "http://localhost.evil.example/mcp",
        "https://user:pass@team.example/mcp",
        "https://user@team.example/mcp",
        "https://team.example/mcp?a=1",
        "https://team.example/mcp?",
        "https://team.example/mcp#frag",
        "https://team.example\\mcp",
        "https://team.example/mcp\n",
        "https://team.example/api",
        "https://team.example//mcp",
    ):
        with pytest.raises(ValueError):
            mcp_url(bad)


def test_token_file_rejects_group_readable_permissions(tmp_path):
    token = tmp_path / "token"
    token.write_text("secret\n")
    if os.name == "posix":
        token.chmod(0o644)
        with pytest.raises(ValueError, match="chmod 600"):
            read_token_file(token)
    token.chmod(0o600)
    assert read_token_file(token) == "secret"


def test_proxy_initialize_and_tools_list(fake_host):
    with fake_host as host:
        proc = _proxy(host.origin)
        try:
            reply = _call(proc, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
            assert reply["result"]["serverInfo"]["name"] == "fake"
            reply = _call(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            assert [tool["name"] for tool in reply["result"]["tools"]] == ["claim_node", "save_checkpoint"]
        finally:
            proc.stdin.close()
            proc.wait(timeout=10)


def test_proxy_maps_maintenance_and_upgrade(fake_host):
    with fake_host as host:
        proc = _proxy(host.origin)
        try:
            host.mode = "maintenance"
            reply = _call(proc, {"jsonrpc": "2.0", "id": 1, "method": "initialize"})
            assert reply["error"]["code"] == -32012
            assert reply["error"]["data"]["error"] == "host_maintenance"
            host.mode = "upgrade"
            reply = _call(proc, {"jsonrpc": "2.0", "id": 2, "method": "initialize"})
            assert reply["error"]["code"] == -32011
            assert "Host upgrade in progress" in reply["error"]["message"]
            assert "deprecated" in reply["error"]["message"].lower()
            assert "-32012" in reply["error"]["message"]
            assert reply["error"]["data"]["deprecated"] is True
            assert reply["error"]["data"]["replacement_code"] == -32012
            assert reply["error"]["data"]["retry_after_seconds"] == 3
        finally:
            proc.stdin.close()
            proc.wait(timeout=10)


def test_proxy_budget_blocks_only_budgeted_tools(fake_host):
    with fake_host as host:
        proc = _proxy(host.origin, "--max-calls", "1")
        try:
            reply = _call(proc, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                 "params": {"name": "claim_node", "arguments": {"agent_id": "a1"}}})
            assert reply["result"]
            reply = _call(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                 "params": {"name": "verify_draft", "arguments": {}}})
            assert reply["error"]["code"] == -32010
        finally:
            proc.stdin.close()
            proc.wait(timeout=10)


def test_proxy_auto_releases_a_claim_on_exit(fake_host):
    with fake_host as host:
        proc = _proxy(host.origin, "--auto-release")
        reply = _call(proc, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                             "params": {"name": "claim_node", "arguments": {"agent_id": "a1"}}})
        assert reply["result"]
        proc.stdin.close()
        proc.wait(timeout=10)
        releases = [message for message in host.mcp_calls
                    if message.get("method") == "tools/call"
                    and (message.get("params") or {}).get("name") == "save_checkpoint"]
        assert releases
        arguments = releases[-1]["params"]["arguments"]
        assert arguments["release"] is True
        assert arguments["node_id"] == "n1"
        assert arguments["lease_epoch"] == 3


def test_local_db_mode_is_not_shipped():
    result = subprocess.run([sys.executable, "-m", "proofmesh_client.stdio", "--db", "board.sqlite3"],
                            cwd=ROOT, capture_output=True, text=True, timeout=30)
    assert result.returncode == 2
    assert "unrecognized arguments" in result.stderr or "required" in result.stderr


def _submit_and_close(fake_host, name, **fields):
    args = {"agent_id": "a1", "node_id": "n1", "lease_epoch": 3, **fields}
    with fake_host as host:
        proc = _proxy(host.origin, "--auto-release")
        try:
            _call(proc, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                         "params": {"name": "claim_node", "arguments": {"agent_id": "a1"}}})
            reply = _call(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                 "params": {"name": name, "arguments": args}})
            assert reply["result"]
        finally:
            proc.stdin.close()
            assert proc.wait(timeout=10) == 0
        return [m["params"]["arguments"] for m in host.mcp_calls
                if (m.get("params") or {}).get("name") == "save_checkpoint"]


def test_proxy_does_not_auto_release_a_pending_submission(fake_host):
    fake_host.tool_results["submit_proof"] = {"pending": True, "job_id": "test-job"}
    assert not _submit_and_close(fake_host, "submit_proof", submission_id="s1", proof_body="by trivial")


def test_proxy_reads_a_private_token_file(tmp_path, fake_host):
    token = tmp_path / "token"
    token.write_text("member-token\n")
    token.chmod(0o600)
    host = fake_host
    host.protected = True
    with host:
        proc = subprocess.Popen(
            [sys.executable, "-m", "proofmesh_client.stdio", "--url", host.origin + "/mcp",
             "--token-file", str(token)],
            cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, bufsize=1)
        try:
            reply = _call(proc, {"jsonrpc": "2.0", "id": 1, "method": "initialize"})
            assert reply["result"]["serverInfo"]["name"] == "fake"
        finally:
            proc.stdin.close()
            proc.wait(timeout=10)


@pytest.mark.parametrize("ok", [True, False])
def test_async_verification_and_exact_submit_retry(fake_host, ok):
    args = {"node_id": "n1", "agent_id": "a1", "proof_body": "by trivial"}
    submit = {**args, "lease_epoch": 3, "submission_id": "test-submit"}
    fake_host.tool_results.update(verify_draft={"pending": True, "job_id": "draft"},
                                  submit_proof={"pending": True, "job_id": "submit"})

    with fake_host as host:
        proc = _proxy(host.origin, "--max-calls", "2", "--auto-release")

        def call(name, arguments):
            return _call(proc, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                "params": {"name": name, "arguments": arguments}})

        try:
            call("claim_node", {"agent_id": "a1"})
            call("verify_draft", args)
            assert call("submit_proof", submit)["error"]["code"] == -32010
            host.tool_results["get_verification_job"] = {"status": "DONE", "pending": False, "result": {"ok": ok}}
            call("get_verification_job", {"job_id": "draft"})
            if ok:
                assert "result" in call("submit_proof", submit)
                call("get_verification_job", {"job_id": "submit"})
                assert "result" in call("submit_proof", submit)
                assert call("submit_proof", {**submit, "submission_id": "new"})["error"]["code"] == -32010
            else:
                assert call("submit_proof", submit)["error"]["code"] == -32010
        finally:
            proc.stdin.close()
            assert proc.wait(timeout=10) == 0
        assert any(m["params"]["name"] == "save_checkpoint" for m in host.mcp_calls) == (not ok)


def test_refused_calls_refund_budget_and_tools_change_notifies(fake_host):
    with fake_host as host:
        proc = _proxy(host.origin, "--max-calls", "1")
        try:
            _call(proc, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            request = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                       "params": {"name": "claim_node", "arguments": {"agent_id": "a1"}}}
            host.mode = "rate_limit"
            query = {**request, "params": {"name": "list_tasks", "arguments": {}}}
            assert _call(proc, query)["error"]["code"] == -32013
            for mode, code in [("maintenance", -32012), ("upgrade", -32011)]:
                host.mode = mode
                assert _call(proc, request)["error"]["code"] == code
            host.mode = "ok"
            host.tools_hash = "hash-2"
            assert "result" in _call(proc, request)
            proc.stdin.close()
            proc.wait(timeout=10)
            assert json.loads(proc.stdout.read())["method"] == "notifications/tools/list_changed"
        finally:
            proc.stdin.close()
            proc.wait(timeout=10)


def test_retired_exploration_and_toolkit_tools_removed():
    retired = {
        "list_exploration", "search_toolkit_catalog", "search_success_cases",
        "check_route_barriers", "read_exploration_context",
        "claim_exploration", "claim_next_exploration", "renew_exploration",
        "delegate_exploration", "check_exploration", "submit_exploration_candidate",
        "guide_exploration_node", "apply_exploration_candidate",
        "review_exploration_candidate", "resolve_exploration",
        "publish_exploration",
    }
    assert not (retired & set(POLL_TOOLS))
    assert not (retired & set(BUDGETED_TOOLS))


def test_submit_refinement_and_skeleton_commit_decomposition_and_auto_release(fake_host):
    tracker = LeaseTracker()
    tracker.observe("claim_node", {"agent_id": "a1"}, ok_json({"node_id": "n1", "lease_epoch": 5, "dispatched": True}))

    # Direct McpDecompositionOutcome::Rejected keeps parent lease intact and tracks no child.
    parent = {"mode": "refinement", "agent_id": "a1", "node_id": "n1", "lease_epoch": 5}
    tracker.observe("decompose_node", parent, ok_json({"ok": False, "error": "rejected"}))
    assert tracker.claims == {("a1", "n1"): {"node_id": "n1", "lease_epoch": 5, "agent_id": "a1"}}

    # Direct sync CommitDecompositionOutcome (real wire shape: status="DECOMPOSED", NO "ok" key).
    decomposed = {"node_id": "n1", "status": "DECOMPOSED", "kept_claim": {"node_id": "n1_c1", "lease_epoch": 6}}
    tracker.observe("decompose_node", parent, ok_json(decomposed))
    assert ("a1", "n1") not in tracker.claims
    assert tracker.claims[("a1", "n1_c1")] == {"node_id": "n1_c1", "lease_epoch": 6, "agent_id": "a1"}

    # End-to-end proxy: sync submit_refinement with kept_claim causes --auto-release to release n1_c1.
    fake_host.tool_results["decompose_node"] = decomposed
    releases = _submit_and_close(fake_host, "decompose_node", mode="refinement")
    assert len(releases) == 1
    assert releases[0]["node_id"] == "n1_c1"
    assert releases[0]["lease_epoch"] == 6
    assert releases[0]["release"] is True


def test_async_decomposition_and_870_receipt_settlement(fake_host):
    tracker = LeaseTracker()
    tracker.observe("claim_node", {"agent_id": "a1"}, ok_json({"node_id": "n1", "lease_epoch": 5, "dispatched": True}))

    # Pending submit_refinement captures server-generated submission_id for #870 lookup.
    tracker.observe(
        "decompose_node",
        {"mode": "refinement", "agent_id": "a1", "node_id": "n1", "lease_epoch": 5},
        ok_json({"pending": True, "job_id": "job-ref-1", "submission_id": "srv-sub-1"}),
    )
    assert "job-ref-1" in tracker.pending
    assert tracker.pending["job-ref-1"][1]["submission_id"] == "srv-sub-1"

    # not_found / queued / running MUST NOT evict self.pending.
    for st in ("not_found", "queued", "running"):
        tracker.observe("get_verification_job", {"job_id": "job-ref-1"}, ok_json({"status": st, "pending": False}))
        assert "job-ref-1" in tracker.pending

    # #870 receipt-only get_verification_job (job_id=None, looked up via submission_id tuple).
    tracker.observe(
        "get_verification_job",
        {"operation": "submit_refinement", "node_id": "n1", "lease_epoch": 5, "submission_id": "srv-sub-1"},
        ok_json({
            "status": "succeeded",
            "pending": False,
            "job_id": None,
            "result": {"node_id": "n1", "status": "DECOMPOSED", "kept_claim": {"node_id": "n1_c1", "lease_epoch": 6}},
        }),
    )
    assert not tracker.pending
    assert ("a1", "n1") not in tracker.claims
    assert tracker.claims[("a1", "n1_c1")]["lease_epoch"] == 6

    # Job-settled get_verification_job with nested result.decomposition.kept_claim.
    tracker.observe(
        "decompose_node",
        {"mode": "skeleton", "agent_id": "a1", "node_id": "n1_c1", "lease_epoch": 6},
        ok_json({"pending": True, "job_id": "job-skel-2"}),
    )
    tracker.observe(
        "get_verification_job",
        {"job_id": "job-skel-2"},
        ok_json({
            "pending": False,
            "result": {"ok": True, "decomposition": {"kept_claim": {"node_id": "n1_c2", "lease_epoch": 7}}},
        }),
    )
    assert not tracker.pending
    assert ("a1", "n1_c1") not in tracker.claims
    assert tracker.claims[("a1", "n1_c2")]["lease_epoch"] == 7

    # #870 receipt-only submit_proof settles cleanly and records exact retry receipt.
    submit_args = {
        "agent_id": "a1", "node_id": "n1_c2", "lease_epoch": 7,
        "submission_id": "sub-proof-1", "proof_body": "by trivial",
    }
    tracker.observe("submit_proof", submit_args, ok_json({"pending": True, "job_id": "job-proof-3"}))
    tracker.observe(
        "get_verification_job",
        {"operation": "submit_proof", "node_id": "n1_c2", "lease_epoch": 7, "submission_id": "sub-proof-1"},
        ok_json({"status": "succeeded", "pending": False, "job_id": None, "result": {"node_id": "n1_c2", "status": "VERIFIED"}}),
    )
    assert not tracker.pending
    assert not tracker.claims
    assert tracker.allow_submit(submit_args)

    # Proxy must NOT auto-release a pending submit_refinement or submit_skeleton job on exit.
    fake_host.tool_results["decompose_node"] = {"pending": True, "job_id": "job-async-decomp"}
    assert not _submit_and_close(fake_host, "decompose_node", mode="refinement")


def test_v4_planner_budget_and_blocked_calls_do_not_inflate_count(fake_host):
    with fake_host as host:
        proc = _proxy(host.origin, "--max-calls", "1")

        def call(name, arguments):
            return _call(proc, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                "params": {"name": name, "arguments": arguments}})

        try:
            assert "result" in call("claim_node", {"agent_id": "a1"})
            for tool_name, arguments in (
                ("update_node", {"action": "guidance", "node_id": "n1"}),
                ("update_node", {"action": "routing", "node_id": "n1"}),
                ("update_node", {"action": "dispatch", "node_id": "n1"}),
                ("update_node", {"action": "force_release", "node_id": "n1"}),
                ("manage_task", {"action": "update_policy", "task_id": "t1"}),
                ("replan_node", {"action": "propose", "node_id": "n1"}),
            ):
                blocked = call(tool_name, arguments)
                assert blocked["error"]["code"] == -32010
                assert "calls 1/1" in blocked["error"]["message"]
            # Handoff/shutdown tools remain allowed when capped.
            assert "result" in call("task_notes", {"action": "post", "task_id": "t1", "content": "handoff"})
            assert "result" in call("notices", {"action": "ack", "notice_id": 1})
        finally:
            proc.stdin.close()
            assert proc.wait(timeout=10) == 0


def test_verify_draft_not_configured_unblocks_final_submit():
    tracker = LeaseTracker()
    claim_reply = ok_json({"node_id": "n1", "lease_epoch": 5, "dispatched": True})
    tracker.observe("claim_node", {"agent_id": "a1"}, claim_reply)
    submit = {"agent_id": "a1", "node_id": "n1", "lease_epoch": 5,
              "submission_id": "sub-1", "proof_body": "by decide", "mode": "final"}
    assert not tracker.allow_submit(submit)
    not_configured = {"result": {"isError": True, "content": [
        {"type": "text", "text": "external verifier is not configured for verify_draft"}]}}
    tracker.observe("submit_proof", {"mode": "draft", "agent_id": "a1", "node_id": "n1", "proof_body": "by decide"}, not_configured)
    assert tracker.draft_retired is True
    assert tracker.allow_submit(submit)


def test_tools_hash_watch_notifies_on_change_and_skips_on_tools_list(fake_host):
    with fake_host as host:
        proc = _proxy(host.origin)
        try:
            _call(proc, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
            # Changing hash during tools/list must NOT emit a redundant list_changed notification.
            host.tools_hash = "hash-2"
            reply = _call(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            assert "result" in reply
            # Changing hash during tools/call MUST emit notifications/tools/list_changed.
            host.tools_hash = "hash-3"
            reply = _call(proc, {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                 "params": {"name": "list_work", "arguments": {"view": "tasks"}}})
            assert "result" in reply
            note = json.loads(proc.stdout.readline())
            assert note == {"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}
        finally:
            proc.stdin.close()
            assert proc.wait(timeout=10) == 0


def test_v4_orthogonal_tools_budget_and_lease_tracking(fake_host):
    fake_host.tool_results["decompose_node"] = {"ok": True}
    with fake_host as host:
        proc = _proxy(host.origin, "--max-calls", "2", "--auto-release")

        def call(name, arguments):
            return _call(proc, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                "params": {"name": name, "arguments": arguments}})

        try:
            assert "result" in call("claim_node", {"agent_id": "a1"})
            assert "result" in call("decompose_node", {"mode": "refinement", "agent_id": "a1", "node_id": "n1", "lease_epoch": 3})
            # Budget is now exhausted (2/2): budgeted v4 orthogonal mutations are blocked, read-only actions pass.
            assert call("manage_lease", {"action": "renew", "node_id": "n1"})["error"]["code"] == -32010
            assert call("decompose_node", {"mode": "skeleton", "node_id": "n1"})["error"]["code"] == -32010
            assert call("submit_proof", {"mode": "draft", "node_id": "n1", "proof_body": "by decide"})["error"]["code"] == -32010
            assert call("manage_task", {"action": "create"})["error"]["code"] == -32010
            assert call("replan_node", {"action": "execute"})["error"]["code"] == -32010
            assert "result" in call("manage_lease", {"action": "status", "node_id": "n1"})
            assert "result" in call("replan_node", {"action": "list"})
            assert "result" in call("list_work", {"view": "open_nodes"})
        finally:
            proc.stdin.close()
            assert proc.wait(timeout=10) == 0
        # decompose_node(refinement) released the claim, so --auto-release must not send save_checkpoint.
        assert not any((m.get("params") or {}).get("name") == "save_checkpoint" for m in host.mcp_calls)


def test_v4_submit_proof_draft_and_retired_draft_unblocks_final_submit():
    tracker = LeaseTracker()
    claim_reply = ok_json({"node_id": "n1", "lease_epoch": 5, "dispatched": True})
    tracker.observe("claim_node", {"agent_id": "a1"}, claim_reply)
    submit = {"agent_id": "a1", "node_id": "n1", "lease_epoch": 5,
              "submission_id": "sub-1", "proof_body": "by decide", "mode": "final"}
    assert not tracker.allow_submit(submit)

    # Canonical submit_proof(mode="draft") returning retired unlocks final submit for the active claim.
    retired_reply = {"result": {"isError": True, "content": [
        {"type": "text", "text": "verify_draft has been retired on this Host"}]}}
    tracker.observe("submit_proof", {"mode": "draft", "agent_id": "a1", "node_id": "n1", "proof_body": "by decide"}, retired_reply)
    assert tracker.draft_retired is True
    assert tracker.allow_submit(submit)
    assert not tracker.allow_submit({**submit, "proof_body": "   "})
    assert not tracker.allow_submit({**submit, "lease_epoch": 99})

    # Canonical decompose_node(mode="skeleton") tracks kept_claim like submit_skeleton.
    skel_reply = ok_json({"ok": True, "kept_claim": {"node_id": "n1_child", "lease_epoch": 6}})
    tracker.observe("decompose_node", {"mode": "skeleton", "agent_id": "a1", "node_id": "n1", "lease_epoch": 5}, skel_reply)
    assert ("a1", "n1") not in tracker.claims
    assert tracker.claims[("a1", "n1_child")]["lease_epoch"] == 6


def test_claim_without_agent_id_tracks_claimed_by_across_explicit_and_implicit_calls(fake_host):
    # Regression: claim_node without agent_id receives claimed_by from Host; both
    # explicit agent_id=claimed_by and implicit (omitted) agent_id must match the lease.
    claim_reply = ok_json({"node_id": "n1", "lease_epoch": 7, "dispatched": True, "claimed_by": "member-1"})
    assert claim_window("claim_node", {}, claim_reply) == {
        "node_id": "n1", "lease_epoch": 7, "agent_id": "member-1",
    }

    tracker = LeaseTracker()
    tracker.observe("claim_node", {}, claim_reply)
    assert tracker.claims[("member-1", "n1")]["lease_epoch"] == 7

    # Draft verified without agent_id unlocks final submit with explicit agent_id=claimed_by
    ok_reply = ok_json({"ok": True})
    tracker.observe("submit_proof", {"mode": "draft", "node_id": "n1", "proof_body": "by decide"}, ok_reply)
    assert tracker.allow_submit({
        "node_id": "n1", "agent_id": "member-1", "lease_epoch": 7,
        "submission_id": "sub-1", "proof_body": "by decide",
    })
    assert tracker.allow_submit({
        "node_id": "n1", "lease_epoch": 7,
        "submission_id": "sub-1", "proof_body": "by decide",
    })
    # Different explicit agent_id must NOT match member-1's claim.
    assert not tracker.allow_submit({
        "node_id": "n1", "agent_id": "other-agent", "lease_epoch": 7,
        "submission_id": "sub-1", "proof_body": "by decide",
    })

    # Releasing via save_checkpoint(agent_id="member-1", release=True) clears the tracked lease.
    tracker.observe("save_checkpoint", {"node_id": "n1", "agent_id": "member-1", "lease_epoch": 7, "release": True}, ok_reply)
    assert not tracker.claims

    # End-to-end proxy test: claim without agent_id, release with claimed_by -> no duplicate auto-release.
    fake_host.tool_results["claim_node"] = {"node_id": "n1", "lease_epoch": 7, "dispatched": True, "claimed_by": "member-1"}
    with fake_host as host:
        proc = _proxy(host.origin, "--auto-release")
        try:
            _call(proc, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                         "params": {"name": "claim_node", "arguments": {}}})
            _call(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                         "params": {"name": "save_checkpoint", "arguments": {
                             "node_id": "n1", "agent_id": "member-1", "lease_epoch": 7, "release": True}}})
        finally:
            proc.stdin.close()
            assert proc.wait(timeout=10) == 0
        releases = [m for m in host.mcp_calls if (m.get("params") or {}).get("name") == "save_checkpoint"]
        assert len(releases) == 1


def _session(*, max_calls=None, auto_release=False):
    args = SimpleNamespace(
        url="https://example/mcp", token=None, max_calls=max_calls,
        max_minutes=None, auto_release=auto_release,
    )
    return stdio.ProxySession(args)


def test_session_refunds_refusals_and_notifies_only_after_hash_change(monkeypatch):
    session = _session(max_calls=1)
    replies = iter([
        ({"result": {}}, {"tools_hash": "a"}),
        ({"error": {"code": -32013}}, {"tools_hash": None, "refused": True}),
        ({"result": {}}, {"tools_hash": "b"}),
    ])
    monkeypatch.setattr(stdio, "remote", lambda *args: next(replies))
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "claim_node", "arguments": {}}}
    assert session.process_line(b"invalid")[0]["error"]["code"] == -32700
    assert session.process_message({"method": "tools/list"})[1] is False
    assert session.process_message(request)[0]["error"]["code"] == -32013
    assert session.calls == 0
    reply, notify = session.process_message(request)
    assert "result" in reply and notify
    assert session.calls == 1
    assert session.process_message(request)[0]["error"]["code"] == -32010


def test_session_preserves_http_error_and_observes_failed_tools(monkeypatch):
    session = _session()
    observed = []
    body = BytesIO(b"private")

    def fail(*args):
        raise HTTPError("https://example/mcp", 403, "forbidden", {}, body)

    monkeypatch.setattr(stdio, "remote", fail)
    monkeypatch.setattr(session.leases, "observe", lambda *args: observed.append(args))
    request = {"jsonrpc": "2.0", "id": 9, "method": "tools/call",
               "params": {"name": "verify_draft", "arguments": {}}}
    reply, notify = session.process_message(request)
    assert not notify
    assert reply["id"] == 9
    assert reply["error"]["data"] == {"http_status": 403, "error": "forbidden"}
    assert body.closed
    assert observed == [("verify_draft", {}, reply)]


def test_session_close_skips_only_the_pending_submission_epoch(monkeypatch):
    session = _session(auto_release=True)
    session.leases.claims = {
        ("a", "n1"): {"agent_id": "a", "node_id": "n1", "lease_epoch": 3},
        ("a", "n2"): {"agent_id": "a", "node_id": "n2", "lease_epoch": 5},
    }
    session.leases.pending = {
        "job1": ("submit_proof", {"agent_id": "a", "node_id": "n1", "lease_epoch": 3}),
        "job2": ("submit_proof", {"agent_id": "a", "node_id": "n2", "lease_epoch": 4}),
    }
    requests = []

    def release(url, token, message, timeout):
        requests.append(message["params"]["arguments"])
        return {"result": {}}, {}

    monkeypatch.setattr(stdio, "remote", release)
    session.close()
    assert len(requests) == 1
    assert requests[0]["node_id"] == "n2"
    assert requests[0]["lease_epoch"] == 5 and requests[0]["release"] is True


@pytest.mark.parametrize("mode,operation", [
    ("final", "submit_proof"), ("skeleton", "submit_skeleton"), ("refinement", "submit_refinement")])
@pytest.mark.parametrize("status", ["queued", "running", "not_found", "succeeded", "failed", "rejected", "offline", "reclaim", None])
@pytest.mark.parametrize("retry", [False, True])
def test_auto_release_after_uncertain_submission(monkeypatch, mode, operation, status, retry):
    session = _session(auto_release=True)
    claim = {"agent_id": "a", "node_id": "n", "lease_epoch": 3}
    session.leases.claims["a", "n"] = claim
    calls = []

    def remote(url, token, message, timeout=None):
        calls.append(message["params"])
        if calls[-1]["name"] == name:
            assert session.leases.pending
            if status == "rejected" or len(calls) > 1:
                return {"result": {"isError": True}}, {"tools_hash": None}
            raise ConnectionRefusedError() if status == "offline" else stdio.IncompleteRead(b"")
        return ok_json({"status": status}), {}

    monkeypatch.setattr(stdio, "remote", remote)
    name = "submit_proof" if mode == "final" else "decompose_node"
    args = dict(claim, mode=mode, submission_id="s", helpers="private")
    request = {"method": "tools/call", "id": 1, "params": {"name": name, "arguments": args}}
    reply, _ = session.process_message(request)
    if status != "rejected":
        assert reply["error"]["code"] == -32603
    if retry:
        session.process_message(request)  # A rejected replay cannot cancel the earlier unknown write.
    if status == "reclaim":
        session.leases.observe("claim_node", claim, ok_json(dict(claim, lease_epoch=4)))
    session.close()
    expected = [request["params"]] * (2 if retry else 1)
    if status not in ("rejected", "offline", "reclaim"):
        expected.append({"name": "get_verification_job", "arguments": dict(claim, operation=operation, submission_id="s")})
    if status in ("failed", "rejected", "offline", "reclaim"):
        release = calls.pop()
        assert release["name"] == "save_checkpoint"
        assert release["arguments"]["lease_epoch"] == (4 if status == "reclaim" else 3)
    assert calls == expected
    assert bool(session.leases.claims) == (status != "succeeded")
