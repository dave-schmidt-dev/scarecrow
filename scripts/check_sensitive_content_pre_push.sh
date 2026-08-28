#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="$ROOT/.venv/bin/python"
FAILED=0

while read -r local_ref local_oid remote_ref remote_oid; do
  [[ -z "${local_oid:-}" ]] && continue
  if [[ "${remote_oid:-}" == "0000000000000000000000000000000000000000" ]]; then
    revision_range="$local_oid"
  else
    revision_range="$remote_oid..$local_oid"
  fi
  "$PYTHON" "$ROOT/scripts/check_sensitive_content.py" --range "$revision_range" || FAILED=1
done

exit "$FAILED"
