#!/usr/bin/env bash
set -euo pipefail

# Native SwiftUI launches this wrapper outside a terminal.  Keep the bridge
# on the repository venv, give it a private discovery endpoint, and let the
# Python supervisor own bounded restarts and teardown.
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="$ROOT/.venv/bin/python"
if [[ ! -x "$PYTHON" ]]; then
  echo "Scarecrow bridge requires the repository venv: $PYTHON" >&2
  exit 78
fi

SOCKET_PATH="${SCARECROW_BRIDGE_SOCKET:-${HOME:?HOME is required}/Library/Application Support/Scarecrow/Runtime/native-bridge.sock}"
mkdir -p "$(dirname "$SOCKET_PATH")"
chmod 700 "$(dirname "$SOCKET_PATH")" 2>/dev/null || true
export SCARECROW_BRIDGE_SOCKET="$SOCKET_PATH"
export SCARECROW_RUNTIME_DIR="$(dirname "$SOCKET_PATH")"
export PYTHONUNBUFFERED=1
umask 077

if [[ "${1:-}" == "--check" ]]; then
  printf '%s\n' \
    'launcher=ok' \
    'python=repository-venv' \
    'socket_scope=application-support' \
    'permissions=owner-only'
  exit 0
fi

exec /usr/bin/arch -arm64 "$PYTHON" -m scarecrow.native_bridge --socket "$SOCKET_PATH" "$@"
