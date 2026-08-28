#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="$ROOT/.venv/bin/python"
FAILED=0

ZERO_OID="0000000000000000000000000000000000000000"

scan_push() {
  local old_oid="$1"
  local new_oid="$2"
  local revision_range
  if [[ -z "$old_oid" || -z "$new_oid" ]]; then
    echo "sensitive-content pre-push: malformed or deleted push ref" >&2
    return 1
  fi
  [[ "$new_oid" == "$ZERO_OID" ]] && return 0
  if [[ "$old_oid" == "$ZERO_OID" ]]; then
    revision_range="$new_oid"
  else
    revision_range="$old_oid..$new_oid"
  fi
  "$PYTHON" "$ROOT/scripts/check_sensitive_content.py" \
    --range "$revision_range" --manifest-ref "$new_oid"
}

# Native git pre-push supplies ref lines on stdin.  pre-commit's pre-push
# emulation has empty stdin, so use its ref environment when available.
PUSH_INPUT="$(cat)"
if [[ -n "$PUSH_INPUT" ]]; then
  while IFS=' ' read -r local_ref local_oid remote_ref remote_oid extra; do
    if [[ -n "${extra:-}" || -z "${local_ref:-}" || -z "${local_oid:-}" || -z "${remote_ref:-}" || -z "${remote_oid:-}" ]]; then
      echo "sensitive-content pre-push: unable to parse git push ref input" >&2
      FAILED=1
      continue
    fi
    scan_push "$remote_oid" "$local_oid" || FAILED=1
  done <<< "$PUSH_INPUT"
else
  from_ref="${PRE_COMMIT_FROM_REF:-}"
  to_ref="${PRE_COMMIT_TO_REF:-}"
  if [[ -n "$from_ref" && -n "$to_ref" ]]; then
    scan_push "$from_ref" "$to_ref" || FAILED=1
  elif [[ -n "$from_ref" || -n "$to_ref" ]]; then
    echo "sensitive-content pre-push: incomplete pre-commit ref environment" >&2
    FAILED=1
  else
    # No ref metadata is fail-safe: inspect every locally reachable commit.
    "$PYTHON" "$ROOT/scripts/check_sensitive_content.py" \
      --range=--all --manifest-ref HEAD || FAILED=1
  fi
fi

exit "$FAILED"
