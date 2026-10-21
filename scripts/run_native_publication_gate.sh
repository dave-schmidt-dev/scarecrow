#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="$ROOT/.venv/bin/python"
ZERO_OID="0000000000000000000000000000000000000000"

# A hook inherits repo-local git variables (GIT_DIR, GIT_INDEX_FILE, ...);
# test fixtures that create their own repos would otherwise write into this one.
cd "$ROOT"
# shellcheck disable=SC2046
unset $(git rev-parse --local-env-vars)

progress() {
  echo "[publication-gate] $*" >&2
}

if [[ ! -x "$PYTHON" ]]; then
  echo "publication gate: missing $PYTHON; run scripts/setup.py first" >&2
  exit 2
fi

ref_input=''
paths_file=''
cleanup() {
  [[ -z "$ref_input" ]] || rm -f -- "$ref_input"
  [[ -z "$paths_file" ]] || rm -f -- "$paths_file"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
ref_input="$(mktemp "${TMPDIR:-/tmp}/scarecrow-push-refs.XXXXXX")"
paths_file="$(mktemp "${TMPDIR:-/tmp}/scarecrow-push-paths.XXXXXX")"
cat >"$ref_input"

progress "checking sensitive content"
bash "$ROOT/scripts/check_sensitive_content_pre_push.sh" <"$ref_input"

full_gate=0
if [[ -s "$ref_input" ]]; then
  while IFS=' ' read -r local_ref local_oid remote_ref remote_oid extra; do
    if [[ -n "${extra:-}" || -z "${local_ref:-}" || -z "${local_oid:-}" || -z "${remote_ref:-}" || -z "${remote_oid:-}" ]]; then
      echo "publication gate: unable to parse git push ref input" >&2
      exit 2
    fi
    if [[ "$local_oid" == "$ZERO_OID" ]]; then
      progress "branch deletion has no new publication payload: $remote_ref"
      continue
    fi
    if [[ "$remote_oid" == "$ZERO_OID" ]]; then
      full_gate=1
      continue
    fi
    git -C "$ROOT" diff --name-only --diff-filter=ACDMRTUXB "$remote_oid..$local_oid" >>"$paths_file"
  done <"$ref_input"
else
  from_ref="${PRE_COMMIT_FROM_REF:-}"
  to_ref="${PRE_COMMIT_TO_REF:-}"
  if [[ -n "$from_ref" && -n "$to_ref" ]]; then
    if [[ "$to_ref" == "$ZERO_OID" ]]; then
      progress "branch deletion has no new publication payload"
    elif [[ "$from_ref" == "$ZERO_OID" ]]; then
      full_gate=1
    else
      git -C "$ROOT" diff --name-only --diff-filter=ACDMRTUXB "$from_ref..$to_ref" >"$paths_file"
    fi
  elif [[ -n "$from_ref" || -n "$to_ref" ]]; then
    echo "publication gate: incomplete pre-commit ref environment" >&2
    exit 2
  else
    # A first publication has no reliable remote baseline, so verify every lane.
    full_gate=1
  fi
fi

sort -u -o "$paths_file" "$paths_file"
shared=0
ios=0
mac=0
companion=0
if [[ "$full_gate" -eq 1 ]]; then
  shared=1; ios=1; mac=1; companion=1
else
  while IFS= read -r path; do
    case "$path" in
      native/ScarecrowShared/*|native/ScarecrowSharedTests/*)
        shared=1; ios=1; mac=1 ;;
      native/ScarecrowiOS/*|native/ScarecrowiOSTests/*)
        ios=1 ;;
      native/ScarecrowMac/*|native/ScarecrowMacTests/*|scripts/native_mac_ui_gate.py|scripts/native_defaults_guard.py)
        mac=1 ;;
      native/ScarecrowMac-Info.plist)
        mac=1 ;;
      native/ScarecrowMVP.xcodeproj/*|scripts/native_mvp_gate.py|scripts/native_gate_temp.py|scripts/launchservices.py)
        shared=1; ios=1; mac=1 ;;
      native/*)
        shared=1; ios=1; mac=1 ;;
      companion/*|scripts/tcc_spike/build.sh)
        companion=1 ;;
      .pre-commit-config.yaml|scripts/run_native_publication_gate.sh|scripts/setup.py)
        shared=1; ios=1; mac=1; companion=1 ;;
    esac
  done <"$paths_file"
fi

# A test failure never stops the gate: every leg runs and all failures are
# reported together. Only environment, preflight, signal and cleanup
# failures stop early.
failed_legs=()

# The Python suite needs no Apple lock, so it runs before the lock wait.
progress "running isolated Python suite"
python_rc=0
bash "$ROOT/scripts/run_test_suite.sh" || python_rc=$?
if [[ "$python_rc" -eq 1 ]]; then
  failed_legs+=(python)
elif [[ "$python_rc" -ne 0 ]]; then
  echo "publication gate: Python suite stopped before running tests (exit $python_rc)" >&2
  exit "$python_rc"
fi

# Every serialized lane runs under one exclusive lock acquisition. Taking
# the lock once per lane re-queued this push behind other agents' UI runs
# up to four times.
lanes=(cleanup)
[[ "$shared" -eq 0 ]] || lanes+=(shared)
[[ "$ios" -eq 0 ]] || lanes+=(ios)
[[ "$mac" -eq 0 ]] || lanes+=(mac)
ui_lock="${APPLE_UI_TEST_LOCK:-$HOME/.agent/bin/apple-ui-test-lock}"
if [[ ! -x "$ui_lock" ]]; then
  echo "publication gate: UI-test lock unavailable: $ui_lock" >&2
  exit 2
fi
progress "waiting once for the exclusive Apple native gate lock: ${lanes[*]}"
# Exit 1 lists failed lanes on stderr; a cleanup failure (exit 2) or a signal
# stops at once.
native_rc=0
# shellcheck disable=SC2016  # the inner script expands its own arguments
"$ui_lock" --label "Scarecrow publication gate" -- \
  bash -c 'set -uo pipefail; py=$1; gate=$2; shift 2; failed=()
    for lane; do
      rc=0; "$py" "$gate" --inside-ui-lock "$lane" || rc=$?
      [[ "$rc" -eq 0 ]] && continue
      [[ "$rc" -ge 128 ]] && exit "$rc"
      [[ "$lane" == cleanup ]] && exit 2
      failed+=("$lane")
    done
    [[ "${#failed[@]}" -eq 0 ]] && exit 0
    echo "[publication-gate] failed native lanes: ${failed[*]}" >&2
    exit 1' \
  _ "$PYTHON" "$ROOT/scripts/native_mvp_gate.py" "${lanes[@]}" || native_rc=$?
if [[ "$native_rc" -eq 1 ]]; then
  failed_legs+=(native)
elif [[ "$native_rc" -ne 0 ]]; then
  exit "$native_rc"
fi
if [[ "$companion" -eq 1 ]]; then
  companion_rc=0
  "$PYTHON" "$ROOT/scripts/native_mvp_gate.py" companion || companion_rc=$?
  if [[ "$companion_rc" -ge 128 ]]; then
    exit "$companion_rc"
  elif [[ "$companion_rc" -ne 0 ]]; then
    failed_legs+=(companion)
  fi
fi

if [[ "${#failed_legs[@]}" -gt 0 ]]; then
  echo "publication gate: FAILED legs: ${failed_legs[*]}" >&2
  exit 1
fi
progress "pass"
