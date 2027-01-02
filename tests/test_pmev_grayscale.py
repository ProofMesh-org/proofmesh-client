import base64
import gzip
import io
import json
import os
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.error import HTTPError

import pytest

from proofmesh_client import cli, host_checks, http_transport, stdio, submissions
from proofmesh_client.grayscale import (
    DEFAULT_SINGLE_FILE_MAX_BYTES,
    PMEV_DEFINITIONS_BUDGET_MAX_BYTES,
    PMEV_MAX_MODULES,
    PMEV_MODULE_SOFT_WARN_BYTES,
    PMEV_SINGLE_FILE_MAX_BYTES,
    PMEV_SINGLE_MODULE_MAX_BYTES,
    PMEV_TOTAL_MODULES_MAX_BYTES,
    RESERVED_ROOTS,
    SubmissionValidationError,
    derive_module_name,
    inspect_lean_source,
    is_valid_module_identifier,
    pack_modules,
    prepare_submission_payload,
)
from proofmesh_client.http_transport import (
    GZIP_REQUEST_THRESHOLD_BYTES,
    LARGE_REQUEST_TIMEOUT,
    MAX_COMPRESSED_REQUEST_BYTES,
    MAX_UNCOMPRESSED_REQUEST_BYTES,
    RequestPayloadTooLargeError,
    encode_json_request,
    mcp_request,
)


def _session(*, url="https://example/mcp", max_calls=None, auto_release=False):
    args = SimpleNamespace(
        url=url,
        token="member-token",
        max_calls=max_calls,
        max_minutes=None,
        auto_release=auto_release,
    )
    return stdio.ProxySession(args)


def test_single_file_default_2mib_vs_pmev_8mib_guardrails():
    # Default channel: exact 2 MiB passes, 2 MiB + 1 fails.
    exact_2m = "a" * DEFAULT_SINGLE_FILE_MAX_BYTES
    payload, warnings = prepare_submission_payload({"proof_body": exact_2m})
    assert payload["proof_body"] == exact_2m and "verifier_channel" not in payload
    assert warnings == []

    with pytest.raises(SubmissionValidationError) as exc_default:
        prepare_submission_payload({"proof_body": exact_2m + "a"})
    assert exc_default.value.error_code == "single_file_size_exceeded"
    assert "2 MiB" in str(exc_default.value)

    # Multi-byte UTF-8 characters are counted in UTF-8 bytes, not Python codepoints.
    # '∀' is 3 bytes in UTF-8: 699051 * 3 = 2,097,153 B (> 2 MiB).
    with pytest.raises(SubmissionValidationError) as exc_utf8:
        prepare_submission_payload({"proof_body": "∀" * 699_051})
    assert exc_utf8.value.error_code == "single_file_size_exceeded"

    # Combined proof_body + helpers > 2 MiB rejected on default channel.
    half = "a" * (DEFAULT_SINGLE_FILE_MAX_BYTES // 2 + 1)
    with pytest.raises(SubmissionValidationError) as exc_combined:
        prepare_submission_payload({"proof_body": half, "helpers": half})
    assert exc_combined.value.error_code == "single_file_size_exceeded"

    # PMEV channel: 3 MiB and exact 8 MiB pass; 8 MiB + 1 fails.
    mid_3m = "a" * (3 * 1024 * 1024)
    p3, w3 = prepare_submission_payload({"verifier_channel": "pmev", "proof_body": mid_3m})
    assert p3["verifier_channel"] == "pmev" and w3 == []

    exact_8m = "a" * PMEV_SINGLE_FILE_MAX_BYTES
    p8, w8 = prepare_submission_payload({"verifier_channel": "pmev", "proof_body": exact_8m})
    assert len(p8["proof_body"]) == PMEV_SINGLE_FILE_MAX_BYTES and w8 == []

    with pytest.raises(SubmissionValidationError) as exc_pmev:
        prepare_submission_payload({"verifier_channel": "pmev", "proof_body": exact_8m + "a"})
    assert exc_pmev.value.error_code == "single_file_size_exceeded"
    assert "8 MiB" in str(exc_pmev.value)

    # Invalid verifier_channel value rejected.
    with pytest.raises(SubmissionValidationError) as exc_chan:
        prepare_submission_payload({"verifier_channel": "beta-v9", "proof_body": "rfl"})
    assert exc_chan.value.error_code == "invalid_verifier_channel"


def test_multifile_directory_packing_role_inference_and_import_dag(tmp_path):
    work = tmp_path / "workspace"
    (work / "GrayWork").mkdir(parents=True)
    # Hidden/build dirs like .lake and .git must be skipped automatically.
    (work / ".lake" / "packages").mkdir(parents=True)
    (work / ".lake" / "packages" / "Ignored.lean").write_text("def bad := 1\n", encoding="utf-8")

    (work / "GrayWork" / "Defs.lean").write_text(
        "import Init\n"
        "/- Nested comment /- def fakeInsideComment := 0 -/ -/\n"
        "def myConst : Nat := 42\n",
        encoding="utf-8",
    )
    (work / "GrayWork" / "LemmaA.lean").write_text(
        "import GrayWork.Defs\n"
        "import Mathlib.Tactic\n"
        "-- def commentedOutDef := 99\n"
        'theorem GrayWork.LemmaA.ok (n : Nat := 0) : "def in str" = "def in str" ∧ myConst = 42 :=\n'
        "  ⟨rfl, rfl⟩\n",
        encoding="utf-8",
    )
    (work / "GrayWork" / "Root.lean").write_text(
        "import GrayWork.Defs\n"
        "import GrayWork.LemmaA\n"
        "theorem GrayWork.Root.main : myConst + 0 = 42 := by\n"
        "  exact (GrayWork.LemmaA.ok 0).2\n",
        encoding="utf-8",
    )

    packed = pack_modules(module_dir=work, root_module="GrayWork/Root.lean")
    assert [m["module_name"] for m in packed] == [
        "GrayWork.Defs",
        "GrayWork.LemmaA",
        "GrayWork.Root",
    ]
    assert [m["path"] for m in packed] == [
        "GrayWork/Defs.lean",
        "GrayWork/LemmaA.lean",
        "GrayWork/Root.lean",
    ]
    defs_mod, lemma_mod, root_mod = packed
    assert defs_mod["role"] == "definitions"
    assert defs_mod["imports"] == ["Init"]
    assert defs_mod["deps"] == []
    assert "is_root" not in defs_mod

    assert lemma_mod["role"] == "proof"
    assert lemma_mod["deps"] == ["GrayWork.Defs"]
    assert lemma_mod["imports"] == ["Mathlib.Tactic"]
    # Wire payload omits auto-derived `signatures` when caller did not explicitly pass them ([F-05]).
    assert "signatures" not in lemma_mod
    assert inspect_lean_source(lemma_mod["code"])["signatures"] == [
        'theorem GrayWork.LemmaA.ok (n : Nat := 0) : "def in str" = "def in str" ∧ myConst = 42'
    ]

    assert root_mod["role"] == "proof"
    assert root_mod["is_root"] is True
    assert root_mod["deps"] == ["GrayWork.Defs", "GrayWork.LemmaA"]
    assert "signatures" not in root_mod
    assert inspect_lean_source(root_mod["code"])["signatures"] == [
        "theorem GrayWork.Root.main : myConst + 0 = 42"
    ]

    # Omitting verifier_channel on multi-file payload auto-sets verifier_channel="pmev".
    normalized, warnings = prepare_submission_payload({"node_id": "n1", "modules": packed})
    assert normalized["verifier_channel"] == "pmev"
    assert warnings == []

    # Explicit verifier_channel="default" with modules is rejected immediately.
    with pytest.raises(SubmissionValidationError) as exc_req:
        prepare_submission_payload({"verifier_channel": "default", "modules": packed})
    assert exc_req.value.error_code == "pmev_channel_required"


def test_multifile_limits_64_modules_4mib_module_2mib_definitions_16mib_total_and_512kib_warn(tmp_path):
    # 1. Soft warning boundary: exact 512 KiB -> no warning; 512 KiB + 1 -> soft warning (non-blocking).
    header = "theorem T.ok : True := trivial\n-- "
    pad_exact_512k = header + ("x" * (PMEV_MODULE_SOFT_WARN_BYTES - len(header.encode("utf-8"))))
    assert len(pad_exact_512k.encode("utf-8")) == PMEV_MODULE_SOFT_WARN_BYTES
    _, warn_exact = prepare_submission_payload(
        {"modules": [{"module_name": "T.Exact", "role": "proof", "code": pad_exact_512k}]}
    )
    assert warn_exact == []

    _, warn_over = prepare_submission_payload(
        {"modules": [{"module_name": "T.Large", "role": "proof", "code": pad_exact_512k + "x"}]}
    )
    assert len(warn_over) == 1 and "T.Large" in warn_over[0] and "512 KiB" in warn_over[0]

    # 2. 64 module cap: 64 passes, 65 fails.
    mods_64 = [{"path": f"Batch/M{i:02d}.lean", "code": "theorem ok : True := trivial\n"} for i in range(PMEV_MAX_MODULES)]
    mods_64[-1]["deps"] = [f"Batch.M{i:02d}" for i in range(63)]
    norm_64, _ = prepare_submission_payload({"modules": mods_64})
    assert len(norm_64["modules"]) == 64
    assert norm_64["modules"][0]["module_name"] == "Batch.M00"

    mods_65 = [*mods_64, {"path": "Batch/M64.lean", "code": "theorem ok : True := trivial\n"}]
    with pytest.raises(SubmissionValidationError) as exc_65:
        prepare_submission_payload({"modules": mods_65})
    assert exc_65.value.error_code == "module_count_exceeded"

    # Also test pack_modules directory scan rejecting > 64 .lean files.
    many_dir = tmp_path / "many"
    many_dir.mkdir()
    for i in range(PMEV_MAX_MODULES + 1):
        (many_dir / f"M{i:03d}.lean").write_text("theorem t : True := trivial\n", encoding="utf-8")
    with pytest.raises(SubmissionValidationError) as exc_dir_65:
        pack_modules(module_dir=many_dir)
    assert exc_dir_65.value.error_code == "module_count_exceeded"

    # 3. Single module 4 MiB cap: exact 4 MiB proof passes (with soft warning), 4 MiB + 1 fails.
    proof_4m = header + ("p" * (PMEV_SINGLE_MODULE_MAX_BYTES - len(header.encode("utf-8"))))
    assert len(proof_4m.encode("utf-8")) == PMEV_SINGLE_MODULE_MAX_BYTES
    _, warn_4m = prepare_submission_payload(
        {"modules": [{"module_name": "Big.Proof", "role": "proof", "code": proof_4m}]}
    )
    assert len(warn_4m) == 1

    with pytest.raises(SubmissionValidationError) as exc_4m:
        prepare_submission_payload(
            {"modules": [{"module_name": "Big.Proof", "role": "proof", "code": proof_4m + "p"}]}
        )
    assert exc_4m.value.error_code == "module_size_exceeded"

    # 4. Definitions 2 MiB budget cap: exact 2 MiB passes, 2 MiB + 1 fails with definitions_budget_exceeded.
    def_prefix = "def k : Nat := 1\n-- "
    def_1m = def_prefix + ("d" * (1024 * 1024 - len(def_prefix.encode("utf-8"))))
    assert len(def_1m.encode("utf-8")) == 1024 * 1024
    prepare_submission_payload(
        {
            "modules": [
                {"module_name": "Defs.A", "code": def_1m},
                {"module_name": "Defs.B", "code": def_1m},
                {"module_name": "Checked", "code": "theorem t : True := trivial", "deps": ["Defs.A", "Defs.B"]},
            ]
        }
    )
    with pytest.raises(SubmissionValidationError) as exc_def_budget:
        prepare_submission_payload(
            {
                "modules": [
                    {"module_name": "Defs.A", "code": def_1m},
                    {"module_name": "Defs.B", "code": def_1m + "d"},
                ]
            }
        )
    assert exc_def_budget.value.error_code == "definitions_budget_exceeded"
    assert "definitions_budget_exceeded" in str(exc_def_budget.value)
    assert exc_def_budget.value.details["limit_bytes"] == PMEV_DEFINITIONS_BUDGET_MAX_BYTES

    # 5. Pre-dedup total source 16 MiB cap: 4 * 4 MiB = 16 MiB passes; 4 * 4 MiB + 1 B fails even if code duplicates.
    four_4m = [{"module_name": f"Big.P{i}", "role": "proof", "code": proof_4m} for i in range(4)]
    four_4m[-1]["deps"] = ["Big.P0", "Big.P1", "Big.P2"]
    assert sum(len(m["code"].encode("utf-8")) for m in four_4m) == PMEV_TOTAL_MODULES_MAX_BYTES
    prepare_submission_payload({"modules": four_4m})

    with pytest.raises(SubmissionValidationError) as exc_16m:
        prepare_submission_payload(
            {"modules": [*four_4m, {"module_name": "Big.Extra", "role": "proof", "code": "x"}]}
        )
    assert exc_16m.value.error_code == "total_source_size_exceeded"


def test_import_and_dag_dependency_errors():
    with pytest.raises(SubmissionValidationError) as exc_mid:
        prepare_submission_payload(
            {
                "modules": [
                    {
                        "module_name": "Bad.MidImport",
                        "code": "def x := 1\nimport Init.Data.List\n",
                    }
                ]
            }
        )
    assert exc_mid.value.error_code == "invalid_import"

    with pytest.raises(SubmissionValidationError) as exc_unknown:
        prepare_submission_payload(
            {
                "modules": [
                    {
                        "module_name": "Bad.Dep",
                        "role": "proof",
                        "code": "theorem t : True := trivial\n",
                        "deps": ["Missing.Mod"],
                    }
                ]
            }
        )
    assert exc_unknown.value.error_code == "unknown_module_dependency"

    with pytest.raises(SubmissionValidationError) as exc_cycle:
        prepare_submission_payload(
            {
                "modules": [
                    {"module_name": "Cyc.A", "code": "import Cyc.B\ntheorem a : True := trivial\n"},
                    {"module_name": "Cyc.B", "code": "import Cyc.A\ntheorem b : True := trivial\n"},
                ]
            }
        )
    assert exc_cycle.value.error_code == "cyclic_module_dependency"

    with pytest.raises(SubmissionValidationError):
        derive_module_name("../Escape.lean")


def test_transport_auto_gzip_above_64kib_and_dual_32mib_16mib_anti_bomb_guards(monkeypatch):
    # <= 64 KiB (exact 65,536 B raw JSON) stays uncompressed.
    prefix = b'{"pad":"'
    suffix = b'"}'
    exact_64k = prefix + (b"a" * (GZIP_REQUEST_THRESHOLD_BYTES - len(prefix) - len(suffix))) + suffix
    assert len(exact_64k) == GZIP_REQUEST_THRESHOLD_BYTES
    body_small, headers_small = encode_json_request(exact_64k)
    assert body_small == exact_64k and headers_small == {}

    # 64 KiB + 1 B triggers automatic gzip compression.
    over_64k = prefix + (b"a" * (GZIP_REQUEST_THRESHOLD_BYTES + 1 - len(prefix) - len(suffix))) + suffix
    body_gzip, headers_gzip = encode_json_request(over_64k)
    assert headers_gzip == {"Content-Encoding": "gzip"}
    assert len(body_gzip) < 1024
    assert gzip.decompress(body_gzip) == over_64k

    # PROOFMESH_GZIP_REQUEST=0 disables automatic gzip for minimal test stubs.
    monkeypatch.setenv("PROOFMESH_GZIP_REQUEST", "0")
    body_plain, headers_plain = encode_json_request(over_64k)
    assert body_plain == over_64k and headers_plain == {}
    monkeypatch.delenv("PROOFMESH_GZIP_REQUEST", raising=False)

    # Uncompressed > 32 MiB is blocked before compression/upload.
    too_big_raw = prefix + (b"a" * (MAX_UNCOMPRESSED_REQUEST_BYTES + 1 - len(prefix) - len(suffix))) + suffix
    with pytest.raises(RequestPayloadTooLargeError) as exc_raw:
        encode_json_request(too_big_raw)
    assert exc_raw.value.error_code == "request_payload_too_large"
    assert exc_raw.value.limit_bytes == MAX_UNCOMPRESSED_REQUEST_BYTES

    # Uncompressed <= 32 MiB whose gzip output exceeds 16 MiB is blocked by compressed limit.
    # 17 MiB of os.urandom has 17 MiB of Shannon entropy (cannot compress below 17 MiB > 16 MiB),
    # while its Base64 encoding is ~22.67 MiB (< 32 MiB uncompressed cap).
    high_entropy_ascii = base64.b64encode(os.urandom(17 * 1024 * 1024))
    incompressible_json = prefix + high_entropy_ascii + suffix
    assert MAX_COMPRESSED_REQUEST_BYTES < len(incompressible_json) < MAX_UNCOMPRESSED_REQUEST_BYTES
    with pytest.raises(RequestPayloadTooLargeError) as exc_comp:
        encode_json_request(incompressible_json)
    assert exc_comp.value.error_code == "compressed_payload_too_large"
    assert exc_comp.value.limit_bytes == MAX_COMPRESSED_REQUEST_BYTES

    # An explicit opt-in also allows compression on upgraded Hosts.
    monkeypatch.setenv("PROOFMESH_GZIP_REQUEST", "1")
    req = mcp_request("https://host.example/mcp", "tok", {"proof": "x" * (GZIP_REQUEST_THRESHOLD_BYTES + 100)})
    assert req.get_header("Content-encoding") == "gzip"
    assert json.loads(gzip.decompress(req.data))["proof"].startswith("x")


def test_end_to_end_cli_and_mcp_gzip_and_timeouts(fake_host, tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    fake_host.protected = True

    mod_dir = tmp_path / "pkg"
    (mod_dir / "Gray").mkdir(parents=True)
    (mod_dir / "Gray" / "Defs.lean").write_text("def baseVal : Nat := 7\n", encoding="utf-8")
    # Make Root.lean > 512 KiB so it triggers BOTH the > 512 KiB soft warning AND > 64 KiB HTTP gzip!
    big_comment = "-- " + ("lemma_step " * 55_000) + "\n"
    root_code = "import Gray.Defs\n" + big_comment + "theorem Gray.Root.goal : baseVal = 7 := rfl\n"
    assert len(root_code.encode("utf-8")) > PMEV_MODULE_SOFT_WARN_BYTES
    (mod_dir / "Gray" / "Root.lean").write_text(root_code, encoding="utf-8")

    # Dry-run packs and prints without network request or --url.
    assert cli.main(
        [
            "api",
            "/api/verification-jobs",
            "--dry-run",
            "--module-dir",
            str(mod_dir),
            "--root-module",
            "Gray.Root",
        ]
    ) == 0
    dry_io = capsys.readouterr()
    dry_payload = json.loads(dry_io.out)
    assert dry_payload["verifier_channel"] == "pmev"
    assert [m["module_name"] for m in dry_payload["modules"]] == ["Gray.Defs", "Gray.Root"]
    assert dry_payload["modules"][1]["is_root"] is True
    assert "512 KiB" in dry_io.err

    with fake_host as host:
        # 1. CLI POST /api/verification-jobs with --pmev and --module-dir compresses over the wire with gzip.
        rc = cli.main(
            [
                "api",
                "/api/verification-jobs",
                "--url",
                host.origin,
                "--token",
                host.token,
                "--pmev",
                "--module-dir",
                str(mod_dir),
                "--root-module",
                "Gray.Root",
                "--data",
                '{"node_id":"n1"}',
            ]
        )
        assert rc == 0
        io_out = capsys.readouterr()
        reply = json.loads(io_out.out)
        assert reply == {
            "ok": True,
            "pending": True,
            "job_id": "job-gray-1",
            "verifier_channel": "pmev",
            "module_count": 2,
        }
        assert "512 KiB" in io_out.err
        meta = host.post_meta[-1]
        assert meta["path"] == "/api/verification-jobs"
        assert meta["content_encoding"] == "gzip"
        assert meta["decoded_bytes"] > PMEV_MODULE_SOFT_WARN_BYTES
        assert meta["wire_bytes"] < meta["decoded_bytes"] // 5

        # 2. CLI single-file --channel pmev --proof-file (> 64 KiB) also compresses via gzip.
        single_file = tmp_path / "SingleBig.lean"
        single_file.write_text("-- " + ("s" * 80_000) + "\ntheorem ok : True := trivial\n", encoding="utf-8")
        assert cli.main(
            [
                "api",
                "/api/verification-jobs",
                "--url",
                host.origin,
                "--token",
                host.token,
                "--channel",
                "pmev",
                "--proof-file",
                str(single_file),
            ]
        ) == 0
        capsys.readouterr()
        assert host.post_meta[-1]["content_encoding"] == "gzip"
        assert host.requests[-1][2]["verifier_channel"] == "pmev"

        # 3. MCP ProxySession submit_proof (> 64 KiB multi-file) auto-sets pmev, warns on > 512 KiB, and gzips HTTP body.
        stdio.configure_network(host.origin + "/mcp", "direct", quiet=True)
        sess = _session(url=host.origin + "/mcp")
        rpc_req = {
            "jsonrpc": "2.0",
            "id": 77,
            "method": "tools/call",
            "params": {
                "name": "submit_proof",
                "arguments": {
                    "node_id": "n1",
                    "lease_epoch": 3,
                    "submission_id": "sub-gray-77",
                    "modules": [
                        {"path": "Gray/Defs.lean", "code": "def baseVal : Nat := 7\n"},
                        {"path": "Gray/Root.lean", "code": root_code, "is_root": True},
                    ],
                },
            },
        }
        rpc_reply, _ = sess.process_message(rpc_req)
        assert "result" in rpc_reply
        assert "512 KiB" in capsys.readouterr().err
        mcp_meta = host.post_meta[-1]
        assert mcp_meta["path"] == "/mcp"
        assert mcp_meta["content_encoding"] == "gzip"
        forwarded_args = host.mcp_calls[-1]["params"]["arguments"]
        assert forwarded_args["verifier_channel"] == "pmev"
        assert [m["module_name"] for m in forwarded_args["modules"]] == ["Gray.Defs", "Gray.Root"]

        # 4. MCP preflight rejection does not consume call budget or send HTTP traffic.
        before_posts = len(host.post_meta)
        capped_sess = _session(url=host.origin + "/mcp", max_calls=1)
        bad_rpc = {
            "jsonrpc": "2.0",
            "id": 78,
            "method": "tools/call",
            "params": {
                "name": "submit_proof",
                "arguments": {
                    "verifier_channel": "default",
                    "modules": [{"module_name": "Gray.Defs", "code": "def x := 1\n"}],
                },
            },
        }
        err_reply, _ = capped_sess.process_message(bad_rpc)
        assert err_reply["error"]["code"] == -32602
        assert err_reply["error"]["data"]["error"] == "pmev_channel_required"
        assert capped_sess.calls == 0
        assert len(host.post_meta) == before_posts

    # 5. Verify host_checks.request elevates timeout to >= 60s for /api/verification-jobs while keeping 30s for GET.
    seen_timeouts = []

    def fake_open_query(req, timeout, *, retryable):
        seen_timeouts.append(timeout)
        return io.BytesIO(b'{"ok":true}')

    monkeypatch.setattr(stdio, "open_query", fake_open_query)
    host_checks.request("https://host.example", "/api/health")
    host_checks.request("https://host.example", "/api/verification-jobs", data=b'{"proof_body":"rfl"}')
    assert seen_timeouts == [30, LARGE_REQUEST_TIMEOUT]
    assert LARGE_REQUEST_TIMEOUT >= 60


def test_server_grayscale_429_503_413_400_error_handling_in_mcp_and_cli(fake_host, capsys, monkeypatch):
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    with fake_host as host:
        stdio.configure_network(host.origin + "/mcp", "direct", quiet=True)

        # 1. MCP 429 PMEV_GRAYSCALE_INFLIGHT_LIMIT: structured error, Retry-After preserved, budget refunded.
        host.mode = "pmev_inflight_limit"
        sess = _session(url=host.origin + "/mcp", max_calls=1)
        call_msg = {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {
                "name": "submit_proof",
                "arguments": {"verifier_channel": "pmev", "proof_body": "by trivial"},
            },
        }
        rep_429, _ = sess.process_message(call_msg)
        assert rep_429["error"]["code"] == -32013
        assert rep_429["error"]["data"]["http_status"] == 429
        assert rep_429["error"]["data"]["error"] == "PMEV_GRAYSCALE_INFLIGHT_LIMIT"
        assert rep_429["error"]["data"]["retry_after_seconds"] == 15
        assert "PMEV_GRAYSCALE_INFLIGHT_LIMIT" in rep_429["error"]["message"]
        assert sess.calls == 0

        # 2. MCP 503 pmev_grayscale_unavailable: structured -32012 error, budget refunded.
        host.mode = "pmev_unavailable"
        rep_503, _ = sess.process_message(call_msg)
        assert rep_503["error"]["code"] == -32012
        assert rep_503["error"]["data"]["http_status"] == 503
        assert rep_503["error"]["data"]["error"] == "pmev_grayscale_unavailable"
        assert "pmev_grayscale_unavailable" in rep_503["error"]["message"]
        assert sess.calls == 0

        # 3. MCP 400 definitions_budget_exceeded & 413 payload_too_large passthrough.
        uncapped = _session(url=host.origin + "/mcp")
        host.mode = "definitions_budget_exceeded"
        rep_400, _ = uncapped.process_message(call_msg)
        assert rep_400["error"]["data"]["http_status"] == 400
        assert rep_400["error"]["data"]["error"] == "definitions_budget_exceeded"
        assert "definitions_budget_exceeded" in rep_400["error"]["message"]
        capsys.readouterr()

        host.mode = "payload_too_large"
        rep_413, _ = uncapped.process_message(call_msg)
        assert rep_413["error"]["data"]["http_status"] == 413
        assert rep_413["error"]["data"]["error"] == "payload_too_large"
        assert "413" in rep_413["error"]["message"]
        capsys.readouterr()

        host.mode = "ok"

        # 4. CLI api error passthrough for 429 PMEV_GRAYSCALE_INFLIGHT_LIMIT, 503 pmev_grayscale_unavailable, 400, 413.
        cases = [
            (
                (429, {"error": "PMEV_GRAYSCALE_INFLIGHT_LIMIT", "message": "global DAG inflight limit (3)"}, {"Retry-After": "12"}),
                ["Host HTTP 429", "retry after 12s", "PMEV_GRAYSCALE_INFLIGHT_LIMIT", "global DAG inflight limit (3)"],
            ),
            (
                (503, {"error": "pmev_grayscale_unavailable", "message": "beta router offline"}, None),
                ["Host HTTP 503", "pmev_grayscale_unavailable", "beta router offline"],
            ),
            (
                (400, {"error": "definitions_budget_exceeded", "message": "defs total 2500000 > 2097152"}, None),
                ["Host HTTP 400", "definitions_budget_exceeded", "2 MiB"],
            ),
            (
                (413, {"error": "payload_too_large", "message": "exceeds 16 MiB gzip cap"}, None),
                ["Host HTTP 413", "payload_too_large", "exceeds 16 MiB gzip cap"],
            ),
        ]
        for response_spec, expected_substrings in cases:
            host.post_results["/api/verification-jobs"] = response_spec
            assert cli.main(
                [
                    "api",
                    "/api/verification-jobs",
                    "--url",
                    host.origin,
                    "--pmev",
                    "--data",
                    '{"proof_body":"rfl"}',
                ]
            ) == 1
            err_text = capsys.readouterr().err
            for piece in expected_substrings:
                assert piece in err_text, f"missing {piece!r} in {err_text!r}"


def test_open_query_never_replays_429_pmev_grayscale_inflight_limit(monkeypatch):
    opener = Mock()
    body = io.BytesIO(b'{"error":"PMEV_GRAYSCALE_INFLIGHT_LIMIT"}')
    opener.open.side_effect = HTTPError("https://example.test", 429, "Too Many Requests", {"Retry-After": "1"}, body)
    monkeypatch.setattr(stdio, "opener", opener)
    sleep = Mock()
    monkeypatch.setattr(stdio.time, "sleep", sleep)
    with pytest.raises(HTTPError) as caught:
        stdio.open_query(http_transport.urllib.request.Request("https://example.test/api/tasks"), 10, retryable=True)
    assert caught.value.code == 429
    assert opener.open.call_count == 1
    sleep.assert_not_called()


def test_explicit_module_flags_data_file_role_overrides_and_lease_tracker_multifile(fake_host, tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    f_defs = tmp_path / "Defs.lean"
    f_root = tmp_path / "Root.lean"
    f_defs.write_text("theorem PurelyTheoremButExplicitDefs : True := trivial\n", encoding="utf-8")
    f_root.write_text("import Custom.Defs\ntheorem Custom.Root.ok : True := PurelyTheoremButExplicitDefs\n", encoding="utf-8")

    data_file = tmp_path / "base.json"
    data_file.write_text('{"node_id": "n-custom", "lease_epoch": 2}', encoding="utf-8")

    # --module with Explicit.Name=path.lean + --data-file + --root-module
    assert cli.main(
        [
            "api",
            "/api/verification-jobs",
            "--dry-run",
            "--data-file",
            str(data_file),
            "--module",
            f"Custom.Defs={f_defs}",
            "--module",
            f"Custom.Root={f_root}",
            "--root-module",
            "Custom.Root",
        ]
    ) == 0
    packed_payload = json.loads(capsys.readouterr().out)
    assert packed_payload["node_id"] == "n-custom"
    assert packed_payload["verifier_channel"] == "pmev"
    assert [m["module_name"] for m in packed_payload["modules"]] == ["Custom.Defs", "Custom.Root"]
    assert packed_payload["modules"][1]["deps"] == ["Custom.Defs"]
    assert packed_payload["modules"][1]["is_root"] is True

    # Explicit role="definitions" counts toward 2 MiB definitions budget even if code only has `theorem`.
    big_thm = "theorem T : True := trivial\n-- " + ("z" * PMEV_DEFINITIONS_BUDGET_MAX_BYTES)
    with pytest.raises(SubmissionValidationError) as exc_explicit_role:
        prepare_submission_payload(
            {"modules": [{"module_name": "Explicit.Defs", "role": "definitions", "code": big_thm}]}
        )
    assert exc_explicit_role.value.error_code == "definitions_budget_exceeded"

    # Invalid explicit role is rejected.
    with pytest.raises(SubmissionValidationError) as exc_bad_role:
        prepare_submission_payload(
            {"modules": [{"module_name": "Bad.Role", "role": "helper", "code": "def x := 1\n"}]}
        )
    assert exc_bad_role.value.error_code == "invalid_module_role"

    # LeaseTracker tracks multi-file draft digests and draft_retired without requiring proof_body.
    tracker = stdio.LeaseTracker()
    claim = {"node_id": "n1", "lease_epoch": 5, "agent_id": "a1"}
    tracker.observe("claim_node", claim, {"result": {"content": [{"type": "text", "text": json.dumps({**claim, "dispatched": True})}]}})
    mods_v1 = [{"module_name": "M.Root", "role": "proof", "code": "theorem t : True := trivial\n", "is_root": True}]
    mods_v2 = [{"module_name": "M.Root", "role": "proof", "code": "theorem t : True := by trivial\n", "is_root": True}]
    draft_call = {**claim, "mode": "draft", "submission_id": "d1", "verifier_channel": "pmev", "modules": mods_v1}
    tracker.observe("submit_proof", draft_call, {"result": {"content": [{"type": "text", "text": '{"ok": true}'}]}})
    assert tracker.allow_submit({**claim, "submission_id": "f1", "verifier_channel": "pmev", "modules": mods_v1})
    assert not tracker.allow_submit({**claim, "submission_id": "f1", "verifier_channel": "pmev", "modules": mods_v2})

    # Auto-release still releases the lease when submit_proof is refused with 429 PMEV_GRAYSCALE_INFLIGHT_LIMIT or 503 pmev_grayscale_unavailable.
    for refusal_mode in ("pmev_inflight_limit", "pmev_unavailable"):
        host = fake_host if refusal_mode == "pmev_inflight_limit" else type(fake_host)()
        with host as running:
            stdio.configure_network(running.origin + "/mcp", "direct", quiet=True)
            sess = _session(url=running.origin + "/mcp", auto_release=True)
            claim_req = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "claim_node", "arguments": {"agent_id": "a1"}},
            }
            assert "result" in sess.process_message(claim_req)[0]
            running.mode = refusal_mode
            sub_req = {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "submit_proof",
                    "arguments": {
                        "agent_id": "a1",
                        "node_id": "n1",
                        "lease_epoch": 3,
                        "submission_id": "s-refused",
                        "verifier_channel": "pmev",
                        "proof_body": "by trivial",
                    },
                },
            }
            assert "error" in sess.process_message(sub_req)[0]
            running.mode = "ok"
            sess.close()
            releases = [
                m for m in running.mcp_calls
                if m.get("method") == "tools/call" and (m.get("params") or {}).get("name") == "save_checkpoint"
            ]
            assert len(releases) == 1 and releases[0]["params"]["arguments"]["release"] is True


def test_f05_namespace_scopes_private_filter_modifier_stripping_and_no_wire_signature_override(tmp_path):
    # Exact Round 1 staging repro: `namespace GrayNs.Root ... theorem main ... end GrayNs.Root`
    repro_src = (
        "namespace GrayNs.Root\n"
        "theorem main : 42 + 0 = 42 := rfl\n"
        "end GrayNs.Root\n"
    )
    assert inspect_lean_source(repro_src)["signatures"] == [
        "theorem GrayNs.Root.main : 42 + 0 = 42"
    ]

    # Complex nested namespaces, named/unnamed sections, private theorem filtering,
    # @[...] / protected / noncomputable stripping, default arg `:=`, and multi-segment end.
    complex_src = (
        "import Init\n"
        "namespace GrayNs\n"
        "section LocalHelpers\n"
        "@[simp]\n"
        "private noncomputable theorem secret_aux (k : Nat := 1) : k = k := rfl\n"
        "namespace Sub.Inner\n"
        "@[simp]\n"
        "protected noncomputable theorem goal (n : Nat := 42) : n + 0 = n := by\n"
        "  simpa\n"
        "theorem GrayNs.Sub.Inner.already_prefixed : True := trivial\n"
        "section\n"
        "private theorem secret_in_unnamed_sec : True := trivial\n"
        "theorem sec_visible:True:=trivial\n"
        "end\n"
        "end Inner\n"
        "end Sub\n"
        "end LocalHelpers\n"
        "theorem after_inner : 1 = 1 := rfl\n"
        "end GrayNs\n"
        "namespace Alpha\n"
        "namespace Beta\n"
        "theorem combined_close : 2 = 2 := rfl\n"
        "end Alpha.Beta\n"
        "theorem top_level_after_end : 3 = 3 := rfl\n"
    )
    info = inspect_lean_source(complex_src)
    assert info["has_definitions"] is False
    assert info["signatures"] == [
        "theorem GrayNs.Sub.Inner.goal (n : Nat := 42) : n + 0 = n",
        "theorem GrayNs.Sub.Inner.already_prefixed : True",
        "theorem GrayNs.Sub.Inner.sec_visible:True",
        "theorem GrayNs.after_inner : 1 = 1",
        "theorem Alpha.Beta.combined_close : 2 = 2",
        "theorem top_level_after_end : 3 = 3",
    ]

    # Wire JSON behavior: pack_modules & prepare_submission_payload must NOT inject `signatures`
    # when omitted by caller, while preserving explicit `signatures` when provided.
    pkg = tmp_path / "ns_pkg"
    (pkg / "GrayNs").mkdir(parents=True)
    (pkg / "GrayNs" / "Root.lean").write_text(repro_src, encoding="utf-8")
    packed = pack_modules(module_dir=pkg, root_module="GrayNs.Root")
    assert len(packed) == 1
    assert "signatures" not in packed[0]

    norm_omitted, _ = prepare_submission_payload({"modules": packed})
    assert "signatures" not in norm_omitted["modules"][0]

    # Invalid explicit signatures (containing `:=`, kernel axiom collision, or on `definitions`) are rejected.
    for bad_mod in (
        {
            "module_name": "GrayNs.Bad1",
            "role": "proof",
            "code": repro_src,
            "signatures": ["theorem GrayNs.Bad1.t : True := trivial"],
        },
        {
            "module_name": "GrayNs.Bad2",
            "role": "proof",
            "code": repro_src,
            "signatures": ["private theorem GrayNs.Bad2.t : True"],
        },
        {
            "module_name": "GrayNs.Bad3",
            "role": "proof",
            "code": repro_src,
            "signatures": ["theorem Classical.choice : True"],
        },
        {
            "module_name": "GrayNs.Bad4",
            "role": "definitions",
            "code": "def GrayNs.Bad4.c : Nat := 1\n",
            "signatures": ["theorem GrayNs.Bad4.t : True"],
        },
    ):
        with pytest.raises(SubmissionValidationError) as exc_sig:
            prepare_submission_payload({"modules": [bad_mod]})
        assert exc_sig.value.error_code == "invalid_module_signatures"


def test_explicit_signatures_reach_host_verbatim(tmp_path, fake_host):
    signatures = [
        'theorem T : "a  b".length = 4',
        r'theorem Escape : "a\"  b".length = 5',
        'theorem Raw : r#"a  b"#.length = 4',
        'theorem Id («a  b» : Nat) : «a  b» = «a  b»',
        'theorem   Comment : 1 -- keep the newline\n  = 1',
    ]
    code = "".join(f"{sig} := by rfl\n" for sig in signatures)
    (tmp_path / "Demo.lean").write_text(code, encoding="utf-8")
    modules = pack_modules(module_dir=tmp_path)
    modules[0]["signatures"] = signatures
    payload = {"node_id": "n1", "operation": "submit_proof", "modules": modules}
    with fake_host as host:
        assert cli.main(["api", "/api/verification-jobs", "--url", host.origin, "--proxy", "direct",
                         "--token", host.token, "--data", json.dumps(payload)]) == 0
        sent = host.requests[-1][2]["modules"][0]
        assert sent["code"] == code
        assert sent["signatures"] == signatures


def test_f08_module_name_ascii_reserved_roots_windows_devices_case_uniqueness_and_verify_draft(
    fake_host, tmp_path, capsys, monkeypatch
):
    monkeypatch.setenv("no_proxy", "127.0.0.1")

    # 1. RESERVED_ROOTS blocked case-insensitively on user modules.
    for reserved_mod in (
        "Main",
        "main",
        "Lib.Helper",
        "Init.Custom",
        "Std.Data",
        "Mathlib.Fake",
        "ProofMesh.Internal",
        "PmSeal.Anchor",
        "pmseal.hack",
        "PmAnchor.Goal",
        "Lake.Build",
        "All.Everything",
        "Aesop.Custom",
        "Batteries.Extra",
        "Lean.Expr",
        "Qq.Meta",
    ):
        with pytest.raises(SubmissionValidationError) as exc_res:
            prepare_submission_payload(
                {"modules": [{"module_name": reserved_mod, "code": "theorem t : True := trivial\n"}]}
            )
        assert exc_res.value.error_code == "reserved_module_root", reserved_mod

    # Directory packing also rejects reserved roots like Main.lean or PmSeal/Foo.lean.
    bad_dir = tmp_path / "reserved_dir"
    (bad_dir / "PmSeal").mkdir(parents=True)
    (bad_dir / "PmSeal" / "Foo.lean").write_text("theorem t : True := trivial\n", encoding="utf-8")
    with pytest.raises(SubmissionValidationError) as exc_dir_res:
        pack_modules(module_dir=bad_dir)
    assert exc_dir_res.value.error_code == "reserved_module_root"

    # 2. Windows device names blocked in any segment (case-insensitively).
    for win_mod in ("CON", "Gray.prn", "Aux.Sub", "Gray.Work.nul", "Gray.COM1", "lpt9.Test", "Gray.com0"):
        assert not is_valid_module_identifier(win_mod)
        with pytest.raises(SubmissionValidationError) as exc_win:
            prepare_submission_payload(
                {"modules": [{"module_name": win_mod, "code": "theorem t : True := trivial\n"}]}
            )
        assert exc_win.value.error_code == "windows_reserved_module_name", win_mod

    with pytest.raises(SubmissionValidationError) as exc_win_path:
        derive_module_name("Gray/AUX/Lemma.lean")
    assert exc_win_path.value.error_code == "windows_reserved_module_name"

    # 3. Strict ASCII identifier segments `^[A-Za-z][A-Za-z0-9_]*$` & path consistency.
    for invalid_name in (
        "_LeadingUnderscore",
        "Gray._Hidden",
        "Gray.Prime'Name",
        "Gray.1DigitStart",
        "Gray.引理",
        "«Guillemet».Mod",
        "Gray..Empty",
        "A." + ("B" * 256),
    ):
        assert not is_valid_module_identifier(invalid_name)
        with pytest.raises(SubmissionValidationError) as exc_id:
            prepare_submission_payload(
                {"modules": [{"module_name": invalid_name, "code": "theorem t : True := trivial\n"}]}
            )
        assert exc_id.value.error_code == "invalid_module_name", invalid_name

    with pytest.raises(SubmissionValidationError) as exc_mismatch:
        prepare_submission_payload(
            {
                "modules": [
                    {
                        "module_name": "Gray.Alpha",
                        "path": "Gray/Beta.lean",
                        "code": "theorem t : True := trivial\n",
                    }
                ]
            }
        )
    assert exc_mismatch.value.error_code == "module_path_mismatch"

    # 4. Case-insensitive duplicate module_name detection (`Gray.LemmaA` vs `gray.lemmaa`).
    with pytest.raises(SubmissionValidationError) as exc_dup:
        prepare_submission_payload(
            {
                "modules": [
                    {"module_name": "Gray.LemmaA", "code": "theorem a : True := trivial\n"},
                    {"module_name": "gray.lemmaa", "code": "theorem b : True := trivial\n"},
                ]
            }
        )
    assert exc_dup.value.error_code == "duplicate_module_name"

    # 5. Mode-M forbidden import forms (`import all`, `public import`, `import Lake`).
    for bad_import_code in (
        "import all Init\ntheorem t : True := trivial\n",
        "public import Init\ntheorem t : True := trivial\n",
        "import Lake\ntheorem t : True := trivial\n",
    ):
        with pytest.raises(SubmissionValidationError) as exc_imp:
            prepare_submission_payload(
                {"modules": [{"module_name": "Gray.Imp", "code": bad_import_code}]}
            )
        assert exc_imp.value.error_code == "invalid_import"

    # 6. MCP `verify_draft` preflight validation and normalization in ProxySession.
    with fake_host as host:
        stdio.configure_network(host.origin + "/mcp", "direct", quiet=True)
        sess = _session(url=host.origin + "/mcp", max_calls=2)
        before_posts = len(host.post_meta)

        # Invalid `verify_draft` (reserved root / oversized default single-file) fails fast locally (-32602)
        # without sending HTTP traffic or deducting call budget.
        for bad_args, expected_err in (
            (
                {"modules": [{"module_name": "PmSeal.Spoof", "code": "theorem t : True := trivial\n"}]},
                "reserved_module_root",
            ),
            (
                {"proof_body": "a" * (DEFAULT_SINGLE_FILE_MAX_BYTES + 1)},
                "single_file_size_exceeded",
            ),
            (
                {
                    "verifier_channel": "default",
                    "modules": [{"module_name": "Gray.Root", "code": "theorem t : True := trivial\n"}],
                },
                "pmev_channel_required",
            ),
        ):
            bad_draft_req = {
                "jsonrpc": "2.0",
                "id": 91,
                "method": "tools/call",
                "params": {"name": "verify_draft", "arguments": bad_args},
            }
            rep, _ = sess.process_message(bad_draft_req)
            assert rep["error"]["code"] == -32602
            assert rep["error"]["data"]["error"] == expected_err
            assert sess.calls == 0
            assert len(host.post_meta) == before_posts

        # Valid multi-file `verify_draft` (> 64 KiB) auto-sets `verifier_channel="pmev"`, omits `signatures`, and gzips.
        large_draft_code = "-- " + ("step " * 16_000) + "\nnamespace Gray.Draft\ntheorem ok : True := trivial\nend Gray.Draft\n"
        good_draft_req = {
            "jsonrpc": "2.0",
            "id": 92,
            "method": "tools/call",
            "params": {
                "name": "verify_draft",
                "arguments": {
                    "node_id": "n1",
                    "modules": [{"path": "Gray/Draft.lean", "code": large_draft_code, "is_root": True}],
                },
            },
        }
        ok_rep, _ = sess.process_message(good_draft_req)
        assert "result" in ok_rep
        assert sess.calls == 1
        assert host.post_meta[-1]["content_encoding"] == "gzip"
        sent_args = host.mcp_calls[-1]["params"]["arguments"]
        assert sent_args["verifier_channel"] == "pmev"
        assert sent_args["modules"][0]["module_name"] == "Gray.Draft"
        assert "signatures" not in sent_args["modules"][0]




def test_gzip_preserves_legacy_and_unrelated_requests(monkeypatch):
    monkeypatch.delenv("PROOFMESH_GZIP_REQUEST", raising=False)
    raw = json.dumps({"proof_body": "a" * 100_000}).encode()
    req = mcp_request("https://host/mcp", None, {"params": {"name": "submit_proof", "arguments": json.loads(raw)}})
    assert not req.has_header("Content-encoding") and json.loads(req.data)["params"]["arguments"] == json.loads(raw)
    opened = Mock(side_effect=lambda *a, **kw: io.BytesIO(b"{}"))
    monkeypatch.setattr(stdio, "open_query", opened)
    for path in ("/api/verification-jobs", "/api/tasks", "/api/verification-jobs/other"):
        if path != "/api/verification-jobs":
            monkeypatch.setenv("PROOFMESH_GZIP_REQUEST", "1")
        host_checks.request("https://host", path, data=raw)
        req, timeout = opened.call_args.args
        assert req.data == raw and not req.has_header("Content-encoding")
        assert timeout == (120 if path == "/api/verification-jobs" else 30)


def test_native_refusal_refunds_only_once(monkeypatch):
    session = _session(max_calls=1)
    limit = "PMEV_GRAYSCALE_INFLIGHT_LIMIT"
    data = dict(ok=False, error=limit, error_code=limit, retryable=True)
    refusal = {"result": {"isError": True, "content": [{"text": json.dumps(data)}]}}
    remote = Mock(side_effect=[(refusal, {"tools_hash": None}), ({"result": {}}, {"tools_hash": None})])
    monkeypatch.setattr(stdio, "remote", remote)
    request = {"method": "tools/call", "id": 1, "params": {"name": "submit_proof", "arguments": {
        "mode": "draft", "proof_body": "by trivial", "verifier_channel": "pmev"}}}
    assert session.process_message(request)[0] == refusal
    assert session.calls == 0 and remote.call_count == 1
    assert "result" in session.process_message(request)[0]
    assert session.calls == 1 and remote.call_count == 2


def test_multifile_budget_settlement_and_replay(monkeypatch):
    session = _session(max_calls=3, auto_release=True)
    claim = dict(node_id="n", lease_epoch=1, agent_id="a")
    proof = dict(claim, modules=[dict(path="A.lean", code="theorem t : True := trivial")])

    def reply(**data):
        return {"result": {"isError": data.get("ok") is False, "content": [{"text": json.dumps(data)}]}}

    replies = [reply(**claim),
               reply(pending=True, job_id="j"), reply(status="succeeded", result={"ok": True}),
               reply(ok=True), reply(ok=True)]
    remote = Mock(side_effect=[(r, {"tools_hash": None}) for r in replies])
    monkeypatch.setattr(stdio, "remote", remote)

    def call(name, **args):
        return session.process_message({"method": "tools/call", "id": 1,
                                        "params": {"name": name, "arguments": args}})[0]

    call("claim_node", **claim)
    call("submit_proof", **proof, mode="draft", submission_id="d")
    call("get_verification_job", job_id="j")
    assert session.calls == 3
    changed = dict(proof, modules=[dict(proof["modules"][0], code="theorem x : True := trivial")])
    assert call("submit_proof", **changed, submission_id="s")["error"]["code"] == -32010
    for _ in range(2):
        assert "result" in call("submit_proof", **proof, submission_id="s")
    assert remote.call_count == 5


def test_file_limits_precede_scanning(tmp_path, monkeypatch):
    from proofmesh_client import grayscale
    file = tmp_path / "A.lean"
    with file.open("wb") as stream:
        stream.truncate(PMEV_SINGLE_MODULE_MAX_BYTES + 1)
    monkeypatch.setattr(grayscale, "inspect_lean_source", lambda _: pytest.fail("scanned oversized source"))
    with pytest.raises(SubmissionValidationError) as err:
        pack_modules(module_dir=tmp_path)
    assert err.value.error_code == "module_size_exceeded"
    assert cli.main(["api", "/api/verification-jobs", "--dry-run", "--proof-file", str(file)]) == 1
    file.write_bytes(b"abc")
    monkeypatch.setattr(grayscale, "PMEV_TOTAL_MODULES_MAX_BYTES", 2)
    with pytest.raises(SubmissionValidationError) as err:
        pack_modules(module_files=[str(file)])
    assert err.value.error_code == "total_source_size_exceeded"


def test_explicit_modules_stay_inside_root(tmp_path):
    root = tmp_path / "src"
    root.mkdir()
    other = tmp_path / "Other.lean"
    other.write_text("theorem t : True := trivial")
    with pytest.raises(SubmissionValidationError):
        pack_modules(module_dir=root, module_files=[f"Alias={other}"])
    with pytest.raises(SubmissionValidationError):
        pack_modules(module_files=[str(root / ".." / "Other.lean")])
    link = root / "Alias.lean"
    try:
        link.symlink_to(other)
    except OSError:
        pytest.skip("cannot create symlink")
    for options in (dict(module_dir=root), dict(module_files=[str(link)])):
        with pytest.raises(SubmissionValidationError):
            pack_modules(**options)


def test_host_module_paths_and_proof_root():
    proof = dict(path="A.lean", code="theorem t : True := trivial")
    defs = dict(path="B.lean", code="def b : Nat := 1")
    for modules in ([defs], [proof, defs], [proof, dict(defs, is_root=True)], [dict(proof, is_root=True), defs],
                    [dict(proof, path="A.LEAN")], [dict(proof, path="A//B.lean")], [dict(proof, path="/A.lean")]):
        with pytest.raises(SubmissionValidationError):
            prepare_submission_payload(dict(modules=modules))
    prepare_submission_payload(dict(modules=[dict(proof, is_root=True), defs], proof_body="by trivial"))
