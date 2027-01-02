"""Bind asynchronous verification work to the lease that was current at submit time."""

import hashlib
import json

from .grayscale import (
    DEFAULT_SINGLE_FILE_MAX_BYTES,
    PMEV_DEFINITIONS_BUDGET_MAX_BYTES,
    PMEV_MAX_MODULES,
    PMEV_MODULE_SOFT_WARN_BYTES,
    PMEV_SINGLE_FILE_MAX_BYTES,
    PMEV_SINGLE_MODULE_MAX_BYTES,
    PMEV_TOTAL_MODULES_MAX_BYTES,
    RESERVED_ROOTS,
    VERIFIER_CHANNELS,
    WINDOWS_DEVICE_SEGMENTS,
    SubmissionValidationError,
    apply_root_module,
    derive_module_name,
    infer_module_role,
    inspect_lean_source,
    is_valid_module_identifier,
    pack_modules,
    prepare_submission_payload,
    validate_modules_list,
    validate_submission_payload,
)


def digest_args(args, *, draft=False):
    if draft:
        value = [args.get("proof_body"), args.get("helpers", "")]
        if "modules" in args and args.get("modules") is not None:
            value.append(args.get("modules"))
    else:
        value = args
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).digest()


def lease_key(args):
    return args.get("agent_id"), args.get("node_id")


def is_draft(name, args):
    return isinstance(args, dict) and (
        name == "verify_draft" or (name == "submit_proof" and args.get("mode") == "draft")
    )


def receipt_operation(name, args):
    """Host receipts use a verb and the submitted artifact, even for multi-mode tools."""
    if name == "verify_draft":
        return "verify_draft"
    mode = args.get("mode")
    if is_draft(name, args):
        return f"verify_{mode}"
    if name == "decompose_node" and mode in ("skeleton", "refinement"):
        return f"submit_{mode}"
    return name


def submission_key(operation, args):
    return operation, *lease_key(args), args.get("lease_epoch"), args.get("submission_id")


class PendingJobs(dict):
    """Keep lease metadata and proof digests indexed by job, submission and active draft lease."""

    def __init__(self):
        self.by_submission = {}
        self.drafts = {}

    def track(self, name, claim, args, data):
        if not claim or args.get("lease_epoch", claim["lease_epoch"]) != claim["lease_epoch"]:
            return
        sid = args.get("submission_id", data.get("submission_id"))
        bound = dict(claim, submission_id=sid if isinstance(sid, str) else None)
        operation = receipt_operation(name, args)
        key = submission_key(operation, bound)
        if operation != name and "mode" in args:
            bound["mode"] = args["mode"]
        job = data["job_id"] if isinstance(data.get("job_id"), str) else key
        if job in self or key in self.by_submission:
            return
        if name in ("submit_proof", "verify_draft"):
            bound["digest"] = digest_args(dict(args, submission_id=bound["submission_id"]), draft=is_draft(name, args))
        self[job] = (name, bound)
        if job != (guard := submission_key(operation, {**claim, **args})):
            self.discard(guard)
        if job != key and bound["submission_id"] is not None:
            self.by_submission[key] = job
        if is_draft(name, args):
            self.drafts.setdefault(lease_key(claim), set()).add(job)
        return job

    def discard(self, job):
        if original := self.pop(job, None):
            name, bound = original
            self.by_submission.pop(submission_key(receipt_operation(name, bound), bound), None)
            self.drafts.get(lease_key(bound), set()).discard(job)
            return original

    def settle(self, args, data):
        job_id, status, result = args.get("job_id"), data.get("status"), data.get("result")
        if data.get("pending") or any(data.get(k, v) != v for k, v in args.items() if v is not None):
            return
        if isinstance(args.get("submission_id"), str):
            if not isinstance(args.get("operation"), str) or type(args.get("lease_epoch")) is not int:
                return
            key = submission_key(args["operation"], args)
            job_id = self.by_submission.get(key, key)
        elif status in (None, "DONE") and isinstance(result, dict) and isinstance(result.get("ok"), bool):
            status = "succeeded" if result["ok"] else "failed"
        if status in ("failed", "succeeded") and isinstance(job_id, (str, tuple)):
            original = self.discard(job_id)
            return original if status == "succeeded" else None
