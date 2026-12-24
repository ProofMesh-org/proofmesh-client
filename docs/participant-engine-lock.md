# Participant Engine candidate lock

`tests/participant-engine.sha` selects the exact Engine commit used by the
participant integration job. To update it, take the full SHA from the
successful Engine Participant v3 dev Actions run and download its
`participant-candidate-<40sha>` artifact. Review its
`participant-candidate.patch`, run `git apply --check` and then `git apply`,
and include the resulting lock and generated compose template in the Client
PR. Review the applied patch as source code before committing it.

The Client workflow checks the lock format, checks out that complete commit,
and compares the Engine template byte for byte before building the candidate
worker or running the end to end exercise.

The candidate is for CI integration coverage. Engine remains responsible for
promoting a stable verifier image after its production checks. The Client
`engine-smoke` job retains its separate fallback compatibility purpose.

Revert both the SHA and matching generated compose template to roll back the
candidate lock. The workflow uses only the existing read-only repository
checkout permission.
