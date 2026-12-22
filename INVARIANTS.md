# Invariants — scarecrow

> System contract. The harvest tool reads `area:` globs to map HISTORY bug entries
> to invariants. Per-project convention: HISTORY bug entries that touch an invariant
> area SHOULD cite it as `inv: INV-<id>` alongside the required `| files:` list.
>
> These are the foundational contracts whose violation is a serious regression —
> derived from the recurring failure classes in the 2026-06-30 and 2026-07-01
> whole-project reviews (recording-integrity data loss, UI-thread freezes,
> failure-path leaks, silent failures). They are NOT any single plan's feature
> requirements. They hold across every future change.
>
> Native ownership and lease enforcement is bounded in `docs/capture-lifecycle-owner-contract.md`. The Phase 3
> admission substrate is implemented in `scarecrow/capture_lifecycle.py` and
> `scarecrow/capture_executor/`. Hardware and attended acceptance remain
> separate gates.

### INV-1 — A recording's audio file is never read (compressed, summarized, diarized) until its writer thread has flushed and durably closed it; an unclean close marks the segment incomplete, never silently truncated.
area: ["scarecrow/recorder.py", "scarecrow/sys_audio.py", "scarecrow/__main__.py", "scarecrow/segments.py", "scarecrow/capture.py", "scarecrow/capture_executor.py", "scarecrow/capture_executor/**", "scarecrow/capture_lifecycle.py", "scarecrow/native_runtime.py", "scarecrow/native_runtime/**", "scarecrow/native_bridge.py", "scarecrow/native_bridge/**", "scarecrow/pipeline.py"]
gate_test: tests/test_recorder_durable_close.py::test_durable_close_before_downstream_read; tests/test_shutdown_steps.py::test_stop_waits_for_pause_drain_before_closing_sources
threshold: 3
rationale: Prevents the critical writer-close race: the tail of a recording being cut or a partial WAV compressed because a consumer read the file before the writer finished (2026-07-01 CR-1, recorder.py:389). Raw-archive consumers also require the durable asset registry and immutable turn/source-digest map: only exact writer-acknowledged frame intervals in the recorded rate/layout/context are usable. Missing metadata, stale epochs, failed close/conversion and incomplete assets remain unavailable. Legacy filenames or elapsed time cannot supply producer provenance. Policy changes append a fresh context to the existing paired system asset, not a sys-only segment or a cleaned-mic substitute.

### INV-2 — Each capture's SoundFile handle is owned and closed by exactly one thread; no other thread ever closes it.
area: ["scarecrow/recorder.py", "scarecrow/sys_audio.py"]
gate_test: tests/test_recorder_durable_close.py::test_soundfile_closed_once_by_writer
threshold: 3
rationale: Prevents concurrent access / double-close of the non-thread-safe libsndfile handle when the caller closes while the writer may still be writing (the root of the critical corruption finding). Native qualification also exercises actual mic/system writer close errors in `tests/test_native_pipeline_harness.py::test_actual_writer_close_failure_retains_incomplete_evidence`, requiring writer-thread ownership, failed durable-close state and retained `.incomplete` markers.

### INV-3 — Native capture teardown runs outside Swift MainActor; bridge lifecycle waits are finite and an in-flight Stop leaves the reader responsive.
area: ["native/ScarecrowMac/ScarecrowBridgeClient.swift", "native/ScarecrowMac/ViewModels/**", "scarecrow/native_bridge/**", "scarecrow/native_runtime/**", "scarecrow/recorder.py", "scarecrow/sys_audio.py", "scarecrow/batching.py", "scarecrow/capture_factories.py", "scarecrow/capture_lifecycle.py", "scarecrow/capture_executor/**", "scarecrow/capture_resources.py"]
gate_test: tests/test_native_inv3_responsiveness.py::test_actual_teardown_keeps_bridge_responsive_and_failure_closes_once
threshold: 3
rationale: The native client awaits command responses while Swift MainActor can advance. The Python lifecycle worker owns actual source teardown; synchronous compatibility dispatch has a finite 32-second wait over a 30-second admission deadline. While Stop is held at an external source-close boundary, the actual bridge reader answers heartbeats and returns correlated busy/status responses. Failed closure remains visible, retains the exact graph/session marker and replays without another source-close attempt. `native/ScarecrowMacTests/ScarecrowCaptureControlsTests.swift::testINV3HeldRealStopResponseLeavesMainActorResponsiveAndFailureVisible` exercises the actual client, response reader/parser/awaiter and VM with a held synthetic response. Existing bridge Stop-ordering/heartbeat and close/teardown suites retain their protocol and endpoint ownership proofs. The original migration plan intentionally rebinds this gate to native capture now. The Textual application is retired; its CLI now exits before capture setup, and the retained safety tests exercise native/shared owners. This qualification uses synthetic software boundaries and does not establish physical hardware responsiveness. Terminal command identity stays separate from resource teardown: a terminal request replays only an equivalent terminal command, so after Stop a Shutdown still shuts down while Discard answers its own command with an INVALID_STATE response, and an irreversible close is never repeated. Gate regressions: `tests/test_native_runtime_terminal_latch.py` and `tests/test_native_bridge_close_and_teardown.py`.

### INV-4 — A failed `start()` releases every resource it opened before returning, and a single-item failure never destroys another item's already-good output.
area: ["scarecrow/recorder.py", "scarecrow/sys_audio.py", "scarecrow/diarizer.py", "scarecrow/diarizer/**", "scarecrow/devices.py", "scarecrow/devices/**", "scarecrow/capture.py", "scarecrow/capture_factories.py", "scarecrow/capture_lifecycle.py", "scarecrow/capture_executor.py", "scarecrow/capture_executor/**", "scarecrow/capture_resources.py", "scarecrow/aec_capture.py", "scarecrow/aec_capture/**"]
gate_test: tests/test_recorder_durable_close.py::test_failed_start_releases_resources
threshold: 3
rationale: Prevents fd/thread leaks on a failed device open, and prevents a broad `except` from wiping already-completed segments' sidecars (RC3 + RC5).

### INV-5 — No tool or script moves, renames, or deletes a session directory while it has a live `.active` marker (the original owner process, identified by PID plus recorded process start time). An existing marker that cannot be read is treated as live (fail-safe). A native import remains protected through post-processing and the named `awaiting-decision` phase; only resolution of every durable decision or an explicit user archive clears ownership.
area: ["scripts/cleanup.py", "scripts/report.py", "scarecrow/session.py", "scarecrow/session/**", "scarecrow/trash_tombstones.py", "scarecrow/native_runtime.py", "scarecrow/native_runtime/**", "scarecrow/native_bridge.py", "scarecrow/native_bridge/**", "scarecrow/capture_executor.py", "scarecrow/capture_executor/**", "scarecrow/capture_lifecycle.py", "scarecrow/pipeline.py"]
gate_test: tests/test_cleanup.py::test_live_session_never_discarded; tests/test_native_interrupted_session_recovery.py::test_legacy_phase_surfaces_without_adoption_or_pipeline; tests/test_native_interrupted_session_recovery.py::test_explicit_legacy_reprocess_queues_only_selected_session; tests/test_native_interrupted_session_recovery.py::test_explicit_legacy_reprocess_refuses_without_original_mutation; tests/test_native_interrupted_session_recovery.py::test_explicit_legacy_reprocess_thread_start_failure_restores_original; tests/test_native_interrupted_session_recovery.py::test_explicit_legacy_reprocess_failure_retains_owned_marker; tests/test_native_interrupted_session_recovery.py::test_explicit_legacy_reprocess_runs_actual_qualified_pipeline; tests/test_native_interrupted_session_recovery.py::test_explicit_legacy_expired_validation_cannot_claim_marker; tests/test_native_interrupted_session_recovery.py::test_explicit_legacy_sparse_segment_refused_without_suffix_allocation; tests/test_native_runtime_recovery.py::test_explicit_legacy_reprocess_requires_exact_intent_and_digest; tests/test_audio_import_postprocessing.py::test_hold_while_worker_owns_session_stops_at_boundary
threshold: 3
rationale: Prevents cleanup from moving an in-progress recording or unresolved imported session out from under its owner, corrupting/losing work or silently skipping required speaker, summary, or task decisions. PID-only checks are not enough: a reused PID must not protect a crashed session, and a wall-clock step must not make a still-running owner look reclaimable. Unreadable markers fail safe toward protection rather than cleanup. Native discovery preserves legacy phase bytes and ownership and never automatically adopts or resumes legacy work. Explicitly confirmed Reprocess may claim only the selected validated stale legacy session under lifecycle admission after verifying the expected marker digest, safe readable source artifacts and absence of live or protected ownership. It starts fresh processing without replaying old pending decisions. Failed admission preserves original bytes; failures after admission retain owned recovery evidence. A published audio-file import keeps its original transcript and processing marker across an explicit hold. Resume reattaches the same recording and replays pending decisions. Interrupted recovery accepts a capture layout only when the union of microphone and system-audio segments is contiguous from segment 1. A missing channel file is allowed only when the archive registry records its failed start, or when no registry exists, in which case recovery shows a warning naming the missing segments. A registered failed-start stub is treated as never produced by compaction, cleanup and legacy reprocessing alike (`scarecrow/session/audio_layout.py`). A held phone import is released only by explicit Resume on the Mac, verified at the final locked transition. A failed private file import retains its audio and requires an admitted Resume, including after relaunch; recovery checks its receipt before transcription. File-import polling adopts only verified public recordings. Private receipt recovery and fresh publication use the guarded commit, and file and phone receipts remain distinct. Covered by tests/test_audio_import_runtime.py, tests/test_audio_import_workflow.py and tests/test_phone_import_admission.py.

### INV-6 — Dropped audio frames, transcript/recording write failures, and dead capture streams are always surfaced to the user, never silently swallowed.
area: ["scarecrow/recorder.py", "scarecrow/sys_audio.py", "scarecrow/session.py", "scarecrow/session/**", "scarecrow/audio_tap.py", "scarecrow/transcriber.py", "scarecrow/batching.py", "scarecrow/batch_policy/**", "scarecrow/audio_util.py", "scarecrow/devices.py", "scarecrow/devices/**", "scarecrow/aec_capture.py", "scarecrow/aec_capture/**"]
gate_test: tests/test_quiet_system_speech.py; tests/test_batch_policy.py; tests/test_sys_audio.py::test_sys_write_failure_is_surfaced; tests/test_stt_backend.py::test_daemon_stt_failure_is_surfaced; tests/test_native_interrupted_session_recovery.py::test_legacy_phase_surfaces_without_adoption_or_pipeline; tests/test_real_route_chain.py::test_filter_failure_fences_system_audio_and_never_applies_all
threshold: 3
rationale: Prevents silent data loss the user only discovers later — sys-audio frame drops, ongoing transcript-write failures, a dead Process Tap, a swallowed PortAudio re-init that breaks the mic (RC6), or a daemon-only STT failure vanishing instead of surfacing (M1: scarecrow's batch STT has no in-process fallback, so a daemon failure must reach the user, never be silently dropped). App-filter application or restoration failures fence system delivery and remain visible; they never silently become All-mode success. Saved selection, callback reservation and binding readback alone cannot establish applied state. Versioned publication requires the current admitted writer acknowledgement and matching owner revisions; older clients retain the unsupported routing projection. Synthetic and headless checks do not establish permissions, acoustic performance or owner acceptance. Routine system drains use one bounded noise-relative VAD owner and an energy-only snapshot seam. Device-refresh teardown retains the prior 0.010 boundary and ratio gate for valid energy metadata; malformed energy or gain fails closed. It never force-recovers continuous residual audio and retains the existing residual warning. Above-floor speech-gate rejections produce rate-limited status notices; ordinary silence stays quiet. Content-free counters distinguish gate acceptance from successful job admission. Synthetic fixtures and unlabeled replay measure admission, not recognition accuracy.

### INV-7 — Speaker identity is per-segment provenance: an ephemeral per-clustering `SPEAKER_xx` ordinal is never persisted as a durable cross-segment or cross-chunk identity.
area: ["scarecrow/speaker_review.py", "scarecrow/speaker_bootstrap.py", "scarecrow/speaker_bootstrap/**", "scarecrow/segments.py", "scarecrow/diarizer.py", "scarecrow/diarizer/**", "scarecrow/recording_speaker_splits.py", "scarecrow/recording_document_projection.py", "scarecrow/live_speaker_suggestions.py", "scarecrow/native_runtime/live_speaker_suggestion_ops.py", "scarecrow/speaker_review_splits.py", "scarecrow/recording_document_split_metadata.py", "scarecrow/live_speaker_changes.py"]
gate_test: tests/test_live_speaker_library_suggestions.py; tests/test_live_speaker_changes.py; tests/test_recording_speaker_splits.py; tests/test_speaker_review_live_multi_segment.py::test_live_multi_segment_review_no_name_swap; tests/test_recording_speaker_splits.py::test_mixed_cluster_exclusion_covers_bootstrap_calibration_and_rebuild
threshold: 3
rationale: pyannote renumbers SPEAKER_xx independently per clustering unit (segment, and any pre-chunk), so treating a bare label as a stable identity conflates unrelated speakers, producing wrong names in summaries and, worse, admitting a wrong-person embedding into the voice-fingerprint library (F9/F9b; Tasks 12 + 10b). Prevents the biometric-provenance corruption class. Added 2026-07-17 (Tier B plan, warp review CR-7).

Live speaker labels (Mac 0.4.0) keep this invariant: journal ids are opaque, session-scoped `ls:<n>` values and `SPEAKER_xx` is rejected; human `assign`, `label` and `merge` ops always take precedence over automatic `detect` ops; and live names reach the recording document only after the `.active` marker is released. Only human-confirmed names receive human-provenance overrides (INV-5, INV-11).

Mac saved-person merges group explicitly selected source identities. Aliases and
preferred names change future suggestions. The original reference evidence and
confirmed labels in older recordings remain attached to their sources. Undo after
relaunch must restore the original people without overwriting intervening edits.
The runtime journey is covered in `tests/test_saved_people_release_journey.py`.

A corrected passage can become a managed voice reference only when the user
links it to a saved person and the runtime verifies its recording, channel and
exact audio span. Validation uses separately identified held-out recordings.
Removing or forgetting library evidence preserves the original recording and
its confirmed transcript labels. Recoverable evidence stays outside matching.

Automatic mid-line splits require at least 3 seconds of PCM and valid, finite,
in-range, ordered, non-overlapping STT word spans. Invalid geometry abstains.
Human assignments and split/unsplit decisions retain precedence. Turns at or
above the 30-second detection trim remain excluded until STT word times have a
verified offset matching the retained PCM tail.

A microphone default identity is separate configured attribution, frozen only for
new sessions in `session_start.mic_speaker_default_identity`. It is never a human
label, verified voiceprint, or implicit voice-library admission. Old sessions and
the legacy `mic_speaker_defaults` preference retain their original semantics.
Explicit participant choices and human corrections take precedence; configured
Mic attribution never supplies an automatic System identity. Live, saved, and
exported views must preserve that distinction, including after Undo.

New live journal writes cannot create duplicate normalized person names. Named
automatic evidence reuses an existing session identity. It cannot override a
human-separated voice, which instead remains unnamed when the name is taken.
Manual naming and Undo reject new collisions atomically. This is session name
resolution, not voiceprint merging or retrospective journal rewriting.

Saved-name suggestions in a live popover are read-only evidence: they use the
production voice library against the turn's current cluster (or provisional)
centroid, carry a bounded candidate list plus separate manual names, and bind
every reply to the recording, turn, source, cluster and library fingerprint.
Choosing one is a human per-turn assignment. It reuses a normalized current
session identity when one exists and otherwise names only that turn. It never
merges identities, enrolls an embedding, or rewrites the journal or library.
Ambiguous, missing or mismatched evidence leaves only manual choices visible
with a content-free reason. Before a saved-name action mutates anything, the
runtime checks the recording, turn, source, cluster and library fingerprint
again under the journal lock. A roster outsider is checked before its explicit
participant addition and checked again before assignment; if evidence changes
after the participant is added, that partial result stays visible and the turn
remains unassigned.

Saved two-person corrections retain source-bound ranges on immutable transcript
parents and persist a run/segment/source/cluster enrollment exclusion in version-4
feature metadata. Every bootstrap, calibration, rebuild and manual admission path
checks the exclusion; unreadable, conflicted and unsupported document state fails
closed. Derived parts keep parent citation ancestry and do not inherit unsliced
word timings or become separate voice evidence. Undo restores attribution but retains mixed-cluster exclusions, including after compaction. Failed after-Stop corrections show a guarded retry and cannot enroll the rejected centroid.

Live line splits (Mac 0.5.0) keep this invariant: a `split` op only divides one journal entry into session-scoped `<entry>~k` sub-entries, a human assign, unsplit or confirmed speaker on the parent always suppresses an automatic split, and split sub-entries are never published to the recording document. In roster mode, a voice-wide human bind protects only its picked seed entry; later automatically detected entries of that cluster remain eligible for automatic splitting. The live summary sidecar `<session>/live_summary.json` is a separate, replaceable preview: it never modifies transcript, audio or summary artifacts (INV-11), and post-stop summarization stays authoritative. Live summary append and context-rebase publication deduplicate within a section: exact matching spans the section after whitespace, sentence-initial formatting and one final period are normalized; near matching is limited to the latest 20 points and removes unquoted articles only when the following token has no uppercase letter. Unambiguous sentence-initial article capitalization is also accepted. Token order, other words, quotes, punctuation except a final period, signs and units remain significant; near matching does not run on non-ASCII text. Rebase retains the earliest matching row and its ID, including when an earlier rewritten row collides with a later untouched row. Legacy rows receive deterministic IDs before filtering and retained IDs survive rebase, reconnect and replay without changing stored text except for an explicit Context rewrite. Deduplication changes only the live sidecar; post-stop summary and citation bytes remain untouched. The post-stop summary may read that sidecar as a live notes draft (Mac 0.5.1); the draft is bound into the immutable summary admission and request messages, is never part of `input_digest`, and an admission without a draft is byte-identical to the same admission built without draft support. A run with several requests carries the draft only in its synthesis prompt (audit C11).

### INV-8 — The speaker library never persists non-finite numeric values (NaN/Infinity); `save()` validates and raises on any non-finite threshold or embedding component, and the mutators (`set_thresholds`, `admit`) reject non-finite input.
area: ["scarecrow/speaker_library.py", "scarecrow/speaker_library/**", "scarecrow/speaker_bootstrap.py", "scarecrow/speaker_bootstrap/**"]
gate_test: tests/test_speaker_library_validation.py::test_save_rejects_non_finite
threshold: 3
rationale: A NaN/Inf threshold silently disables all speaker auto-suggest (`score >= NaN` is always False, so every match tiers to "none"), and the poison persists across loads because `json.dump` emits non-standard `NaN` and the loader re-reads it faithfully. Read-side guards alone are scattered defenses around an unvalidated store. The class is eliminated only by failing loudly at the write boundary. Calibration (`compute_calibration`) must also never return a non-finite threshold. Added 2026-07-18 (integrity consolidation, contrarian CR-5/CR-9).

### INV-9 — Exactly one CoreAudio Process Tap is live per session; archived system audio is derived from the far channel of the mic+tap aggregate, never from an independent capture stream.
area: ["scarecrow/audio_tap.py", "scarecrow/sys_audio.py", "scarecrow/aec_capture.py", "scarecrow/aec_capture/**", "scarecrow/__main__.py", "scarecrow/capture_executor/**", "scarecrow/capture_resources.py", "scarecrow/capture_lifecycle.py", "scarecrow/system_audio_ingestion.py", "scarecrow/system_audio_terminal.py", "scarecrow/system_audio_writer.py", "scarecrow/system_routing_boundary.py"]
gate_test: tests/test_inv9_single_tap.py
threshold: 3
rationale: Two independent taps on the global system-audio source are the precondition for the tap-wedging failure behind INV-6's repeated recoveries. The aggregate is created before live streams open, and its far frames feed the single system-audio writer. The invariant is unconditional: no focus or fallback path may create a second tap. Added 2026-08-07 (unified aggregate capture plan). The native owner gate counts allocation before both input opens and proves one live aggregate through admitted input switch and topology refresh, with source termination before replacement. The retired CLI guard proves no tap allocation. The four system owner/mixin modules remain writer-only. Guarded include/exclude routing mutates and reads back that same owned tap. No helper guess, second tap or PID fallback is admitted. Fresh All-mode retains its ordinary capture path without a filter dependency, while return from a filtered attempt requires verified restoration. Filtering necessarily changes the shared AEC reference. Direct system selection does not guarantee cancellation of unselected playback or exclude acoustic microphone pickup. The global production host gate remains false. Candidate/instance qualification and owner acceptance remain separate requirements.

#### INV-10 — Retired 2026-10-18: CloudKit transport removed; nearby delivery is the only transport.

Retired record, preserved for historical references; not an active harvest rule.

### INV-11 — Raw original recording artifacts remain immutable: audio samples are never altered, and the only permitted container change is one verified lossless re-encode to FLAC recorded in `audio_compaction.json`, with the original WAV deleted only after sample-exact verification and a durable record; `transcript.jsonl` and summaries stay byte-for-byte immutable, and user corrections and notes are persisted exclusively via an atomically replaced versioned sidecar document anchored by canonical content digest and source SHA-256.
area: ["scarecrow/recording_document.py", "scarecrow/recording_document_store.py", "scarecrow/native_runtime/recording_documents.py", "scarecrow/session/audio_compaction.py"]
gate_test: tests/test_recording_document.py::test_source_bytes_and_artifacts_remain_immutable; tests/test_audio_compaction.py::test_original_deleted_only_after_sample_exact_verification
threshold: 3
rationale: Original recording captures, timestamps, and model transcripts must never be overwritten, destructively edited, or lost during human correction. Audio samples remain immutable. The only permitted container change is one verified lossless re-encode to FLAC recorded in `audio_compaction.json`, and the original WAV is deleted only after sample-exact verification and a durable record. The record detects accidental change and is not authentication. `transcript.jsonl` and summaries remain byte-for-byte immutable. Edit history and reversals are append-only and conflict-checked against source revisions. Added 2026-10-01 (connected native library and durable corrections). Amended 2026-11-11: verified audio compaction supersedes AUDIT-20261018-DATA-SAFETY's "keep WAVs" outcome by owner decision. Amended 2026-11-11: in a hidden-layout recording a root `summary.md` recorded in `root_summary.json` is a derived, replaceable copy of the selected summary version. The immutable summary is the version bundle under `summary_versions/<id>/`. Any other root `summary.md` is never replaced.

Archive shutdown fences prepared sidecar publications under the same lock as atomic rename. `RecordingDocumentStore.close()` returns `false` when a publication syscall already owns that lock and cannot be drained within 0.1 seconds. This is an explicit unknown outcome, never a cancellation receipt. The runtime reports that condition and the finite worker-drain deadline. Clients reconcile the original mutation ID through persisted receipts after reconnecting. Gate regressions: `tests/test_recording_document.py::test_shutdown_fences_prepared_write_before_atomic_publish` and `tests/test_recording_document.py::test_shutdown_reports_already_publishing_outcome_as_unknown`.

For paired phone imports, the WAV, timed-event journal and import receipt remain
immutable through processing, result delivery, withdrawal and retries. Each result
revision belongs to the original pair, session and source manifest. Confirmed names
require human decision evidence on the Mac.

The phone durably binds a package to its first Mac pairing before sending
bytes. Retries stay bound to that pair ID. Unknown legacy destinations and
mismatches stay on the phone with Share Audio, while a genuine first send remains
available. Re-pairing never transfers ownership of an existing delivery.
Without an outbox journal entry, only durable proof of an unsent local
recording permits a first send. Clear that proof durably before sending
audio. A missing journal or a waiting status alone never grants permission.
After verifying the receipt, the phone must save acknowledgement in the outbox
and delivery status in the library before removing staged transfer data.
A retry must confirm both writes after an interruption. In-memory state alone
cannot authorize cleanup.
On the Mac, each phone-import scan or results page shares one verified index
and rechecks it before actions and results. Busy scans, Status and Hold can
reuse audio verification while the files remain unchanged.
Covered by tests/test_phone_import_verification.py and tests/test_phone_results.py.

### INV-12 — Commit hooks, push hooks, and default/phase gates stay headless: none runs or requires screen-seizing verification (XCUITest, real-HID UI automation, screen capture) or a receipt proving such a run; that verification runs only at a major milestone (release, owner-qualification install, walkthrough).
area: [".pre-commit-config.yaml", "scripts/setup.py", "scripts/run_native_publication_gate.sh", "scripts/run_test_suite.sh", "scripts/native_mvp_gate.py", "scripts/native_mac_ui_gate.py"]
gate_test: tests/test_hooks_headless_contract.py
threshold: 3
rationale: A screen-seizing run takes over the owner's display and input, so wiring it (or a receipt check that forces one) into every commit or push makes routine work unusable on the owner's machine. Headless unit, model, contract, and render tests carry day-to-day and phase confidence. The small milestone suite (`native_mvp_gate.py mac-ui`: launch, quit, one or two end-to-end journeys) is reachable only through its explicit mode, never through `all` or a hook. Added 2026-10-09 (owner policy change of 2026-10-04).

### INV-13 — No usage telemetry leaves the machine: third-party telemetry (pyannote metrics, OpenTelemetry, Hugging Face Hub) is forced off before any model library is imported, and a cached model loads with no network request.
area: ["scarecrow/__init__.py", "scarecrow/diarizer/diar_pipeline.py"]
gate_test: tests/test_third_party_telemetry.py::test_pyannote_exporter_never_exports
threshold: 1
rationale: Scarecrow is a local-only recorder. pyannote 4 builds an OTLP exporter to otel.pyannote.ai at import and posted file durations and speaker counts every minute while the bridge ran. `scarecrow/__init__.py` forces `PYANNOTE_METRICS_ENABLED=false`, `OTEL_SDK_DISABLED=true` and `HF_HUB_DISABLE_TELEMETRY=1`, because every entry point, including inference children with allowlisted environments, imports the package first. An inherited opt-in does not win. Diarization loads from the Hub cache with offline mode on and reaches huggingface.co only on a cache miss (first run). The optional Cohere Nano Q4 transcription model is installed by the owner from Terminal; Scarecrow never downloads it (INV-21). `huggingface_hub` reads `HF_HUB_OFFLINE` once at import, so the load flips `huggingface_hub.constants.HF_HUB_OFFLINE`, not the environment variable. Cache-first regressions: `tests/test_diarizer_load_pipeline.py::TestCacheFirstLoad`. Added 2026-10-18 (PYANNOTE-TELEMETRY).

### INV-14 — Catalog references remain local, source-bound and optional; background enrichment never blocks capture or invents a value or source span.
area: ["scarecrow/enrichment/**", "scarecrow/recording_export/**", "native/ScarecrowMac/Models/ScarecrowEnrichment*", "native/ScarecrowMac/Services/Scarecrow*Enrichment*", "native/ScarecrowMac/ViewModels/*Enrichment*", "native/ScarecrowMac/Views/*Reference*", "native/ScarecrowMac/Views/*Enrichment*"]
gate_test: tests/test_enrichment_runtime.py::test_next_start_invalidates_queued_old_recording_and_failed_start_cancels; tests/test_enrichment_export.py::test_last_publication_boundary_revalidates_exact_sidecar
threshold: 1
rationale: Enrichment defaults off. A Start freezes cached immutable settings/catalog without catalog I/O, scanning or waiting for an old worker. Bounded exact matching records original codepoint spans and exact owner catalog metadata; ambiguity abstains. Per-recording sidecars and durable decision receipts preserve canonical transcript/summary/task bytes. Generation, recording, source, revision and catalog identities fence late writes, paging and retries. Corrected spans are mapped from immutable originals, never silently retargeted; deleted/detached/stale or removed-catalog references cannot become current exported URLs. Explicit local Markdown/text/JSON exports bind one exact bounded sidecar/catalog/projection snapshot and revalidate it before publication, while absent/off paths create no enrichment state or locks. No model call, external discovery, URL fetching or automatic URL opening is part of this phase.

### INV-15 — Generated source links bind exact admitted evidence and immutable output versions; missing or changed proof never becomes a fabricated current citation.
area: ["scarecrow/rich_transcript/**", "scarecrow/summarizer/generation*", "scarecrow/summarizer/requests.py", "scarecrow/summarizer/versions.py", "scarecrow/native_runtime/summary_versions.py", "scarecrow/task_review*", "scarecrow/review_rows.py", "scarecrow/summary_review*", "native/ScarecrowMac/Models/ScarecrowRichTranscript*", "native/ScarecrowMac/Services/*RichTranscript*", "native/ScarecrowMac/ViewModels/*RichTranscript*", "native/ScarecrowMac/Views/*RichTranscript*"]
gate_test: tests/test_rich_transcript_generation.py; tests/test_rich_transcript_source_plan.py; tests/test_rich_transcript_navigation.py
threshold: 1
rationale: A generated item carries stable identity and explicit source references from its admitted request, never references reconstructed from finished prose. Exact quotes, codepoint ranges, recording/source/projection/admission identities and the immutable version manifest are verified before publication or navigation. Connected summary excerpts identify their own recording and summary version. They cannot masquerade as transcript spans. Every synthesis transition validates its allowed ranges, and unsupported evidence clears references without another inference call. Human or targeted children do not inherit links by normalized text. Current locations map immutable original anchors or remain explicitly changed/deleted/unavailable. Speaker labels and mutable titles are not identity. Page assemblies bind the current library/document and immutable artifact identities, reject drift, and convert offsets only for display. These checks prove location and provenance, not semantic entailment of a generated claim.

### INV-16 — Confirmed connections inherit eligible predecessors without new stored confirmations; optional series remain explicit local authority.
area: ["scarecrow/prior_context/**", "scarecrow/native_runtime/prior_context.py", "scarecrow/capture_executor/monitoring.py", "scarecrow/session/core.py", "scarecrow/live_summary_prior.py", "native/ScarecrowMac/Services/ScarecrowBridgePriorContextService.swift", "native/ScarecrowMac/ViewModels/ScarecrowPriorContext*", "native/ScarecrowMac/ViewModels/ScarecrowLocalRecorderViewModel+PriorContext.swift", "native/ScarecrowMac/ViewModels/ScarecrowLocalRecorderViewModel+Controls.swift", "native/ScarecrowMac/Views/ScarecrowPriorContextBanner.swift"]
gate_test: tests/test_prior_context_store.py; tests/test_prior_context_series.py; tests/test_native_runtime_start_settings.py; tests/test_native_runtime_prior_context.py; tests/test_prior_context_live.py; tests/test_prior_context_admission.py; native ScarecrowPriorContextTests; native ScarecrowBridgePriorContextTests; native ScarecrowPriorContextWiringTests
threshold: 1
rationale: A schema-1 registry is capped at 256 KiB, atomically written under a cross-process lock, and changed only with an expected revision. Corrupt or unknown-schema data is visible and never overwritten. A selected series and up to three eligible earlier members are frozen in `session_start`; unrelated same-title recordings are never joined by title. Materialization writes ordinary confirmed link rows, and the recording's own denied or removed choice always wins. Active, incomplete, discarded, moving and unavailable recordings stay excluded. Heuristic discovery, manual browsing and rename resolution are deadline-bounded; pending scans stay visible and never block the socket reader. Frozen sessions remain unchanged when future series reuse is disabled, and summary prompts consume one bounded effective-link projection shared with suggestions and lists. Traversal follows only eligible earlier confirmed edges, deduplicates paths and cycles, and preserves root denials/removals without fabricating inherited direct confirmations. Inherited Undo clears only the matching removal receipt. Unknown or incomplete ancestry is explicit and suppresses passive suggestions. Root-scoped cached resolution and ancestor fingerprints share caller deadlines; immutable summary admissions and bundles never change when connections change. Ordinary Start requires no named series.

### INV-17 — Per-recording state paths resolve only through the layout module; a recording in transition between layouts is unreadable rather than ambiguous.
area: ["scarecrow/session_layout.py", "native/ScarecrowMac/Services/ScarecrowSessionLayout.swift"]
gate_test: tests/test_session_layout_guard.py; tests/test_session_layout_hidden.py; tests/test_native_session_layout_contract.py
threshold: 1
rationale: Every per-recording state file's name and location (flat in the recording root, or inside the hidden `.scarecrow` state directory) is owned by `scarecrow/session_layout.py`; callers ask the module for a path instead of hardcoding a layout, and `scripts/check_session_layout.py` fails when code builds a per-recording state path outside it. The Swift mirror `ScarecrowSessionLayout` is held equal to the Python name table by contract test. A recording is hidden exactly when it has a real `.scarecrow` directory; a `.scarecrow.moving` sibling means a conversion is in progress, and layout questions about that recording raise instead of guessing a location, so the app lists it with no actions until the conversion finishes. Tucked legacy outputs resolve through `legacy_output_path` / `legacyOutputURL` (root first, then `.scarecrow/legacy_outputs/`). Added 2026-11-11 (hidden session layout).

### INV-18 — Debug retention removes only redundant legacy audio copies and the display cache, and never writes the audio registry.
area: ["scripts/_debug_retention.py", "scripts/_debug_retention_checks.py", "scripts/debug_retention.py"]
gate_test: tests/test_debug_retention.py; tests/test_debug_retention_safety.py; tests/test_debug_retention_script.py
threshold: 1
rationale: Opt-in retention may unlink only the two categories `legacy_audio` (inside a `legacy_derivatives/legacy-*` child: a capture-audio-named regular file that is byte-identical to the same-named regular file at the recording root, and `legacy-provenance.json`; any other entry keeps the whole child) and `display_cache` (`live_transcript_format.json`). Removal goes through no-follow directory descriptors, so a directory swapped for a symlink fails instead of redirecting it. It never rewrites `archive_spans.json` or any other audio registry, never recursively deletes, and refuses live, unfinished, pending, phone-import and compaction-in-progress recordings. Added 2026-11-12 (debug retention).

### INV-19 - Agenda coverage is evidence-bound and never overrides the owner: a model-derived agenda state cites transcript entries that were in the request it answered, the owner's agenda document is written only by owner commands, a manual mark is never changed by a model result, an agenda failure never stops live summaries, and agenda files never modify the transcript, summaries or the recording-document sidecar. Reading a saved recording's agenda never writes to the recording, and evidence whose transcript line was deleted or moved is reported unavailable and does not count toward a state.
area: ["scarecrow/agenda.py", "scarecrow/agenda_coverage.py", "scarecrow/native_runtime/agenda_handler.py", "scarecrow/live_summary_agenda.py"]
gate_test: tests/test_agenda_document.py; tests/test_agenda_bridge.py; tests/test_live_summary_agenda.py; tests/test_live_summary_agenda_isolation.py
threshold: 3
rationale: Live agenda matching runs on untrusted transcript text, so `scarecrow/agenda_coverage.py` maps model replies strictly through the 1-based item and line tables of the batch request they answered, drops out-of-map numbers and truncated replies, and assigns each line to at most one item. `scarecrow/live_summary_agenda.py` writes model output only to the separate coverage store under session, epoch and generation fencing, while the revisioned agenda store in `scarecrow/agenda.py` is mutated exclusively by explicit owner `agenda_set` commands in `scarecrow/native_runtime/agenda_handler.py`, so manual `done` and `open` marks always win. Agenda jobs share the low-priority summary child behind their own backoff, batch-failure cap and transport counter so malformed replies, timeouts or store errors degrade only agenda coverage and never stop live summaries. Agenda state files never modify the transcript, summary artifacts or the recording-document sidecar (INV-11). Added 2026-12-07 (agenda mode).

### INV-20 - One module owns recording identity: `scarecrow/recording_identity.py` holds the strict rule for naming a new capture folder and the permissive rule readers accept, and every other module asks it instead of keeping its own pattern.
area: ["scarecrow/recording_identity.py", "scarecrow/capture_executor/session_naming.py", "scarecrow/automatic_report_index.py", "scarecrow/native_runtime/automatic_reports.py", "scarecrow/native_runtime/report_jobs.py"]
gate_test: tests/test_recording_identity_contract.py
threshold: 1
rationale: The audit found the same recording identity derived and validated separately in several modules, so a name one accepted another rejected. Creation uses `is_capture_dir_name` (timestamp, optional slug, optional -N suffix). Readers use `is_recording_id`, the `safe_id` alphabet up to 128 characters, so imported, phone and legacy folders stay readable. Automatic report intent IDs are built and parsed only by `automatic_report_intent_id` and `recording_id_from_intent_id`. Added 2026-12-09 (audit fixes).

### INV-21 - A recording uses exactly one transcription model, frozen when it starts, and a failed model never falls back to another: the saved choice is copied to `.scarecrow/transcription_model.json` at Start and at import start, every later reader (live batches, gap fill, recovery, import resume) uses that copy, and a recording without the file is Parakeet 1.1B.
area: ["scarecrow/transcription_models.py", "scarecrow/transcriber.py", "scarecrow/gap_fill_job.py", "scarecrow/audio_import_speech.py", "scarecrow/audio_import_transcription.py", "scarecrow/native_runtime/components_transcription.py", "scarecrow/session_layout.py"]
gate_test: tests/test_transcription_model_selection.py; tests/test_transcription_model_routing.py; tests/test_transcription_model_replay.py; tests/test_transcription_model_not_installed.py
threshold: 1
rationale: Mixing models inside one recording would make replayed gaps, cached import chunks and word timings incomparable, and a silent switch to Parakeet would hide that the chosen model failed. The saved selection (`transcription-model.json`, own revision counter) changes only the next recording; the snapshot (`key`, `model`, `revision`) is written atomically through the layout module (INV-17). Unknown stored values resolve to Parakeet 1.1B, never Cohere. For a Cohere request the daemon reply must carry the snapshot model and `model_revision`, otherwise it is a worker error and its text is dropped. Every `cohere_*` worker error, and any reply whose model or revision differs from the snapshot, is classified once (`cohere_not_ready_code`) as "the worker cannot serve this model right now": it is never retried with another model, capture continues, the loss goes through the existing gap path, and recovery defers the slice without spending a repair attempt, so restoring the worker fills it. Each capture session owns its own transcriber, so a batch queued before Stop keeps that session's model and callbacks when it runs after the next Start. Start reads the saved choice without taking the settings save lock, and an unreadable or too deeply nested preference file keeps the last good choice. A reply for a buffer under 0.1 s is identity-checked but never clears a recorded asset failure; only a model-backed reply or Recheck does. Active comes only from the live capture session. Selecting Cohere is refused (previous selection kept) unless the daemon capabilities report its files `installed`, and the refusal names `update_worker` or `install_model`. Scarecrow has no downloader: the owner installs the files from Terminal and the card's Recheck reads the capabilities again. Capabilities are read only on the Settings worker thread, never on Record start or under a lock Record needs (INV-13). A typed `cohere_assets_*` load failure is remembered until a Cohere reply validates or the owner rechecks; it blocks selecting Cohere and is shown with the install command but never rewrites the saved selection. A recording stopped while the files were missing keeps its audio and deferred gap rows and is recovered from them with the same snapshot once the files are installed. Import `_processing_config` carries model and revision, so a checkpoint from another model is rejected. Added 2026-12-14 (transcription model selector).

### INV-22 - Attached files are the owner's content: Scarecrow copies them into the recording, never edits or deletes them, and never gives them to a model.
area: ["scarecrow/recording_attachments.py", "scarecrow/recording_attachment_manifest.py", "scarecrow/native_runtime/recording_attachments.py", "native/ScarecrowMac/Services/ScarecrowRecordingAttachmentsService.swift"]
gate_test: tests/test_recording_attachments.py; tests/test_native_recording_attachments.py
threshold: 1
rationale: Files live in `<recording>/attachments/` in both layouts and the manifest `attachments.json` is a state file (INV-17). A file is fsynced and renamed into place without overwriting before its manifest row is written. A corrupt or unknown manifest is reported and never replaced. Removing an attachment only drops its row in the runtime; the Mac app moves the file to the Trash first, after the owner confirms. A copy the owner edited stays listed. Paths and file content never appear in logs or bridge errors. Added 2026-12-22.

### Component observation interface (provisional Task 11.2)

The coordinator uses the injected Task 11.1 ReadinessService and original four-role
ComponentRow/Observation/Evidence/Identity values. Configuration and asset evidence
cannot establish loaded identity. Missing runtime receipts remain unknown. List
commands never probe. Status requests bind request ID, increasing generation and
finite deadline (maximum 30 seconds). Late, stale, malformed or timed-out requests
cannot acquire capture admission or publish a successful observation response.
The observation lane bounds pending commands to four and the service bounds probes
to one per role. Mac Models mounts beside Appearance using an injected client.
Shared Settings cards, iOS and daemon protocols remain unchanged. This interface
adds no inference, discovery, download or default selection. INV-11 and all original
artifact immutability obligations remain in force.

Gate: tests/test_native_runtime_components.py (synthetic service and Swift decoder).

## Component job admission

- Named asset selection is persisted only beneath the injected project state root.
- Capture/event-loop admission reads cached immutable references and never hashes a model.
- A selected summary job pins its asset hash, settings revision, output budget and sampling before worker launch. Retry/recovery retains that identity.
- The existing capture coordinator and post-session worker remain the sole lifecycle and processing owners. Settings command I/O does not acquire the capture lane.
- Synthetic receipts remain synthetic. Selection and metadata do not claim actual load.

## Immutable summary pipeline admission (Task 13.2 Python)

Native worker admission freezes the canonical projected transcript, explicit context,
guidance, qualified existing owner job and settings before worker launch. Version-2
checkpoints bind immutable admission and verified bundle identities across recovery.
Original summary/audio/transcript and parent bundles remain byte-identical. Review
and task changes publish human child versions. The existing task mutator receives a
disposable draft and frozen projection. Guard rejection leaves the recording protected
and any complete bundle unselected. Archive reads are bounded, digest-bound and do
not infer. No synthetic receipt qualifies a real model or operational activation.
Processing-owner selection requires the current lease plus unchanged source,
input and revision identity. Archive editing stays disabled during processing.
Selection never clears recording ownership early. Edit receipts and native
reconciliation bind exact request intent, including action, guards, edits and
explicit acknowledgement; conflicting or unprovable retries fail closed. Admitted
semantic events contain all visible canonical additions and resolved annotation
state, so raw historical controls cannot overwrite effective corrections. Native
summary presentation verifies the selected immutable bundle and its stale state.
Legacy root text is available only when no version is selected.
A stored admission holds the transcript once: its events and prompt lines refer to
the frozen snapshot entries, and each reference form is kept only when it expands
to the exact admitted value. Admissions stored with full lists load unchanged.
Cancellation is terminal for its request ID, so a late Start cannot restart it.
After a lost reply, status reads the known job by its ID and digest without
starting generation. Retry resubmits the same request ID. It can start the job
if the original request never arrived or was deferred, but cannot revive
cancelled work. Only a matching completion refreshes the recording once. Each
new regeneration receives a distinct ID. Covered by
tests/test_native_summary_regeneration.py and ScarecrowSummaryRegenerationTests.

Gate: tests/test_summary_pipeline_consumers.py, tests/test_summary_projection.py,
tests/test_native_summary_versions.py, tests/test_recording_projection_parity.py,
tests/test_summary_storage_dedupe.py,
plus the runner-registered tests/test_release_blockers.py and executed native
ScarecrowShipmentBlockerTests class after the exact remediation is integrated.

## Summary templates, request inspection and context planning (Task 14)

- Templates are one-pass and allowlisted (`summary_guidance`, `key_points_guidance`). `{{`/`}}` are literal. Unknown variables, stray braces, blank or oversized templates fail before admission. Substituted values are never rescanned, and transcript text only ever appears in the user message, so it cannot execute or expand placeholders.
- The admitted template, plan and prompts are frozen in the admission. Later template or setting changes affect only future admissions.
- Context overflow is rejected first (fixed system prompt plus output budget must fit). An oversized user payload is chunked losslessly in order and synthesized deterministically (grouped, multi-level). An output that cannot fit fails explicitly. Nothing is silently truncated.
- Request inspection returns the stored call evidence verbatim, which equals what the owner received. Old versions remain inspectable. Versions without model evidence report no requests.
- Request paging binds each cursor to version, manifest and request digest. Identity drift is a stale error. Pages are codepoint-based and bounded. INV-11 remains in force.

Gate: tests/test_summary_templates.py, tests/test_summary_context_plan.py, tests/test_summary_snapshot_paging.py, native ScarecrowSummaryRequestTests.

## Optional loopback model services (Task 15)

- The embedded backend is the default; a service backend exists only by explicit adapter selection and never as a fallback for another backend's failure.
- Admission binds the pinned compatibility-contract digest; a missing or different contract makes the adapters unavailable. Undocumented behavior is unsupported, never guessed.
- Endpoints are literal loopback (`127.0.0.1`, `::1`) only: credentials, names, redirects and proxies are rejected. Every request has a finite deadline, bounded response, and cancellation; failures surface as stable codes.
- Before any request byte, the accepted server socket must belong to a process with this user's uid; otherwise the request fails closed with `service_untrusted` and nothing is sent.
- Model-list probes carry no transcript. Every generation attempt freezes an immutable request snapshot (adapter, origin, model, context, body digest, unsupported settings) before sending. No file is imported into a server store.

Gate: tests/test_local_model_connections.py, tests/test_service_summarizer.py, tests/test_service_job_snapshots.py, tests/test_service_endpoint_peer_auth.py, native ScarecrowModelConnectionTests.

Speaker correction summary refresh is admitted only after a durable voice receipt. It reuses the guarded archive generation and selection path; failures cannot roll back a voice correction or overwrite the previous selected summary. Superseded work is cancelled and capture retains priority. Regression: `tests/test_speaker_summary_refresh.py`.
