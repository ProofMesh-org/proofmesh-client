"""Bind asynchronous verification work to the lease that was current at submit time."""


def submission_key(name, args):
    return name, args.get("agent_id"), args.get("node_id"), args.get("lease_epoch"), args.get("submission_id")


class PendingJobs(dict):
    """Index by the submission tuple until Host supplies a string job ID."""

    def track(self, name, claim, args, data):
        if not claim or args.get("lease_epoch", claim["lease_epoch"]) != claim["lease_epoch"]:
            return
        bound = {**claim, **args}
        key = submission_key(name, bound)
        if isinstance(data.get("job_id"), str):
            bound.setdefault("submission_id", data.get("submission_id"))
            self[data["job_id"]] = (name, bound)
            self.pop(key, None)
        elif not any(submission_key(op, a) == key for op, a in self.values()):
            self[key] = (name, bound)
            return key

    def settle(self, args, data):
        job_id, status, result = args.get("job_id"), data.get("status"), data.get("result")
        if data.get("pending") or any(data.get(k, v) != v for k, v in args.items() if v is not None):
            return
        if isinstance(args.get("submission_id"), str):
            key = submission_key(args.get("operation"), args)
            job_id = next((j for j, (op, a) in self.items() if submission_key(op, a) == key), None)
        elif status in (None, "DONE") and isinstance(result, dict) and isinstance(result.get("ok"), bool):
            status = "succeeded" if result["ok"] else "failed"
        if status in ("failed", "succeeded") and isinstance(job_id, (str, tuple)):
            original = self.pop(job_id, None)
            return original if status == "succeeded" else None
