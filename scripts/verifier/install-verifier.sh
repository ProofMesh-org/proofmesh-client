#!/bin/sh
set -eu
install_verifier() (
    case $(uname -s) in
        Linux) os=linux ;;
        Darwin) os=macos ;;
        *) echo "Use install-verifier.ps1 on Windows." >&2; exit 1 ;;
    esac
    case $(uname -m) in
        x86_64|amd64) arch=amd64 ;;
        arm64|aarch64) arch=arm64 ;;
        *) echo "Unsupported architecture: $(uname -m)" >&2; exit 1 ;;
    esac
    docker compose version >/dev/null && docker info >/dev/null || {
        echo 'Start Docker with Compose v2, then retry.' >&2; exit 1;
    }
    umask 077
    staging=$(mktemp -d)
    trap 'rm -f -- "$staging/verifier" "$staging/checksums"; rmdir -- "$staging"' EXIT
    base='https://github.com/ProofMesh-org/proofmesh-client/releases/download/__TAG__'
    asset="verifier-$os-$arch"
    curl -fsSL --retry 2 "$base/$asset" -o "$staging/verifier"
    curl -fsSL --retry 2 "$base/verifier-checksums.sha256" -o "$staging/checksums"
    expected=$(awk -v asset="$asset" '$2 == asset { print $1 }' "$staging/checksums")
    if command -v sha256sum >/dev/null 2>&1; then
        digest=$(sha256sum "$staging/verifier")
    else
        digest=$(shasum -a 256 "$staging/verifier")
    fi
    if [ "${digest%% *}" != "$expected" ]; then
        echo 'Verifier checksum verification failed.' >&2
        exit 1
    fi
    chmod 700 "$staging/verifier"
    if (: </dev/tty) 2>/dev/null; then
        "$staging/verifier" "$@" </dev/tty
    else
        "$staging/verifier" "$@" </dev/null
    fi
)
install_verifier "$@"
