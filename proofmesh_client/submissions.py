"""Bind asynchronous verification work to the lease that was current at submit time."""

import hashlib
import json


def digest_args(args, *, draft=False):
    value = [args.get("proof_body"), args.get("helpers", "")] if draft else args
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).digest()


def lease_key(args):
    return args.get("agent_id"), args.get("node_id")


def submission_key(name, args):
    return name, *lease_key(args), args.get("lease_epoch"), args.get("submission_id")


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
        key = submission_key(name, bound)
        job = data["job_id"] if isinstance(data.get("job_id"), str) else key
        if job in self or key in self.by_submission:
            return
        if name in ("submit_proof", "verify_draft"):
            bound["digest"] = digest_args(dict(args, submission_id=bound["submission_id"]), draft=name == "verify_draft")
        self[job] = (name, bound)
        if job != (guard := submission_key(name, {**claim, **args})):
            self.discard(guard)
        if job != key and bound["submission_id"] is not None:
            self.by_submission[key] = job
        if name == "verify_draft":
            self.drafts.setdefault(lease_key(claim), set()).add(job)
        return job

    def discard(self, job):
        if original := self.pop(job, None):
            self.by_submission.pop(submission_key(*original), None)
            self.drafts.get(lease_key(original[1]), set()).discard(job)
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
