#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="$ROOT/.venv/bin/python"
PYTEST_WRAPPER="$ROOT/scripts/run_pytest_file.py"

cd "$ROOT"

FAILED=0
TMPDIR_LOGS="${TMPDIR:-/tmp}/scarecrow-test-$$"
mkdir -p "$TMPDIR_LOGS"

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
  )
  if [ "$(uname -s)" = "Darwin" ]; then
    runtime_env+=("DYLD_FALLBACK_LIBRARY_PATH=${DYLD_FALLBACK_LIBRARY_PATH:-/opt/homebrew/lib}")
  fi

  env -i \
    "${runtime_env[@]}" \
    "$PYTHON" "$PYTEST_WRAPPER" "$@"
}

# --- Run all test files in parallel ---
TEST_FILES=(
  tests/test_native_contracts.py
  tests/test_native_protocol.py
  tests/test_native_bridge.py
  tests/test_remote_producer_contract.py
  tests/test_marker_liveness.py
  tests/test_ingest.py
  tests/test_live_processing.py
  tests/test_app.py
  tests/test_console_teardown.py
  tests/test_jsonl_schema.py
  tests/test_recorder.py
  tests/test_recorder_restart_stream.py
  tests/test_repo_policy.py
  tests/test_restart_phase_hook.py
  tests/test_session.py
  tests/test_setup.py
  tests/test_startup.py
  tests/test_suite_runner.py
  tests/test_summarizer.py
  tests/test_summary_review.py
  tests/test_task_review.py
  tests/test_sys_audio.py
  tests/test_audio_tap.py
  tests/test_pipeline.py
  tests/test_session_pipeline.py
  tests/test_segments.py
  tests/test_transcriber.py
  tests/test_batching.py
  tests/test_devices.py
  tests/test_capture.py
  tests/test_audio_plane.py
  tests/test_stt_backend.py
  tests/test_app_infobar.py
  tests/test_app_notes.py
  tests/test_app_shutdown.py
  tests/test_app_pending_batch_marker.py
  tests/test_app_interrupted_sessions.py
  tests/test_aec_warmup_analyzer.py
  tests/test_device_switch_analyzer.py
  tests/test_shutdown_steps.py
  tests/test_app_rotation_guard.py
  tests/test_app_segment_rotation.py
  tests/test_app_recording.py
  tests/test_app_format_elapsed.py
  tests/test_app_pause_resume.py
  tests/test_app_vad_events.py
  tests/test_app_echo_ordering.py
  tests/test_app_sys_audio.py
  tests/test_app_mute_controls.py
  tests/test_app_sys_vad.py
  tests/test_app_context_menu.py
  tests/test_diarizer.py
  tests/test_speaker_bootstrap_rename_failure.py
  tests/test_replay_test_segment.py
  tests/test_report.py
  tests/test_config.py
  tests/test_inv9_single_tap.py
  tests/test_audio_util.py
  tests/test_chunk_buffer.py
  tests/test_aec_capture.py
  tests/test_aec_far_tee.py
  tests/test_sys_tee_rotation.py
  tests/test_app_aec_routing.py
  tests/test_app_aec_start_stamp.py
  tests/test_app_warmup_threshold.py
  tests/test_app_rebuild_generation.py
  tests/test_app_discard_teardown.py
  tests/test_two_column_view.py
  tests/test_app_two_column.py
  tests/test_tui_snapshots.py
  tests/test_coreaudio_helpers.py
  tests/test_html_report.py
  tests/test_footer_marker.py
  tests/test_speaker_review.py
  tests/test_pdf_report.py
  tests/test_speaker_library.py
  tests/test_speaker_library_concurrency.py
  tests/test_speaker_bootstrap.py
  tests/test_speaker_recall.py
  tests/test_cleanup.py
  tests/test_tcc_spike_harness.py
  tests/test_functional_transcription.py
  tests/test_speech_stack_smoke.py
  tests/test_efficacy_corpus_schema.py
  tests/test_corpus_replay_seam.py
  tests/test_corpus_replay_sys_seam.py
  tests/test_efficacy_vad_streak_variation.py
  tests/test_efficacy_speech_preservation.py
  tests/test_efficacy_knob_sweep.py
  tests/test_efficacy_boundary_drain_driver.py
  tests/test_efficacy_baseline_fixture.py
  tests/test_a26_activation_candidate_smoke.py
)

PER_TEST_TIMEOUT=120  # seconds per test file
MAX_PARALLEL=${SCARECROW_TEST_JOBS:-8}  # cap concurrent test processes

PASSED=0
FAIL_FILES=()

# Arrays to track the current batch of running jobs
BATCH_PIDS=()
BATCH_FILES=()
BATCH_LOGS=()

collect_job() {
  # Collect result for a single job by index into BATCH_* arrays
  local idx="$1"
  local pid="${BATCH_PIDS[$idx]}"
  local f="${BATCH_FILES[$idx]}"
  local logfile="${BATCH_LOGS[$idx]}"

  local elapsed=0 rc=""
  while [ $elapsed -lt $PER_TEST_TIMEOUT ]; do
    if ! kill -0 "$pid" 2>/dev/null; then
      wait "$pid" 2>/dev/null && rc=0 || rc=$?
      break
    fi
    sleep 1
    elapsed=$((elapsed + 1))
  done

  if [ -z "$rc" ]; then
    kill "$pid" 2>/dev/null
    wait "$pid" 2>/dev/null || true
    echo "TIMEOUT: $f (>${PER_TEST_TIMEOUT}s)"
    FAIL_FILES+=("$f")
    FAILED=1
  elif [ "$rc" -ne 0 ]; then
    echo "FAIL: $f"
    cat "$logfile"
    FAIL_FILES+=("$f")
    FAILED=1
  else
    PASSED=$((PASSED + 1))
  fi
}

# Launch test files in batches of MAX_PARALLEL
for f in "${TEST_FILES[@]}"; do
  logfile="$TMPDIR_LOGS/$(basename "$f" .py).log"
  run_pytest "$@" "$f" > "$logfile" 2>&1 &
  BATCH_PIDS+=($!)
  BATCH_FILES+=("$f")
  BATCH_LOGS+=("$logfile")

  # When we hit the cap, wait for all current jobs before launching more
  if [ "${#BATCH_PIDS[@]}" -ge "$MAX_PARALLEL" ]; then
    for i in "${!BATCH_PIDS[@]}"; do
      collect_job "$i"
    done
    BATCH_PIDS=()
    BATCH_FILES=()
    BATCH_LOGS=()
  fi
done

# Collect any remaining jobs from the final batch
for i in "${!BATCH_PIDS[@]}"; do
  collect_job "$i"
done

# --- Native (Swift) tests ---
# The Mac shell's XCTest bundle is part of this gate, not a separate ritual: a
# test target nothing runs is a test target that has already stopped working.
#
# Two decisions worth keeping:
#
#   * xcodebuild's exit status is read from `if xcodebuild ...`, never from the
#     tail of its log. A verdict taken from log text instead of from the process
#     that produced it is how this project previously reported a pass that was
#     not one.
#   * The build stays in Xcode's default DerivedData rather than a project-local
#     path. Building under ~/Documents puts the test host app bundle inside a
#     TCC-protected directory, and launching it there blocks on a system prompt
#     no unattended run can answer -- observed as an indefinite hang, twice,
#     against the same sources that pass in seconds from the default location.
NATIVE_TARGET="native/ScarecrowMacTests"
NATIVE_PASSED=0
NATIVE_CASES=0
NATIVE_DECLARED=0
# shellcheck source=scripts/native_case_counts.sh
. "$ROOT/scripts/native_case_counts.sh"

if [ "$(uname -s)" = "Darwin" ] && command -v xcodebuild > /dev/null 2>&1; then
  native_log="$TMPDIR_LOGS/native-mac.log"
  # An alarm rather than a bare invocation: the failure mode above is a hang,
  # and a gate that waits forever reports nothing at all.
  if perl -e 'alarm 300; exec @ARGV' \
      xcodebuild test \
      -project native/ScarecrowMac.xcodeproj \
      -scheme ScarecrowMac \
      -destination 'platform=macOS,arch=arm64' \
      -quiet > "$native_log" 2>&1; then
    # Exit status cannot tell "every test passed" from "no test ran": a target
    # dropped from the scheme's test action, or a filter matching nothing, both
    # exit 0 over an empty run. Under -quiet there is no "Executed N tests"
    # summary to parse, so the per-case lines are the only execution signal.
    #
    # Non-empty is not the same as complete, though, and a floor of one would
    # still pass a suite that quietly went from eleven cases to one. A .swift
    # file that exists on disk but was never added to the target's Compile
    # Sources phase compiles nothing and runs nothing, and the only symptom is
    # a smaller count. So compare against what the sources declare: the run has
    # to account for every case, not merely for some.
    NATIVE_CASES=$(native_ran_cases "$native_log")
    NATIVE_DECLARED=$(native_declared_cases "$ROOT/$NATIVE_TARGET")
    if [ "$(native_uses_swift_testing "$ROOT/$NATIVE_TARGET")" -ne 0 ]; then
      echo "FAIL: $NATIVE_TARGET (uses swift-testing's @Test; this gate counts XCTest only)"
      echo "  Both counters are blind to @Test, so they would agree while the new"
      echo "  cases went unmeasured. Teach scripts/native_case_counts.sh to read"
      echo "  swift-testing output before adding @Test cases here."
      FAIL_FILES+=("$NATIVE_TARGET")
      FAILED=1
    elif [ "${NATIVE_CASES:-0}" -eq 0 ]; then
      echo "FAIL: $NATIVE_TARGET (xcodebuild exited 0 but ran no tests)"
      tail -60 "$native_log"
      FAIL_FILES+=("$NATIVE_TARGET")
      FAILED=1
    elif [ "$NATIVE_CASES" -ne "$NATIVE_DECLARED" ]; then
      echo "FAIL: $NATIVE_TARGET (declares $NATIVE_DECLARED cases, ran $NATIVE_CASES)"
      echo "  A source file present on disk but absent from the target's Compile"
      echo "  Sources build phase is the usual cause."
      grep -E "^Test (case|suite) '" "$native_log" || true
      FAIL_FILES+=("$NATIVE_TARGET")
      FAILED=1
    else
      NATIVE_PASSED=1
    fi
  else
    echo "FAIL: $NATIVE_TARGET"
    tail -60 "$native_log"
    FAIL_FILES+=("$NATIVE_TARGET")
    FAILED=1
  fi
else
  # Not a silent skip. The native target is macOS-only and this project is a
  # macOS project; a missing toolchain is a broken gate, not an exemption.
  echo "FAIL: $NATIVE_TARGET (xcodebuild unavailable)"
  FAIL_FILES+=("$NATIVE_TARGET")
  FAILED=1
fi

rm -rf "$TMPDIR_LOGS"

echo ""
TOTAL_PASSED=$((PASSED + NATIVE_PASSED))
TOTAL_UNITS=$(( ${#TEST_FILES[@]} + 1 ))
if [ "$FAILED" -ne 0 ]; then
  echo "${#FAIL_FILES[@]} failed, $TOTAL_PASSED passed (${#TEST_FILES[@]} files + $NATIVE_TARGET)"
  exit 1
else
  echo "$TOTAL_PASSED passed ($TOTAL_UNITS units: ${#TEST_FILES[@]} files + $NATIVE_TARGET, ${NATIVE_CASES:-0}/${NATIVE_DECLARED:-0} cases)"
fi
