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
  tests/test_audit_docs_guard.py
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
  tests/test_native_gate_helpers.py
  tests/test_cloudkit_code_coverage.py
  tests/test_cloudkit_entitlement_pairing.py
  tests/test_status_sinks_are_connected.py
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
# Every native test target is part of this gate, not a separate ritual: a test
# target nothing runs is a test target that has already stopped working.
#
# Decisions worth keeping:
#
#   * xcodebuild's exit status is read from the wrapper's status, never from the
#     tail of its log. A verdict taken from log text instead of from the process
#     that produced it is how this project previously reported a pass that was
#     not one.
#   * The build stays in Xcode's default DerivedData rather than a project-local
#     path. Building under ~/Documents puts the test host app bundle inside a
#     TCC-protected directory, and launching it there blocks on a system prompt
#     no unattended run can answer -- observed as an indefinite hang, twice,
#     against the same sources that pass in seconds from the default location.
#   * The legs are a list, not a scalar. Two targets read from one set of
#     `NATIVE_*` variables would report the last leg's counts as if they were
#     everything, and a leg that never ran would look exactly like two that
#     passed. Every leg reports its own `ran/declared` by name, and the unit
#     total is the length of this list.
#   * Both legs run under one lock. Several agents share this machine, this
#     DerivedData and this set of simulators; two pushes landing together are
#     enough to produce a boot failure on one of them. Waiting is cheaper than
#     a red leg on a commit that touched nothing native.
NATIVE_LEGS=(
  "native/ScarecrowMacTests|ScarecrowMac|platform=macOS,arch=arm64|300|qualified"
  "native/ScarecrowiOSTests|ScarecrowiOSTests|@ios-simulator|600|qualified"
)
# Fixed, not per-run: a lock under $$ would be a lock nobody else can contend
# for, which is a lock that does nothing.
NATIVE_LOCK="${TMPDIR:-/tmp}/scarecrow-native-xcodebuild.lock"
NATIVE_PASSED=0
NATIVE_SUMMARY=()
# shellcheck source=scripts/native_case_counts.sh
. "$ROOT/scripts/native_case_counts.sh"
# shellcheck source=scripts/native_ios.sh
. "$ROOT/scripts/native_ios.sh"

native_leg_failed() {
  echo "FAIL: $1"
  shift
  while [ "$#" -gt 0 ]; do
    echo "  $1"
    shift
  done
}

# A leg that produced no measurement still names itself in the summary.
#
# The failing paths below all `continue`, so they used to skip the
# `NATIVE_SUMMARY+=` at the bottom of the loop entirely -- and a leg missing
# from the summary line is spelled exactly like a leg that was never
# configured.  The `FAIL:` above it says otherwise, but the summary is the
# line that gets read, and it would have said "ScarecrowMacTests 11/11" on a
# run where the iOS leg measured nothing at all.
#
# "not measured" and not "0/0": a count of zero is a result, and this is the
# absence of one.
native_leg_unmeasured() {
  NATIVE_SUMMARY+=("$(basename "$1") not measured")
  FAIL_FILES+=("$1")
  FAILED=1
}

if [ "$(uname -s)" = "Darwin" ] && command -v xcodebuild > /dev/null 2>&1; then
  for leg in "${NATIVE_LEGS[@]}"; do
    IFS='|' read -r leg_dir leg_scheme leg_dest leg_alarm leg_qualified <<< "$leg" || true
    leg_log="$TMPDIR_LOGS/$(basename "$leg_dir").log"
    leg_bundle=""
    if [ -n "$leg_qualified" ]; then
      leg_bundle="$TMPDIR_LOGS/$(basename "$leg_dir").xcresult"
      rm -rf "$leg_bundle"
    fi

    if [ "$leg_dest" = "@ios-simulator" ]; then
      leg_dest="$(native_ios_destination || true)"
      if [ -z "$leg_dest" ]; then
        # Not a skip. This project ships an iOS client; a machine with no iOS
        # simulator cannot verify it, and saying nothing would let the leg
        # disappear on exactly the machine that most needs it reported.
        native_leg_failed "$leg_dir" \
          "no available iOS simulator on this machine." \
          "Install an iOS runtime: Xcode > Settings > Components."
        native_leg_unmeasured "$leg_dir"
        continue
      fi
    fi

    leg_status=0
    python3 "$ROOT/scripts/exclusive.py" "$NATIVE_LOCK" "$leg_alarm" "$leg_alarm" \
      xcodebuild test \
      -project native/ScarecrowMac.xcodeproj \
      -scheme "$leg_scheme" \
      -destination "$leg_dest" \
      ${leg_bundle:+-resultBundlePath "$leg_bundle"} \
      -quiet > "$leg_log" 2>&1 || leg_status=$?

    if [ "$leg_status" -ne 0 ]; then
      # A no-verdict is not a test failure, and the three are distinguished so
      # nobody debugs a phantom in their own change.
      case "$leg_status" in
        75)
          native_leg_failed "$leg_dir" \
            "another gate run held the native lock for ${leg_alarm}s; nothing was measured." \
            "This is contention between concurrent pushes, not a failure in this change."
          ;;
        124)
          native_leg_failed "$leg_dir" \
            "still running after ${leg_alarm}s; nothing was measured."
          ;;
        *)
          if [ "$(native_unreadable_project "$leg_log")" -ne 0 ]; then
            native_leg_failed "$leg_dir" \
              "the Xcode project could not be read; nothing was measured." \
              "This is about this machine, not about this change."
          elif [ "$(native_ios_infrastructure_failure "$leg_log")" -ne 0 ]; then
            native_leg_failed "$leg_dir" \
              "the simulator could not be started; nothing was measured." \
              "This is about this machine, not about this change."
          else
            native_leg_failed "$leg_dir"
          fi
          tail -60 "$leg_log"
          ;;
      esac
      native_leg_unmeasured "$leg_dir"
      continue
    fi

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
    leg_cases=$(native_ran_cases "$leg_log")
    leg_declared=$(native_declared_cases "$ROOT/$leg_dir")
    if [ "$(native_uses_swift_testing "$ROOT/$leg_dir")" -ne 0 ]; then
      native_leg_failed "$leg_dir" \
        "uses swift-testing's @Test; this gate counts XCTest only." \
        "Both counters are blind to @Test, so they would agree while the new" \
        "cases went unmeasured. Teach scripts/native_case_counts.sh to read" \
        "swift-testing output before adding @Test cases here."
      FAIL_FILES+=("$leg_dir")
      FAILED=1
    elif [ "${leg_cases:-0}" -eq 0 ]; then
      native_leg_failed "$leg_dir" "xcodebuild exited 0 but ran no tests."
      tail -60 "$leg_log"
      FAIL_FILES+=("$leg_dir")
      FAILED=1
    elif [ "$leg_cases" -ne "$leg_declared" ]; then
      native_leg_failed "$leg_dir" \
        "declares $leg_declared cases, ran $leg_cases." \
        "A source file present on disk but absent from the target's Compile" \
        "Sources build phase is the usual cause."
      grep -E "^Test (case|suite) '" "$leg_log" || true
      FAIL_FILES+=("$leg_dir")
      FAILED=1
    # Equal totals are not the same as the same cases. One class running twice
    # while another never runs at all leaves both counts intact, and the counters
    # above cannot see it. This compares the `Class.method` sets and names what
    # is missing.
    elif [ -n "$leg_bundle" ] \
        && ! python3 "$ROOT/scripts/native_declared_vs_ran.py" "$ROOT/$leg_dir" "$leg_bundle"; then
      native_leg_failed "$leg_dir" "the cases that ran are not the cases declared."
      FAIL_FILES+=("$leg_dir")
      FAILED=1
    else
      NATIVE_PASSED=$((NATIVE_PASSED + 1))
    fi
    NATIVE_SUMMARY+=("$(basename "$leg_dir") ${leg_cases:-0}/${leg_declared:-0}")
  done
else
  # Not a silent skip. These targets are macOS-hosted and this project is a
  # macOS project; a missing toolchain is a broken gate, not an exemption.
  for leg in "${NATIVE_LEGS[@]}"; do
    IFS='|' read -r leg_dir _ _ _ _ <<< "$leg" || true
    native_leg_failed "$leg_dir" "xcodebuild unavailable."
    native_leg_unmeasured "$leg_dir"
  done
fi

# Deliberately outside the leg loop and not gated on xcodebuild.  Every counter
# above counts *tests*, and none of them can see a subject that was never
# compiled into the test target: no test file can name the type, so none
# declares a case about it, so declared and ran agree at a smaller number that
# looks like the right one.  Running this inside the chain would make a static
# fact conditional on a dynamic run, and the leg failing for any other reason
# would hide it.
# A list for the same reason `NATIVE_LEGS` is one: the unit total has to be the
# length of what actually runs.  A written-down `+ 1` keeps printing a unit's
# worth of credit after the check stops being invoked, which is the shape
# `test_the_unit_total_counts_the_legs_rather_than_a_written_down_number`
# exists to refuse.  Fields: sources-dir|pbxproj|sources-phase-id.
# The Mac entry points at the *app* target (A7...01), not ScarecrowMacTests.
# That is not a copy-paste slip: ScarecrowMacTests sets BUNDLE_LOADER/TEST_HOST
# and reaches its subjects through `@testable import ScarecrowMac`, so its own
# Sources phase holds test files only and pointing this at it would report all
# three Mac subjects as missing while they are correctly configured. The iOS
# test target has no host and must compile its subjects in. Same hazard, two
# topologies -- see the checker's module docstring before harmonising these.
SUBJECT_TARGET_CHECKS=(
  "native/ScarecrowiOS|native/ScarecrowMac.xcodeproj/project.pbxproj|A70000000000000000000007"
  "native/ScarecrowCore|native/ScarecrowMac.xcodeproj/project.pbxproj|A70000000000000000000001"
)
STATIC_PASSED=0
for check in "${SUBJECT_TARGET_CHECKS[@]}"; do
  IFS='|' read -r check_dir check_proj check_phase <<< "$check" || true
  if python3 "$ROOT/scripts/native_subject_in_test_target.py" \
      "$ROOT/$check_dir" "$ROOT/$check_proj" "$check_phase"; then
    STATIC_PASSED=$((STATIC_PASSED + 1))
  else
    echo "FAIL $check_dir: a source is not compiled into its test target."
    FAIL_FILES+=("$check_dir")
    FAILED=1
  fi
done

# --- Built-product checks ---
# Everything above this line reads sources, project settings or fakes, and that
# gap has cost this project twice under a green suite. Both times a build
# setting was present and correct and never reached the binary:
# `INFOPLIST_KEY_UIBackgroundModes` (Xcode drops unrecognised INFOPLIST_KEY_
# names silently) and `CODE_SIGNING_ALLOWED = NO` (entitlements are applied at
# signing time, so an unsigned app carries none). Neither is findable by
# reading project.pbxproj. The only witness is the product.
#
# Under the same lock as the legs: this runs xcodebuild, and the comment on
# NATIVE_LOCK applies unchanged -- several agents share this machine.
#
# Not gated on `qualified` and not a leg, because it counts no tests. It is a
# list for the same reason NATIVE_LEGS is one; see
# `test_the_unit_total_counts_the_legs_rather_than_a_written_down_number`.
# Fields: script|lock-wait-and-run-seconds.
BUILT_PRODUCT_CHECKS=(
  "scripts/check_built_ios_app.py|420"
)
BUILT_PASSED=0
for check in "${BUILT_PRODUCT_CHECKS[@]}"; do
  IFS='|' read -r check_script check_alarm <<< "$check" || true
  # An `else` rather than a `continue`, and deliberately so:
  # `test_no_leg_leaves_the_loop_without_naming_itself` scans *every* `continue`
  # in this file and requires the line above it to be
  # `native_leg_unmeasured "$leg_dir"`. That is the right rule inside the leg
  # loop and has no meaning here, but the scan is file-wide, so a `continue` in
  # this loop fails that test with a message about legs. Restructuring costs
  # nothing; widening a peer's invariant to accommodate this loop would cost
  # the invariant.
  if [ "$(uname -s)" != "Darwin" ] || ! command -v xcodebuild > /dev/null 2>&1; then
    # Not a skip, for the same reason the iOS leg does not skip: a machine that
    # cannot build the app is exactly the machine whose silence is worthless.
    echo "FAIL $check_script: xcodebuild unavailable; the built product was never inspected."
    FAIL_FILES+=("$check_script")
    FAILED=1
  else
    check_status=0
    python3 "$ROOT/scripts/exclusive.py" "$NATIVE_LOCK" "$check_alarm" "$check_alarm" \
      python3 "$ROOT/$check_script" || check_status=$?
    case "$check_status" in
      0)
        BUILT_PASSED=$((BUILT_PASSED + 1))
        ;;
      75)
        echo "FAIL $check_script: another gate run held the native lock for ${check_alarm}s; nothing was inspected."
        echo "  This is contention between concurrent pushes, not a failure in this change."
        FAIL_FILES+=("$check_script")
        FAILED=1
        ;;
      124)
        echo "FAIL $check_script: still running after ${check_alarm}s; nothing was inspected."
        FAIL_FILES+=("$check_script")
        FAILED=1
        ;;
      *)
        # The checker prints its own diagnosis; this only records the verdict.
        FAIL_FILES+=("$check_script")
        FAILED=1
        ;;
    esac
  fi
done

rm -rf "$TMPDIR_LOGS"

echo ""
TOTAL_PASSED=$((PASSED + NATIVE_PASSED + STATIC_PASSED + BUILT_PASSED))
# In the denominator, not reported beside it: a check whose result is outside
# the totals is one the summary line reads as clean.
TOTAL_UNITS=$(( ${#TEST_FILES[@]} + ${#NATIVE_LEGS[@]} + ${#SUBJECT_TARGET_CHECKS[@]} + ${#BUILT_PRODUCT_CHECKS[@]} ))
NATIVE_NAMES=$(printf ', %s' "${NATIVE_SUMMARY[@]:-none run}")
if [ "$FAILED" -ne 0 ]; then
  echo "${#FAIL_FILES[@]} failed, $TOTAL_PASSED passed of $TOTAL_UNITS units${NATIVE_NAMES}"
  exit 1
else
  echo "$TOTAL_PASSED passed ($TOTAL_UNITS units: ${#TEST_FILES[@]} files${NATIVE_NAMES})"
fi
