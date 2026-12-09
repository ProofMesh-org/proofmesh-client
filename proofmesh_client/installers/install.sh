#!/bin/sh
set -eu
install_proofmesh() (
    case $(uname -s) in
        Linux|Darwin) ;;
        *) echo 'Use install.ps1 on Windows.' >&2; exit 1 ;;
    esac
    command -v python3 >/dev/null || { echo 'Python 3.11+ required.' >&2; exit 1; }
    python3 -c 'import sys; sys.exit(sys.version_info < (3,11))' || { echo 'Python 3.11+ required.' >&2; exit 1; }
    umask 077
    staging=$(mktemp -d)
    trap 'rm -r -- "$staging"' 0
    curl -fsS --output "$staging/client.pyz" --retry 2 --retry-delay 1 \
        --connect-timeout 10 --max-time 120 '__ORIGIN__/client.pyz'
    checksum=$(curl -fsS --retry 2 --retry-delay 1 --connect-timeout 10 --max-time 120 \
        '__ORIGIN__/client.pyz.sha256')
    if command -v sha256sum >/dev/null 2>&1; then
        actual=$(sha256sum "$staging/client.pyz" | cut -d" " -f1)
    elif command -v shasum >/dev/null 2>&1; then
        actual=$(shasum -a 256 "$staging/client.pyz" | cut -d" " -f1)
    else
        echo "需要 sha256sum 或 shasum 校验 client.pyz。" >&2
        exit 1
    fi
    if [ "$checksum" != "$actual" ]; then
        echo "client.pyz 校验失败，已终止安装。" >&2
        exit 1
    fi
    if [ -t 0 ]; then
        python3 -I "$staging/client.pyz" install '__ORIGIN__' "$@"
    elif (: </dev/tty) 2>/dev/null; then
        python3 -I "$staging/client.pyz" install '__ORIGIN__' "$@" </dev/tty
    else
        python3 -I "$staging/client.pyz" install '__ORIGIN__' "$@" </dev/null
    fi
)
install_proofmesh "$@"

