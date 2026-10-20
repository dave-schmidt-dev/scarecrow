#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="$ROOT/.venv/bin/python"
if [ -n "${SCARECROW_TEST_PYTHON:-}" ]; then
  if [[ "$SCARECROW_TEST_PYTHON" != /* ]] || [ ! -x "$SCARECROW_TEST_PYTHON" ]; then
    echo "Invalid SCARECROW_TEST_PYTHON: expected an absolute executable path" >&2
    exit 2
  fi
  PYTHON="$SCARECROW_TEST_PYTHON"
fi
PYTEST_WRAPPER="$ROOT/scripts/run_pytest_file.py"

cd "$ROOT"

FAILED=0
TMPDIR_LOGS="${TMPDIR:-/tmp}/scarecrow-test-$$"
JOB_PIDS=()

terminate_test_groups() {
  local pid deadline
  local -a remaining=()

  if [ "${#JOB_PIDS[@]}" -gt 0 ]; then
    for pid in "${JOB_PIDS[@]:-}"; do
      if [[ "$pid" =~ ^[1-9][0-9]*$ ]] && [ "$pid" -ne "$$" ]; then
        if kill -0 -- "-$pid" 2>/dev/null; then
          kill -TERM -- "-$pid" 2>/dev/null || true
        elif kill -0 "$pid" 2>/dev/null; then
          kill -TERM "$pid" 2>/dev/null || true
        fi
      fi
    done
  fi

  deadline=$((SECONDS + 5))
  while :; do
    remaining=()
    for pid in "${JOB_PIDS[@]:-}"; do
      if [[ "$pid" =~ ^[1-9][0-9]*$ ]] && [ "$pid" -ne "$$" ]; then
        if kill -0 -- "-$pid" 2>/dev/null || kill -0 "$pid" 2>/dev/null; then
          remaining+=("$pid")
        fi
      fi
    done
    if [ "${#remaining[@]}" -eq 0 ] || [ "$SECONDS" -ge "$deadline" ]; then
      break
    fi
    sleep 0.1
  done

  if [ "${#remaining[@]}" -gt 0 ]; then
    for pid in "${remaining[@]:-}"; do
      if [[ "$pid" =~ ^[1-9][0-9]*$ ]] && [ "$pid" -ne "$$" ]; then
        if kill -0 -- "-$pid" 2>/dev/null; then
          kill -KILL -- "-$pid" 2>/dev/null || true
        elif kill -0 "$pid" 2>/dev/null; then
          kill -KILL "$pid" 2>/dev/null || true
        fi
      fi
    done
  fi
  if [ "${#JOB_PIDS[@]}" -gt 0 ]; then
    for pid in "${JOB_PIDS[@]:-}"; do
      if [[ "$pid" =~ ^[1-9][0-9]*$ ]]; then
        wait "$pid" 2>/dev/null || true
      fi
    done
  fi
}


cleanup_test_logs() {
  local status=$?
  trap - EXIT
  trap '' HUP INT TERM
  if [ "$status" -ne 0 ]; then
    terminate_test_groups
  fi
  if ! rm -rf -- "$TMPDIR_LOGS"; then
    echo "Failed to remove test log directory: $TMPDIR_LOGS" >&2
    if [ "$status" -eq 0 ]; then
      status=1
    fi
  fi
  exit "$status"
}

trap cleanup_test_logs EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

mkdir -p "$TMPDIR_LOGS"
# Test scratch lives inside the per-run directory, so the EXIT trap removes it
# even when a timed-out or signalled test never reaches its own cleanup.
mkdir -p "$TMPDIR_LOGS/scratch"

run_pytest() {
  # The runner starts each test in a blank environment.  Restore the macOS
  # Homebrew library fallback that lets WeasyPrint load GLib, without replacing
  # a caller-provided value.
  local -a runtime_env=(
    "HOME=$HOME"
    "PATH=$PATH"
    "TMPDIR=${TMPDIR:-/tmp}"
    "TERM=${TERM:-xterm-256color}"
    "LANG=${LANG:-en_US.UTF-8}"
    "LC_ALL=${LC_ALL:-en_US.UTF-8}"
    "PYTHONPATH=$ROOT"
    "SCARECROW_TEST_SCRATCH=$TMPDIR_LOGS/scratch"
    # Tests never reach the host's LaunchServices database: unless a test
    # installs its own fake, lsregister resolves to a path that never exists.
    "SCARECROW_LSREGISTER=$TMPDIR_LOGS/lsregister-unavailable-in-tests"
  )
  if [ -n "${SCARECROW_TEST_TIMEOUT_SCALE:-}" ]; then
    # Scales tests.helpers.wait_until deadlines on a loaded or slow host.
    runtime_env+=("SCARECROW_TEST_TIMEOUT_SCALE=$SCARECROW_TEST_TIMEOUT_SCALE")
  fi
  if [ -n "${SCARECROW_HOST_TESTS:-}" ]; then
    runtime_env+=("SCARECROW_HOST_TESTS=$SCARECROW_HOST_TESTS")
    # Host-only tests find the summary GGUF through these; env -i would
    # otherwise hide a GGUF that is configured by environment.
    local name
    for name in SCARECROW_LIVE_SUMMARY_GGUF LOCAL_MODELS_DIR \
      SCARECROW_SUMMARIZER_GGUF_STD_FILENAME; do
      if [ -n "${!name:-}" ]; then
        runtime_env+=("$name=${!name}")
      fi
    done
  fi
  if [ -n "${SCARECROW_PYTEST_REPORT:-}" ]; then
    # Passing files print only PASS and their logs are removed with the run
    # directory, so a caller that needs per-test outcomes asks for JUnit XML.
    runtime_env+=("SCARECROW_PYTEST_REPORT=$SCARECROW_PYTEST_REPORT")
    set -- "--junitxml=$SCARECROW_PYTEST_REPORT" "$@"
  fi
  if [ "$(uname -s)" = "Darwin" ]; then
    runtime_env+=("DYLD_FALLBACK_LIBRARY_PATH=${DYLD_FALLBACK_LIBRARY_PATH:-/opt/homebrew/lib}")
  fi

  # Keep the test as the background job's PID and give its descendants a
  # dedicated process group so a timeout cannot leave workers behind.
  exec env -i \
    "${runtime_env[@]}" \
    "$PYTHON" -c 'import os, sys, runpy; sys.path.insert(0, os.environ["PYTHONPATH"]); os.setsid(); sys.argv = sys.argv[1:]; runpy.run_path(sys.argv[0], run_name="__main__")' \
    "$PYTEST_WRAPPER" "$@"
}

# --- Discover test files ---
# Every tests/**/test_*.py runs unless tests/suite_excludes.txt names it with a
# reason. A new test file is in the gate the moment it exists.
EXCLUDES_FILE="tests/suite_excludes.txt"
EXCLUDED=()
if [ -f "$EXCLUDES_FILE" ]; then
  while IFS= read -r line || [ -n "$line" ]; do
    entry="${line%%#*}"
    entry="${entry#"${entry%%[![:space:]]*}"}"
    entry="${entry%"${entry##*[![:space:]]}"}"
    if [ -z "$entry" ]; then
      continue
    fi
    if [ ! -f "$entry" ]; then
      # A stale exclude would claim to remove something that no longer exists.
      echo "Invalid $EXCLUDES_FILE: '$entry' does not exist" >&2
      exit 2
    fi
    EXCLUDED+=("$entry")
  done < "$EXCLUDES_FILE"
fi

is_excluded() {
  local candidate="$1" entry
  for entry in ${EXCLUDED[@]+"${EXCLUDED[@]}"}; do
    if [ "$entry" = "$candidate" ]; then
      return 0
    fi
  done
  return 1
}

TEST_FILES=()
while IFS= read -r f; do
  if ! is_excluded "$f"; then
    TEST_FILES+=("$f")
  fi
done < <(find tests -type f -name 'test_*.py' -not -path '*/__pycache__/*' 2>/dev/null | LC_ALL=C sort)

if [ "${#TEST_FILES[@]}" -eq 0 ]; then
  # Fail closed: an empty discovery must never read as a passing suite.
  echo "No test files discovered under tests/" >&2
  exit 2
fi

if [ -n "${SCARECROW_TEST_FILES+x}" ]; then
  if [ -z "$SCARECROW_TEST_FILES" ]; then
    echo "Invalid SCARECROW_TEST_FILES: expected non-empty list of test files" >&2
    exit 2
  fi

  selected_files=()
  IFS=',' read -ra split_files <<< "$SCARECROW_TEST_FILES"
  if [ "${#split_files[@]}" -eq 0 ]; then
    echo "Invalid SCARECROW_TEST_FILES: no files specified" >&2
    exit 2
  fi
  for f in "${split_files[@]}"; do
    f_trimmed="${f#"${f%%[![:space:]]*}"}"
    f_trimmed="${f_trimmed%"${f_trimmed##*[![:space:]]}"}"
    if [ -z "$f_trimmed" ]; then
      echo "Invalid SCARECROW_TEST_FILES: contains empty file entry" >&2
      exit 2
    fi
    for prev in "${selected_files[@]:-}"; do
      if [ "$prev" = "$f_trimmed" ]; then
        echo "Invalid SCARECROW_TEST_FILES: duplicate file entry '$f_trimmed'" >&2
        exit 2
      fi
    done
    found=0
    for rf in "${TEST_FILES[@]}"; do
      if [ "$rf" = "$f_trimmed" ]; then
        found=1
        break
      fi
    done
    if [ "$found" -eq 0 ]; then
      echo "Invalid SCARECROW_TEST_FILES: unregistered file '$f_trimmed' (not under tests/ as test_*.py, or listed in $EXCLUDES_FILE)" >&2
      exit 2
    fi
    selected_files+=("$f_trimmed")
  done
  TEST_FILES=("${selected_files[@]}")
fi

if [ "${SCARECROW_TEST_LIST:-}" = "1" ]; then
  # Print the files this invocation would run, one per line, and run nothing.
  printf '%s\n' "${TEST_FILES[@]}"
  exit 0
fi

if [ -n "${SCARECROW_PYTEST_REPORT:-}" ]; then
  # Parallel files would overwrite one another's report at the same path.
  if [[ "$SCARECROW_PYTEST_REPORT" != /* ]] || [ "${#TEST_FILES[@]}" -ne 1 ]; then
    echo "Invalid SCARECROW_PYTEST_REPORT: expected an absolute path and exactly one selected test file" >&2
    exit 2
  fi
fi

PER_TEST_TIMEOUT=${SCARECROW_TEST_FILE_TIMEOUT_SECONDS:-240}
if [[ ! "$PER_TEST_TIMEOUT" =~ ^[1-9][0-9]*$ ]]; then
  echo "Invalid SCARECROW_TEST_FILE_TIMEOUT_SECONDS: expected a positive integer" >&2
  exit 2
fi
MAX_PARALLEL=${SCARECROW_TEST_JOBS:-8}  # cap concurrent test processes
if [[ ! "$MAX_PARALLEL" =~ ^[1-9][0-9]*$ ]]; then
  echo "Invalid SCARECROW_TEST_JOBS: expected a positive integer" >&2
  exit 2
fi

PASSED=0
FAIL_FILES=()

# Parallel arrays describing exactly the jobs still running. The signal trap
# kills from JOB_PIDS, so a collected job is removed from every array at once.
JOB_PIDS=()
JOB_FILES=()
JOB_LOGS=()
JOB_STARTS=()
JOB_UPDATES=()

signal_job() {
  # Send a signal to the job's process group, or to the pid if no group is alive.
  local sig="$1" pid="$2"
  if kill -0 -- "-$pid" 2>/dev/null; then
    kill -"$sig" -- "-$pid" 2>/dev/null || true
  elif kill -0 "$pid" 2>/dev/null; then
    kill -"$sig" "$pid" 2>/dev/null || true
  fi
}

collect_job() {
  # Inspect one job; return 1 while it is still within its launch-time budget.
  local idx="$1"
  local pid="${JOB_PIDS[$idx]}"
  local f="${JOB_FILES[$idx]}"
  local logfile="${JOB_LOGS[$idx]}"
  local started="${JOB_STARTS[$idx]}"

  local elapsed rc=""
  elapsed=$((SECONDS - started))
  if ! kill -0 "$pid" 2>/dev/null; then
    wait "$pid" 2>/dev/null && rc=0 || rc=$?
  elif [ "$elapsed" -lt "$PER_TEST_TIMEOUT" ]; then
    if [ $((elapsed - ${JOB_UPDATES[$idx]})) -ge 15 ]; then
      echo "WAIT: $f (${elapsed}s elapsed)"
      JOB_UPDATES[$idx]="$elapsed"
    fi
    return 1
  fi

  if [ -z "$rc" ]; then
    if [[ "$pid" =~ ^[1-9][0-9]*$ ]] && [ "$pid" -ne "$$" ]; then
      signal_job TERM "$pid"
      sleep 0.1
      signal_job KILL "$pid"
      wait "$pid" 2>/dev/null || true
    fi
    echo "TIMEOUT: $f (>${PER_TEST_TIMEOUT}s)"
    FAIL_FILES+=("$f")
    FAILED=1
  elif [ "$rc" -ne 0 ]; then
    echo "FAIL: $f"
    cat "$logfile"
    FAIL_FILES+=("$f")
    FAILED=1
  else
    echo "PASS: $f"
    PASSED=$((PASSED + 1))
  fi
  return 0
}

reap_jobs() {
  # Collect every finished or timed-out job; REAPED counts how many freed a slot.
  local i
  local -a pids=() files=() logs=() starts=() updates=()
  REAPED=0
  for i in "${!JOB_PIDS[@]}"; do
    if collect_job "$i"; then
      REAPED=$((REAPED + 1))
    else
      pids+=("${JOB_PIDS[$i]}")
      files+=("${JOB_FILES[$i]}")
      logs+=("${JOB_LOGS[$i]}")
      starts+=("${JOB_STARTS[$i]}")
      updates+=("${JOB_UPDATES[$i]}")
    fi
  done
  JOB_PIDS=(${pids[@]+"${pids[@]}"})
  JOB_FILES=(${files[@]+"${files[@]}"})
  JOB_LOGS=(${logs[@]+"${logs[@]}"})
  JOB_STARTS=(${starts[@]+"${starts[@]}"})
  JOB_UPDATES=(${updates[@]+"${updates[@]}"})
}

JOB_SEQ=0

launch_job() {
  local f="$1" logfile
  shift
  logfile="$TMPDIR_LOGS/${f//\//__}.log"
  JOB_SEQ=$((JOB_SEQ + 1))
  # Each file gets its own pytest basetemp inside the run directory. The shared
  # default ($TMPDIR/pytest-of-$USER) grows without bound under parallel lanes,
  # and once it holds tens of thousands of entries every tmp_path setup stalls
  # for minutes. A short numeric name keeps tmp_path socket paths as short as
  # the default's.
  run_pytest "--basetemp=$TMPDIR_LOGS/t$JOB_SEQ" "$@" "$f" > "$logfile" 2>&1 &
  JOB_PIDS+=($!)
  JOB_FILES+=("$f")
  JOB_LOGS+=("$logfile")
  JOB_STARTS+=("$SECONDS")
  JOB_UPDATES+=(0)
  echo "RUN: $f (timeout ${PER_TEST_TIMEOUT}s)"
}

# Sliding window: start the next file as soon as any running file finishes,
# keeping MAX_PARALLEL busy instead of waiting for the slowest of a batch.
# Bash 3.2 has no `wait -n`, so finished jobs are found by polling.
NEXT=0
TOTAL=${#TEST_FILES[@]}
while [ "$NEXT" -lt "$TOTAL" ] || [ "${#JOB_PIDS[@]}" -gt 0 ]; do
  while [ "$NEXT" -lt "$TOTAL" ] && [ "${#JOB_PIDS[@]}" -lt "$MAX_PARALLEL" ]; do
    launch_job "${TEST_FILES[$NEXT]}" "$@"
    NEXT=$((NEXT + 1))
  done
  reap_jobs
  if [ "$REAPED" -eq 0 ]; then
    sleep 0.2
  fi
done

echo ""
if [ "$FAILED" -ne 0 ]; then
  echo "${#FAIL_FILES[@]} failed, $PASSED passed (${#TEST_FILES[@]} files)"
  exit 1
else
  echo "$PASSED passed (${#TEST_FILES[@]} files)"
fi
