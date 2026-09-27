#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="$ROOT/.venv/bin/python"
PYTEST_WRAPPER="$ROOT/scripts/run_pytest_file.py"

cd "$ROOT"

FAILED=0
TMPDIR_LOGS="${TMPDIR:-/tmp}/scarecrow-test-$$"
BATCH_PIDS=()

terminate_test_groups() {
  local pid deadline
  local -a remaining=()

  if [ "${#BATCH_PIDS[@]}" -gt 0 ]; then
    for pid in "${BATCH_PIDS[@]:-}"; do
      if [[ "$pid" =~ ^[1-9][0-9]*$ ]] && kill -0 -- "-$pid" 2>/dev/null; then
        kill -TERM -- "-$pid" 2>/dev/null || true
      fi
    done
  fi

  deadline=$((SECONDS + 5))
  while :; do
    remaining=()
    for pid in "${BATCH_PIDS[@]:-}"; do
      if [[ "$pid" =~ ^[1-9][0-9]*$ ]] && kill -0 -- "-$pid" 2>/dev/null; then
        remaining+=("$pid")
      fi
    done
    if [ "${#remaining[@]}" -eq 0 ] || [ "$SECONDS" -ge "$deadline" ]; then
      break
    fi
    sleep 0.1
  done

  if [ "${#remaining[@]}" -gt 0 ]; then
    for pid in "${remaining[@]:-}"; do
      if [[ "$pid" =~ ^[1-9][0-9]*$ ]]; then
        kill -KILL -- "-$pid" 2>/dev/null || true
      fi
    done
  fi
  if [ "${#BATCH_PIDS[@]}" -gt 0 ]; then
    for pid in "${BATCH_PIDS[@]:-}"; do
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

  # Keep the test as the background job's PID and give its descendants a
  # dedicated process group so a timeout cannot leave workers behind.
  exec env -i \
    "${runtime_env[@]}" \
    "$PYTHON" -c 'import os, sys; os.setsid(); os.execv(sys.executable, [sys.executable, *sys.argv[1:]])' \
    "$PYTEST_WRAPPER" "$@"
}

# --- Run all test files in parallel ---
TEST_FILES=(
  tests/test_mac_installer.py
  tests/test_build_install_mac_app.py
  tests/test_native_mvp_contract.py
  tests/test_native_simulator_selection.py
  tests/test_native_simulator_cleanup.py
  tests/test_native_temp_hygiene.py
  tests/test_capture_lifecycle.py
  tests/test_capture_lifecycle_contract.py
  tests/test_shared_capture_rotation.py
  tests/test_shared_capture_devices.py
  tests/test_shared_capture_aec.py
  tests/test_shared_capture_lifecycle.py
  tests/test_shared_capture_shutdown.py
  tests/test_runtime_protocol.py
  tests/test_decision_runtime.py
  tests/test_runtime_module_boundaries.py
  tests/test_capture_factories.py
  tests/test_capture_slot_inventory.py
  tests/test_decomposition_boundaries.py
  tests/test_python_source.py
  tests/test_invariant_coverage.py
  tests/test_mac_capture_layout_contract.py
  tests/test_mac_permission_settings_contract.py
  tests/test_native_runtime.py
  tests/test_native_bridge.py
  tests/test_mac_tui_parity_contract.py
  tests/test_mac_tui_parity_receipt.py
  tests/test_native_import.py
  tests/test_app.py
  tests/test_jsonl_schema.py
  tests/test_recorder.py
  tests/test_recorder_restart_stream.py
  tests/test_repo_policy.py
  tests/test_check_file_size.py
  tests/test_no_stray_build_artifacts.py
  tests/test_xcodebuild_derived_data_policy.py
  tests/test_sensitive_content.py
  tests/test_restart_phase_hook.py
  tests/test_session.py
  tests/test_marker_liveness.py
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
  tests/test_batch_policy.py
  tests/test_batch_jobs.py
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
  tests/test_mic_residual_echo_drain.py
  tests/test_aec_far_tee.py
  tests/test_sys_tee_rotation.py
  tests/test_aec_recovery_policy.py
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

PER_TEST_TIMEOUT=${SCARECROW_TEST_FILE_TIMEOUT_SECONDS:-240}
if [[ ! "$PER_TEST_TIMEOUT" =~ ^[1-9][0-9]*$ ]]; then
  echo "Invalid SCARECROW_TEST_FILE_TIMEOUT_SECONDS: expected a positive integer" >&2
  exit 2
fi
MAX_PARALLEL=${SCARECROW_TEST_JOBS:-8}  # cap concurrent test processes

PASSED=0
FAIL_FILES=()

# Arrays to track the current batch of running jobs
BATCH_PIDS=()
BATCH_FILES=()
BATCH_LOGS=()
BATCH_STARTS=()
BATCH_UPDATES=()

collect_job() {
  # Inspect one job; return 1 while it is still within its launch-time budget.
  local idx="$1"
  local pid="${BATCH_PIDS[$idx]}"
  local f="${BATCH_FILES[$idx]}"
  local logfile="${BATCH_LOGS[$idx]}"
  local started="${BATCH_STARTS[$idx]}"

  local elapsed rc="" now
  now=$(date +%s)
  elapsed=$((now - started))
  if ! kill -0 "$pid" 2>/dev/null; then
    wait "$pid" 2>/dev/null && rc=0 || rc=$?
  elif [ "$elapsed" -lt "$PER_TEST_TIMEOUT" ]; then
    if [ $((elapsed - ${BATCH_UPDATES[$idx]})) -ge 15 ]; then
      echo "WAIT: $f (${elapsed}s elapsed)"
      BATCH_UPDATES[$idx]="$elapsed"
    fi
    return 1
  fi

  if [ -z "$rc" ]; then
    kill -TERM -- "-$pid" 2>/dev/null || true
    sleep 0.1
    if kill -0 -- "-$pid" 2>/dev/null; then
      kill -KILL -- "-$pid" 2>/dev/null || true
    fi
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
    echo "PASS: $f"
    PASSED=$((PASSED + 1))
  fi
  return 0
}

collect_batch() {
  local remaining="${#BATCH_PIDS[@]}" i
  local -a collected=()
  while [ "$remaining" -gt 0 ]; do
    for i in "${!BATCH_PIDS[@]}"; do
      if [ "${collected[$i]:-0}" -eq 0 ] && collect_job "$i"; then
        collected[$i]=1
        remaining=$((remaining - 1))
      fi
    done
    if [ "$remaining" -gt 0 ]; then
      sleep 1
    fi
  done
}

# Launch test files in batches of MAX_PARALLEL
for f in "${TEST_FILES[@]}"; do
  logfile="$TMPDIR_LOGS/$(basename "$f" .py).log"
  run_pytest "$@" "$f" > "$logfile" 2>&1 &
  BATCH_PIDS+=($!)
  BATCH_FILES+=("$f")
  BATCH_LOGS+=("$logfile")
  BATCH_STARTS+=("$(date +%s)")
  BATCH_UPDATES+=(0)
  echo "RUN: $f (timeout ${PER_TEST_TIMEOUT}s)"

  # When we hit the cap, wait for all current jobs before launching more
  if [ "${#BATCH_PIDS[@]}" -ge "$MAX_PARALLEL" ]; then
    collect_batch
    BATCH_PIDS=()
    BATCH_FILES=()
    BATCH_LOGS=()
    BATCH_STARTS=()
    BATCH_UPDATES=()
  fi
done

# Collect any remaining jobs from the final batch
collect_batch
BATCH_PIDS=()

echo ""
if [ "$FAILED" -ne 0 ]; then
  echo "${#FAIL_FILES[@]} failed, $PASSED passed (${#TEST_FILES[@]} files)"
  exit 1
else
  echo "$PASSED passed (${#TEST_FILES[@]} files)"
fi
