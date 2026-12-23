#!/bin/bash
# Never accept a remote executable, runner or workspace. The local prefix
# forces pm-worker's strict LeanPlan schema and duplicate fields are rejected.
set -eu
umask 077
PM_VERIFY_WORKER_TOKEN=$(cat /run/secrets/draft_pat)
ready=$PM_VERIFY_HEARTBEAT_FILE
export PM_VERIFY_WORKER_TOKEN PM_VERIFY_PLANS=/tmp/plans PM_VERIFY_HEARTBEAT_FILE=/tmp/worker-loop
mkdir -p "$PM_VERIFY_PLANS"
cd /project
pin=$(cat lean-toolchain)
manifest=$(sha256sum lake-manifest.json | cut -d' ' -f1)
prefix=$(printf '{"lean":"/opt/lean/bin/lean","directory":"/project","lake":"/opt/lean/bin/lake","revision":"%s","toolchain":"%s","manifest_sha256":"%s",' "${manifest:0:40}" "$pin" "$manifest")
echo "Participant verifier started ($PM_VERIFY_URL)"
idle=0
while true; do
    if ! reply=$(printf 'Authorization: Bearer %s\n' "$PM_VERIFY_WORKER_TOKEN" |
        curl --silent --show-error --compressed --max-time 20 --max-filesize 2097152 --proto '=https' \
            --header @- --header 'X-PM-Draft-Capabilities: client-memory-mb' --request POST "$PM_VERIFY_URL/v1/draft/plan" \
            --output /tmp/plan --write-out '%{http_code}:%header{x-plan-file}'); then
        sleep 10; continue
    fi
    case "$reply" in
        204:*) touch "$ready"; if [ "$idle" -eq 0 ]; then echo "Polling for verification jobs"; idle=1; fi; sleep 10 ;;
        200:*)
            name=${reply#200:}
            [[ $name =~ ^[a-f0-9]{64}$ ]] || { echo "Invalid x-plan-file header" >&2; exit 1; }
            plan=$PM_VERIFY_PLANS/$name.json
            if grep -qE '(^|[^\\])"memory_mb"[[:space:]]*:' /tmp/plan; then m=''; else m='"memory_mb":8192,'; fi
            { printf '%s%s' "$prefix" "$m"; tail -c +2 /tmp/plan; } >"$plan"
            if PM_VERIFY_HEARTBEAT_FILE=$([ -f "$ready" ] && echo "$ready" || echo /tmp/worker-loop) /usr/local/bin/pm-worker-entrypoint --service-once; then touch "$ready"; echo "Verification job completed"
            else echo "Verification job failed, retrying" >&2; sleep 10
            fi
            idle=0; unlink "$plan" ;;
        401:*|403:*) echo "Verifier authorization rejected" >&2; exit 1 ;;
        *) echo "Verifier service HTTP ${reply%%:*}" >&2; sleep 10 ;;
    esac
done
