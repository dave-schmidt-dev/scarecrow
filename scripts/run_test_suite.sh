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
BATCH_PIDS=()

terminate_test_groups() {
  local pid deadline
  local -a remaining=()

  if [ "${#BATCH_PIDS[@]}" -gt 0 ]; then
    for pid in "${BATCH_PIDS[@]:-}"; do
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
    for pid in "${BATCH_PIDS[@]:-}"; do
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

# --- Run all test files in parallel ---
TEST_FILES=(
  tests/test_recording_document_compatibility.py
  tests/test_participant_metadata.py
  tests/test_mac_design_hygiene.py
  tests/test_summary_requests.py
  tests/test_summary_versions.py
  tests/test_summary_admission_retry.py
  tests/test_summary_version_exports.py
    tests/test_component_job_snapshots.py
  tests/test_component_assets.py
  tests/test_component_settings.py
  tests/test_pipeline_qualification_metrics.py
  tests/test_pipeline_qualification_identity_echo.py
  tests/test_pipeline_qualification_replay.py
  tests/test_gpu_observed_schema.py
  tests/test_pipeline_qualification_overlap.py
  tests/test_pipeline_qualification_wire_smoke.py
  tests/test_pipeline_qualification_schedule.py
  tests/test_librispeech_mix_corpus.py
  tests/test_speaker_library_legacy_writer.py
  tests/test_speaker_identity_migration.py
  tests/test_capture_controls.py
  tests/test_capture_poll_resilience.py
  tests/test_capture_routing_availability.py
  tests/test_capture_all_baseline_restore.py
  tests/test_capture_test_readiness.py
  tests/test_capture_routing_liveness.py
  tests/test_capture_callback_controls.py
  tests/test_archive_spans.py
  tests/test_atomic_io.py
  tests/test_capture_compatibility.py
  tests/test_capture_preferences.py
  tests/test_component_readiness.py
  tests/test_native_runtime_components.py
  tests/test_native_production_components.py
  tests/test_mac_installer.py
  tests/test_mac_installer_guards.py
  tests/test_check_versions.py
  tests/test_packaging_paths.py
  tests/test_build_install_mac_app.py
  tests/test_native_publication_gate_contract.py
  tests/test_native_mac_ui_recordings_evidence.py
  tests/test_native_mac_ui_release_remediation.py
  tests/test_ui_gate_launchservices.py
  tests/test_native_defaults_guard.py
  tests/test_native_mvp_gate_cache.py
  tests/test_native_mvp_contract_sharing_nearby_and_logging.py
  tests/test_native_mvp_contract_assets.py
  tests/test_native_mvp_contract_ios.py
  tests/test_native_mvp_contract_mac_and_audio_tap.py
  tests/test_native_mvp_contract_adaptive_shell.py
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
  tests/test_native_terminal_retention.py
  tests/test_native_system_terminal_retention.py
  tests/test_native_hardware_open_admission.py
  tests/test_native_partial_startup.py
  tests/test_runtime_protocol.py
  tests/test_decision_runtime.py
  tests/test_runtime_module_boundaries.py
  tests/test_capture_factories.py
  tests/test_capture_slot_inventory.py
  tests/test_decomposition_boundaries.py
  tests/test_python_source.py
  tests/test_invariant_coverage.py
  tests/test_mac_capture_layout_contract.py
  tests/test_mac_process_steps_panel_contract.py
  tests/test_mac_annotation_contract.py
  tests/test_participants_rows_contract.py
  tests/test_recording_library_ui_contract.py
  tests/test_mac_permission_settings_contract.py
  tests/test_native_runtime_liveness.py
  tests/test_native_runtime_raw_recovery.py
  tests/test_hw_mic_recovery_reliability.py
  tests/test_native_runtime_dead_aec.py
  tests/test_native_runtime_rotation_pause_commit.py
  tests/test_native_runtime_annotations.py
  tests/test_native_runtime_lifecycle_decisions.py
  tests/test_native_runtime_processing_control.py
  tests/test_native_runtime_recovery.py
  tests/test_wav_salvage.py
  tests/test_native_runtime_mute_switch.py
  tests/test_native_runtime_input_switch.py
  tests/test_native_runtime_rotation_boundary.py
  tests/test_native_runtime_stop_metrics.py
  tests/test_native_runtime_postprocessing.py
  tests/test_native_runtime_recall.py
  tests/test_native_runtime_response_status.py
  tests/test_native_runtime_terminal_latch.py
  tests/test_native_bridge_close_and_teardown.py
  tests/test_native_bridge_protocol_framing.py
  tests/test_native_bridge_capability_contract.py
  tests/test_native_bridge_golden_frames.py
  tests/test_voice_clip_transport.py
  tests/test_voice_excerpt_audio.py
  tests/test_voice_inference_worker.py
  tests/test_voice_inference_worker_protocol.py
  tests/test_voice_inference_command_liveness.py
  tests/test_voice_excerpt_embeddings.py
  tests/test_voice_reference_store.py
  tests/test_voice_management.py
  tests/test_mac_voices_settings_sibling.py
  tests/test_native_bridge_stop_ordering_heartbeat.py
  tests/test_native_inv3_responsiveness.py
  tests/test_native_bridge_meter_backlog_postprocessing.py
  tests/test_native_bridge_processing_backlog.py
  tests/test_native_bridge_relaunch_handshake.py
  tests/test_native_bridge_transport_guards.py
  tests/test_native_bridge_hygiene_and_logging.py
  tests/test_native_bridge_live_speaker_op.py
  tests/test_native_bridge_live_speaker_deltas.py
  tests/test_native_bridge_live_speaker_source_deltas.py
  tests/test_mac_tui_parity_contract.py
  tests/test_mac_tui_parity_receipt.py
  tests/test_hooks_headless_contract.py
  tests/test_trash_tombstones.py
  tests/test_recording_document.py
  tests/test_ios_mac_saved_recording.py
  tests/test_recording_voice_assignments.py
  tests/test_recording_voice_deltas.py
  tests/test_recording_effective_snapshot.py
  tests/test_recording_trash_admission.py
  tests/test_recording_trash_inv5.py
  tests/test_recording_export.py
  tests/test_recording_export_storage.py
  tests/test_recording_export_subtitles.py
  tests/test_report_templates.py
  tests/test_report_jobs.py
  tests/test_recording_autoname.py
  tests/test_live_speaker_publication.py
  tests/test_speaker_assignment_consumers.py
  tests/test_legacy_speaker_membership.py
  tests/test_recording_projection_parity.py
  tests/test_recording_snapshot_api.py
  tests/test_recording_document_rollback.py
  tests/test_recording_document_regressions.py
  tests/test_recording_revision_capacity.py
  tests/test_recording_document_live.py
  tests/test_transcript_projection.py
  tests/test_live_projection_index.py
  tests/test_live_source_entries.py
  tests/test_live_correction_rename.py
  tests/test_native_runtime_recording_documents.py
  tests/test_native_runtime_live_publication.py
  tests/test_app.py
  tests/test_jsonl_schema.py
  tests/test_meeting_types.py
  tests/test_mic_speaker_defaults.py
  tests/test_recorder_lifecycle.py
  tests/test_recorder_silence_drain.py
  tests/test_recorder_writer_resilience.py
  tests/test_recorder_batch_buffer.py
  tests/test_recorder_durable_close.py
  tests/test_recorder_restart_stream.py
  tests/test_repo_policy.py
  tests/test_check_file_size.py
  tests/test_no_stray_build_artifacts.py
  tests/test_xcodebuild_derived_data_policy.py
  tests/test_sensitive_content.py
  tests/test_restart_phase_hook.py
  tests/test_session_creation.py
  tests/test_session_compression.py
  tests/test_session_active_marker.py
  tests/test_session_resolve_audio_path.py
  tests/test_marker_liveness.py
  tests/test_setup.py
  tests/test_startup_imports_and_env.py
  tests/test_third_party_telemetry.py
  tests/test_tui_retirement.py
  tests/test_startup_main_wiring.py
  tests/test_startup_transcriber_review.py
  tests/test_startup_logging_detection.py
  tests/test_suite_runner.py
  tests/test_summarizer_discovery.py
  tests/test_summarizer_prompt.py
  tests/test_summarizer_generation.py
  tests/test_summary_output_check.py
  tests/test_summary_prompt_precedence.py
  tests/test_summary_version_stats.py
  tests/test_summary_storage_dedupe.py
  tests/test_summary_pdf_switch.py
  tests/test_summarizer_backend.py
  tests/test_summarizer_targeted_edit.py
  tests/test_summarizer_segments.py
  tests/test_summary_review.py
  tests/test_legacy_summary_compatibility.py
  tests/test_legacy_summary_producers.py
  tests/test_task_review.py
  tests/test_task_review_no_tasks.py
  tests/test_followup_time.py
  tests/test_entity_reconcile.py
  tests/test_processing_steps.py
  tests/test_diarization_failure_retry.py
  tests/test_sys_audio.py
  tests/test_system_audio_terminal_integrity.py
  tests/test_system_routing_boundary.py
  tests/test_audio_tap.py
  tests/test_pipeline.py
  tests/test_session_pipeline_sequencing.py
  tests/test_session_pipeline_parity.py
  tests/test_session_pipeline_segments.py
  tests/test_segments.py
  tests/test_transcriber.py
  tests/test_transcript_words.py
  tests/test_batching.py
  tests/test_capture_submit_metric.py
  tests/test_mic_drain_instrumentation.py
  tests/test_batch_policy.py
  tests/test_batch_jobs.py
  tests/test_batch_terminal_integrity.py
  tests/test_stt_gap_sidecar.py
  tests/test_devices.py
  tests/test_capture.py
  tests/test_audio_plane.py
  tests/test_stt_backend.py
  tests/test_app_infobar.py
  tests/test_app_notes_submission.py
  tests/test_app_notes_counts_display.py
  tests/test_app_notes_speakers_rename.py
  tests/test_app_notes_label.py
  tests/test_app_notes_bare_sp.py
  tests/test_app_shutdown_dispatch.py
  tests/test_app_shutdown_flush_finalize.py
  tests/test_app_shutdown_circuit_flush.py
  tests/test_app_shutdown_post_exit.py
  tests/test_app_shutdown_discard_quit.py
  tests/test_app_pending_batch_marker.py
  tests/test_app_interrupted_sessions.py
  tests/test_native_interrupted_session_recovery.py
  tests/test_aec_warmup_analyzer.py
  tests/test_analyze_capture_quality.py
  tests/test_log_format.py
  tests/test_logs_merge.py
  tests/test_device_switch_analyzer.py
  tests/test_shutdown_steps.py
  tests/test_app_rotation_guard.py
  tests/test_app_segment_rotation.py
  tests/test_app_recording_lifecycle.py
  tests/test_app_recording_ui_state.py
  tests/test_app_recording_preflight.py
  tests/test_app_recording_pause_resume.py
  tests/test_app_recording_rotation.py
  tests/test_app_pause_resume.py
  tests/test_app_vad_events.py
  tests/test_app_echo_ordering.py
  tests/test_app_sys_audio.py
  tests/test_app_mute_controls.py
  tests/test_app_sys_vad.py
  tests/test_app_context_menu.py
  tests/test_diarizer_notes_and_paths.py
  tests/test_diarizer_label_events.py
  tests/test_diarizer_label_provenance.py
  tests/test_diarizer_channel_cleanup.py
  tests/test_diarizer_embeddings.py
  tests/test_diarizer_load_pipeline.py
  tests/test_diarizer_waveform_input.py
  tests/test_speaker_bootstrap_rename_failure.py
  tests/test_replay_test_segment.py
  tests/test_report.py
  tests/test_report_selected_summary.py
  tests/test_config.py
  tests/test_tap_routing.py
  tests/test_tap_routing_owner.py
  tests/test_tap_readback_diagnostics.py
  tests/test_audio_app_inventory.py
  tests/test_app_audio_qualification.py
  tests/test_app_audio_recorder_host.py
  tests/test_routing_activation.py
  tests/test_inv9_single_tap.py
  tests/test_aec_mic_selection.py
  tests/test_capture_visibility.py
  tests/test_capture_topology_poll.py
  tests/test_audio_util.py
  tests/test_chunk_buffer.py
  tests/test_source_span_buffer.py
  tests/test_turn_sample_clock.py
  tests/test_batch_turn_clock.py
  tests/test_live_producer_wiring.py
  tests/test_live_diarization_ipc.py
  tests/test_live_diarization_worker.py
  tests/test_poststop_reconciliation.py
  tests/test_source_clock_feed.py
  tests/test_aec_capture_lifecycle.py
  tests/test_aec_terminal_integrity.py
  tests/test_aec_capture_stream.py
  tests/test_aec_capture_corpus_hook.py
  tests/test_aec_capture_engine.py
  tests/test_mic_residual_echo_drain.py
  tests/test_aec_far_tee.py
  tests/test_sys_tee_rotation.py
  tests/test_aec_recovery_policy.py
  tests/test_app_aec_routing_stt_source.py
  tests/test_app_aec_routing_teardown_rebuild.py
  tests/test_app_aec_routing_identity_rotation.py
  tests/test_app_aec_routing_recovery_tiers.py
  tests/test_app_aec_routing_recovery_grace_periods.py
  tests/test_app_aec_routing_recovery_logging.py
  tests/test_app_aec_routing_fast_detect.py
  tests/test_app_aec_start_stamp.py
  tests/test_app_warmup_threshold.py
  tests/test_app_rebuild_generation.py
  tests/test_app_discard_teardown.py
  tests/test_coreaudio_helpers.py
  tests/test_html_report_core.py
  tests/test_html_report_flags.py
  tests/test_html_report_print_mode.py
  tests/test_footer_marker.py
  tests/test_speaker_review_prompt_basics.py
  tests/test_speaker_review_library_prefill.py
  tests/test_speaker_review_admit_provenance.py
  tests/test_speaker_review_live_multi_segment.py
  tests/test_speaker_review_decisions.py
  tests/test_pdf_report.py
  tests/test_speaker_library_persistence.py
  tests/test_speaker_library_matching.py
  tests/test_speaker_library_management.py
  tests/test_speaker_library_validation.py
  tests/test_speaker_library_concurrency.py
  tests/test_speaker_bootstrap_discovery.py
  tests/test_speaker_bootstrap_artifacts.py
  tests/test_speaker_bootstrap_precompute_mocked.py
  tests/test_speaker_bootstrap_precompute_basic.py
  tests/test_speaker_bootstrap_label_loop.py
  tests/test_speaker_bootstrap_calibration.py
  tests/test_speaker_bootstrap_management.py
  tests/test_speaker_recall.py
  tests/test_cleanup.py
  tests/test_tcc_spike_harness.py
  tests/test_functional_transcription.py
  tests/test_native_pipeline_harness.py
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
  tests/test_summary_pipeline_consumers.py
  tests/test_summary_projection.py
  tests/test_native_summary_versions.py
  tests/test_archive_component_jobs.py
  tests/test_archive_model_cancellation.py
  tests/test_summary_child_timeout.py
  tests/test_archive_job_path.py
  tests/test_summary_templates.py
  tests/test_summary_context_plan.py
  tests/test_summary_live_draft.py
  tests/test_summary_prompt_shape.py
  tests/test_summary_live_speaker_names.py
  tests/test_summary_roster.py
  tests/test_roster_corrections.py
  tests/test_summary_snapshot_paging.py
  tests/test_release_blockers.py
  tests/test_local_model_connections.py
  tests/test_service_summarizer.py
  tests/test_service_job_snapshots.py
  tests/test_service_endpoint_peer_auth.py
  tests/test_live_speaker_labels.py
  tests/test_live_speaker_roster.py
  tests/test_live_speaker_roster_runtime.py
  tests/test_live_speaker_roster_detection.py
  tests/test_live_speaker_roster_corrections.py
  tests/test_live_speaker_reply_split.py
  tests/test_live_speaker_roster_placeholders.py
  tests/test_live_speaker_split.py
  tests/test_live_speaker_detection.py
  tests/test_live_speaker_resilience.py
  tests/test_live_speaker_changes.py
  tests/test_live_speaker_provisional.py
  tests/test_live_speaker_authority.py
  tests/test_live_speaker_naming.py
  tests/test_live_speaker_fold_carry.py
  tests/test_live_speaker_journal_reads.py
  tests/test_live_speaker_journal_view.py
  tests/test_live_speaker_backfill_batch.py
  tests/test_live_summary.py
  tests/test_live_summary_append.py
  tests/test_live_summary_activity.py
  tests/test_live_summary_stop_lock.py
  tests/test_live_summary_child.py
  tests/test_live_summary_grammar.py
  tests/test_host_tested_versions.py
  tests/test_live_summary_label_names.py
  tests/test_live_summary_requests.py
  tests/test_live_summary_pass_a_stale.py
  tests/test_meeting_type_summary_policy.py
  tests/test_live_summary_speaker_prefix.py
  tests/test_live_summary_structural_scope.py
  tests/test_live_summary_annotations.py
  tests/test_live_transcript_projection.py
  tests/test_live_transcript_format.py
  tests/test_native_runtime_live_summary.py
  tests/test_live_summary_transport.py
  tests/test_native_runtime_live_speakers.py
)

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
      echo "Invalid SCARECROW_TEST_FILES: unregistered file '$f_trimmed'" >&2
      exit 2
    fi
    selected_files+=("$f_trimmed")
  done
  TEST_FILES=("${selected_files[@]}")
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

PASSED=0
FAIL_FILES=()

# Arrays to track the current batch of running jobs
BATCH_PIDS=()
BATCH_FILES=()
BATCH_LOGS=()
BATCH_STARTS=()
BATCH_UPDATES=()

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
  local pid="${BATCH_PIDS[$idx]}"
  local f="${BATCH_FILES[$idx]}"
  local logfile="${BATCH_LOGS[$idx]}"
  local started="${BATCH_STARTS[$idx]}"

  local elapsed rc=""
  elapsed=$((SECONDS - started))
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
  BATCH_STARTS+=("$SECONDS")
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
