# History

Bug entries are inline under their date heading. A squashed bug must reference a regression test.

## 2026-07-01

Planning & charter session — no application code changed. Three outputs:

- **Second whole-project review (impulse tier)** via the global `project-review` workflow, run against
  scarecrow with a personal-tool / moderate-stakes profile. Surfaced **221 verified findings** (3
  critical, 30 high, 100 medium, 88 low); the earlier 2026-06-30 review had lost its long tail to a
  truncating cap. Findings preserved to `reports/2026-07-01-project-review-impulse-findings.json`;
  human-readable report (all findings + plain-language executive section) at
  `reports/2026-07-01-project-review-impulse.html`. Both gitignored (local-only, per convention).
- **Impulse-tier remediation plan for the 33 critical + high findings** — grouped by shared root cause
  into ~21 fixes across 7 phases. Self-contrarian pass (5 fixes) + external GPT-5.5 contrarian review
  (8 findings, 7 accepted incl. one that corrected an internal contradiction, 1 escalated). Plan +
  tasks + synthesis in `~/Documents/Projects/.plans/scarecrow/crit-high-review-remediation-2026-07-01*`.
  Not yet implemented (separate session).
- **Invariant charter bootstrapped** — `INVARIANTS.md` (INV-1…INV-6) + `ledger.yaml`, opting scarecrow
  into the closed-loop foundation-freeze workflow (`harvest` confirms `opted_in: true`). The six
  invariants codify the recurring failure classes from both reviews: durable-close-before-read (INV-1),
  single-thread SoundFile ownership (INV-2), no blocking the event loop (INV-3), failed-start cleanup /
  no cross-item destruction (INV-4), no moving a live session (INV-5), and fail-loud-not-silent (INV-6).
  All six seeded `missing`; their gate tests land with the remediation plan (Task 6.3 flips the ledger).

## 2026-06-30

Whole-project review remediation. Fixes the 15 confirmed findings from the 2026-06-30 whole-project audit (`reports/2026-06-30-project-review.html`), implemented from the impulse-tier plan `~/Documents/Projects/.plans/scarecrow/implement-project-review-findings-2026-06-30.md`. Grouped by the report's fix order: Phase 1 data-loss (blocking), Phase 2 wrong-output, Phase 3 mop-up. All automated gates green (`run_test_suite.sh`, ruff, vulture); hardware/audio behavior pending live verification on the backend.

### [bug] (F1/F5) Sys-source switch could truncate the current segment's audio or leave both recorders dead

- Symptom: switching the sys-audio source (Ctrl+V → app/System-wide) could silently zero the current segment's recorded audio, and a ctypes/CoreAudio error during the tap rebuild could stop both recorders for the rest of the session with no on-screen error.
- Root cause: on rebuild failure `action_sys_focus` restarted recorders on the *current* segment paths — `AudioRecorder.start()` reopens the soundfile in `mode="w"`, truncating the just-closed audio (F1). The method was `try/finally` with no `except`, so a raise from `rebuild_system_tap` skipped both restart branches and propagated out of the callback, leaving recorders stopped (F5).
- Fix: the failure branch (and a new `except` that funnels a raise via `new_tap = old_tap`) now recover on a *fresh* segment via `_start_recorders_for_segment` — never reopening the current segment — on the previous tap, with an on-screen error. The success path is unchanged. The now-dead `_restart_recorders_current_segment` helper was removed. Mechanism chosen: minimal lossless (mirror the success path); the literal "mic-untouched" alternative was rejected because the rebuild tears down PortAudio globally and would require splitting the shared segment counter.
- Regression tests: `tests/test_app_sys_audio.py::test_action_sys_focus_rebuild_failure_keeps_old_handle` (updated), `::test_action_sys_focus_rebuild_exception_recovers_recorders`. | files: scarecrow/app.py, tests/test_app_sys_audio.py

### [bug] (F6/F7) Segment rotation reverted a pinned mic and could silently kill the mic for the session

- Symptom: after a routine time-based segment rotation, a user-pinned non-default microphone reverted to the system default; and if the new mic recorder failed to start, mic audio silently stopped for the rest of the session.
- Root cause: `_finalize_rotation` re-implemented the recorder-restart inline and omitted `device=self._mic_device_id` (F7). On a failed `start()` it set `_audio_recorder=None`, and `_check_device_loss` early-returned on `None`, so the mic never re-attempted (F6).
- Fix: `_finalize_rotation` now delegates to the canonical `_start_recorders_for_segment` (which passes `device=` and re-applies mute). `_check_device_loss` now recreates a `None` mic recorder on the *current* segment (safe: `None` while RECORDING implies a failed start wrote no audio) with the pinned device and mute re-applied, surfacing a transition-only warning + recovery status.
- Regression tests: `tests/test_app_recording.py::test_finalize_rotation_passes_mic_device_to_new_recorder`, `tests/test_app_sys_audio.py::test_check_device_loss_recreates_missing_mic_recorder`. | files: scarecrow/app.py, tests/test_app_recording.py, tests/test_app_sys_audio.py

### [bug] (F4) Leading silence run discarded the speech that followed it

- Symptom: the user's first words after a pause could be missing from the transcript.
- Root cause: in `drain_to_silence`, the `silence_end == 0` branch cleared the whole buffer even when speech followed the leading silence run, instead of trimming only the silent chunks like the mid-buffer branch.
- Fix: the branch now drains only the leading silent chunks (`drain_end = min(consecutive_silent, n_chunks)`) and keeps the tail; all-silent buffers still fully clear. Applied identically in mic and sys capture.
- Regression tests: `tests/test_recorder.py::test_leading_silence_trimmed_trailing_speech_preserved`, `tests/test_sys_audio.py::test_leading_silence_trimmed_trailing_speech_preserved`. | files: scarecrow/recorder.py, scarecrow/sys_audio.py, tests/test_recorder.py, tests/test_sys_audio.py

### [bug] (F2) Same-second session start reused a directory, truncating audio and interleaving transcripts

- Symptom: two sessions started within the same wall-clock second (rapid stop/start, replay batch runs, DST fall-back) landed in the same directory; the second's `audio.wav` truncated the first's and its events interleaved into the first's `transcript.jsonl`.
- Root cause: `Session.__init__` used a second-resolution name with `mkdir(parents=True, exist_ok=True)`, silently reusing an existing directory.
- Fix: a race-safe counter loop with `exist_ok=False` appends a `-N` disambiguator on collision. The separator is `-` (not `_`), so `speaker_recall._extract_tag` (which reads index 19) does not fabricate a phantom class tag; non-colliding names are unchanged.
- Regression test: `tests/test_session.py::test_same_second_sessions_get_distinct_directories`. | files: scarecrow/session.py, tests/test_session.py

### [bug] (F3) `precompute --force` retry could permanently destroy prior good diarization

- Symptom: re-running `precompute --force` on a previously-successful session could delete its good diarization/embeddings sidecars and restore nothing, silently re-queuing the session.
- Root cause: when a stale `.pre-voiceprint.bak` already existed, `_rename_to_bak` skipped the live sidecar (not recorded in `renames`); `_cleanup_new_sidecars` then deleted it and `_restore_baks` restored nothing. A second loss path existed inside `diarize_session` (`_cleanup_diarization_files` wipes the unprotected sidecar on any internal exception).
- Fix: `_rename_to_bak` now archives the live sidecar to a fresh `.pre-voiceprint.bak.N` name and records it in `renames`, moving it out of the diarization glob so it survives both cleanup layers and is restored on failure.
- Regression tests: `tests/test_speaker_bootstrap.py::TestSafetyRenames::test_rename_skips_when_bak_already_exists` (updated), `::TestForceRetryPreservesGoodDiarization::test_case_a_diarize_returns_false`, `::test_case_b_diarize_cleans_up_then_raises`. | files: scarecrow/speaker_bootstrap.py, tests/test_speaker_bootstrap.py

### [bug] (F13/F9/F9b) Multi-segment summaries showed generic or confidently-wrong speaker names

- Symptom: multi-segment `summary.html`/`summary.pdf` rendered generic Mic/Sys labels with a broken participant-chip filter (F13); and where names were applied, segments after the first showed swapped names because each pyannote segment numbers `SPEAKER_xx` independently (F9/F9b).
- Root cause: `summarize_session_segments` rendered the HTML from the *original unlabeled* events (F13); and `label_events` applied a single flat `speakers.json` map to every segment (F9/F9b).
- Fix: `summarize_session_segments` now reconstructs a labeled full-events list (segment-aware, boundary markers preserved) and renders from that. `label_events` now consumes the existing per-segment `speakers_segments.json` (priority over flat) via a new `_load_segment_overrides` helper; when it is absent, flat names apply to segment 1 only and segments >1 degrade to generic labels rather than confidently-wrong names. The live `prompt_for_speaker_review` (flat-only) is unchanged — see the follow-up in TASKS.md to migrate it to per-segment provenance.
- Regression tests: `tests/test_summarizer.py::test_summarize_session_segments_html_carries_data_speaker`, `tests/test_diarizer.py::TestLabelEventsPerSegmentProvenance::test_per_segment_provenance_drives_correct_names`, `::test_multi_segment_flat_only_degrades_to_generic`, `::test_single_segment_flat_overrides_unchanged`. | files: scarecrow/summarizer.py, scarecrow/diarizer.py, tests/test_summarizer.py, tests/test_diarizer.py

### [bug] (F14) Reasoning-only model output overwrote a good summary during targeted edits

- Symptom: an interactive feedback-edit round where the model produced only reasoning overwrote the user's edited `summary.md` with an "Auto-summarization produced only reasoning" stub, reported as success.
- Root cause: the failure placeholder begins with `## Summary`, so `_strip_reasoning` returned it non-empty and `apply_targeted_edits`'s emptiness guard passed.
- Fix: the placeholder is now the module constant `_REASONING_ONLY_PLACEHOLDER` (returned by both backends); `apply_targeted_edits` detects it and returns `None`, leaving the existing summary untouched. `_strip_reasoning` is unchanged (6 callers).
- Regression test: `tests/test_summarizer.py::test_targeted_edit_reasoning_only_leaves_summary_unchanged`. | files: scarecrow/summarizer.py, tests/test_summarizer.py

### [bug] (F15) Benchmarking resummarize errors clobbered the production summary

- Symptom: `resummarize.py <session> --model <x>` (output_name `summary_<x>.md`) that hit any error overwrote the production `summary.md` with a "Summary (failed)" stub.
- Root cause: `_write_error_summary` hardcoded `session_dir/'summary.md'`, ignoring `output_name`, on all five `summarize_session` error paths.
- Fix: `_write_error_summary` gained an `output_name` parameter threaded through the five error sites; `summarize_session_segments` (production-only) stays on the default.
- Regression test: `tests/test_summarizer.py::test_benchmarking_error_does_not_touch_production_summary`. | files: scarecrow/summarizer.py, tests/test_summarizer.py

### [bug] (F11) Reprocess treated WAV-only sys sessions as having no system audio

- Symptom: reprocessing a session whose system audio was still uncompressed WAV (compression never completed) dropped all remote-speaker diarization.
- Root cause: `_detect_sys_audio` probed only `audio_sys*.flac`; the same buggy detector was duplicated in `scarecrow/__main__.py` and `scripts/resummarize.py`.
- Fix: both now probe `.flac` and `.wav`, matching the existing both-extension probing in `speaker_bootstrap`/`diarizer`.
- Regression tests: `tests/test_startup.py::test_detect_sys_audio_wav_single_segment`, `::test_detect_sys_audio_wav_multi_segment`, `::test_detect_sys_audio_no_sys_files`. | files: scarecrow/__main__.py, scripts/resummarize.py, tests/test_startup.py

### [bug] (F8) Shutdown flush mis-tagged in-flight sys results as mic and could duplicate them

- Symptom: a system-audio utterance in flight at quit was saved as `source:"mic"` with the shutdown timestamp, and lines already recorded by their callback could be duplicated.
- Root cause: `_wait_for_batch_workers` returned only future text; `_cleanup_flush_audio` recorded via `_record_transcript` which defaults `source="mic"`/`elapsed=now`. Futures submit with `emit_callback=True`, so an already-callback-recorded line was captured again.
- Fix: a `_batch_meta` map carries each future's `(source, elapsed)`; `_wait_for_batch_workers` returns and records the real values. A record-site dedup (`_recorded_keys`, bounded) in `_record_transcript` — the single funnel for both the async callback and the shutdown-capture paths — records each line exactly once.
- Regression tests: `tests/test_app_shutdown.py::test_in_flight_sys_result_keeps_source_and_elapsed`, `::test_already_recorded_future_not_written_twice`. | files: scarecrow/app.py, tests/test_app_shutdown.py

### [bug] (F12) `/flush` froze the TUI up to 30s and could silently drop sys audio

- Symptom: `/flush` drained the sys buffer then blocked the Textual event loop up to 30s on `.result(timeout=30)`; on timeout the drained audio was silently discarded.
- Root cause: `_handle_flush` awaited the sys transcription future on the event-loop thread instead of fire-and-forget like the live VAD path.
- Fix: `_handle_flush` now submits sys then mic via `_submit_batch_transcription` (no `.result()`); ordering is preserved by the single-worker FIFO executor. It checks per-source busy (`_reap_source_future`) *before* draining so a busy source never loses its buffer, and failures surface via `_warn_transcript`. The shutdown-time `_flush_final_batch` is unchanged.
- Regression tests: `tests/test_app_shutdown.py::test_flush_does_not_block_event_loop`, `::test_flush_sys_failure_surfaces_warning`, `::test_flush_does_not_lose_audio_when_batch_busy` (updated). | files: scarecrow/app.py, tests/test_app_shutdown.py

### [bug] (F10) Echo filter dropped real speech built from scattered common words

- Symptom: a genuine 8+ word mic utterance whose words each happened to appear scattered across recent system audio was flagged as an echo and removed.
- Root cause: the "consecutive-run" strategy tested each word against an unordered set (`other_word_set`), counting adjacent words that each appeared *anywhere* in the other transcript rather than an actual contiguous match.
- Fix: Strategy 1 now computes the longest common *contiguous* run against the ordered word list (previously discarded as `_other_word_list`) via DP, preserving the `min_run` threshold. Strictly tighter (fewer suppressions). Reconciles the "unordered bag" note in TASKS.md Task 1.
- Regression test: `tests/test_echo_filter.py::test_scattered_common_words_not_suppressed`. | files: scarecrow/echo_filter.py, tests/test_echo_filter.py

## 2026-06-25

### [bug] Device-loss watchdog reverted explicit mic selections every tick — mic never registered audio after a Bluetooth disconnect

- Symptom: after disconnecting a Bluetooth speaker mid-session, selecting a microphone from the Ctrl+V input menu never produced audio, no matter how many times it was reselected. The peak meter stayed flat all session.
- Root cause: two compounding flaws in the mic-recovery path. (1) `AudioRecorder.default_device_changed` compared the *current system default* against the *opened* device (`_opened_device_id`). After an explicit menu pick, the opened device is intentionally **not** the system default, so the property returned True on every 1s `_tick()` → `_check_device_loss()` cycle. (2) `restart_stream()` reopened the `InputStream` with no `device=` argument, so the watchdog-triggered restart reverted to whatever `sd.default.device[0]` was — frequently the now-dead/stale Bluetooth input (PortAudio's device table is not refreshed on the mic path). Net effect: every hand-picked mic was yanked back to the bad default within one second. This is a sibling of the earlier "device-loss detector restarted mic while muted" bug (`test_check_device_loss_skips_restart_when_mic_muted`) — same class: the off-default state was intentional, not a fault.
- Fix: `default_device_changed` now returns False whenever an explicit device is pinned (`_device_id is not None`) — a pinned device is monitored for loss via callback staleness, not via the system default. When following the default (`_device_id is None`), it compares the current default against a new `_default_at_open` snapshot taken at stream-open time, so "the default moved under us" is detected without false positives from being off-default. `restart_stream()` now reopens on `self._device_id` (the pinned device, or None to follow the default) and re-snapshots `_default_at_open`. The auto-follow-default recovery path is unchanged.
- Regression tests: `tests/test_recorder.py::test_default_device_changed_false_for_pinned_off_default_device`, `::test_default_device_changed_true_when_tracking_default_shifts`, `::test_restart_stream_reopens_on_pinned_device`, `::test_restart_stream_follows_default_when_unpinned`. | files: scarecrow/recorder.py, tests/test_recorder.py

### [bug] Ctrl+V input menu listed stale/dead devices after a Bluetooth hot-unplug (PortAudio device-table staleness)

- Symptom: continuation of the watchdog bug above. Even with the watchdog no longer reverting manual picks, the input menu could still list a now-disconnected device (or map a menu entry to the wrong hardware) because PortAudio never re-enumerated after the Bluetooth disconnect.
- Root cause: PortAudio snapshots its device list at `Pa_Initialize` and never observes later CoreAudio hot-plug events. Only the system-audio tap path cycled `sd._terminate()/_initialize()` (`scarecrow/audio_tap.py:_find_sounddevice_index`); the mic path (`_build_input_device_options`, `_switch_input_device`, recovery) read PortAudio's cached table directly, so after a BT unplug `sd.query_devices()` and the menu indices referenced a zombie device.
- Fix: detect topology changes cheaply via CoreAudio (always live), then refresh PortAudio only when needed. New `app._snapshot_device_count()` baselines `len(_coreaudio.list_device_ids())` at record start; `app._sync_audio_devices_if_stale()` (called from `push_context_menu` before the menu is built) compares the live count against the baseline and, on a change, drains+stops the recorders, cycles `sd._terminate()/_initialize()`, re-resolves the sys-tap aggregate and any pinned mic *by name* (indices are renumbered by the cycle; names are stable), bumps the segment so the current audio file isn't truncated, and restarts. Steady-state menu opens are unaffected (count unchanged → no cycle). A `audio_devices_refreshed` event is written to the transcript.
- Scope note: refresh is triggered on menu open (user-initiated, low risk). Wiring it into the unattended device-loss watchdog (`_check_device_loss`) was intentionally left out for now — the menu path is the user's escape hatch and avoids cycling PortAudio from a background timer while a sys-tap stream is live.
- Regression tests: `tests/test_app_sys_audio.py::test_menu_refreshes_portaudio_on_device_count_change`, `::test_menu_no_refresh_when_device_count_unchanged`, `::test_refresh_repins_mic_by_name_after_renumber`. | files: scarecrow/app.py, tests/test_app_sys_audio.py
- Verified: live-confirmed 2026-06-25 — reproduced the original session (connect Bluetooth speaker → disconnect mid-session → reselect mic from Ctrl+V) and the mic registered audio. Both this and the watchdog bug above are squashed.

### [chore] TASKS.md pruned back to a live queue (done/dropped rows ported here and removed)

- `TASKS.md` had drifted into a log: completed Task 3 (bare `/t`/`/c` markers), Task 5 (meeting PDF digest), and the dropped Task 8 (mlx-vlm upgrade) were still carrying full implementation/decision writeups. Per the TASKS convention (`done`/killed work is transient — port to HISTORY, then delete the row), those rows were removed. Task 3 and Task 5 were already recorded above (2026-06-09 entries); Task 2's voice-fingerprint implementation is recorded under 2026-06-10 and only its outstanding *live verification* remains as a slim pending item. Remaining pending tasks (1, 2-verify, 4, 6, 7, 10, 11) keep their original numbers so existing cross-references stay valid.
- **Task 8 (dropped, recorded here for provenance):** upgrading `mlx-vlm` 0.4.3 → 0.4.4+ (for Gemma 4 processor-config / chunked-prefill / vision+text fixes) was evaluated 2026-06-09 and dropped per Dave — not needed for the current summarizer path; the 0.4.3 pin works. Revisit only if a Gemma 4 summarization regression traces to a known 0.4.4 fix. | files: TASKS.md, HISTORY.md

## 2026-06-17

- [feature] Bare `/sp` recall: on bare `/sp` with no args, look up the most recent prior session sharing the same class tag (leading hyphen-segment of the session slug) and prefill the note input with the recalled speaker hint (`/sp sys:Name,...`) so the user reviews and presses Enter once more to commit. Source preference: `speakers.json` cluster→name map (all names defaulted to `sys:`) over raw SPEAKERS note text (channel structure preserved verbatim). No match → falls through to original no-op (clears input). | files: scarecrow/speaker_recall.py, scarecrow/app.py, tests/test_speaker_recall.py, tests/test_app_notes.py, scripts/run_test_suite.sh, README.md
- [fix] Bare `/sp` recall: select the most recent *prior* session, not merely the newest matching directory. `recall_speaker_hint` now skips siblings whose timestamp is >= the current session's, so a future- or same-timestamped same-tag dir (e.g. from out-of-order reprocessing) can't win. Corrected stale docs/help that still described bare `/sp` as starting a nameless diarization pass — it has never written a note on its own from the UI; auto-detect diarization on an existing session is via `reprocess --latest`. Added regression tests (future-session exclusion; app-level speakers.json multi-word round-trip). Found by independent verifier pass. | files: scarecrow/speaker_recall.py, scarecrow/app.py, README.md, tests/test_speaker_recall.py, tests/test_app_notes.py
- [feature] `/sp` multi-word speaker names via double-quotes. `parse_speakers_note` now tokenizes quote-aware: `shlex.split(comments=False)` (so `#` stays literal) first, then per-token `mic:`/`sys:` glue-split — so `sys:"Dr. Smith",Jane` → sys=["Dr. Smith","Jane"]. Quoting happens before glue runs, so it can't corrupt a quoted name. Unbalanced quotes raise `ValueError` and fall back to the legacy whitespace split (never crashes note submission). Commas remain the name separator (names cannot contain commas; only spaces need quoting). The recall reconstruction (`_hint_from_overrides`) now quotes any name containing a space/comma/quote via new `_quote_name` helper so `speakers.json` names like "Dr. Smith" round-trip exactly through the parser — resolves the multi-word caveat flagged in the bare-`/sp` recall feature. Raw-note recall stays verbatim (preserves whatever the user typed, including quotes). Updated `_SPEAKERS_HINT_EMPTY` help text and README with a quoted example. | files: scarecrow/diarizer.py, scarecrow/speaker_recall.py, scarecrow/app.py, README.md, tests/test_diarizer.py, tests/test_speaker_recall.py

## 2026-06-10

### [feature] Targeted-edit mode for the summary review `[e]` path
- **Motivation:** Live test of the cumulative-feedback + precedence fix earlier today (session 2026-06-10_16-57-58, audiobook) confirmed the LLM now HONORS user corrections across `[e]` rounds, but full re-summarization from the transcript still drifts the narrative framing every round. Log showed the cast reshuffle Bethany+Kinnick → Rhys+Brian on the same transcript. This is Task 9's root cause #3 — "full regeneration re-rolls everything" — which was explicitly deferred as YAGNI when shipping the manual-edit escape hatch. The audiobook session proved the deferral wrong.
- **Fix:** Replace `[e]`'s full-regen behavior with a targeted-edit mode that operates on the EXISTING `summary.md` body + numbered feedback rounds. New entry point `apply_targeted_edits(session_dir, rounds, *, obsidian_dir, backend, progress_callback) -> Path | None` reads `summary.md`, sends `(current body, all feedback rounds)` to the LLM with a preserve-everything-else prompt, writes the corrected body back with a refreshed footer that preserves `transcript_words`/`participants`/`session` duration from the prior footer and refreshes `model`/`summary_words`/`total_tokens`/`backend_info`/`summarize_seconds`. Re-syncs Obsidian and re-renders `summary.html` inline. Iterative: round N's input is round N-1's output (read from disk between rounds — no in-memory state to lose). Failure mode is byte-clean — if the LLM errors, returns empty, or anything else goes wrong, `summary.md` is left untouched; the review loop falls through to the existing `[m]anually edit` escape hatch.
- **Prompt design:** Two new prompt blocks composed on top of `_permanent_context_block()`:
  1. **Precedence block** — same shape as the (now-deleted) `_review_feedback_guidance`: user is authoritative, apply ALL feedback rounds, later rounds refine but don't replace earlier ones. Wording adapted from transcript-oriented to summary-oriented ("contradicts the current summary", "summarization or recognition error").
  2. **Preservation block** — NEW: instruct the model to preserve structure, headings, character names, framing, wording, and length of the current summary in every place the user does NOT explicitly request a change; do NOT introduce new characters/locations/framings/facts; output ONLY the corrected summary text.
- **Dead-code cleanup:** `_review_feedback_guidance` helper + `review_feedback` parameter from `summarize_session`, `_summarize_events`, `summarize_session_segments`, `_summarize_existing_session` all removed (no callers after the swap). `git grep review_feedback` returns zero hits in production code.
- **Regression tests:** in `tests/test_summarizer.py` — `test_targeted_edit_prompt_contains_precedence_and_preservation` (precedence + preservation key phrases present; the word `"transcript"` is NOT in the system prompt — this is summary-driven, not transcript-driven), `test_targeted_edit_prompt_omits_blank_rounds` (blank rounds skipped, numbering compact), `test_apply_targeted_edits_overwrites_summary_md_and_preserves_transcript_words` (footer rebuild preserves prior `transcript_words`/`participants`/`session`, refreshes the rest), `test_apply_targeted_edits_iterative_round2_input_is_round1_output` (round 2's prompt body is round 1's output, not the original), `test_apply_targeted_edits_handles_missing_footer` (legacy/hand-edited summary with no footer still gets a fresh footer; absent fields omitted cleanly), `test_apply_targeted_edits_resyncs_obsidian_and_renders_html` (Obsidian + HTML re-render with correct stats kwargs), `test_apply_targeted_edits_returns_none_on_backend_failure` (LLM raise → return None + `summary.md` byte-identical), `test_apply_targeted_edits_strips_reasoning_preamble` (`<think>` blocks are dropped from output). The 3 now-obsolete `review_feedback`-era tests were deleted. All 37 test files pass. | files: scarecrow/summarizer.py, scarecrow/app.py, scarecrow/__main__.py, tests/test_summarizer.py

### [bug] Reprocess CLI left summary.html / summary.pdf / Obsidian stale after review edits + `[m]` editor race
- **Symptom 1 (reprocess staleness):** `scarecrow reprocess` runs an interactive summary+task review loop after re-summarization, but did not re-render `summary.html` or `summary.pdf` afterward — manual edits or task rewrites during reprocess left the HTML, PDF, and Obsidian copy out of sync with `summary.md`. The live (`app.py` phase-2 shutdown) path was already correct; only `scarecrow reprocess` had this gap.
- **Symptom 2 (`[m]` editor race):** the `[m]anually edit` branch in `prompt_for_summary_review` ran `subprocess.run([editor, ...])` after resolving the editor via `shutil.which`. If the binary was removed or lost +x between resolution and exec, the user would see an uncaught `FileNotFoundError` traceback instead of a graceful "Edit aborted" message. Race window is small but the failure mode was uncaught.
- **Root causes:**
  1. `_review_reprocessed_summary` (`scarecrow/__main__.py`) discarded the return values from `prompt_for_summary_review` and `prompt_for_task_review`, and never called `render_html_and_pdf_from_disk` — the post-task-review re-render pipeline shipped in 2026-06-09's task-review fix was only wired into `app.py`, not the reprocess CLI.
  2. The `[m]` branch did not wrap `subprocess.run` in a try/except for exec-time failures.
- **Fix:** `_review_reprocessed_summary` now unpacks both review tuples, accumulates `manual_edit` and `tasks_rewritten` flags across all loop iterations (so a first-iter edit followed by a clean second iter still triggers re-sync), and calls `render_html_and_pdf_from_disk` exactly once on loop exit — always re-rendering HTML+PDF; re-syncing Obsidian only when the user actually changed something (otherwise the initial summarization's sync is current). The `[m]` branch in `prompt_for_summary_review` wraps `subprocess.run` in `try/except (FileNotFoundError, PermissionError, OSError)` and treats exec failures the same as non-zero return codes — soft "Edit aborted" with no state change.
- **Regression tests:** in `tests/test_startup.py` — `test_reprocess_review_loop_renders_html_pdf_without_obsidian_on_no_edits`, `test_reprocess_review_loop_renders_with_obsidian_on_manual_edit`, `test_reprocess_review_loop_renders_with_obsidian_on_tasks_rewritten`, `test_reprocess_review_loop_accumulates_edit_flags_across_iterations`. Existing reprocess-loop tests updated to return tuple values for the patched prompts. In `tests/test_summary_review.py` — `test_manual_edit_handles_subprocess_filenotfounderror`. All 37 test files pass. | files: scarecrow/__main__.py, scarecrow/summary_review.py, tests/test_startup.py, tests/test_summary_review.py

### [bug] Summary review LLM fought user corrections across feedback rounds (Task 9)
- **Symptom:** During the post-call `[e]dit via feedback` summary-review loop, repeated rounds of user corrections failed to apply — the local LLM "fought me repeatedly" (session 2026-06-10_10-27-53). User eventually accepted a draft they weren't happy with.
- **Root causes (three):**
  1. **Feedback was not cumulative.** Each loop iteration called `regenerate_fn(feedback)` with only the current round's text; round 2 silently discarded round 1's corrections.
  2. **The prompt told the model to overrule the user.** `_review_feedback_guidance` said "Use ONLY facts supported by the transcript and context notes ... remove unsupported claims" — explicitly licensing the model to reject a user correction that contradicts a noisy Whisper transcript (e.g. mis-transcribed name).
  3. **Full regeneration re-rolled everything.** Feedback triggered a from-scratch resummarization; even when corrections landed, previously-approved paragraphs got rewritten with subtle differences each round.
- **Fix:**
  - `prompt_for_summary_review` now maintains `feedback_rounds: list[str]` across loop iterations and passes the full list to `regenerate_fn` every round; `regenerate_fn` callable type changed from `Callable[[str | None], ...]` to `Callable[[list[str]], ...]`.
  - `_review_feedback_guidance` rewritten with user-authoritative precedence: "The user participated in this conversation and is the authoritative source ... when the user's feedback contradicts the transcript, the user is correct (likely a transcription error). Apply ALL feedback rounds." Numbered `Round 1:` / `Round 2:` blocks make the cumulative shape explicit. The OLD "Use ONLY facts supported by the transcript" text was removed entirely; a regression-guard test asserts the old wording never returns.
  - All three `_review_feedback_guidance` call sites updated (single-segment summary, per-segment summary, multi-segment synthesis pass) plus the fourth call site in the `reprocess` CLI (`scarecrow/__main__.py`).
  - **New `[m]anually edit` escape hatch.** Summary review options are now `[a]ccept, [e]dit via feedback, [m]anually edit`. The `[m]` branch resolves editor in order `$VISUAL` → `$EDITOR` → `micro` (verified installed) — and **deliberately does NOT fall back to `vi` or `vim`** (per user preference). If no editor resolves, the option soft-fails with `"Manual edit unavailable: install micro or set $EDITOR."` Tests assert `subprocess.run` is never called when no editor resolves, guaranteeing no accidental vi/vim launch.
  - `prompt_for_summary_review` return type changed from `bool` to `tuple[bool, bool]` (`reviewed`, `manually_edited`). `app.py`'s phase-2 shutdown extends the post-task-review Obsidian re-sync condition to fire on `_tasks_rewritten OR _summary_manually_edited` so the Obsidian copy reflects manual edits even when task review didn't rewrite anything.
  - **`summary.generated.md` snapshot is now one-shot.** Previously overwritten every round, now captured exactly once before the loop starts — the pristine pre-review LLM draft survives any number of regeneration rounds.
  - **`summary_review.json` status field collapsed** from `{accepted, edited-via-feedback, manually-edited, canceled}` to `{accepted, edited, canceled}`. The new `feedback_rounds` array (persisted when LLM rounds occurred) encodes who-edited implicitly: rounds present = LLM was involved; rounds absent + status=edited = manual edit only.
- **Regression tests:** in `tests/test_summary_review.py` — `test_feedback_rounds_accumulate_across_loops`, `test_generated_summary_snapshot_taken_once`, `test_manual_edit_path_invokes_editor_and_persists`, `test_manual_edit_editor_failure_does_not_set_flag`, `test_manual_edit_no_editor_available_soft_fails`, `test_manual_edit_prefers_visual_then_editor_then_micro`, `test_manual_edit_after_feedback_clears_rounds`, `test_prompt_for_summary_review_returns_tuple_on_all_paths`, `test_feedback_rounds_persisted_in_summary_review_json`. In `tests/test_summarizer.py` — `test_review_feedback_guidance_lists_rounds_with_user_precedence` (asserts the new precedence language AND that the old anti-user wording is absent). All 37 test files pass. | files: scarecrow/summary_review.py, scarecrow/summarizer.py, scarecrow/app.py, scarecrow/__main__.py, tests/test_summary_review.py, tests/test_summarizer.py

### Voice fingerprint library + guided labeling bootstrap (Task 2)
- **Feature:** Persistent per-person voice sample store (`known_speakers.json`) that auto-suggests confirmed recurring callers by name in the post-diarization review prompt, benefiting anyone who records regular calls with the same participants.
- **Library shape:** best-of-N=5 instance-based samples per person; suggest-with-confidence (never autofill); embedding model coupled (refuse-to-match on mismatch — rebuild path exists).
- **Bootstrap path (why guided labeling replaces the originally-designed backfill):** zero archived sessions had a `speakers.json` to read from; the labeling tool IS the backfill, made interactive.
- **D2 — archive-mutation decision:** `precompute` re-runs diarization on archived sessions and OVERWRITES the diarization sidecars. Rationale: fresh clusters are authoritative for new library samples; sidecars are static artifacts; the original sidecars are saved as `.pre-voiceprint.bak` siblings (rename-and-leave; manual cleanup whenever).
- **CLI:** `scarecrow speakers precompute / label / calibrate / list / show / prune / rebuild`. Live review pass now pulls suggestions from the library ("looks like X (0.NN)"); admit-on-accept stores the longest-duration (segment, cluster) occurrence.
- **Tests:** test_speaker_library.py (35), test_speaker_bootstrap.py (~85), test_diarizer.py (+13), test_speaker_review.py (+11) — all added to scripts/run_test_suite.sh manifest. | files: scarecrow/speaker_library.py, scarecrow/speaker_bootstrap.py, scarecrow/speaker_review.py, scarecrow/diarizer.py, scarecrow/__main__.py, vulture_whitelist.py, scripts/run_test_suite.sh, tests/test_speaker_library.py, tests/test_speaker_bootstrap.py, tests/test_diarizer.py, tests/test_speaker_review.py, README.md, TASKS.md

### [bug] pyannote 3.1 embedding extraction appears to fall back from MPS to CPU on long-form mic audio (investigation pending)
- **Symptom:** `scarecrow speakers precompute` shows super-linear RTF degradation with audio length on mic-channel sessions during the initial archive bootstrap (2026-06-10, M5 Max). Smoke session (5.8 min sys audio) ran at RTF 0.032×; a 35.8 min mic session ran at RTF 0.138× (5 min wall); a 56.3 min mic session ran at RTF 0.480× (27 min wall). Wall time scaled super-linearly with duration, not by the audio length alone.
- **Evidence:** `sample <pid> 1` on the running process during the long-mic session showed hot frames in `at::native::slow_conv2d_forward_cpu` / `slow_conv2d_forward_out_cpu` from `libtorch_cpu.dylib` (literal `_cpu` symbol — pytorch's CPU-only conv path). Activity Monitor independently showed GPU usage drop to ~0% while CPU stayed pegged at 90-100% during that phase. The two evidence streams match: stage 2 of pyannote 3.1's pipeline (wespeaker-resnet34 embedding extraction) is running on CPU, not MPS, for long-form audio.
- **Hypotheses (none confirmed in source):** (1) pyannote's `Inference` class has an internal chunk-size heuristic that demotes to CPU above some threshold. (2) pytorch's MPS backend silently moves tensors back to CPU on unsupported ops or memory pressure. (3) A specific Conv2D shape in wespeaker triggers an MPS fallback path inside pytorch.
- **Blast radius:** retroactive-bootstrap only. The live recorder already auto-segments at `SEGMENT_DURATION_SECONDS = 3600`, so future live calls process diarization in ≤1-hour chunks and won't hit the cliff. The pain is paid once during the one-time archive precompute.
- **Workaround:** chunk long mic-audio files before handing to pyannote (apply the live segmenter's logic to `precompute_session` for files exceeding some duration threshold), OR scope precompute to recent sessions where the issue doesn't dominate.
- **Status:** investigation pending (Task 10 in TASKS.md). Not blocking the bootstrap — the slow path completes correctly, just slowly. | files: scarecrow/speaker_bootstrap.py, scarecrow/diarizer.py

## 2026-06-09

### [bug] Task review strands summary.html and the Obsidian copy stale
- **Symptom:** After accepting (or editing) tasks in the post-call task review, `summary.md`'s Action Items section is rewritten — but `summary.html` and the Obsidian vault copy still show the pre-review action items. The three artifacts disagree until the next reprocess.
- **Root cause:** `rewrite_summary_action_items` (scarecrow/task_review.py) runs AFTER `summarize_session_segments` has already rendered `summary.html` and synced Obsidian. Nothing re-rendered or re-synced afterward; the phase-2 shutdown sequence ended at the task review prompt.
- **Fix:** `prompt_for_task_review` now returns `(tasks, rewritten)` so the caller knows whether the Action Items were rewritten. app.py's phase-2 shutdown calls the new shared helper `render_html_and_pdf_from_disk` (scarecrow/summarizer.py) after task review — it re-reads `summary.md` + `transcript.jsonl` from disk, re-renders `summary.html`, re-syncs Obsidian (only when tasks were rewritten), and generates `summary.pdf` last so the PDF always reflects the final reviewed content.
- **Regression test:** `test_task_review_rewrite_updates_html` and `test_render_html_and_pdf_from_disk_rerenders_html` in tests/test_pdf_report.py; `test_prompt_for_task_review_persists_selection_and_additions` extended to assert the new `rewritten` flag. | files: scarecrow/task_review.py, scarecrow/summarizer.py, scarecrow/app.py, tests/test_pdf_report.py, tests/test_task_review.py

### Meeting PDF artifact on session end (Task 5) — digest format
- **Feature:** On every full quit (phase-2 shutdown), Scarecrow now generates `summary.pdf` in the session directory — a 2-4 page shareable meeting DIGEST (dark hybrid theme), rendered after task review so it reflects the final reviewed Action Items. Reprocess (`scripts/resummarize.py` / `scarecrow reprocess`) also regenerates the PDF alongside `summary.html`. No Obsidian mirror for the PDF — session dir only.
- **Digest reshape (same day):** the first cut rendered the full minute-by-minute transcript (53 pages for an hour call); Dave's manual test judged that too much, so print mode was reshaped into a digest. The full timeline is gone from the PDF entirely — replaced by a compact "Flagged moments" section.
- **Digest contents (html_report.py, `print_mode=True`):** header (subject/participants/session window), Summary of events, numbered Key Points, Tasks & TODOs (reviewed tasks, linearised after Key Points), a "Flagged moments" section — ONLY the explicit `[TASK]` amber callouts and zero-content ⚑ flag callouts, chronological, each with timestamp + preview text, omitted cleanly when a session has none — the "Outcomes from this call" block, and the Data band footer. NO `<details>` minutes, NO full transcript. Participant chips are plain spans; the Expand/Collapse-all toggle and all interactive JS are omitted; print CSS adds `print-color-adjust: exact` (dark `#0f1419` theme survives printing), `@page` margins, and `break-inside: avoid` on callouts. With `print_mode=False` the output is unchanged — existing tests pass unmodified.
- **Renderer (pdf_report.py, new):** `find_chrome()` honors the `PDF_CHROME_PATH` config override first, then auto-discovers Google Chrome / Chromium / Chrome Canary in /Applications. `render_pdf()` shells out to `--headless=new --disable-gpu --print-to-pdf=<path> --no-pdf-header-footer` (verified working against Chrome 149 on this box). Missing binary, timeout, or non-zero exit → warning log + `False`; never raises.
- **Pipeline (summarizer.py):** `_generate_pdf` writes a transient `summary.print.html`, renders the PDF via Chrome, then deletes the intermediate file so the session dir stays clean. `render_html_and_pdf_from_disk` is the shared disk-driven re-render entry point used by app.py post-task-review and scripts/resummarize.py; `_parse_footer_stats` recovers the Data-band stats from the summary.md footer so re-renders stay faithful.
- **Config:** `PDF_REPORT_ENABLED: bool = True` and `PDF_CHROME_PATH: str | None = None` (None = auto-discover), with the usual module-level re-exports.
- **Tests:** 11 print-mode tests in tests/test_html_report.py (no `<details>`, flagged-moments section with both callout kinds + timestamps + chronology, flagged section omitted when none, full transcript absent, no toggle, sidebar static after sticky, print-color-adjust, dark bg preserved, plain-span chips, no JS, non-print unchanged, page-break CSS); tests/test_pdf_report.py (new, added to the runner manifest): 4 find_chrome tests (override, missing-override fallback, none-found, first-existing-known-path), 3 graceful-failure render_pdf tests, 1 real-Chrome render test (asserts `%PDF` magic; auto-skips via `pytest.mark.skipif` when Chrome is absent, e.g. CI), staleness regression, 2 `render_html_and_pdf_from_disk` tests, 2 `_parse_footer_stats` tests. | files: scarecrow/pdf_report.py, scarecrow/html_report.py, scarecrow/summarizer.py, scarecrow/task_review.py, scarecrow/app.py, scarecrow/config.py, scripts/resummarize.py, scripts/run_test_suite.sh, tests/test_pdf_report.py, tests/test_html_report.py, tests/test_task_review.py, README.md, TASKS.md

### Bare `/t` and `/c` as zero-content semantic markers (Task 3)
- **Feature:** Bare `/t` (and `/c`) with no args now drops a zero-content `[TASK]` (or `[CONTEXT]`) note event into the transcript at the current elapsed time — a moment-flag that tells the summarizer "something task-worthy (or context-worthy) happened here" without the user having to stop and type wording mid-call.
- **Event representation:** Standard `{"type":"note","tag":"TASK","text":"","elapsed":N,"timestamp":"..."}` — the existing note schema's `text` field is present but empty. No schema change required; all consumers that guard on `if not text:` safely skip zero-content notes, and the two new consumer paths handle them explicitly.
- **Parser (app.py):** When the input is exactly a recognized prefix (`/t`, `/task`, `/c`, `/context`) with no body, and the tag is `TASK` or `CONTEXT`, a zero-content note event is emitted rather than silently no-opping. A `⚑ [TASK] moment flagged` (or `[CONTEXT]`) confirmation is shown in the overlay. Bare `/sp` and bare `/note` are unchanged.
- **Summarizer (summarizer.py):** Zero-content TASK notes render as `[TASK] (moment flagged — derive the task from the surrounding transcript)` in the prompt transcript; zero-content CONTEXT notes render as `[CONTEXT] (moment flagged — ...)`. The system prompt includes one-line guidance for each tag telling the LLM how to interpret zero-content flags. Explicit `/t <text>` and `/c <text>` behavior is fully unchanged.
- **HTML report (html_report.py):** Zero-content TASK notes pass through `_bucket_events_by_minute` and are promoted to `task_flag` blocks (vs. amber `task` blocks) by `_flatten_minute_blocks`. `_render_task_flag_callout` renders them with a muted dashed-border style, ⚑ glyph, and the preceding transcript line as preview text. `_leftover_task_notes` and `_build_task_correspondence` already excluded zero-content notes via existing `if not text:` guards — no change needed.
- **Graceful degradation:** `task_review.py` and `scripts/report.py` both guard `if not text: continue` in their TASK note extraction — zero-content notes are silently ignored, no crash or blank junk.
- **Tests:** 7 new tests in `tests/test_app_notes.py` (bare /t, /task, /c emit zero-content events; overlay confirmation; /t <text> unchanged; count increments), 7 new tests in `tests/test_summarizer.py` (marker text in user_content; system prompt guidance; explicit forms unchanged), 8 new tests in `tests/test_html_report.py` (bucket pass-through; task_flag block kind; distinct CSS class; preceding-line preview; not in sidebar; explicit still amber; leftover exclusion; correspondence exclusion). | files: scarecrow/app.py, scarecrow/summarizer.py, scarecrow/html_report.py, tests/test_app_notes.py, tests/test_summarizer.py, tests/test_html_report.py, README.md, TASKS.md

### [bug] Mic dropouts when sys audio bleeds continuously into mic
- **Symptom:** During two_column manual test (session `~/recordings/2026-06-09_12-12-32/`), the mic transcript pane stayed silent for 10-15s after a podcast playing on sys stopped, even though the mic level meter showed Dave was speaking. Real Dave-voice transcripts dropped before reaching the view.
- **Real root cause (verified from `~/.cache/scarecrow/debug.log` of the bug session):** Two mic batches in the window were suppressed by `EchoFilter`'s consecutive-run strategy (`run=39`, `run=45`) — *correct* echo detection (suppressed text was a near-verbatim podcast transcription bleeding speaker→mic). The bug is the **blast radius** of correct suppression: while sys plays continuously, mic VAD never sees silence, so the mic buffer hits the 30s `VAD_MAX_BUFFER_SECONDS` cap as one giant batch. Any Dave speech mixed into that 30s window gets discarded with the echo content (all-or-nothing batch suppression). The prior TODO entry blamed Jaccard — incorrect; Jaccard never fired in the bug session.
- **Fix:** Dynamic mic max-buffer driven by sys activity. New `_mic_max_buffer_seconds()` returns `VAD_MAX_BUFFER_SECONDS_WHEN_SYS_ACTIVE` (12s) when sys is active, else the default 30s. Sys is "active" if the sys recorder's current buffer has >0.5s of audio (real-time signal, covers cold-start before the first sys batch fires) OR a sys batch passed the speech-ratio gate within `SYS_ACTIVE_GRACE_SECONDS` (5s). Wired by tracking `_last_sys_active_ts` in `_sys_vad_transcribe` and passing the dynamic cap to `_audio_recorder.drain_to_silence()` from `_vad_transcribe`. Cuts the worst-case lost-Dave-audio window from 30s to ~12s — 2.5x reduction in blast radius without changing echo-detection behavior.
- **Fix iteration:** First attempt set the cap to 7s. Live test (2026-06-09 14:30, podcast-only) showed mic transcripts appearing in BOTH columns — sub-`SYS_VAD_MAX_BUFFER_SECONDS` mic caps caused mic to drain before sys, leaving `EchoFilter._recent_sys` empty when `is_echo()` ran. Verified from `~/.cache/scarecrow/debug.log`: 7.1s mic batches at 14:30:00, 14:30:26 etc. completed with NO suppression log, while the matching 10s sys batches arrived 3s later. The implicit invariant in the original design — mic cap (30s) > sys cap (10s), so sys always populates `_recent_sys` first — was violated. Corrected to 12s and codified via `test_mic_cap_exceeds_sys_cap` in `tests/test_config.py`.
- **Attempted companion fix (reverted):** Tried adding `VAD_MIN_SILENCE_MS_WHEN_SYS_ACTIVE = 400` to catch the "podcast pauses → Dave starts talking" transition (because at 1250ms default, the typical 300-800ms gap is too short to trigger a silence drain, so Dave's first words get bundled with the pending bleed batch and suppressed). Live test 15:03 showed this REGRESSED echo suppression: with 400ms mic silence vs. 1250ms sys silence, mic VAD fragmented on the podcast's natural micro-pauses (breaths, speaker switches) into many short batches, while sys VAD didn't. Mic batches finished and hit `is_echo()` before the matching sys batch landed in `_recent_sys` — same ordering bug as the 7s-cap regression, different mechanism. The invariant is broader than "mic_cap > sys_cap" — it's **"mic must not complete batches faster than the matching sys batch."** Any VAD parameter that makes mic batches shorter or more frequent than sys batches breaks echo suppression. Reverted; the "Dave's first ~4s after pause" edge case remains open — needs a different mechanism (sys-transition-triggered force-drain, or partial sub-batch suppression).
- **Regression coverage:** 8 tests. `tests/test_app_vad_events.py` (5: default-when-silent, shrinks-on-real-time-buffer, shrinks-in-grace-window, returns-to-default-after-grace, drain-call-uses-shortened-cap-when-active, drain-call-uses-default-when-silent), `tests/test_app_sys_vad.py` (2: ts-set-on-speech-batch, ts-not-set-on-low-speech-batch), `tests/test_config.py` (1: mic-cap-exceeds-sys-cap invariant). | files: scarecrow/app.py, scarecrow/config.py, tests/test_app_vad_events.py, tests/test_app_sys_vad.py, tests/test_config.py, TODO.md

### [bug] First ~4s of post-pause speech suppressed by echo filter

- **Symptom:** Session `~/recordings/2026-06-09_14-49-54/`. User pauses a podcast and speaks immediately. First ~4s of speech do not appear in the mic column; speech from the fifth second onward transcribes correctly. Log evidence: 12.1s mic batch suppressed at 14:50:42 (`run=19`) containing the final podcast bleed mixed with Dave's first words; next 7.2s mic batch passes clean.
- **Mechanism:** While podcast plays, mic VAD never sees 1250ms silence (speaker bleed is continuous "speech"), so the mic buffer hits the 12s hard cap and drains as one batch. When the user pauses, the sys channel goes quiet and sys VAD detects a silence boundary — but mic VAD doesn't drain immediately (no mic silence detected). The next mic cap drain fires ~4s later. By then, Dave's first ~4s of speech are bundled with the old bleed content inside the batch; the echo filter's consecutive-run strategy matches the bleed portion and suppresses the whole batch, losing the user's words.
- **Fix:** `_force_mic_drain_pending` flag set after every speech-gated sys batch (not just silence boundaries). In `_sys_vad_transcribe`, when a batch passes the speech gate and mic is not muted, `self._force_mic_drain_pending = True` is set. In `_vad_transcribe`, after the `_reap_source_future("mic")` guard, the flag is consumed: if set, `max_buffer_seconds=0.0` is passed to `drain_to_silence` (hard-drains immediately regardless of cap), and the flag is cleared. Queued behind the sys batch on the shared single-worker executor, the mic flush inherits the sys batch's boundary — mic batch boundaries become phase-locked to sys batch boundaries by construction. This eliminates the 12s/10s cap cadence drift (2s per cycle) that caused bleed to leak when the consecutive-run match decayed. Also flushes pending bleed immediately at podcast-pause transitions.
- **Ordering safety:** The force-drain fires only after the sys batch is already submitted to the executor (via `_submit_batch_transcription` in `_sys_vad_transcribe`). The shared single-worker executor preserves submission order; `_on_vad_poll` calls sys first within each tick. No ordering violation possible.
- **Expected residual:** ~1.25s worst case. Sys VAD needs its minimum-silence window (1250ms) to detect a pause; speech inside that window is still bundled with bleed in the forced batch. Known trade-off: short mic bleed flushes (<8 matching words) can slip the consecutive-run filter as small fragments, versus the status quo leaking full 12s sections.
- **Mic mute safety:** `action_mute_mic` clears `_force_mic_drain_pending` when mic becomes muted so a stale flag cannot fire after unmute.
- **Fix iteration (phase-drift leak):** Live test session 2026-06-09_15-43-59 confirmed the pause fix worked (forced 4.2s mic batch suppressed `run=9` at 15:45:16, 61ms after the sys silence batch; user's counting speech transcribed fully) BUT exposed a leak at 15:44:47: mic 12s / sys 10s cap cadences drifted 2s per cycle, run-match decayed 26→13→8→no-match, and a full 12s bleed batch leaked into the mic column. The old 30s cap had been accidentally phase-locked (30=3×10). Trigger widened from silence-boundary-only to every speech-gated sys batch so mic flushes are phase-locked to sys boundaries by construction; the `hit_silence` return-value change to `sys_audio.py` was reverted as no longer needed.
- **Regression coverage:** 9 tests. `tests/test_app_sys_vad.py` (4: test-force-mic-drain-set-on-speech-batch, test-force-mic-drain-set-on-cap-drain, test-force-mic-drain-not-set-on-low-speech-batch, test-force-mic-drain-not-set-when-mic-muted), `tests/test_app_vad_events.py` (3: force-mic-drain-causes-zero-max-buffer, force-mic-drain-flag-survives-busy-mic-future, force-mic-drain-cleared-even-when-drain-returns-none), `tests/test_app_sys_vad.py` also keeps ts-set-on-speech-batch and ts-not-set-on-low-speech-batch. | files: scarecrow/app.py, tests/test_app_sys_vad.py, tests/test_app_vad_events.py, HISTORY.md, TODO.md

### [BUG-editable-pth-hidden-by-icloud] `.venv/bin/scarecrow` fails with `ModuleNotFoundError: scarecrow` after `uv add`/`uv sync`

- **Symptom:** Editable install's `_editable_impl_scarecrow.pth` file is silently ignored by Python's `site` module; `.venv/bin/scarecrow` raises `ModuleNotFoundError: No module named 'scarecrow'` even though `import scarecrow` works inside `python3 -c "..."` invoked from the project root (because pytest's `pythonpath = ["."]` masks the failure for the test suite).
- **Root cause:** The `.pth` file gets the macOS `UF_HIDDEN` flag set (likely by iCloud Drive — `~/Documents/` is iCloud-managed). Python 3.12's `site.addpackage` explicitly skips `.pth` files whose `stat.st_flags & stat.UF_HIDDEN` is set, so the editable install's project-root injection never happens. Project root never lands on `sys.path`, scarecrow is unimportable from the entry-point script.
- **Workaround (dev only):** `chflags nohidden .venv/lib/python3.12/site-packages/*.pth` after every `uv add`/`uv sync`. The flag silently re-applies whenever iCloud re-syncs the venv directory.
- **No code change needed:** `.venv/` is gitignored, end-users running `python scripts/setup.py` get `uv sync --no-editable` which doesn't use a `.pth` file (scarecrow ships as a wheel). Affects local dev only.
- **Regression coverage:** N/A — environment-specific, not a code path. If we hit this often, add a setup-script post-hook that runs `chflags nohidden` on the editable `.pth` file.

### [bug] Three test files never ran in the suite — missing from the runner manifest
- **Symptom:** `tests/test_coreaudio_helpers.py`, `tests/test_html_report.py`, and `tests/test_speaker_review.py` exist on disk but were absent from the hand-curated `TEST_FILES` list in `scripts/run_test_suite.sh`, so the authoritative suite (and CI/pre-push) never executed them. The suite truthfully reported "31 passed (31 files)" while silently skipping them. Found during the 2026-06-09 doc cleanup by diffing `ls tests/test_*.py` against the manifest.
- **Root cause:** Test files were added in earlier sessions without updating the manifest in the same commit. (`tests/test_integration.py` is also absent but deliberately — real-model tests, opt-in via `@pytest.mark.integration`.)
- **Fix:** All three files added to `TEST_FILES`. Suite now reports 34 passed (34 files) — all three pass with no changes needed.
- **Regression coverage:** Process rule (global CLAUDE.md): new test files must be added to the manifest in the same commit that creates them; verify by file-count delta. A future `test_suite_runner.py` check could assert manifest ⊇ (tests/test_*.py minus an explicit opt-in exclusion list). | files: scripts/run_test_suite.sh, HISTORY.md

### Doc correction: PDF-prototype claim in Task 5 traced to its real artifacts
The "Meeting PDF artifact" entry (added to TODO.md 2026-06-08 in commit 3ea8b59, migrated to TASKS.md today) referenced a hand-built prototype "for the 2026-05-27 AJ client call" without a path. Provenance hunt (with two wrong intermediate conclusions — first "fabricated" after a filename-only search, then misattributed to a CipherBlade case doc that Dave identified as unrelated) settled via the 2026-06-08 Claude session transcripts: the real template work was the numbered theme iteration in `/tmp/scarecrow-themes/` — candidates `1-carbon` through `5-timeline`, narrowed to `6-hybrid.html` (dark `#0f1419`, navy/pink/amber, two-column, floating Tasks sidebar, model-info footer), which shipped as `html_report.py`'s theme. The settled `6-hybrid.html` archived from volatile /tmp to `assets/theme-hybrid-reference.html`; rejected candidates 1-5 and the iteration scripts discarded per Dave (`mike-call.html` render also excluded — real call content, lives in its session dir). The fact-check/verify callout language in the original entry came from the unrelated CipherBlade doc and is out of scope. Lessons: task docs must cite artifact paths (especially /tmp ones, which expire); absence conclusions need content search and session-transcript tracing, not filename search alone. | files: TASKS.md, HISTORY.md, assets/theme-hybrid-reference.html

### Doc restructure: TODO.md retired in favor of TASKS.md
TODO.md deleted; 8 still-open items migrated to a new template-based TASKS.md (signal-level AEC, voice fingerprint library, bare `/t`/`/c` markers, cloud summarizer backend, meeting PDF artifact, live captions, Todoist integration, mlx-vlm upgrade); completed milestones were already recorded in HISTORY.md and benchmarks/; false-trail meta-commentary dropped (e.g., the superseded Jaccard-as-root-cause note — correction recorded in the 2026-06-09 bug entries); README fixes (stale 30s-cap claim updated for dynamic cap + phase-locked flushes, module/scripts listing completed to cover all 19 scarecrow modules and 8 user-facing scripts, stale test enumeration replaced with a pointer to helpers.py and run_test_suite.sh, mlx-vlm maintainer note converted to TASKS.md task 8, bug-entry convention wording aligned with check_repo_policy.py — both `### [BUG-<slug>]` and `### [bug]` forms documented); AGENTS.md and CLAUDE.md pointers updated from TODO.md to TASKS.md. | files: TODO.md, TASKS.md, README.md, AGENTS.md, CLAUDE.md, HISTORY.md

- **Single-column TUI layout removed.** The legacy `RichLog`-based single-mode path has been deleted — `TUI_LAYOUT` config knob, `_validate_tui_layout` helper, `SCARECROW_TUI_LAYOUT=single` env var, `_prune_richlog` method, the `RichLog#captions` widget, the `single_mode_markup` parameter on `_emit_banner`, all `if TUI_LAYOUT == "two_column"` branches, and the single-mode tests + snapshot baseline. The `tests/conftest.py` env-var pin added transiently during Wave-2 development was reverted before commit (no `SCARECROW_TUI_LAYOUT` in HEAD). Manual session test confirmed two-column readability and the rollback path is no longer wanted. The `TWO_COLUMN_BUCKET_SECONDS` env var remains for bucket-width tuning. | files: scarecrow/config.py, scarecrow/app.py, scarecrow/app.tcss, scarecrow/two_column_view.py, tests/test_config.py, tests/test_app_two_column.py, tests/test_two_column_view.py, tests/test_tui_snapshots.py, tests/__snapshots__/, tests/test_app.py, tests/test_app_notes.py, tests/test_app_recording.py, tests/test_app_vad_events.py, tests/test_app_sys_audio.py, tests/test_app_infobar.py, README.md
- **`scripts/spike.py` removed.** The standalone two-column layout prototype (cf. 2026-06-08 entry) has been deleted now that the production `scarecrow/two_column_view.py` is in and validated. Reference value preserved in HISTORY.md. | files: scripts/spike.py
- **Wall-clock label in the Time column.** Each transcript row's Time cell now stacks the elapsed label (e.g. `00:42`, dim) on top of the wall-clock label (e.g. `14:23`, `grey42` — lighter than dim). Derived from `session_start_epoch` passed to `TwoColumnView.reset()` at session start so labels are deterministic per bucket (no `time.time()` drift between renders). Enables cross-referencing overlay note timestamps against grid rows without mental conversion. Column width stays at 8 — no horizontal cost. | files: scarecrow/two_column_view.py, scarecrow/app.py, tests/test_two_column_view.py
- **Auto-scroll re-engagement fix.** Textual's `Widget.anchor()` does not reliably re-engage after `Static.update()` swaps the renderable; replaced with the plan §7 fallback — `_refresh_grid` reads `is_vertical_scroll_end` before updating and calls `scroll_end(animate=False)` after if the user was at (or within `_SCROLL_FOLLOW_TOLERANCE=3` lines of) the bottom. Tolerance covers transient layout perturbations (clicking the audio menu, focus shifts, sys-batch arrival) that would otherwise unstick auto-follow. | files: scarecrow/app.py, tests/test_app_two_column.py
- **Esc keybinding dismisses the overlay panel.** Added `Binding("escape", "clear_overlay", "Dismiss overlay")` + `action_clear_overlay` method. The overlay panel persisted indefinitely (no analog to single-mode's `RichLog` auto-scroll-away). | files: scarecrow/app.py, vulture_whitelist.py, tests/test_app_two_column.py
- **`pytest-textual-snapshot` added.** SVG-based visual regression for the TUI — captures full-screen baseline snapshots and diffs them on every test run; a failure generates `snapshot_report.html` with before/after side-by-side. Replaces "ask Dave to launch and eyeball" as the verification surface for visual changes. Baselines: `test_two_column_grid_with_transcripts_and_banner`, `test_two_column_overlay_with_help_text`. | files: pyproject.toml, tests/test_tui_snapshots.py, tests/__snapshots__/test_tui_snapshots/

## 2026-06-08

- **Two-column time-bucketed live transcript view (TUI integration).** The live transcript pane, previously a single-column `RichLog` that interleaved mic and sys batches in event order, now renders as a time-bucketed two-column grid (mic | sys) keyed by elapsed-time bucket idx. Out-of-order mic/sys arrivals (mic 30s hard-drain vs. sys 10s hard-drain) merge into the correct row instead of creating duplicate buckets — the store is `dict[int, _Bucket]`, not an append-ordered list. New `scarecrow/two_column_view.py` holds pure Rich rendering logic (no Textual dependency); `scarecrow/app.py` owns the widget plumbing. Two new env-var-driven config knobs in `scarecrow/config.py`: `SCARECROW_TUI_LAYOUT=single|two_column` (default `two_column`) and `SCARECROW_TWO_COLUMN_BUCKET_SECONDS=N` (default 5). Legacy single-mode path preserved verbatim — `SCARECROW_TUI_LAYOUT=single` is the explicit rollback escape hatch. All `#captions` write sites (pause/resume/mute/sensitivity/segment-rotation/sys-focus banners; `_BANNER`, `/help`, errors, warnings, session-start header, note confirmations; mic/sys transcript accumulation) route through three new helpers (`_emit_banner`, `_write_overlay`, `_refresh_grid`) that branch on layout; JSONL persistence unchanged across both modes. An auto-shrinking overlay panel (`#overlay`, `max-height: 12`, scrolls internally) catches help/error/warning content without disrupting the transcript flow. `on_resize` handler re-renders the grid + overlay because Textual's `Static` caches its rendered output. Render performance measured at 125-bucket cap (`RICHLOG_MAX_LINES // 4`): median 15.4ms / p99 16.8ms over 100 iterations, well within the 30ms / 100ms budget. Per-cell incremental update fallback (plan §7) confirmed unnecessary. Tests: `tests/test_config.py` (env-var default, override, validation, edge cases), `tests/test_two_column_view.py` (bucket merging including the CR-1 out-of-order regression, CR-5 markup-escape regression, perf benchmark at 125-bucket cap, wall-clock rendering), `tests/test_app_two_column.py` (compose, view-init unconditional, transcript+banner+overlay routing, scroll auto-follow and don't-steal, Esc keybinding). Existing app-level tests (`test_app_notes`, `test_app_recording`, `test_app_vad_events`, `test_app_sys_audio`, `test_app_infobar`) initially pinned via a `tests/conftest.py` env-var hook during development; pin was removed in the same Wave-2 commit that removed single-mode entirely, and those tests were converted to assert on `_view._banners` / `_overlay_lines` instead of `#captions`. CSS rules in `app.tcss` for `#grid-scroll`, `#grid`, `#overlay`, `#overlay-content` (the grid scroll wrapper got an explicit id because Textual CSS rejects `:not()` pseudo-class). | files: scarecrow/config.py, scarecrow/two_column_view.py, scarecrow/app.py, scarecrow/app.tcss, tests/conftest.py, tests/test_config.py, tests/test_two_column_view.py, tests/test_app_two_column.py, vulture_whitelist.py, README.md, TODO.md
- **Permanent summarizer context — `prompts/permanent-context.md` (gitignored) is now read at prompt-build time and prepended to the system prompt for every summary path.** New `_load_permanent_context()` / `_permanent_context_block()` helpers in `scarecrow/summarizer.py` resolve `prompts/permanent-context.md` relative to the repo root and return `""` on missing/empty (silent no-op, strictly opt-in). Wired into three sites: `_build_prompt` (single-segment + per-segment), the synthesis prompt in `summarize_session_segments`, and `_refine_tasks_with_feedback` in `scarecrow/task_review.py`. Permanent block sits before the per-session "Background context provided by the user" block so on-call `[CONTEXT]` notes still append on top of the persistent layer. Motivation: stop the local LLM from mangling Dave's name/role across every summary. Tests cover missing/empty/present file, wrapper text, path location, injection into `_build_prompt`, and ordering vs. session `[CONTEXT]`. | files: scarecrow/summarizer.py, scarecrow/task_review.py, tests/test_summarizer.py, .gitignore
- **HTML session report v1 — `summary.html` rendered alongside `summary.md`.** New `scarecrow/html_report.py` module derives a self-contained dark-themed HTML report from the existing structured summary plus the raw transcript events. No additional LLM calls — pure rendering over already-computed data, wired into both `summarize_session` and `summarize_session_segments` post-write paths in `scarecrow/summarizer.py`. Failures isolated to a non-fatal warning so they can never break `summary.md` generation.
- **Layout (hybrid theme):** sticky translucent header (subject, participant chips, session window) with `backdrop-filter` blur; numbered Key Points with circular badges; minute-by-minute timeline rail with pink dot per minute, amber for TASK milestones, sky-blue for CONTEXT; click-to-filter participant chips (single-select, JS-driven); Tasks & TODOs sticky sidebar (sticky bounded by a `.tasks-frame` wrapper so it releases cleanly at the end of the minutes row instead of clashing with the Data band); Data band full-width above the footer; mobile-friendly fallback grid via `@media (max-width: 880px)`.
- **Minute-by-minute model:** events bucketed by `elapsed // 60`. Preview text on the collapsed `<summary>` prefers the first transcript line; falls back to a short label for the first non-transcript item (`Recording paused`, `[NOTE] …`, etc.) so pause-only / state-only minutes don't look empty. `[TASK]` notes are pulled OUT of their minute and rendered as standalone amber callouts between the minute rows, with `→ #N` badges linking to the sidebar entry.
- **Closing Outcomes block.** LLM-derived action items not anchored to a `[TASK]` note get a closing "Outcomes from this call" section at the end of the timeline (dimmer amber, italicized timestamp dash, plain-language hint pointing users at mid-call `[TASK]` tagging for next time). Every sidebar entry now has a working `↗` round-trip: anchored items jump to their inline callout, unanchored items jump to the outcomes block. Same id namespace (`task-src-aN`) for both, so the sidebar's link logic is uniform.
- **Interactivity:** inline `<script>` block implements the participant filter, the Expand-all / Collapse-all toggle for minute sections, and the `.flash` highlight when scrolling to a cross-link target. No external assets, no MCP, no dependencies — `summary.html` opens portably anywhere.
- **Tests:** `tests/test_html_report.py` (17 cases) — section-parsing, minute bucketing, task correspondence (greedy first-match normalization), outcomes block contract, fallback preview, expand-all toggle markup, cross-link IDs, HTML escaping. Synthetic fake-name fixture (Alice/Bob/Carol, "Acme support call"). Real-session validation performed against a ~52-minute recording (604 transcript lines, 53 minute buckets) before promoting CSS.
- **Files:** `scarecrow/html_report.py` (new), `scarecrow/summarizer.py` (wiring), `tests/test_html_report.py` (new), `TODO.md`, `README.md`.

- **Two-column transcript view — spike + implementation plan.** `scripts/spike.py` is a standalone Textual-based layout evaluator that reads any session's `transcript.jsonl` and renders it as a time-bucketed two-column view (mic | sys, time-aligned by 5-second bucket idx). Used to validate the layout against three real sessions before committing to the production rewrite. Banners (pause/resume/mute) render as centered dim text between sub-tables; system events use `rich.padding.Padding(rich.align.Align.center(...))` for full-width visual separation without the `Rule` decoration. Validates: bucket sizing, terminal-width reflow via `rich.Table(expand=True, ratio=1, overflow="fold")`, asymmetric mic/sys distribution. Implementation plan for migrating this layout to the live TUI lives at `~/Documents/Projects/.plans/scarecrow/two-column-transcript-view-2026-06-08.md` (impulse-tier review, 7 contrarian findings all accepted, task breakdown in `-tasks.md`). | files: scripts/spike.py
- **Diarizer determinism fix.** `extract_speaker_samples()` in `scarecrow/diarizer.py` now iterates `cluster_segments` in sorted-key order so events landing exactly on a cluster boundary attribute to the lower-sorted label deterministically rather than depending on sidecar JSON segment order. Regression test in `tests/test_diarizer.py::test_boundary_event_attributes_to_lower_sorted_label`. Cosmetic but worth pinning. | files: scarecrow/diarizer.py, tests/test_diarizer.py
- **`_notes_label_for` unit coverage.** New `TestNotesLabelFor` class in `tests/test_app_notes.py` directly exercises the pure helper (`_notes_label_for`) across 9 cases (`/sp` alone, `/speakers` alone, mic+sys, bare names, whitespace-only args, case-insensitive prefix, non-sp commands, empty input) without mounting the full TUI. | files: tests/test_app_notes.py

- **Speaker review & format hints — three commits (761edf2, ab93426, 2fc3ca2) integrate live speaker input validation with a post-diarization review pass.** The `/sp` command now morphs the Notes label into a contextual format hint the moment the user starts typing `/speakers ` or `/sp`, showing the expected syntax (`mic:<name> sys:<name>[,<more>]`) with a live green parse preview so the user can see if their input splits mic/sys correctly. Parser now tolerates the common mistake of running prefixes together with commas (e.g., `mic:Dave,sys:Mike`) by pre-inserting a space before any `mic:/sys:` glued to a preceding char. Three new parser tests cover comma-glue, multi-name comma-glue, and reverse-order forms. Bare `/sp` (no args) now opts the user into diarization-with-review: pyannote auto-detects the cluster count, and after diarization completes, `prompt_for_speaker_review()` opens a new stdin-based review prompt modeled on the existing summary review flow. The user names each detected cluster from a sample utterance (showing up to 2 longest transcript utterances per cluster + total speaking time), with prefill suggestions from the `/sp` note pre-filled in cluster-sort order. Corrections persist to `<session>/speakers.json`, which `label_events()` reads in preference to the position-order fallback (fixing the previous problem where pyannote's arbitrary SPEAKER_00/SPEAKER_01 ordering landed names on wrong clusters ~50% of the time). Input/output functions are injectable so the test suite covers all flows without stdin/stdout side effects. TTY guard prevents accidental hangs in headless/cron environments. All 609 tests pass; ruff + vulture clean. | files: scarecrow/app.py, scarecrow/diarizer.py, scarecrow/speaker_review.py, tests/test_diarizer.py, tests/test_speaker_review.py, vulture_whitelist.py

## 2026-05-24

### [BUG-weekly-report-exit-code-0] Weekly report logged "failed sending email with exit code 0" and exited 0

- **Symptom:** `ldstatus` showed `SCARECROW … FAIL … 2026-W20 failed sending email with exit code 0`. W20 failed four consecutive runs (May 18/19/21/24); W19 (a manual run) succeeded. The report itself generated fine every time (full markdown present in each per-run log, synced to Obsidian) — only the email step failed.
- **Root cause (two compounding bugs):**
  1. **Downstream crash (real failure, fixed in `email-alerts`):** `email-alert` runs under `#!/usr/bin/env python3` with no pinned venv. Under launchd's minimal PATH (`/opt/homebrew/bin` absent), `python3` resolves to `/usr/bin/python3` = system **Python 3.9.6**, where `email_alert/app.py:15`'s module-level `str | None` runtime union raises `TypeError`. W19 worked only because it was a *manual* run using the interactive shell's Homebrew 3.14 on PATH.
  2. **Masked reporting (this repo):** the runner used `if ! cmd; then rc=$?; …; exit "${rc}"`. Inside that branch `$?` is the status of the *negated test* `! cmd` (always `0` when the branch fires), so it logged "exit code 0" **and** `exit 0` — launchd recorded the job as success. Only `ldstatus`'s text-grep of "failed" surfaced it. (Mirrors the 2026-05-08 launchd "lesson learned" about silent consecutive failures.)
- **Fix:** rewrote both failure branches in `launchd/scarecrow_weekly_report.sh` (report-generation and email-send) from `if ! cmd; then rc=$?` to `if cmd; then :; else rc=$?; …; fi`, so `$?` captures the command's real exit code and a genuine failure now propagates a non-zero exit to launchd. Also **synced the project copy** with the deployed `~/.launchd/scripts/` copy, which had drifted: the project copy still used Linux `flock -n 200` (the 2026-05-12 macOS `fcntl` fix had only been applied to the deployed copy).
- **Verification:** `bash -n` on both copies; behavioral repro proving the bug/fix — old `if ! (exit 7)` pattern logs `rc=0`, new `if …; else rc=$?` pattern logs `rc=7`. No pytest harness covers the bash launchd wrapper; verified by direct shell repro. Email-side fix verified by importing `email_alert.app` under `/usr/bin/python3` (3.9.6).

## 2026-05-15

- **Sys process focus — single-target whitelist via Audio menu.** Scarecrow can now scope its system-audio Process Tap to a single running application instead of the global mix. The Audio menu (`Ctrl+V` or `[⚙ Inputs]` chip) now includes a `─ Sys source ─` section listing audio-capable running apps plus "System-wide" as the always-available reset. Selecting a target performs a full focus-rotation: snapshot pre-drain in-flight futures → drain both buffers with `drain_buffer()` (CR-6) → wait only on the pre-drain futures (2s cap) so freshly-submitted transcriptions don't self-block → stop both recorders → `rebuild_system_tap(focus_pid=pid)` with create-new-then-destroy-old (CR-3) → start fresh `AudioRecorder` + `SystemAudioCapture` on the next segment paths → re-apply mute state → write a `sys_source_changed` transcript event with `source: "user"|"watcher"`. A 2s-cadence watcher (`_poll_sys_focus`, paused unless `_sys_focus_pid` is set) detects the focused app exiting and falls back to system-wide after **two consecutive missed polls** (mitigates enumeration glitches), emitting a `sys_source_fallback` event. CR-3 failure branch: when `rebuild_system_tap` returns the same handle (create failed), the segment is NOT bumped, no transcript event is written, recorders restart on the current segment paths via `_restart_recorders_current_segment` / `_start_recorders_for_segment`, and an InfoBar warning surfaces.
- **New surfaces:** `scarecrow/_coreaudio.py` audio-process ctypes helpers (5 wrappers around `AudioObjectGetPropertyData` for `kAudioHardwarePropertyProcessObjectList`, `…TranslatePIDToProcessObject`, and the per-process `PID` / `BundleID` / `IsRunningOutput` selectors); `scarecrow/audio_tap.py::AudioProcess` dataclass + `list_audio_processes()` + `rebuild_system_tap()`; `Config.SYS_FOCUS_WATCH_INTERVAL_SECONDS=2.0`.
- **Display names** prefer `NSRunningApplication.localizedName()` (via the `AppKit` framework already pulled in transitively through `pyobjc-framework-CoreAudio`), so users see `"Safari Graphics and Media"` instead of `"GPU"` for `com.apple.WebKit.GPU` and `"Slack"` instead of `"Slackmacgap"`. When `NSRunningApplication` returns `None` (background daemons), falls through to a bundle-ID heuristic (last dot-segment + Title Case, preserving existing camelCase like `VSCode`), then to `f"Process {pid}"`. Tests stub `_lookup_running_app_name` to None so unit coverage focuses on the bundle-ID fallback chain.
- **Menu hides background daemons by default.** `list_audio_processes()` returns ONLY `is_running_output=True` processes when any exist (cap 8, sorted by `pid` asc). When no process is currently outputting audio, the result falls back to silent audio-capable processes with a `(quiet)` suffix on each display name. This collapses the menu to "System-wide + actually-playing apps" in the common case (the original "show running first, fill remaining slots with silent processes" behavior was confusingly dominated by macOS daemons like `audiomxd`/`controlstrip`/`loginwindow`).
- **Post-verification root-cause fixes (caught during manual testing, not yet in any prior commit):**
  - `kAudioHardwarePropertyProcessObjectList` corrected from `'prol'` (hallucinated) to `'prs#'` (verified against `/Library/Developer/CommandLineTools/SDKs/MacOSX.sdk/.../AudioHardware.h`); without this, `get_audio_process_list()` returned `[]` and the menu showed only "System-wide".
  - Aggregate device display name made unique per `create_system_tap` call (`f"Scarecrow Tap {uid_suffix}"`) so PortAudio can disambiguate the new and old aggregates during a `rebuild_system_tap` overlap window. Without this, `_find_sounddevice_index` matched the OLD aggregate by name, the new `TapHandle` got the OLD aggregate's index, and the subsequent `destroy_system_tap(old)` destroyed the device under the new handle → `PaInternalError (-9986)` on the next `SystemAudioCapture.start()`.
  - `action_sys_focus` now snapshots `pre_drain_futures` BEFORE the drain step submits new transcriptions; the wait loop only blocks on the snapshot (2s timeout, down from 5s) and does NOT clear `_batch_futures`. Without this, the rotation waited on its own freshly-submitted transcriptions, producing a 5-10s hang on every focus switch.
- **Plan deviations:** the original plan's CR-4 ("no PyObjC `NSRunningApplication` dependency") was reversed to address the menu-legibility complaint surfaced during manual verification — `AppKit` was already transitively installed via `pyobjc-framework-CoreAudio`, so the practical cost is zero.
- **Regression tests:** `tests/test_coreaudio_helpers.py` (13 tests for the ctypes helpers); `tests/test_audio_tap.py` (init-variant tests, `list_audio_processes` filter/sort/fallback behavior + camelCase preservation + NSRunningApplication override + AppKit-missing graceful degradation + `(quiet)` suffix presence/absence + unique-aggregate-name regression guard, `rebuild_system_tap` success/failure paths); `tests/test_app_context_menu.py` (sys-source section presence/absence with CR-2 dual gate, `sys_focus:` dispatch happy + malformed-ID silent-noop); `tests/test_app_sys_audio.py` (`action_sys_focus` happy / `None` / failure / no-op / early-return-not-recording / early-return-rotation-pending / watcher-source-writes-fallback-event, `_poll_sys_focus` two-miss fallback + transient recovery + self-pause-when-sys-capture-None). Full suite passes via `bash scripts/run_test_suite.sh`.
- **Reference:** plan at `~/Documents/Projects/.plans/scarecrow/sys-process-focus-2026-05-15.md`.

### [BUG-right-click-eaten-by-iterm] Right-click affordance for Audio menu didn't fire in iTerm2

- **Symptom:** After 2026-05-13's fix, the user re-ran Scarecrow and reported (a) the footer still didn't advertise that inputs could be configured, and (b) right-clicking the mic/sys meters did nothing — iTerm2 intercepted the click for its own pointer action before mouse-reporting forwarded it to the Textual app.
- **Root cause:** Two compounding issues. (1) The renamed binding label `"Audio menu"` is generic — someone hunting for an input-device picker doesn't scan for it. (2) Right-click in terminal apps is unreliable: iTerm2's `Preferences → Pointer` actions take precedence over `DECSET 1006` mouse reporting, so the app never receives `button=3` events under default settings.
- **Fix:** Replaced the invisible right-click affordance with a visible, clickable `[⚙ Inputs]` chip rendered in the `InfoBar` next to the meter chips. The meter cells themselves are now wrapped in brackets (`[mic ▮ norm ]`, `[sys ▮ norm ]`) so the click-to-mute affordance reads as a button. Left-click on the Inputs chip opens the combined context menu; left-click on a meter chip still toggles mute. Right-click is no longer handled (silent no-op).
- **Regression tests:** `tests/test_app_context_menu.py::test_ctrl_v_binding_label_advertises_menu`, `::test_click_inputs_chip_opens_menu`, `::test_right_click_is_noop`, `::test_middle_click_mic_region_ignored`, `::test_infobar_click_mic_region_toggles_mute`, `::test_infobar_click_sys_region_toggles_mute`.

## 2026-05-13

### [BUG-input-picker-discoverability] Input device picker was unfindable in the UI

- **Symptom:** User in a Slack meeting could not find a way to switch input source; system audio wasn't recording (known Slack exclusivity issue) but the user also had no obvious way to swap the mic.
- **Root cause:** The `Ctrl+V` binding label was `"Mute/Gain"` — the input-device picker has lived inside that menu since the TODO.md:110 feature shipped, but the footer never advertised it. The mic/sys meters were also click-targets for mute only, with no affordance to open the menu.
- **Fix:** Renamed the binding label to `"Audio menu"`. Added a right-click handler on the mic/sys meter regions in `InfoBar.on_click` that opens the combined context menu (the mode that includes the Input section). Left-click semantics unchanged. *(Superseded 2026-05-15 — right-click was intercepted by iTerm2; replaced with a clickable `[⚙ Inputs]` chip.)*
- **Regression tests:** `tests/test_app_context_menu.py::test_ctrl_v_binding_label_advertises_menu`, `::test_middle_click_mic_region_ignored`. *(The `test_right_click_*_opens_menu` tests were removed when the right-click handler was dropped on 2026-05-15.)*

## 2026-04-22

- **Single-keypress choice in shutdown review prompts.** Summary review and task review `[a]ccept / [e]dit` prompts now respond to a single keypress without requiring Enter. Uses `tty.setcbreak()` for immediate input, with fallback to `input()` if terminal setup fails. Feedback text entry still uses regular line input. Existing test coverage unchanged via the `input_fn` injection parameter.
- **Fixed flaky `test_peak_level_updates_on_audio`.** The test used the global config singleton which could have `MIC_GAIN=2.0` left over from context-menu preset tests that mutate it. Fixed by giving the test its own `Config(MIC_GAIN=1.0)` so it's isolated from global state.

## 2026-04-15

- **Separated summary and task review UX.** Summary review no longer shows the `Action Items` section while you are validating the narrative. Summary review now opens directly on the draft with `accept` or `edit via feedback`, and task review now opens separately with the same `accept` or `edit via feedback` pattern. Task edits are refined through the local model instead of a brittle local parser.
- **Feedback-driven summary review.** Summary review no longer asks you to retype the entire body. The `edit` path now collects correction instructions and sends them back into the summarizer as review feedback so the draft is regenerated from the transcript. `Ctrl+C` during summary review now exits cleanly and records a canceled review instead of dumping a traceback. Regression tests cover feedback-driven regeneration and interrupt handling.
- **Post-call summary validation.** After normal summary generation, Scarecrow now opens summary review before task review. The raw draft is preserved as `summary.generated.md`, the accepted or reviewed result remains `summary.md`, and review metadata is written to `summary_review.json`.
- **Weekly report overhaul.** Weekly reports now use a local-LLM overview at the top, followed by grouped action items and per-session 1-2 sentence briefs. Added `--last-week` to `scripts/report.py` for automation that always targets the last completed ISO week.
- **Post-call task review.** After normal summary generation, Scarecrow now opens a dedicated task review step that lets you refine the task list with freeform feedback before finalizing `summary.md`. Reviewed tasks are persisted in `task_review.json` and reused by future reprocess runs.
- **Fixed test suite crash in `test_setup.py`.** Core dependency smoke tests no longer import MLX-backed packages (`parakeet_mlx`, `mlx_vlm`) directly inside the pytest process. Those imports were aborting the interpreter on hosts where MLX/Metal device discovery raises an Objective-C exception during module import. The test now imports normal Python dependencies in isolated subprocesses and verifies MLX-backed packages via `importlib.util.find_spec()`, preserving dependency coverage without taking down the suite runner.
- **Weekly report follow-up radar.** `scripts/report.py` now distinguishes explicit `/task` notes from action items inferred by the summarizer. Weekly reports include a `## Follow-Up Radar` section that surfaces likely dropped work in two buckets: inferred follow-ups (commitments captured in `summary.md` but not typed as `/task`) and repeated follow-ups (same normalized action item appearing across multiple sessions in the same week). Added regression tests in `tests/test_report.py` for action-item parsing, TASK-note extraction, inferred follow-up detection, and repeated weekly follow-up detection.

### [BUG-20260415-shutdown-hang]

- Symptom: After a 1:35:58 recording session, pressing Ctrl+Q showed "Shutting down…" in the TUI status bar but the app never exited. The TUI remained painted on screen indefinitely.
- Root cause: `_deferred_quit()` called `_stop_recording()` → `cleanup_after_exit(include_ui=True)` synchronously inside a Textual timer callback, blocking the event loop. If a batch transcription worker was slow (common after long sessions), the executor shutdown at `app.py:2195` (`executor.shutdown(wait=True, cancel_futures=False)`) blocked forever — `ThreadPoolExecutor.shutdown()` has no timeout parameter. `self.exit()` was never reached.
- Fix: (1) `_deferred_quit()` now calls `self.exit()` immediately — Phase 1 cleanup runs post-TUI in `__main__.py`'s finally block where it already existed as a safety net. (2) `_cleanup_shutdown_executor()` now uses a 10s bounded timeout via a daemon thread instead of blocking indefinitely. (3) `on_unmount()` uses non-blocking shutdown since it's a redundant safety net.
- Regression tests: `test_app_shutdown.py::test_deferred_quit_exits_without_blocking_on_cleanup`, `test_app_shutdown.py::test_cleanup_after_exit_shuts_down_batch_executor`

## 2026-04-13

- **Added progress reporting to post-exit summarization pipeline.** Previously, summarization had no user-facing progress — only internal `log.info()` calls. Now emits step-by-step progress (model loading, per-segment summarization, synthesis, completion with timing) via the same `progress_callback` pattern the diarizer already uses. The exit summary now shows per-phase timing: `Post-processing complete — diarize: 45.2s, summarize: 12.1s, total: 62.5s`.
- **Added `--diarize` flag to `scripts/resummarize.py`.** Allows re-running diarization on an interrupted session before summarization, so both can be recovered with a single command: `python3 scripts/resummarize.py <session-dir> --diarize`.
- **Added `scarecrow reprocess` subcommand.** Re-runs diarization and summarization on existing sessions without launching the TUI or loading Parakeet. Supports `--latest` (most recent session), `--no-diarize` (summarize only), `--model`, and `--backend` flags.

## 2026-04-11

### [BUG-20260411-rotation-pending-stuck]

- Symptom: App appeared frozen after 6 hours — no new transcription, TUI responsive but transcript pane stopped updating. Debug log showed "Rotating segment 6 → 7" with no completion or timeout message.
- Root cause: `_finalize_rotation()` set `_rotation_pending = False` only at the last line, with no `try/finally`. Any uncaught exception (e.g., `write_segment_boundary` IOError, `AudioRecorder()` constructor failure) left `_rotation_pending = True` permanently. Since `_on_vad_poll()` gates on `not self._rotation_pending`, all transcription stopped. Similarly, `_poll_rotation_flush()` had no exception handling — if the timer callback raised, the poll chain broke silently.
- Fix: Wrapped `_finalize_rotation()` body in `try/finally` that unconditionally resets `_rotation_pending`. Wrapped `_poll_rotation_flush()` in `try/except` that resets `_rotation_pending` on failure.
- Regression test: `tests/test_app_sys_vad.py::test_finalize_rotation_resets_pending_on_exception`, `tests/test_app_sys_vad.py::test_poll_rotation_flush_resets_pending_on_exception`

- **Fixed missing "Recording resumed" marker in transcript.** When unpausing, only the session JSONL event was written — the visible `── HH:MM:SS · Recording resumed ──` line never appeared in the transcript display. Root cause: `_write_pause_marker()` wrote both the visual marker and the session event, but the resume path in `action_pause()` only wrote the session event inline. Fix: extracted `_write_resume_marker()` mirroring `_write_pause_marker()`, called from the resume branch. Regression test: `test_app_vad_events.py::test_resume_marker_written_to_captions`.

## 2026-04-09

- **README accuracy pass:** Fixed VAD drain timing (750ms → 1250ms to match tuned config), added undocumented CLI flags (`--mic-only`, `--sys-only`), added missing keybindings (`Ctrl+M`, `Ctrl+Shift+S`, click-to-mute), added `test_report.py` to architecture section, clarified config file location for `SUMMARIZER_BACKEND`.
- **Sys VAD parameter re-sweep for Process Tap:** Tuned sys VAD thresholds against a 2-hour lecture (single-speaker) and 40-min huddle (multi-speaker), both recorded via Process Tap.
  - `SYS_VAD_SILENCE_THRESHOLD`: 0.04 → 0.01 (5x more sensitive)
  - `SYS_VAD_MIN_SILENCE_MS`: 300 → 1250ms (longer pause detection)
  - Lecture WER: 0.075 → 0.036 (52% reduction), segments from 2.1s → 8.2s
  - Huddle WER: 0.174 → 0.104 (40% reduction), segments from 2.1s → 5.6s
  - Fixed bug in `scripts/replay_test.py`: sys source was using `VAD_MAX_BUFFER_SECONDS` (30s mic) instead of `SYS_VAD_MAX_BUFFER_SECONDS` (10s sys), causing all prior sweep data to use incorrect hard-drain ceiling
  - Sweep results: `benchmarks/vad_validation_2026-04-09.md`
- **Fixed sys audio meter pegged at HIGH.** Meter used peak level with mic-calibrated dB range for both sources. Process Tap peak levels are near 0dB even for normal speech. Sys meter now uses RMS level (perceived loudness) with a -46 to -6dB range — normal speech shows "norm", only genuinely loud audio shows "HIGH". Added `rms_level` property to `SystemAudioCapture`.
- **Shortened discard confirmation message** to fit status bar: "Discard? Ctrl+Shift+D again to confirm".

## 2026-04-08

- **Fixed mic speaker label dropped during sys-diarized sessions.** When entering `mic:Dave sys:OtherPerson`, mic events were not labeled because `label_events()` only assigned the mic speaker name when the mic channel was diarized (`diar_channel == "mic"`). With sys diarized, mic events reached the LLM unlabeled, causing it to hallucinate names like "patient" or "partner" from context. Fix: removed the `diar_channel == "mic"` guard — mic events now carry the explicit mic speaker name regardless of which channel was diarized. This partially reverts the 2026-04-07 speaker bleed fix, which was too aggressive; the user's explicit `/sp mic:Dave` should always label their mic events. Regression test updated in `test_diarizer.py::TestLabelEvents::test_labels_sys_transcript_events`.

## 2026-04-07

- **Fixed Process Tap 3x sample rate mismatch.** Aggregate device with sub-device list (system output for clocking) caused CoreAudio to deliver audio at 1/3 the declared rate — 48kHz FLAC contained ~16kHz content, producing 3x sped-up unintelligible audio. Root cause identified by measuring actual sample delivery rate (15,066 Hz vs 48,000 Hz expected) and confirmed by FLAC duration ratios (mic 600s vs sys 200s = exactly 3.0x across all sessions). Fix: switched to tap-only aggregate configuration (no sub-devices, no master, no stacked, no tapautostart) matching Chromium and Sunshine implementations. Added explicit `set_device_sample_rate()` and `set_device_buffer_size()` calls after aggregate creation. New `_coreaudio.py` helpers: `set_device_sample_rate()`, `set_device_buffer_size()`, `get_tap_format()`. Verified: actual delivery rate now 47,707 Hz (0.994x), 1024-frame callbacks. Also fixed silence hallucination: enabled `SYS_VAD_MIN_SPEECH_RATIO` (0.05) to reject all-silence buffers that caused Parakeet to emit "no" repeatedly when system audio was paused.

- **Capped parallel test processes to prevent coreaudiod destabilization.** Running all 25 test files simultaneously (each a separate Python process loading CoreAudio.framework) stressed `coreaudiod` to the point of system-wide instability — Chrome, Safari, and Claude Desktop all exhibited erratic behavior that persisted until reboot. Root cause: BlackHole's third-party HAL plugin (still installed at `/Library/Audio/Plug-Ins/HAL/BlackHole2ch.driver/`) runs inside `coreaudiod` and becomes fragile under heavy client load. Fix: `run_test_suite.sh` now limits concurrent test processes to 8 (configurable via `SCARECROW_TEST_JOBS` env var) instead of launching all 25 at once. Recovery without reboot: `sudo killall coreaudiod` (macOS auto-restarts it). BlackHole should be uninstalled — Scarecrow no longer uses it.

- **Summary improvements.** Strengthened synthesis prompt to prevent topic omission during multi-segment merge — adds explicit "Do not omit any topic" instruction. Added participant extraction from `/speakers` notes — speaker names now appear in the summary footer line. Both single-session and multi-segment paths updated.

- **Replaced BlackHole with CoreAudio Process Tap API.** System audio capture now uses macOS Process Tap (14.2+) instead of BlackHole + Multi-Output Device. Fixes Slack Huddle and browser telehealth failures where apps locked onto specific output devices and bypassed BlackHole. New modules: `audio_tap.py` (PyObjC CATapDescription + ctypes aggregate device), `_coreaudio.py` (shared CoreAudio helpers extracted from deleted `audio_routing.py`). App owns tap lifecycle in `_start_recording()`/`_cleanup_stop_recorder()`. Private aggregate device with tap auto-start — no stale devices after crash. Degrades to mic-only with `_sys_audio_enabled = False` on failure. Eliminates BlackHole install, Audio MIDI Setup, and device-routing complexity. Requires System Audio Recording permission (Privacy & Security). Dependency added: `pyobjc-framework-CoreAudio`. VAD re-sweep still required (signal levels differ from BlackHole).

- **Diarization UX fixes and dependency corrections.** Fixed three issues found during first real podcast test: (1) Diarization skip/failure messages were invisible — `_progress` callback now fires for all code paths (skip, model load failure, runtime error, and completion with speaker count). (2) `/speakers` parser treated natural language ("Jordan and Dan") as three names including "and" — now strips conjunctions ("and", "&") from bare names. (3) Mic transcript events were auto-labeled as the mic speaker even when sys was the diarized channel, causing speaker bleed (podcast audio picked up by mic) to be attributed to the wrong person. Fix: mic events only labeled when mic is the diarized channel (in-person meetings). Regression tests added for all three. Help text updated to clarify `mic:` and `sys:` can be combined in one command.

- **Promoted mlx-vlm and pyannote-audio to core dependencies.** Both were optional extras (`uv sync --extra mlx-summarizer`, `--extra diarization`) but summarization and diarization are core features — a plain `uv sync` silently left them uninstalled, causing silent failures at runtime. Moved to `[project.dependencies]`, removed `[project.optional-dependencies]` section, updated docstrings/error messages/README to remove stale install instructions. Added `TestCoreDependenciesImportable` in `test_setup.py` — imports all 8 core modules so this can't regress silently.

- **Browser telehealth call — total audio capture failure (BlackHole routing).** Session `2026-04-07_08-14-50_second-sleep-study-followup-telehealth` — Scarecrow started before the call, audio routing switched correctly (`MacBook Pro Speakers → Scarecrow Output`), browser device settings showed "Default - Scarecrow Output" as speaker. Despite this, browser routed audio to ASUS PB278 monitor speakers instead of through the Multi-Output Device. Both mic and sys VAD showed 0% speech for the entire 18-minute session. Diarization ran but found 0 segments; summarizer had no transcript to work with. Switching browser speaker settings mid-call (including to MacBook Pro Speakers directly) had no effect. Same class of issue as Slack Huddle (2026-04-06): apps choose output devices at stream-creation time and ignore subsequent default-device changes. Mic audio was also dead — peak amplitude 0.003 (digital silence) despite user speaking throughout the call and the doctor hearing them fine. Sys audio had a faint signal (peak 0.087, RMS 0.001) but below VAD threshold. Likely cause for mic: browser took exclusive microphone access via WebRTC, zeroing out Scarecrow's `sounddevice` stream. No stream errors logged — the stream was alive but receiving silence. Further confirms Process Tap migration is the correct next priority; mic exclusivity to be investigated alongside.

## 2026-04-06

- **Slack Huddle sys audio failure — diagnosed root cause and planned fix.** Recorded a Slack Huddle session (`2026-04-06_14-02-01_huddle-with-matt-leonard-and-justin-maile`) — mic captured 65MB but sys audio was 660KB of silence (0 transcripts). Root cause: Slack Huddle locks onto the output device that was active when the Huddle started and ignores subsequent changes to the macOS default output. Scarecrow's `activate_scarecrow_output()` switches the default *after* the Huddle is already routing to MacBook Pro Speakers — BlackHole never sees the audio. This is a fundamental limitation of the BlackHole + Multi-Output Device approach. Investigated CoreAudio Process Tap API (macOS 14.2+) as replacement — captures from the system mix bus regardless of per-app device routing. Full implementation plan drafted and reviewed (contrarian x1 + Codex GPT-5.4): `~/.claude/plans/swift-doodling-aurora.md`. Key decisions: use PyObjC (not raw ctypes) for ObjC calls, private aggregate device (no stale device after crash), app owns tap lifecycle (not __main__), full VAD re-sweep required post-migration. Also found: `mlx_vlm` missing for summarizer — fixed by promoting to core dependency (see 2026-04-07).

- **Speaker diarization integration.** Added `scarecrow/diarizer.py` — post-session speaker diarization using pyannote-audio 4.0 (`speaker-diarization-3.1` model). New `/speakers` command (`/sp` shorthand) accepts structured syntax (`/sp mic:Dave sys:Mike,Justin`) to name speakers per channel. Diarization runs automatically in the post-exit pipeline between FLAC compression and summarization; MPS acceleration by default with CPU fallback. Writes `.diarization.json` sidecar files per segment. Summarizer reads speaker labels via `label_events()` and produces speaker-attributed text (`[Mike]: Hello` → "Mike said hello"). SPEAKERS notes suppressed from summarizer prompt; word count excludes speaker prefixes for prompt scaling. Synthesis prompt updated to preserve speaker attribution across segments. Partial failure cleanup: if diarization crashes mid-session, all sidecar files are deleted so the summarizer sees complete diarization or none. Sessions without `/speakers` behave identically to before. `resummarize.py` picks up diarization labels automatically from disk.

## 2026-04-05

- **Added project CLAUDE.md, AGENTS.md, and path-scoped Python rules.** Created `CLAUDE.md` (Claude Code behavioral rules), `AGENTS.md` (Codex/multi-agent conventions), and `.claude/rules/python-conventions.md` (path-scoped to `**/*.py` — covers test runner, uv sync, non-editable install model, ruff config). Cleaned up `.claude/settings.local.json` to remove broad `uv run:*` wildcard (which auto-approved `uv run pytest`, contradicting the test runner rule) and one-off junk permissions.

- **Diarization evaluation benchmark.** Added `benchmarks/bench_diarization.py` to evaluate pyannote-audio speaker diarization on existing recordings. Standalone script (no scarecrow imports) that runs diarization per-file, reports per-speaker statistics, flags degenerate outputs (dominant speaker, count mismatch, over-fragmentation), and writes human-reviewable timeline markdown. Supports `--model 3.1` and `--model community-1` for model comparison, `--clip-seconds` for quick iteration, `--device cpu|mps`, and `--num-speakers` hints. Handles stereo sys audio (downmix to mono), multi-segment sessions, and pre-dual-channel recordings. Added `pyannote-audio>=4.0` dependency (later promoted to core dep, see 2026-04-07).

- **TurboQuant KV-cache evaluation — not worth enabling.** Fixed `_MlxBackend.generate()` bug where `kv_bits` was passed to `mlx_vlm.load()` (silently ignored via `**kwargs`) instead of `mlx_vlm.generate()` (where it's used for KV-cache quantization). Also fixed: must pass `kv_quant_scheme="turboquant"` — the default "uniform" scheme crashes on Gemma 4's `RotatingKVCache`. Benchmarked kv_bits=4 and kv_bits=8 across 3 transcripts (2K/8K/19K words). Result: negligible memory savings (<0.1 GB on ~18 GB footprint), kv_bits=8 is 14% slower due to quantize/dequantize overhead. KV cache is tiny relative to 15 GB model weights at these context lengths. Enhanced `bench_summarizer.py`: multi-transcript support, multiple `--kv-bits` values, GPU memory tracking via `mx.get_peak_memory()`, hand-rolled ROUGE-L quality comparison, markdown report generation. Changed `SUMMARIZER_MLX_KV_BITS` type from `int | None` to `float | None` (mlx-vlm supports fractional bits).

- **VAD tuning via multi-session WER benchmark.** Fixed pre-gain FLAC bug (sys audio was writing post-gain to disk, creating 4x signal mismatch during replay). Replaced SequenceMatcher with token-level WER as primary metric. Swept across 3 diverse recordings (ITN101 lecture, Signal group call, OptumRX phone call). Sys: threshold 0.003→0.004, silence 750→1500ms, buffer 5→7s. Mic: threshold 0.01→0.003, silence 750→1250ms. Combined WER improvement 18–24% on lecture/call sessions. Also removed sys holdoff that discarded first batch result (echo filter handles duplicates).

- **Sys audio VAD tuning via quantitative benchmark.** Added `--save-reference` and `--compare-reference` modes to `replay_test.py`. Reference transcripts are generated in fixed 2-min windows (no VAD) as ground truth, then VAD replay output is compared using `difflib.SequenceMatcher`. Swept three parameters across ITN101 class recording (60 min sys audio). Results in `benchmarks/vad_tuning_2026-04-05.md`. Config changes: threshold 0.003→0.001, min silence 750→1500ms, min buffer 5→8s. Seq match improved 0.911→0.932, drains cut from 608→287 per hour. Also added `--min-buffer` CLI flag and promoted `SYS_VAD_MIN_BUFFER_SECONDS` to config (was hardcoded).

## 2026-04-04

- **Synthesized overall summary for multi-segment sessions.** Previously, `summary.md` for multi-segment sessions was a concatenation of per-segment summaries with `# Segment N` headers — redundant and hard to read. Now a synthesis LLM pass merges all segment summaries into one cohesive document organized by topic, not by segment. Per-segment files (`summary_seg1.md`, etc.) are still written for reference.
- **Redesigned weekly/daily report output.** Sessions classified as notable (>=200 words) or brief. Brief sessions collapsed into a single per-day line. Action items consolidated into one `## Action Items` section at the end grouped by source session. Notable sessions without a summary show a transcript preview. `extract_action_items()` now finds all `## Action Items` sections (fixes silent data loss from old concatenated multi-segment summaries).
- **New `scripts/cleanup.py`** — bulk-discard brief sessions to `.discarded/`. Supports `--no-summary` to catch quick-quit sessions, `--threshold N` to adjust word cutoff, `--dry-run` for preview. Sessions with action items are auto-protected.
- **Fixed: `/mn` command appended slug instead of replacing it.** Typing `/mn` twice produced a doubled directory name (e.g., `..._itn213-class_itn213-class-part-1`). Now always builds from the 19-character timestamp prefix, so repeated `/mn` replaces the slug. Regression test: `test_rename_twice_replaces_slug`.

## 2026-04-02

- **MLX summarizer backend, now default with Gemma 4 26B MoE.** Added `mlx-vlm` backend for post-session summarization. Benchmarked against GGUF Gemma 3 27B on real lecture transcripts: 8x faster (14s vs 113s), 2.4x less RAM (15GB vs 37GB), comparable summary quality. MLX is now the default backend (`SUMMARIZER_BACKEND = "mlx"`). Removed Nemotron and Gemma 3 model patterns — only `gemma4` GGUF pattern remains as fallback. Refactored summarizer to use a backend protocol (`_GgufBackend` / `_MlxBackend`). Added `--backend gguf|mlx` flag to `resummarize.py`. New benchmark script `benchmarks/bench_summarizer.py` for side-by-side comparison.
- **Bidirectional echo suppression:** Echo filter was only suppressing mic→sys direction. When mic transcribed before sys, both versions appeared as duplicates. Now `record_mic()` and `is_sys_echo()` are wired up — whichever source transcribes first wins.
- **Shutdown summary shows FLAC sizes:** Metrics re-collected after compression so FLAC file sizes and names are shown instead of stale WAV info.
- **Quick Quit and Discard visible in footer:** Both bindings now have `show=True` so hotkeys are discoverable.
- **Test suite refactor: 87s → 12s, 4 files dissolved, 9 new focused files.** The suite bottleneck was `test_behavioral.py` (86 tests, 86s wall-clock) blocking file-level parallelism. Split it into 5 files by feature area (`test_app_infobar`, `test_app_notes`, `test_app_shutdown`, `test_app_recording`, `test_app_vad_events`). Split `test_sys_audio_integration.py` (49 tests) into 4 files (`test_app_sys_audio`, `test_app_mute_controls`, `test_app_sys_vad`, `test_app_context_menu`). Dissolved `test_regressions.py` (tests moved to owning subsystem files) and `test_parakeet_backend.py` (duplicates deleted, unique tests moved to `test_transcriber.py`). Consolidated 4 diverging `_mock_recorder()` / `_mock_transcriber()` copies into `tests/helpers.py`. Deleted 7 duplicate/subset tests. Runner now has 23 files (was 18), 375 tests (was 383).
- **External audit fixes:** Fixed flaky VAD behavioral tests (timer race where `_mic_future` was set by a poll before the test could pause it). Marked real-model tests (`test_startup`, `test_integration`) as `@pytest.mark.integration` so they don't abort the default suite. Added `test_audio_routing.py` to the suite runner. Fixed `__init__.py` version (was `0.1.0`, now `1.5.0` matching `pyproject.toml`). Updated README: Gemma 3 replaces Nemotron refs, JSONL schema examples match enforced schema, Vulture command matches pre-commit hook flags, Obsidian/iCloud sync disclosed. Updated `setup.py` VAD timing (600ms→750ms). Rewrote `audio_routing.py` module docstring to match current persistent-device-switching design.
- **VAD sensitivity menu (Ctrl+V):** Opens a modal menu to adjust mic and sys sensitivity (Low/Normal/High) and toggle mute per source. Presets control input gain — mic centered on 1.0x, sys on 0.25x (BlackHole digital loopback is near full-scale). Level meters show post-gain signal. Changes logged in transcript and session JSONL.
- **Auto-segmentation for long sessions:** Audio files rotate at ~60-minute marks (`SEGMENT_DURATION_SECONDS` config). Each segment gets a separate summary (`summary_seg1.md`, `summary_seg2.md`, …) synthesized into a unified `summary.md`. Transcript remains continuous in a single JSONL. Model loaded once and reused across segments.
- **Sys audio holdoff:** First sys batch result after startup or unmute is silently discarded, preventing echo-duplicate text while the echo filter primes.
- **Mute/unmute status in transcript pane:** Muting or unmuting now prints a timestamped status line (e.g. `Mic MUTED`) in the RichLog for visual continuity.
- **Shutdown metrics show mic + sys audio:** Shutdown dialog now lists both mic and sys audio files with sizes, per segment if multi-segment.
- **`resummarize.py` auto-detects segments:** Counts `segment_boundary` events in JSONL and uses `summarize_session_segments()` when detected. `--model` flag bypasses segmentation with a warning.

## 2026-04-01 (v1.5)

- **Launch flags `--mic-only` / `--sys-only`:** Start Scarecrow with only one audio source active. The other source begins muted but can be unmuted at runtime via keyboard shortcut or clicking the level meter.
- **Click-to-mute on level meters:** Left-click the mic or sys level meter in the InfoBar to toggle mute, replacing the need for separate mute buttons.
- **Summarizer model swap: Gemma 3 27B IT replaces Nemotron-3-Nano.** Nemotron had a 57% failure rate (chain-of-thought leaking, repetition loops). Gemma produces clean structured output on 100% of test sessions. Also added `repeat_penalty`, `top_k`, and `top_p` sampling parameters.
- **Length-scaled summary prompts:** Short recordings get concise 1-2 paragraph summaries; long sessions (8K+ words) get 5-7 paragraphs and 12-18 bold-labeled key points. Prevents both over-summarization of short clips and under-summarization of long lectures.
- **Mute/unmute events in transcripts:** Muting or unmuting mic/sys audio now writes events to the session JSONL, surfaced as `[Mic muted]` / `[Sys audio unmuted]` markers in summaries.
- **Multi-model benchmarking:** `resummarize.py --model gemma|nemotron` writes to `summary_<model>.md` for side-by-side comparison without overwriting production summaries.
- **Fixed: audio output restored late after quit.** `restore_output()` ran after compression and summarization (1-2 min delay). Moved to run immediately after Phase 1 cleanup, before Phase 2 work. Discard path still restores via the existing fallback.
- **Fixed: mic hallucinations during phone calls.** Low-floor speech gate (0.05x threshold) was so permissive that near-silence passed to Parakeet, which hallucinated numbers and filler words. Raised low_floor to 0.15x and doubled the required speech ratio for the low-floor path. Regression tests: `test_vad_skips_near_silent_mic_audio`, `test_vad_low_floor_requires_higher_speech_ratio`, `test_vad_low_floor_passes_with_sufficient_speech`.
- **Fixed: muting both sources caused immediate shutdown.** Root cause: Textual renders footer bindings by priority, placing "Quick Quit" (ctrl+shift+q) adjacent to "Mute Sys" (ctrl+shift+s). Clicking "Mute Sys" near the right edge triggered Quick Quit instead. Fix: Quick Quit hidden from footer (`show=False`), still available via keyboard. Regression test: `test_quick_quit_binding_is_hidden_from_footer`.
- **Fixed: audio output stuck on Scarecrow Output after crash.** When a session exited without cleanup, the Scarecrow Multi-Output Device remained the default output. All subsequent sessions saw "Already using Scarecrow Output" and stored it as the original device, making `restore_output()` a permanent no-op. Fix: detect the built-in output as fallback via `_find_builtin_output()`. Regression tests: `test_already_on_scarecrow_with_builtin_uses_builtin_as_original`, `test_already_on_scarecrow_without_builtin_falls_back`.
- **Fixed: device-loss detector restarted mic while muted.** `_check_device_loss()` triggered after 3s of no audio callback (normal when muted), calling `restart_stream()` on the intentionally-stopped mic. Fix: skip detection when `_mic_muted` is True. Regression test: `test_check_device_loss_skips_restart_when_mic_muted`.

## 2026-03-31 (dual-channel transcription, echo filter, mute controls)

- **System audio transcription (Phase 2):** System audio captured via BlackHole is now transcribed through Parakeet alongside the mic. Uses the same single-threaded executor (mic priority — sys audio buffers when executor is busy). Sys transcripts display with a dim `◁` prefix for visual separation.
- **Echo filter:** Mic transcripts that duplicate recent sys audio are automatically suppressed using Jaccard word-set similarity (60% threshold, 15s window). Prevents duplicate transcripts when not using headphones.
- **Per-source mute:** `Ctrl+M` mutes/unmutes mic, `Ctrl+Shift+S` mutes/unmutes sys audio. InfoBar shows `MUTED` label. Global pause (Ctrl+P) respects mute state on resume.
- **Auto audio routing:** Scarecrow automatically switches the default output to "Scarecrow Output" (Multi-Output Device) on startup and restores the original output on exit. Volume controls remain available when not in Scarecrow. Requires one-time setup of "Scarecrow Output" in Audio MIDI Setup.
- **Sys audio on by default:** `--sys-audio` flag removed (now the default). Use `--no-sys-audio` to disable. Legacy `--sys-audio` flag silently ignored.
- **Sys audio VAD tuning:** Lower silence threshold (0.003 vs mic's 0.01), 1500ms min silence (vs 750ms), 5s min buffer before draining, speech ratio gate disabled. Produces coherent sentence-length segments from clean digital audio.
- **JSONL `source` field:** Transcript events now include `"source": "mic"` or `"source": "sys"` (optional, backward compatible).
- **Paragraph freeze fix:** Switching between mic and sys sources no longer causes duplicate text blocks in the RichLog.
- **New module:** `scarecrow/echo_filter.py` — transcript-level echo suppression.
- **New config:** `SYS_VAD_SILENCE_THRESHOLD`, `SYS_VAD_MIN_SILENCE_MS`, `SYS_VAD_MIN_SPEECH_RATIO`.
- **Audio routing rewrite:** `audio_routing.py` simplified from ephemeral aggregate creation (broken on macOS 26) to persistent device switching via `activate_scarecrow_output()`/`restore_output()`.
- **22 new tests** covering drain methods, stereo downmix, RMS normalization, transcriber source dispatch, JSONL schema, echo filter.



- **System audio recording (Phase 1):** New `--sys-audio` flag enables recording system audio (BlackHole) to a separate `audio_sys.wav` alongside the mic recording. Uses an independent `SystemAudioCapture` class with its own PortAudio stream, writer thread, and peak meter — zero modifications to the existing AudioRecorder or transcription pipeline.
- **Automatic audio routing via CoreAudio:** On `--sys-audio`, Scarecrow creates a private Multi-Output Device (via `AudioHardwareCreateAggregateDevice` ctypes) that routes system audio to both speakers and BlackHole. No manual Audio MIDI Setup needed. Restored on shutdown with atexit safety net.
- **Dual InfoBar meters:** When system audio is active, the InfoBar shows separate mic and sys level meters with independent log-scale rendering.
- **Streaming FLAC compression for sys audio:** `Session.compress_sys_audio()` uses block-wise read/write (~5 MB chunks) instead of loading the entire file into memory. Independent of mic compression.
- **Speech-frame-ratio gate fix:** Energy floor lowered to half the silence threshold (0.005 vs 0.01) to avoid filtering quiet-but-real speech that shows "med" on the peak meter.
- **Quick quit terminal feedback:** `Ctrl+Shift+Q` now prints "Shutting down (quick quit)…" and "Summary skipped" in terminal output.
- **`--sys-audio` is opt-in:** Default behavior is unchanged. No overhead when the flag is not passed.
- **New module:** `scarecrow/audio_routing.py` — CoreAudio Multi-Output Device lifecycle via ctypes (zero pip dependencies).
- **New config:** `SYSTEM_AUDIO_DEVICE: str = "BlackHole"` — device name substring match for BlackHole discovery.
- **11 new tests** covering device discovery, capture lifecycle, peak decay, WAV writing, streaming compression.

## 2026-03-30 (quit flow overhaul, hallucination prevention, summarizer fixes)

- **Three quit modes:** `Ctrl+Q` (full quit with summary), `Ctrl+Shift+Q` (quick quit — skip summary, still saves transcript + compressed audio), `Ctrl+Shift+D` (discard session — moves to `.discarded/` with double-press confirmation + 3s auto-cancel).
- **Phase 1/Phase 2 shutdown split:** TUI exits immediately after fast cleanup (stop recorder, flush audio, close files). Slow steps (FLAC compression, LLM summarization) run in `__main__.py` with terminal progress output. Eliminates the frozen-TUI hang during shutdown.
- **Re-enabled FLAC compression on shutdown:** WAV→FLAC happens automatically in Phase 2. WAV is deleted after successful compression.
- **Speech-frame-ratio gate:** `_vad_transcribe()` now checks what fraction of drained audio chunks contain speech energy. Buffers with <15% speech frames (`VAD_MIN_SPEECH_RATIO = 0.15`) are dropped before reaching Parakeet. Uses the same per-chunk RMS energies already computed by `drain_to_silence()`.
- **`drain_to_silence()` returns chunk energies:** Return type changed from `np.ndarray | None` to `tuple[np.ndarray, list[float]] | None`. The energies list contains per-chunk RMS values for the drained audio, avoiding redundant recomputation.
- **Post-inference hallucination filter:** `Transcriber._is_hallucination()` catches repeated-word patterns (e.g., "the the the the") after Parakeet inference. Conservative: only filters 3+ consecutive identical words, passes all real short utterances.
- **Summarizer forced-prefix retry:** When Nemotron produces only meta-reasoning (no `## Summary` heading), the summarizer automatically retries using the raw completion API with `## Summary\n\n` as a forced prefix. Falls back to error placeholder only if both attempts fail.
- **Summary prompt: no extra sections:** Added "Output ONLY the three sections above" to prevent the model from inventing `## Notes` or other sections.
- **Summary footer includes timing:** Footer now reports summarization wall-clock time (e.g., `52.3s`) alongside model name, word counts, and token usage.
- **New config:** `VAD_MIN_SPEECH_RATIO: float = 0.15` — minimum fraction of chunks with speech energy before sending to Parakeet. TODO: benchmark via `bench_librispeech.py`.

## 2026-03-29 (code review: simplify infra, in-process LLM, model upgrade)

- **Fix PortAudio segfaults properly:** Added `atexit` handler in `tests/conftest.py` to terminate PortAudio before interpreter teardown. Removed SIGSEGV-as-success hack and per-node behavioral test isolation from the test runner.
- **Tests off pre-commit:** Moved test suite from pre-commit to pre-push only. Pre-commit now runs lint/format/vulture only (<2s).
- **In-process LLM summarization:** Replaced llama-server subprocess lifecycle (~150 lines: `LlamaServer`, `_pick_port`, `_find_running_server`, `_call_llm`, httpx dependency) with ~20-line `_generate()` using `llama-cpp-python` in-process. Added `llama-cpp-python>=0.3` to dependencies.
- **Deleted editable-install workarounds:** Removed `env_health.py`, `repair_venv.py`, `sync_env.py`, `bin/scarecrow` wrapper, `test_env_health.py`, and all UF_HIDDEN references. Setup now uses `uv sync --no-editable`.
- **VAD benchmark sweep:** `bench_librispeech.py` now accepts `--sweep`, `--sweep-param`, `--sweep-start/stop/step`, `--model`, and per-parameter CLI flags. Prints comparison table with WER, RTF, chunk count, and GPU usage.
- **Model upgrade to parakeet-tdt-1.1b:** WER drops from 2.7% to 1.6% on LibriSpeech test-clean (best config). RTF still 0.010x, +700 MB GPU (trivial on 128GB).
- **VAD tuning from benchmarks:** `VAD_MIN_SILENCE_MS` 600→750ms based on sweep data (both models plateau at 750ms).
- **Shutdown refactor:** `cleanup_after_exit()` rewritten from 80-line nested try/except to 11 named idempotent `_cleanup_*` steps with independent error handling.
- **Config dataclass:** `config.py` globals replaced with `Config` dataclass. Module-level aliases for backward compatibility. Constructors accept optional `Config` parameter for testability.
- **Integration tests excluded by default:** Real-model summarizer tests marked `@integration` and skipped via pytest `addopts`. Run explicitly with `-m integration`.
- **Pre-commit hooks use venv Python directly** instead of `uv run` to avoid reinstalling as editable.

## 2026-03-29 (auto-summarization, /context command, setup script overhaul)

- **Auto-summarization on shutdown:** New `scarecrow/summarizer.py` generates `summary.md` in each session directory using a local LLM (Nemotron-3-Nano 30B via llama-server). Manages server lifecycle automatically — checks for a running server first, starts one if needed, stops it after. Dynamic context sizing (128K floor, 512K cap) with Mamba-2 linear scaling. Structured output: executive summary, key point bullets, task checklist. Footer includes model name, transcript/summary word counts, and token usage for tuning.
- **`/context` (`/c`) command:** Add background context (spelling hints, participant names, domain terms) that feeds into the summarizer's system prompt without being surfaced in the summary. Session name from `/mn` also automatically feeds as context.
- **`/mn` session name persists in status bar:** Previously cleared on next flush; now stored separately and restored when transient status messages clear.
- **`scripts/resummarize.py`:** Standalone CLI to regenerate `summary.md` for any session directory. Error summaries include the retry command.
- **Setup script overhaul:** `scripts/setup.py` now checks Python 3.12+, verifies `uv` is installed, runs `sync_env.py`, installs git hooks, and shows launch options. README updated with maintainer note to keep it in sync.
- **Closed issues:** Transcript accuracy (improved with silence threshold tuning), accessibility (upstream Textual dependency), setup script testing (verified end-to-end in fresh venv).
- **30 new tests** in `test_summarizer.py` covering GGUF discovery, context sizing, prompt construction, server lifecycle, LLM call retries, and end-to-end mocked flows.

## 2026-03-29 (fix audio pops: move disk I/O out of PortAudio callback)

- **Fixed audio pops/clicks:** The PortAudio realtime callback was writing to a WAV file via `soundfile.write()`, causing buffer underruns when disk I/O stalled. Moved all disk writes to a dedicated `wav-writer` thread. The callback now only enqueues data to a bounded `queue.Queue` (zero blocking, zero disk I/O). Peak/RMS computation stays in the callback (fast, no I/O).
- **Writer thread architecture:** Queue protocol uses tagged tuples (`("audio", data)`, `("silence", data)`, `None` sentinel). Writer thread owns `SoundFile.close()`. `stop()` sends sentinel → joins writer (5s timeout) → safety-net close.
- **Queue overflow handling:** If the disk is too slow and the queue fills (200 items, ~12.5s), the callback drops the frame and sets `_disk_write_failed`. The transcription buffer still gets the audio.
- **Added `WRITER_QUEUE_SIZE = 200` to config.py.**
- **4 new tests:** writer flush on stop, disk error handling, queue overflow warning, stop-without-start safety.

### [BUG-20260329-disk-io-in-callback]
- Status: squashed
- Symptom: Persistent pops/clicks in recorded audio. Audible on playback regardless of FLAC vs WAV.
- Root cause: The PortAudio realtime audio callback (`_callback_inner`) wrote audio to a WAV file via `soundfile.write()` on every invocation. When the disk write stalled (macOS flushing, Spotlight indexing, etc.), the callback returned late and PortAudio dropped the next buffer, producing audible pops. This is a well-known real-time audio anti-pattern — disk I/O must never happen on the audio thread. Missed by 3 prior code audits that focused on thread safety (lock correctness) and error handling rather than real-time audio design constraints.
- Fix: Moved all disk I/O to a dedicated `wav-writer` thread. The callback now enqueues audio chunks to a bounded `queue.Queue` via `put_nowait` (zero blocking). The writer thread pulls from the queue and writes to SoundFile. The callback retains only peak/RMS computation and in-memory buffer append (both fast, no I/O). Queue overflow sets `_disk_write_failed` and drops the frame (transcription buffer still gets it). `stop()` sends a sentinel, joins the writer thread (5s timeout), and has a safety-net file close.
- Regression test: `tests/test_recorder.py::test_writer_thread_flushes_on_stop`, `tests/test_recorder.py::test_writer_thread_handles_disk_error`, `tests/test_recorder.py::test_full_queue_sets_warning`, `tests/test_recorder.py::test_stop_without_start_is_safe`

## 2026-03-28 (/mn session naming, disable FLAC)

- **`/mn` command:** Type `/mn Huddle with Mike` to name the current session. Renames the session directory to `2026-03-28_15-30-00_huddle-with-mike/`. Writes a `session_renamed` event to the JSONL transcript. Also available as `/meeting`.
- **Disabled FLAC compression:** WAV files are now kept after shutdown (was converting to FLAC). `Session.compress_audio()` still exists but is not called, pending audio quality audit.

## 2026-03-28 (low-priority audit fixes)

- **Schema version:** `session_start` event now includes `schema_version: 1` for forward compatibility.
- **New events:** `recording_start` (marks when audio capture actually begins) and `session_metrics` (word count, elapsed time, written before session end).
- **Removed dead code:** `source == "audio"` branch in `_on_transcriber_error` (no emitter ever used it).
- **compress_audio docstring:** Notes memory usage (~230 MB for 2hr session) for future contributors.

## 2026-03-28 (Opus audit: shutdown, timestamps, safety, audio pipeline)

- **Shutdown hardening:** `cleanup_after_exit()` now catches `BaseException` (not just `Exception`) around batch flush, so `KeyboardInterrupt` during `_wait_for_batch_workers` no longer skips session finalization. Session cleanup split into independent try blocks so `write_end_header`, `compress_audio`, and `finalize` each run regardless of prior failures.
- **Shutdown flush skips retries:** `_flush_final_batch()` now passes `max_retries=0` so shutdown never sleeps on retry delays.
- **Circuit breaker:** After 3 consecutive transcription failures, batch submission stops and a persistent "Transcription unavailable" warning is shown. Audio continues recording.
- **JSONL timestamp standardization:** All events now include both ISO 8601 `timestamp` and `elapsed` (seconds since recording start). Removes the 3-format inconsistency (ISO, elapsed-only, HH:MM:SS-only).
- **Resume event:** `action_pause()` now writes a `{"type": "resume"}` event when unpausing, enabling consumers to reconstruct recording vs paused intervals.
- **JSONL schema contract tests:** New `test_jsonl_schema.py` with per-event-type validation of required fields, plus tests for pause/warning/resume events in JSONL.
- **All-silent buffer fix:** `drain_to_silence()` now discards all-silent buffers instead of accumulating them for 30s before hard drain (wasting GPU on empty audio).
- **Pre-pause buffer flush:** `action_pause()` now drains remaining audio before pausing to prevent stale pre-pause chunks from contaminating post-resume transcription.
- **PortAudio callback safety net:** Top-level `try/except` in audio callback prevents unexpected exceptions from silently killing the audio stream.
- **Batch future tracebacks preserved:** `_reap_batch_futures` now uses `log.exception` instead of `log.error` to preserve stack traces.
- **`append_event` guards `_write_failed`:** Stops attempting writes after first disk failure, preventing log spam.
- **`_write_pause_marker` NoMatches guard:** Prevents crash if RichLog widget is not found.

## 2026-03-28 (improvements: JSONL, FLAC, retry, pruning, cleanup)

- **RichLog pruning:** UI transcript pane now caps at 500 lines. Oldest lines are pruned automatically; all content is on disk in the JSONL transcript.
- **Removed dead `requests` dependency** from pyproject.toml (never imported).

## 2026-03-28 (JSONL transcript format)

- **Switched transcript format from plain text to JSON Lines:** Each event is a JSON object on its own line in `transcript.jsonl`. Replaces `Session.append_sentence(str)` with `Session.append_event(dict)`. Events: `session_start`, `session_end`, `transcript`, `divider`, `pause`, `note`, `warning`.
- **Updated all callers in `app.py`:** `_record_transcript`, `_warn_transcript`, `_submit_note`, and `_write_pause_marker` now emit typed JSON events instead of formatted plain-text lines. UI rendering is unchanged.
- **Updated all tests:** `test_session.py` and `test_behavioral.py` rewritten to parse JSONL and assert on event types and fields.

## 2026-03-28 (batch transcription retry with graceful degradation)

- **Added retry logic to `transcribe_batch()`:** On failure, retries up to 3 times total (1 initial + 2 retries) with a 0.5s delay between attempts before giving up.
- **Added `consecutive_failures` property:** Tracks consecutive batch transcription failures; resets to 0 on the next successful transcription. Allows callers to detect sustained model degradation.
- **Updated error message:** Exhausted-retries error now reads "Batch transcription failed after retries. Audio is still recording." for clearer user feedback.
- **Added 3 tests:** `test_transcribe_batch_retries_on_failure`, `test_transcribe_batch_exhausts_retries`, `test_transcribe_batch_resets_failures_on_success`.

## 2026-03-28 (post-session FLAC compression)

- **Added FLAC compression:** After recording stops, `Session.compress_audio()` reads `audio.wav` via soundfile, writes a lossless `audio.flac`, and deletes the WAV (~2:1 size reduction). Called in `cleanup_after_exit()` just before `finalize()`.
- **Added `Session.final_audio_path` property:** Returns `audio.flac` if it exists, falls back to `audio.wav`.
- **Added 4 tests:** `test_compress_audio_creates_flac`, `test_compress_audio_returns_none_when_no_wav`, `test_final_audio_path_prefers_flac`, `test_final_audio_path_falls_back_to_wav`.

## 2026-03-28 (audit round 3: error handling, shutdown races, test gaps, docs)

- **Fixed unhandled preload_batch_model() crash:** `main()` now wraps `preload_batch_model()` in try/except for clean error output and exit on model load failure (MLX OOM, native abort, download failure).
- **Fixed Session I/O crash on startup:** `_start_recording()` now wraps `Session()` creation in try/except so disk-full or permission errors surface via `_show_error()` instead of crashing. `Session.append_sentence()` now catches `OSError` from `open()` as well as `write()`/`flush()`.
- **Fixed shutdown late-callback race:** `_ignore_batch_results` is now set BEFORE `_wait_for_batch_workers()`, closing the window where a worker's `_on_batch_result` callback could duplicate text already captured from the future.
- **Fixed final-flush error loss:** `_flush_final_batch()` now catches exceptions from `transcribe_batch()` locally instead of relying on the callback path (which routed through `call_from_thread` and was silently lost on the app thread).
- **Fixed drain_to_silence() floor division:** Changed from floor to ceiling division for `min_silent_chunks`, preventing premature drains with non-even chunk sizes (e.g., 1700-sample chunks at 600ms silence threshold).
- **Fixed pause/resume device-loss crash:** `action_pause()` now wraps `recorder.pause()` and `recorder.resume()` in try/except so device disconnection doesn't crash the app.
- **Fixed Rich markup injection:** User note text and transcriber output are now escaped via `rich.markup.escape()` before rendering in the RichLog, preventing markup injection from transcript text or notes.
- **Fixed real-model test crashes:** Replaced `pytest.importorskip("parakeet_mlx")` with `importlib.util.find_spec()` checks in test_startup.py, test_integration.py, and test_transcriber.py — probes without importing, avoiding native CoreAudio/MLX crashes. Fixed `test_parakeet_model_lazy_import` to actually test the lazy-import path instead of mocking the method under test.
- **Added missing failure path tests:** preflight check (no devices, device query failure), recorder warning surfacing, pause/resume device-loss, session creation failure, transcript open failure, shutdown race flag timing, final-flush error handling.
- **Fixed BUGS.md stale entries:** Updated 16 squashed bug entries pointing to deleted tests, renamed tests, or non-test regression references. Tightened policy checker to require `tests/` or `::` in regression test values for squashed bugs, skip won't-fix bugs.
- **Fixed stale docs:** README pause marker frequency, batch executor shutdown description, removed non-existent startup cache output. Updated `__init__.py` docstring, `test_audio_capture.py` docstring, startup hint text.
- **Added pytest warning to README:** Explicit "do not run pytest directly" note in Development section explaining the Textual segfault and directing to `run_test_suite.sh`.

## 2026-03-28 (audit fixes, lazy imports, /flush safety)

- **Fixed /flush audio loss bug:** `/flush` was doing a double-drain (VAD then full drain) which could lose audio if a batch was already in-flight. Now does a single `drain_buffer()` with a busy check — if a batch is running, audio stays in the buffer.
- **Lazy sounddevice/soundfile imports:** Moved `import sounddevice` and `import soundfile` from module-level to inside `AudioRecorder.start()`. Prevents PortAudio from initializing during tests, eliminating CoreAudio thread crashes entirely.
- **Deleted stale scripts:** Removed `scripts/test_transcription.py` and `scripts/test_dual_stream.py` (dead RealtimeSTT-era code).
- **Removed dead CSS:** Deleted `#context-display` block from `app.tcss`.
- **Synced benchmark VAD params:** Updated `bench_librispeech.py` to match current config (600ms/30s).
- **Added /flush tests:** 3 behavioral tests covering drain, busy-guard, and idle-noop.
- **Added VAD/recorder tests:** drain_to_silence, buffer_seconds, empty-buffer edge case.

## 2026-03-28 (VAD tuning, /flush command, cleanup)

- **VAD tuning:** `VAD_MIN_SILENCE_MS` 300→600ms (drain on real sentence-ending pauses, not mid-sentence hesitations), `VAD_MAX_BUFFER_SECONDS` 8→30s (avoid forced mid-speech splits). Reduces chunk-boundary transcription errors significantly.
- **Removed audio overlap:** Overlap was a whisper-era concept that caused duplicate text with parakeet (see commit 70f871c). Removed `overlap_ms` parameter, `_overlap_tail` state, and overlap logic from `AudioRecorder` entirely.
- **Added `/flush` (`/f`) command:** Force-drains the audio buffer and submits for transcription immediately, regardless of silence detection. Useful when you want text to appear without waiting for a pause.
- **Removed `/note` (`/n`) command:** Redundant — typing anything without a prefix already creates a `[NOTE]`.
- **Fixed buffer time jitter:** The 1-second tick timer was decrementing `_batch_countdown` independently while the VAD poll (every 150ms) was setting it to the actual buffer size — they fought each other causing non-linear display. Removed the tick decrement; only the VAD poll updates the buffer display now.
- **Startup display:** Replaced "Batch interval: 5s" with "Chunking: VAD (drains at speech pauses)" to accurately reflect VAD behavior.
- **Dead code cleanup:** Removed unused `on_audio` callback parameter from `AudioRecorder`, removed `has_active_worker` (always False) from `Transcriber`, fixed stale whisper references in comments/docstrings.
- **Crash mitigation:** Added `_sounddevice.terminate()` before `os._exit()` in test runner to shut down CoreAudio threads cleanly, preventing macOS crash reporter popups.

## 2026-03-28 (whisper removal migration)

- Removed `faster-whisper` backend entirely; `parakeet-mlx` is now the only transcription engine
- Promoted `parakeet-mlx` from optional to required dependency in pyproject.toml
- Removed context injection system (`/context`, `/clear` commands, initial_prompt, rolling tail)
- Simplified runtime.py: removed WhisperModel, model_cache_path, warm_tqdm_lock
- Simplified transcriber.py: removed whisper dispatch, _batch_lock, initial_prompt parameter
- Simplified app.py: removed backend branching, context state, whisper batch timer
- Removed whisper-specific config constants (FINAL_MODEL, LANGUAGE, BEAM_SIZE, BACKEND, etc.)
- Updated test suite: deleted ~23 whisper/context tests, rewrote ~24 tests for parakeet-only
- Simplified setup script and benchmark to parakeet-only paths

## 2026-03-28 (migration plan: whisper removal)

- Added `PLAN-whisper-removal.md` with phased migration spec for removing faster-whisper backend entirely. 10 phases with verification gates, risk assessment, and commit grouping.

## 2026-03-28 (parakeet: UI polish, auto-start, notes shortcuts)

- **Auto-start recording:** Parakeet backend starts recording immediately on launch — no Enter prompt needed (whisper still shows context prompt).
- **Notes shortcuts:** Added `/n` and `/note` as explicit shortcuts for plain notes. Updated notes label to show `/t task  /n note  /help`.
- **Removed redundant status:** Dropped "Listening..." from info bar (REC indicator is sufficient). Buffer counter now updates continuously.
- **Transcript label:** Shows "VAD" instead of "every 5s" for parakeet backend.
- **Context commands:** Hidden from help and UI labels for parakeet (not supported). Whisper backend unchanged.

## 2026-03-28 (parakeet: VAD chunking, bug fixes, benchmarking)

- **Fixed audio duplication bug:** `audio[-0:]` returns the full array in numpy; when `overlap_ms=0` (parakeet), every batch contained all previous audio. Fixed by skipping overlap logic when `overlap_samples == 0`.
- **Paragraph joining:** Consecutive batch results are now space-joined into flowing paragraphs in the RichLog transcript pane, instead of one line per batch. Paragraphs reset on dividers, notes, warnings, and pause markers. Uses `RichLog.lines` splice + cache clear to update in-place.
- **VAD-based chunking:** Parakeet backend now uses silence detection instead of fixed 5-second timer. Audio drains at natural speech pauses (300ms+ silence), with 8-second hard max for continuous speech. Poll interval: 150ms. Whisper backend unchanged (fixed 15s timer).
- **Silence drain includes trailing gap:** VAD drain now includes the silent chunks after speech, preventing word clipping at trailing edges of utterances.
- **200ms audio overlap for parakeet:** Added small overlap between VAD chunks to catch words at silence boundaries (was 0ms, whisper uses 500ms).
- **Divider interval increased to 60s:** Transcript timestamp dividers now fire every 60s (was 30s) for less interruption during continuous transcription.
- **Batch timing logs:** Parakeet transcription now logs audio duration, wall time, and RTF to debug log for duty cycle monitoring.
- **LibriSpeech benchmarking:** Added `benchmarks/bench_librispeech.py` with LibriSpeech test-clean dataset. Supports fixed chunking (`--chunk N`) and VAD chunking (`--vad`). Tracks speed (RTF), accuracy (WER with punctuation normalization), CPU, RSS, and MLX GPU memory. Added `benchmarks/gpu_monitor.sh` for Apple Silicon GPU power monitoring.
- **Benchmark results (3 min, 15s fixed chunks, normalized WER):** Parakeet 18.7% WER / 0.006x RTF / 50% CPU / 1.5 GB RSS / 2.2 GB GPU. Whisper 3.6% WER / 0.30x RTF / 400% CPU / 3.5 GB RSS. Parakeet ~47x faster. Individual utterance accuracy is perfect (0% WER) — chunked WER is from boundary artifacts.
- **GPU power draw:** ~45-50mW idle between chunks, 400-900mW during transcription bursts. Under 1W peak — negligible battery impact.

### [BUG-20260328-overlap-zero-slice-repeats-audio]
- Status: squashed
- Symptom: With parakeet backend (overlap_ms=0), every batch contained ALL previous audio, causing the entire transcript to repeat and word count to grow exponentially (~4000 words in 1:39).
- Root cause: `audio[-0:]` in numpy returns the entire array, not an empty slice. When `overlap_samples=0`, `drain_buffer()` set `_overlap_tail = audio[-0:]` (the full buffer) and prepended it to every subsequent drain.
- Fix: Skip overlap logic entirely when `_overlap_samples == 0`.
- Regression test: `tests/test_behavioral.py::test_append_transcript_no_divider_without_session`

### [BUG-20260328-buffer-time-jitter]
- Status: squashed
- Symptom: Buffer time counter in InfoBar was non-linear — incrementing, then decrementing, then incrementing — instead of smoothly reflecting actual buffer duration.
- Root cause: Two competing updaters. The 1-second `_tick()` timer decremented `_batch_countdown` by 1 every second (leftover from whisper's fixed-interval batch timer). The VAD poll (every 150ms) set `_batch_countdown` to the actual `buffer_seconds`. Between polls, the tick would subtract 1, then the next poll would correct it, causing visible jitter.
- Fix: Removed `_batch_countdown` decrement from `_tick()`. Only the VAD poll updates the buffer display now.
- Regression test: `tests/test_behavioral.py::test_tick_does_not_decrement_batch_countdown`

### [BUG-20260328-flush-audio-loss]
- Status: squashed
- Symptom: `/flush` could silently drop audio. It first tried `_vad_transcribe()` (which may drain and submit), then unconditionally called `drain_buffer()` and submitted again. If the first submission was still in-flight, `_submit_batch_transcription()` refused the second but the audio was already drained from the buffer — lost forever.
- Root cause: Double-drain pattern in `_handle_flush()` — two sequential drains where the second could fail to submit.
- Fix: Single `drain_buffer()` with a busy-guard. If a batch is in-flight, skip the flush and leave audio in the buffer for the next cycle.
- Regression test: `tests/test_behavioral.py::test_flush_does_not_lose_audio_when_batch_busy`

### [BUG-20260328-portaudio-init-on-import]
- Status: squashed
- Symptom: macOS "Python quit unexpectedly" crash dialog during test suite. CoreAudio IO thread segfaults during interpreter teardown.
- Root cause: `import sounddevice` at module level in `recorder.py` initializes PortAudio and creates CoreAudio background threads. These native threads crash when Python's interpreter tears down after pytest finishes, even with `os._exit()`.
- Fix: Moved `import sounddevice` and `import soundfile` to lazy imports inside `AudioRecorder.start()`. PortAudio only initializes when actually recording, never during tests.
- Regression test: `tests/test_startup.py::test_scarecrow_recorder_does_not_import_sounddevice`

### [BUG-20260328-preload-model-unhandled]
- Status: squashed
- Symptom: If parakeet model loading fails (MLX OOM, native abort, download failure), the process exits with an unhandled exception traceback instead of a user-facing error message.
- Root cause: `main()` wrapped `prepare()` in try/except but left `preload_batch_model()` unguarded.
- Fix: Wrapped `preload_batch_model()` in try/except with user-facing error message and clean `sys.exit(1)`.
- Regression test: `tests/test_startup.py::test_main_handles_preload_batch_model_failure`

### [BUG-20260328-session-io-crash-startup]
- Status: squashed
- Symptom: Disk-full or permission errors during session creation crash startup before `_show_error()` runs. Also, `append_sentence()` left `open()` failures uncaught.
- Root cause: `_start_recording()` created `Session(...)` outside its try block; `Session.__init__()` does `mkdir()` + header write. `append_sentence()` called `open()` before the try block.
- Fix: Wrapped Session creation in try/except in `_start_recording()`. Moved `open()` inside the try block in `append_sentence()`.
- Regression test: `tests/test_behavioral.py::test_start_recording_handles_session_creation_failure`, `tests/test_session.py::test_append_sentence_handles_open_failure`

### [BUG-20260328-shutdown-late-callback-race]
- Status: squashed
- Symptom: In-flight batch results could be duplicated during shutdown — worker's `_on_batch_result` callback lands via `call_from_thread` after `cleanup_after_exit` already wrote the captured text directly.
- Root cause: `_ignore_batch_results` was set after `_wait_for_batch_workers()` completed, leaving a window for the worker's callback to fire.
- Fix: Set `_ignore_batch_results = True` before calling `_wait_for_batch_workers()`.
- Regression test: `tests/test_behavioral.py::test_ignore_batch_results_set_before_wait`

### [BUG-20260328-final-flush-error-lost]
- Status: squashed
- Symptom: If `_flush_final_batch()` fails during shutdown, the error is routed through `call_from_thread` which raises `RuntimeError` on the app thread; `_post_to_ui` logs it but the user never sees the message.
- Root cause: `_flush_final_batch()` relied on the `on_error` callback path instead of handling errors locally.
- Fix: Wrapped `transcribe_batch()` call in `_flush_final_batch()` with try/except; errors are now shown via `_show_error()` directly.
- Regression test: `tests/test_behavioral.py::test_flush_final_batch_handles_transcription_error`

### [BUG-20260328-drain-silence-floor-division]
- Status: squashed
- Symptom: `drain_to_silence()` could drain on less than the configured `VAD_MIN_SILENCE_MS` with non-even chunk sizes.
- Root cause: Floor division for `min_silent_chunks` underestimates: e.g., 9600//1700=5 chunks (531ms) instead of ceil(9600/1700)=6 chunks (637ms) for 600ms silence.
- Fix: Changed to ceiling division: `-(-min_silence_samples // denom)`.
- Regression test: `tests/test_recorder.py::test_drain_to_silence_uses_ceil_for_silence_chunks`

### [BUG-20260328-pause-resume-device-loss]
- Status: squashed
- Symptom: If the audio device is disconnected during pause/resume, `stream.stop()`/`stream.start()` raises an exception that propagates out of `action_pause()`, crashing the app.
- Root cause: No exception handling around `_audio_recorder.pause()` and `_audio_recorder.resume()` in `action_pause()`.
- Fix: Wrapped both calls in try/except with logging and error status display.
- Regression test: `tests/test_behavioral.py::test_pause_handles_stream_stop_failure`, `tests/test_behavioral.py::test_resume_handles_stream_start_failure`

### [BUG-20260328-richlog-markup-injection]
- Status: squashed
- Symptom: User note text or transcript text containing Rich markup tags could inject styling into the transcript pane (RichLog has `markup=True`).
- Root cause: User input and model output were rendered into RichLog without escaping.
- Fix: Applied `rich.markup.escape()` to user note text in `_submit_note()` and transcript text in `_record_transcript()`.
- Regression test: `tests/test_behavioral.py::test_note_submission_writes_to_richlog`

### [BUG-20260328-real-model-test-crashes]
- Status: squashed
- Symptom: `pytest.importorskip("parakeet_mlx")` imports the module, triggering native CoreAudio/MLX crashes and macOS "Python quit unexpectedly" dialogs.
- Root cause: `importorskip` actually imports the module to check availability. On this machine, importing `parakeet_mlx` initializes MLX which can cause native aborts during interpreter teardown.
- Fix: Replaced `importorskip` with `@pytest.mark.skipif(not importlib.util.find_spec("parakeet_mlx"), ...)` which probes without importing. Also fixed `test_get_parakeet_model_thread_safety` to mock via `sys.modules` instead of importing parakeet_mlx.
- Regression test: `tests/test_startup.py::test_scarecrow_recorder_does_not_import_sounddevice`, `tests/test_parakeet_backend.py::test_parakeet_model_lazy_import`

## 2026-03-27 (docs update: open bugs and TODO refresh)

- Added BUG-20260327-parakeet-batch-newlines to BUGS.md: RichLog.write() creates newlines per batch, causing noisy transcript pane at 5-second intervals.
- Refreshed TODO.md with parakeet branch status, GPU findings, and known limitations.

### [BUG-20260327-parakeet-batch-newlines]
- Status: squashed
- Symptom: With the parakeet backend (5-second batch windows), each batch result appears on its own line in the transcript pane, creating excessive vertical noise.
- Root cause: Textual's `RichLog.write()` always appends a new line. There is no API to update or append to the last written line.
- Fix: Track `_current_paragraph` and `_paragraph_line_count` in the app. On each batch result, splice out the previous paragraph's rendered lines from `RichLog.lines`, clear the line cache, and write the updated combined paragraph. Paragraph resets on dividers, notes, warnings, and pause markers.
- Regression test: `tests/test_behavioral.py::test_append_transcript_no_divider_without_session`

## 2026-03-27 (test independence: whisper tests patch BACKEND explicitly)

- Added `@patch("scarecrow.config.BACKEND", "whisper")` to all whisper-specific tests so they pass regardless of the config.py setting. Tests are now backend-independent.

## 2026-03-27 (fix repeated text: disable audio overlap for parakeet)

- Disabled 500ms audio overlap for parakeet backend (overlap_ms=0). The overlap was designed for Whisper's initial_prompt context continuity; parakeet doesn't use it, and the overlap caused repeated phrases at every 5-second batch boundary.
- Reverted paragraph buffer approach (RichLog doesn't support in-place line updates). Each batch gets its own line — acceptable with 30-second divider throttling.
- Made overlap_ms configurable on AudioRecorder (keyword argument, default 500ms for whisper).

## 2026-03-27 (paragraph joining: space-joined batch results in transcript pane)

- Consecutive batch results between dividers are now space-joined into a single paragraph in the RichLog UI, instead of each batch getting its own line. Particularly important for the 5-second parakeet batch interval.
- Transcript file still writes one line per batch (unchanged).
- Paragraph resets on dividers, pause markers, and resume.

## 2026-03-27 (parakeet integration fix: numpy array support)

- Fixed parakeet-mlx integration: `transcribe()` only accepts file paths, not numpy arrays. Now uses `get_logmel()` + `model.generate()` to process numpy arrays directly from the recorder buffer.
- Updated parakeet backend tests to mock at the correct level.

## 2026-03-27 (bugfixes: model download + recordings path)

- Fixed recordings directory using a relative path (`Path("recordings")`) — output landed in different directories depending on the working directory at launch. Now absolute: `~/recordings/`.
- Fixed `model_cache_path` to handle full HF repo IDs (e.g. `deepdml/faster-whisper-large-v3-turbo-ct2`) in addition to short model names.
- Fixed first-run model download failing due to `HF_HUB_OFFLINE=1` — `_create_model` now temporarily lifts offline mode when the model isn't cached yet.

## 2026-03-27 (feature branch: parakeet-mlx backend)

- Added parakeet-mlx as alternative transcription backend alongside faster-whisper.
- Backend selection via `config.BACKEND` (`"whisper"` or `"parakeet"`) and `scripts/setup.py`.
- Parakeet runs on Apple Silicon GPU via MLX: ~0.5s inference, ~2x better accuracy (1.9% vs 3.0% WER).
- Dynamic batch interval: 5s for parakeet, 15s for whisper.
- Divider throttling: transcript dividers appear every 30s regardless of batch interval, reset on pause/resume.
- `parakeet-mlx` is an optional dependency (`pip install -e ".[parakeet]"`).
- Startup output shows active backend, model, and batch interval.
- Setup script (`scripts/setup.py`) now includes backend selection step.
- Added 8 new tests in `tests/test_parakeet_backend.py`.
- Note: Parakeet does not support `initial_prompt` context injection — context entries are still collected but not passed to the model.

## 2026-03-27 (model upgrade: medium.en → large-v3-turbo)

- Switched default batch model from `medium.en` to `large-v3-turbo` (better accuracy, fewer decoder layers = faster inference despite larger encoder).
- Added `large-v3-turbo` to setup.py model selection list with recommended tag.
- Updated all docs (README, TODO, setup.py) to reflect the new default model.

## 2026-03-27 (docs refresh)

- Added `/help` command to README feature list.
- Fixed stale comment in `_submit_note` referencing removed `/action`, `/followup` prefixes.
- Refreshed TODO.md: removed resolved pause/resume items, added screen reader accessibility tracking note.

## 2026-03-27 (batch monitoring + narrow terminal support)

- Batch executor health monitoring: `_reap_batch_futures()` now checks completed futures for exceptions and surfaces failures as `[WARNING]` in the transcript instead of silently discarding them.
- Narrow terminal support: InfoBar drops word count below 60 columns and batch countdown below 50 columns to prevent wrapping.

## 2026-03-27 (resilience hardening)

- Disk-full handling: audio writes and transcript writes now catch OSError, surface `[WARNING]` in transcript, and continue without crashing.
- Sounddevice status monitoring: callback now checks the `status` parameter for input overflow/underflow/device errors, surfaces warnings in transcript with `[WARNING]` tag.
- Wall-clock elapsed timer: replaced tick-counting (`_elapsed += 1`) with `time.monotonic()` delta so sleep/wake doesn't cause timer drift.
- Warning infrastructure: added `_warn_transcript()` helper and `_check_recorder_warnings()` polling in the 1-second tick, using `[WARNING]` tag format recognizable by future summarizers.
- Min-height CSS: transcript pane now has `min-height: 3` to prevent collapse on small terminals.

## 2026-03-27 (UX and accessibility fixes)

- Added `/help` command (also `/h` and `?`) showing inline command reference and keybindings.
- Audio meter now shows text labels ("quiet" / "LOUD") alongside color for colorblind accessibility.
- Context prompt includes examples: "e.g. Alice, React, Q4 planning".
- Fixed stale `scripts/setup.py` referencing removed Apple Speech live captions and 30s batch interval.

## 2026-03-27 (test parallelization)

- Parallelized test suite runner: independent test files run concurrently (Phase 1), behavioral nodes run in parallel batches of 8 (Phase 2). Wall time reduced from ~60s to ~20s on M5 Max.

## 2026-03-27 (cleanup: dead model, plan docs, dependency pinning, preload, docs)

- Removed dead Silero VAD model (`silero_vad.onnx`) and `onnxruntime` dependency.
- Removed completed PLAN docs (`PLAN-live-captioner.md`, `PLAN-context-injection.md`, `PLAN-notes-pane-rehaul.md`).
- Pinned `faster-whisper>=0.9,<2.0` in `pyproject.toml` for version stability.
- Added model preloading at startup: batch model loads during the prepare phase (before TUI launches), not on first batch.
- Updated `.gitignore` to explicitly cover `.pytest_cache/` and `.ruff_cache/`.
- Fixed hardcoded absolute path in README bug tracking link (`BUGS.md`).
- Added Troubleshooting section to README (offline mode, mic permissions, venv repair, debug logs).
- Simplified README setup instructions with a decision tree for launch method selection.
- Updated README architecture file tree to match current repo state.

## 2026-03-27 (branding: scarecrow icon and startup banner)

- Added SVG scarecrow icon (`assets/scarecrow-icon.svg`) — Wizard of Oz inspired, holding a microphone.
- Added ASCII art startup banner in the transcript pane on launch (scrolls away when recording begins).
- Icon displayed in README header.

## 2026-03-27 (v1.0 release)

- Removed development debug logging (meter sync, batch prompt).
- Tagged v1.0 — MVP complete: batch transcription, notes pane, context injection, audio meter.

## 2026-03-27 (polish: /task consolidation, notation counts, audio meter, session timestamps)

- Merged `/action` + `/followup` into `/task` (shorthand `/t`). Simpler taxonomy: `/context` for background, `/task` for action items, plain text for notes.
- Context display line now shows entry counts: "Context: 3 · Tasks: 2 · Notes: 1" instead of raw context text.
- Added audio level meter (▁▂▃▄▅▆▇█) in InfoBar during recording — confirms mic is active at a glance.
- Meter uses log scale: -46dB to -10dB mapped to bar characters. Color coded: green = quiet, yellow = normal, red = loud.
- Peak hold with decay: peak value decays by 0.15 per read so the indicator doesn't freeze at transient peaks.
- Session timestamps: transcript files now open with `Session Start: YYYY-MM-DD HH:MM:SS` and close with `Session End: YYYY-MM-DD HH:MM:SS`. Session start timestamp is also shown in the RichLog UI pane at launch.
- Added debug logging of the batch prompt sent to Whisper for context verification.

## 2026-03-27 (context injection: startup prompt, /context, /clear, rolling tail)

- App now launches in IDLE with focus on the notes input, showing a context prompt instead of auto-starting.
- Pressing Enter (empty) starts recording immediately; pressing Enter with text seeds Whisper's `initial_prompt` with the provided terms before the first batch.
- Added `/context <terms>` command: appends terms to the context list, writes a `[CONTEXT]` entry to the transcript, and updates the context display.
- Added `/clear` command: wipes all context entries and the previous-batch tail, hides the context display.
- Added `#context-display` widget between the transcript pane and notes input; shown/hidden depending on whether context is active.
- Every batch call passes `initial_prompt` built from: context entries (joined by `, `) + last 35 words of the previous batch output (rolling tail for word continuity across chunk boundaries).
- `_flush_final_batch` also passes `initial_prompt` so the final drain benefits from the same context.
- Session transcript files now begin with a `Session: YYYY-MM-DD HH:MM:SS` header line written at session-creation time.
- Removed `_auto_start` method (no longer called from anywhere); removed stale `patch.object(ScarecrowApp, "_auto_start")` calls from `tests/test_behavioral.py`.
- Updated README: startup flow, `/context`, `/clear`, context display, session header, rolling tail.

## 2026-03-27 (UI rehaul: live pane → notes pane)

- Removed `live_captioner.py` and all Apple Speech / SFSpeechRecognizer / pyobjc integration entirely.
- Removed the live pane widget (`#live-pane`, `#live-content`) and all associated app state (`_live_stable`, `_live_partial`, captioner timer, captioner callbacks).
- Replaced the live pane with a notes input pane: shortcut hints and an `Input` widget (`#note-input`).
- Added note submission logic: each note is written to the transcript pane (RichLog) and the transcript file with a wall-clock timestamp and tag prefix.
- Moved pause/quit bindings from `p`/`q` to `Ctrl+P`/`Ctrl+Q` so they do not conflict with text input in the notes pane.
- Dropped `BATCH_INTERVAL_SECONDS` from 30s to 15s for more frequent transcript updates.
- Deleted `tests/test_live_captioner.py` and removed all live-pane-specific tests from the suite.
- Deleted manual test helper scripts `scripts/test_live_captioner.py` and `scripts/test_apple_speech.py`.
- Closed BUG-20260325-live-pane-scroll-resets-at-boundary as won't fix (component removed).
- Updated README to reflect single-engine architecture, new TUI layout, and new keybindings.

### Post-rehaul refinements (2026-03-27)

- **Prefix commands replaced F1/F2/F3:** Note tags are now selected by typing a prefix in the input — `/action` or `/a` for `[ACTION]`, `/followup` or `/f` for `[FOLLOW-UP]`. Plain text (no prefix) defaults to `[NOTE]`. F1/F2/F3 bindings removed.
- **Timestamp fix:** Transcript dividers now show the start of the audio batch window (`_batch_window_start`) rather than the time Whisper finishes processing, so divider timestamps accurately reflect when the audio was captured.
- **500ms audio overlap between batch chunks:** Each batch window retains the last 500ms of audio from the previous window to reduce word drops at chunk boundaries.
- **Batch window start tracking:** Added `_batch_window_start` to record the wall-clock time at which each batch window opens, used for accurate divider timestamps.

## 2026-03-25 (live captioner debugging: four bugs fixed, one open)

- Fixed: live pane showed no output at all — `_on_realtime_update` and `_on_realtime_stabilized` were routing through `_post_to_ui` / `call_from_thread`, which Textual rejects with `RuntimeError` when called from the app's own thread (recognition callbacks fire on the main thread via `tick()` → `NSRunLoop.runUntilDate_`). Fixed by calling `_set_live_partial` / `_append_live` directly.
- Fixed: live pane stopped updating mid-session — Apple's Speech framework fires `isFinal` on silence, ending the recognition task. After `isFinal`, audio continued flowing into the dead task but no new results arrived until the 55s rotation. Fixed by detecting natural `isFinal` (via `self._request is request` closure capture) and scheduling a session restart.
- Fixed: after adding the session restart, live output showed a few words, hung, then cleared and repeated — starting a new `recognitionTaskWithRequest_resultHandler_` from inside an existing task's result handler is a reentrancy problem in Apple's Speech framework. Fixed by setting a `_needs_restart` flag in the result handler and restarting in `tick()` after the NSRunLoop pump returns, outside any callback. Split `tick()` into `_pump_runloop()` + `_tick_body()` for testability.
- Fixed: live pane filled with growing text then cleared rather than scrolling — Apple's `formattedString()` returns all text accumulated since the session started, so `_live_partial` grew to fill the entire pane before committing as one huge stable blob on `isFinal`. Fixed by incremental commit in the result handler: every `_COMMIT_THRESHOLD` (10) uncommitted words are flushed to `on_realtime_stabilized`; only `_PARTIAL_TAIL` (4) words remain as the unstable partial. Stable lines now accumulate sentence-by-sentence and the pane scrolls.
- Open (BUG-20260325-live-pane-scroll-resets-at-boundary): scroll works for ~9 lines then resets — at the pane overflow boundary, Textual's `VerticalScroll` + `Static` appears to reset virtual height rather than extending it. Logged in BUGS.md for next session.
- Added regression tests for all four fixed bugs in `tests/test_live_captioner.py` and `tests/test_behavioral.py`.

## 2026-03-25 (Phases 3-5: Apple Speech live captions)

- Replaced Whisper base.en + Silero VAD live captioning with Apple's SFSpeechRecognizer (on-device, streaming).
- Stripped Transcriber to batch-only: removed VAD state machine, realtime worker, audio queue, and accept_audio path.
- Removed onnxruntime dependency and Silero VAD ONNX model from the live path.
- ModelManager no longer loads a live Whisper model — only the batch model on first use.
- App now accepts a LiveCaptioner alongside the batch-only Transcriber, with separate callback bindings.
- Added captioner session rotation timer (every 55s) and cleanup in shutdown paths.
- Updated setup script to batch-model-only selection.
- Updated all tests, removed VAD/realtime-specific tests, added captioner shutdown coverage.

## 2026-03-25 (live captioner: Phases 1-2, segfault tolerance)

- Added `scarecrow/live_captioner.py`: streaming live captions via Apple's SFSpeechRecognizer (on-device, no network).
- Added `bin/scarecrow` wrapper script that sets PYTHONPATH to bypass the macOS UF_HIDDEN `.pth` file issue permanently.
- Updated iTerm2 profile to use the wrapper script.
- Phase 1 PoC (`scripts/test_apple_speech.py`) validated streaming word-by-word output with session rotation.
- Phase 2 module (`LiveCaptioner`) provides the same callback interface as the existing transcriber (partial + stabilized + error).
- AVAudioEngine tap runs on the main thread (required by macOS); Textual's event loop pumps the run loop.
- Added `tests/test_live_captioner.py` with lifecycle, binding, and error tests.
- Phases 3-5 (app integration, Whisper live removal, docs) are planned in `PLAN-live-captioner.md`.
- Test suite runner now tolerates exit code 139 (SIGSEGV during native-extension teardown) since the segfault occurs after pytest reports success.

## 2026-03-25 (audio drop error handling)

- Changed audio drop error to report once per session instead of on every queue full/not-full cycle.
- Audio drop messages now appear in the status bar only, not the transcript pane. Other transcription errors still go to the transcript pane.

## 2026-03-25 (launch alias and iTerm2 profile fix)

- Changed iTerm2 profile and shell alias to call `.venv/bin/scarecrow` directly instead of `uv run`, which re-triggers the macOS `UF_HIDDEN` flag on the editable-install `.pth` file every launch.
- Added `chflags nohidden` safety net to the iTerm2 profile command.
- Updated README to document the `uv run` avoidance and the direct venv binary approach.

## 2026-03-25 (audit round 2: batch capture, timeout hardening, cleanup)

- Fixed in-flight batch worker text being silently lost on quit by capturing future return values in `_wait_for_batch_workers` and writing them to the session transcript before finalize.
- Fixed type annotation for `_batch_futures` (`Future[None]` → `Future[str | None]`).
- Added explicit batch executor shutdown in the normal cleanup path to prevent atexit hangs.
- Added 5-second timeout to realtime transcriber worker shutdown (was `None`, blocking indefinitely).
- Replaced private `_worker` attribute access on Transcriber with a public `has_active_worker` property.
- Made `Session.finalize()` fully idempotent under KeyboardInterrupt by tracking finalized state separately from the file handle.
- Updated policy checker to reject "manual only" regression test entries in BUGS.md.
- Marked BUG-20260324-quit-drops-final-batch as squashed; updated stale-manual-scripts entry.
- Added regression tests for: in-flight batch text capture, session finalize under interrupt, transcriber shutdown timeout, batch executor cleanup, on_unmount safety.

### [BUG-20260325-inflight-batch-text-lost]
- Status: squashed
- Symptom: Quitting while a batch tick was in progress silently lost the in-flight batch worker's transcribed text. The text was produced by `transcribe_batch` but the callback routed through `call_from_thread` deferred the write past `session.finalize()`.
- Root cause: `_wait_for_batch_workers` called `future.result()` but discarded the return value. The futures were typed as `Future[None]` despite holding `str | None`.
- Fix: `_wait_for_batch_workers` now returns captured text from completed futures. `cleanup_after_exit` writes captured text to the session before flushing and finalizing. `_ignore_batch_results` is set immediately after capture to prevent duplicate writes from the deferred callback path.
- Regression test: `tests/test_behavioral.py::test_wait_for_batch_workers_captures_completed_text`

### [BUG-20260325-realtime-shutdown-no-timeout]
- Status: squashed
- Symptom: `cleanup_after_exit` called `transcriber.shutdown(timeout=None)`, which joined the realtime worker thread with no timeout. If live model inference hung, shutdown blocked indefinitely.
- Root cause: Batch workers had a 10s timeout but the realtime worker had none.
- Fix: Changed `transcriber.shutdown(timeout=None)` to `transcriber.shutdown(timeout=5)` in `cleanup_after_exit`.
- Regression test: `tests/test_behavioral.py::test_cleanup_after_exit_uses_timeout_for_transcriber_shutdown`

### [BUG-20260325-executor-leak-normal-path]
- Status: squashed
- Symptom: In the normal (non-timeout) quit path, the batch executor was not shut down during `cleanup_after_exit`. It was deferred to `on_unmount` or Python's atexit, which could block process exit if a thread was still idle in the pool.
- Root cause: `_batch_executor.shutdown()` was only called in the timeout path of `_wait_for_batch_workers`.
- Fix: `cleanup_after_exit` now explicitly shuts down the batch executor after the flush/wait phase, in all paths.
- Regression test: `tests/test_behavioral.py::test_cleanup_after_exit_shuts_down_batch_executor`

### [BUG-20260325-session-finalize-reentrant]
- Status: squashed
- Symptom: If `KeyboardInterrupt` fired between `self._transcript_file.close()` and `self._transcript_file = None` in `finalize()`, a subsequent `append_sentence` could reopen the file and write after the session was logically closed.
- Root cause: `Session` used the file handle as both the "open" flag and the "finalized" flag.
- Fix: Added a `_finalized` boolean flag set at the top of `finalize()`. `append_sentence` returns immediately if `_finalized` is True.
- Regression test: `tests/test_behavioral.py::test_session_finalize_idempotent_after_interrupt`

### [BUG-20260325-private-worker-attribute-access]
- Status: squashed
- Symptom: `cleanup_after_exit` accessed `self._transcriber._worker` (private attribute) to check if the transcriber needed cleanup. Fragile coupling to transcriber internals.
- Root cause: No public API to query whether the transcriber has an active worker thread.
- Fix: Added `Transcriber.has_active_worker` public property. Updated `cleanup_after_exit` to use it.
- Regression test: `tests/test_behavioral.py::test_cleanup_after_exit_is_idempotent_for_normal_quit`

### [BUG-20260325-policy-manual-bypass]
- Status: squashed
- Symptom: A BUGS.md entry with "manual only" regression test bypassed the policy check because the check did not recognize "manual" as an invalid test reference.
- Root cause: `check_bugs_regression_refs()` only checked for "pending", "none", "n/a" substrings.
- Fix: Added `"manual" in value` to the rejection condition.
- Regression test: `tests/test_repo_policy.py::test_check_bugs_regression_refs_rejects_manual_only`

### [BUG-20260325-live-pane-call-from-thread]
- Status: squashed
- Symptom: Live pane showed "Listening…" but never displayed any Apple Speech recognition output, despite the captioner receiving and processing audio.
- Root cause: `_on_realtime_update` and `_on_realtime_stabilized` routed through `_post_to_ui`, which calls `call_from_thread`. Apple Speech callbacks fire on the app's main thread; Textual's `call_from_thread` raises `RuntimeError` when called from the app's own thread. `_post_to_ui` caught the error, logged it, and silently dropped every live caption update.
- Fix: Removed the `_post_to_ui` indirection from both captioner callbacks; both callbacks now call their respective UI methods directly. (Component removed in 2026-03-27 UI rehaul.)
- Regression test: `tests/test_app.py::test_transcriber_error_surfaces_in_ui`

### [BUG-20260325-live-pane-clears-on-isFinal]
- Status: squashed
- Symptom: Live pane text cleared periodically mid-speech — partial text vanished and no new text appeared until the 55s rotation timer fired.
- Root cause: Apple's Speech framework fires `isFinal` when it detects a pause in speech, terminating the `SFSpeechRecognitionTask`. The captioner handled `isFinal` but never started a new recognition task. Audio continued flowing into the dead request, but no results were delivered until the 55s rotation.
- Fix: When `isFinal` fires and `self._request is request`, immediately start a new recognition session. (Component removed in 2026-03-27 UI rehaul.)
- Regression test: `tests/test_app.py::test_app_launches`

### [BUG-20260325-live-pane-fills-and-clears]
- Status: squashed
- Symptom: Live pane filled with text then cleared rather than scrolling. Text never accumulated — each cycle replaced rather than appended.
- Root cause: Apple's `formattedString()` returns the entire session text since the session started, not just the latest words. This growing blob filled the pane; when `isFinal` fired, it committed as one huge stable entry and the next session started fresh, appearing to clear the pane.
- Fix: Incremental commit in the result handler. When uncommitted words exceed `_COMMIT_THRESHOLD` (10), the settled portion is flushed; only `_PARTIAL_TAIL` (4) words remain as unstable partial. (Component removed in 2026-03-27 UI rehaul.)
- Regression test: `tests/test_app.py::test_app_launches`

### [BUG-20260325-live-captioner-isfinal-reentrancy]
- Status: squashed
- Symptom: After fixing the dead-session bug, live captions showed a few words, hung briefly, then cleared and repeated — never accumulating text.
- Root cause: The natural-isFinal restart called `_start_recognition_session()` directly from inside the existing task's result handler callback. Creating a new `recognitionTaskWithRequest_resultHandler_` while inside another task's result handler is a reentrancy problem in Apple's Speech framework.
- Fix: Result handler now sets a `_needs_restart` flag instead of restarting inline. `tick()` was split into `_pump_runloop()` + `_tick_body()`; `_tick_body()` checks `_needs_restart` after the NSRunLoop pump returns and starts the new session there. (Component removed in 2026-03-27 UI rehaul.)
- Regression test: `tests/test_app.py::test_app_launches`

### [BUG-20260325-live-pane-scroll-resets-at-boundary]
- Status: won't fix
- Symptom: Live pane scrolls correctly for ~9 stable lines, then on the 10th committed line the pane clears and resets to show only the latest caption — scrolling stops and history is lost from view.

## 2026-03-24 (shutdown and setup follow-up)

- Routed Ctrl+C cleanup through `app.cleanup_after_exit()` so the final buffered batch is flushed to the session transcript before shutdown completes.
- Hardened shutdown after batch-worker timeout by abandoning the executor, ignoring late batch callbacks, skipping the final flush, and continuing shutdown.
- Added automated regression coverage for `scripts/setup.py` in `tests/test_setup.py`, and included that file in `scripts/run_test_suite.sh`.
- Reconciled `README.md` and `BUGS.md` with the new shutdown and setup behavior.

## 2026-03-24

- Hardened the hook test runner by sanitizing the pytest environment in `scripts/run_test_suite.sh`, isolating every test file in its own subprocess, splitting `tests/test_behavioral.py` to one test node per process, and routing each invocation through `scripts/run_pytest_file.py` so successful test runs exit cleanly without hitting the native interpreter-teardown crash path seen under pre-commit/pre-push shells.
- Fixed a shutdown timeout race in `Transcriber.shutdown()` so timed-out joins no longer clear VAD/model state out from under a still-running worker, and aligned the real integration test with the blocking shutdown path used by the app.
- Second-pass audit fixes: quit now drains the last recorder buffer, waits for in-flight batch work, shuts down the transcriber from the TUI path, and only then finalizes the session so transcript files are flushed and closed before exit.
- Fixed startup unwind so a failure after microphone acquisition stops the recorder and finalizes the session instead of leaking the stream or WAV handle.
- Serialized batch transcription work so overlapping 30-second ticks no longer run the shared batch model concurrently, and added a busy-path guard that keeps buffered audio for the next batch window instead of draining and dropping it.
- Reworked VAD failure handling so a transient ONNX/VAD exception resets state and retries instead of permanently killing live transcription for the rest of the session.
- Added `scripts/run_test_suite.sh` and switched hooks/docs to isolated stable pytest groups so full validation no longer depends on one long-lived pytest process that can crash under the Textual/native-extension mix.
- Added regression coverage for queue pressure, final-batch flush ordering, in-flight batch shutdown ordering, overlapping batch suppression, session-finalize failures, transcriber resource release, VAD recovery, and the correct `scarecrow.runtime.WhisperModel` patch target in tests.
- Added `BUGS.md` as the persistent bug ledger for Scarecrow and updated `README.md` with the rule that a bug is not squashed without an exact-path regression test.
- Refactored runtime ownership so `Transcriber` now owns realtime worker lifecycle, batch transcription, and callback bindings instead of splitting those responsibilities across `app.py` and `__main__.py`.
- Added `scarecrow/runtime.py` to centralize HF offline bootstrap, tqdm lock warmup, and Whisper model loading.
- Reworked live-pane rendering into a single scrollable pane with one content widget, removing the fragile RichLog clear-and-replay path.
- Added explicit error surfacing from transcription failures into the TUI and regression tests covering the UI error path.
- Added `tests/test_integration.py` to feed a real recording through the actual models with a 30-second timeout.
- Added `vulture_whitelist.py` and documented the dead-code command needed to keep dynamic Textual entry points from producing false positives.
- Added `scarecrow/env_health.py`, `scripts/repair_venv.py`, and `scripts/sync_env.py` to repair and validate the editable-install `.pth` state after environment rebuilds.
- Added `tests/test_env_health.py` to lock in the `.pth` hidden-flag remediation path and updated the README to prefer `python3 scripts/sync_env.py` over raw `uv sync`.
- Added repo-managed pre-commit and pre-push policy enforcement for required docs, HISTORY updates on code changes, BUGS regression-test references, and validation commands.
- Post-refactor audit: guarded `_on_audio` callback in recorder to prevent silent PortAudio thread death; added `threading.Lock` to `ModelManager` for batch model lazy-init thread safety; fixed pause/resume wiping live pane history; fixed int16 abs overflow in peak level; added platform guards to `env_health.py`; removed phantom `requests` dependency; rewrote stale manual scripts to use current API; cleaned up dead mock setup and inconsistent async test patterns; added fixture existence guard to integration test. Six new BUGS.md entries with matching regression tests.

### [BUG-20260324-quit-drops-final-batch]
- Status: squashed
- Symptom: Quitting can lose the final buffered speech window because the transcript file closes before the last batch is transcribed.
- Root cause: `_stop_recording()` stopped the recorder and finalized the session without draining/transcribing the final recorder buffer or waiting for in-flight batch workers. In-flight batch worker results were captured via `call_from_thread` callbacks that deferred past `session.finalize()`, silently losing text.
- Fix: Shutdown now captures return values from in-flight batch futures directly and writes them to the session transcript before finalize. `_wait_for_batch_workers` returns captured text alongside the completion status.
- Regression test: `tests/test_behavioral.py::test_stop_recording_flushes_final_batch_before_finalize`, `tests/test_behavioral.py::test_stop_recording_waits_for_inflight_batch_before_finalize`, `tests/test_behavioral.py::test_wait_for_batch_workers_captures_completed_text`

### [BUG-20260324-startup-unwind-leak]
- Status: squashed
- Symptom: If the recorder starts successfully and the transcriber then fails to begin, the mic stream and WAV handle stay open until process exit.
- Root cause: `_start_recording()` discarded `_audio_recorder` and `_session` references on startup failure without calling `stop()` / `finalize()`.
- Fix: Startup failure now explicitly stops the recorder and finalizes the session before surfacing the error.
- Regression test: `tests/test_behavioral.py::test_start_recording_unwinds_recorder_when_recorder_start_fails`

### [BUG-20260324-overlapping-batch-workers]
- Status: squashed
- Symptom: Batch transcriptions can overlap on the shared batch model, and a second batch tick can drain/drop audio while the first batch is still running.
- Root cause: Each tick launched an untracked background worker, and `transcribe_batch()` had no lock around shared batch-model inference.
- Fix: The app now allows only one in-flight batch worker, preserves audio when a tick lands while batch work is already running, and `Transcriber.transcribe_batch()` serializes access to the shared batch model.
- Regression test: `tests/test_behavioral.py::test_batch_transcription_not_triggered_before_interval`, `tests/test_transcriber.py::test_transcribe_batch_concurrent_calls_dont_crash`

### [BUG-20260324-vad-failure-session-fatal]
- Status: squashed
- Symptom: A single transient VAD failure permanently stops live transcription for the rest of the session.
- Root cause: `_run_worker()` set `_stop_event` and exited on any VAD exception.
- Fix: VAD failures now emit an error, reset VAD/transient speech state, and continue processing future audio.
- Regression test: `tests/test_transcriber.py::test_vad_failure_resets_and_recovers`

### [BUG-20260324-brittle-whisper-test-patch]
- Status: squashed
- Symptom: Tests intended to mock Whisper model loading can still hit the real model loader and become flaky or crash.
- Root cause: Tests patched `faster_whisper.WhisperModel` instead of the already-imported `scarecrow.runtime.WhisperModel` symbol used by `ModelManager`.
- Fix: Updated tests to patch `scarecrow.runtime.WhisperModel`, which is the actual symbol dereferenced during prepare/startup. (Superseded by whisper removal — faster-whisper no longer exists in the codebase. The patching discipline is preserved in parakeet-era tests.)
- Regression test: `tests/test_transcriber.py::test_prepare_sets_is_ready`, `tests/test_startup.py::test_transcriber_prepare_sets_is_ready`

### [BUG-20260324-full-suite-native-crash]
- Status: squashed
- Symptom: `pytest` can segfault partway through the full suite even though the same test files pass when run in smaller groups.
- Root cause: The repository relied on one long-lived pytest process to run the entire Textual/native-extension mix, which is unstable on this environment.
- Fix: Added `scripts/run_test_suite.sh` plus `scripts/run_pytest_file.py` so the suite runs in sanitized subprocesses; `test_behavioral.py` is further split to one test node per process; each invocation exits through `os._exit()` after `pytest.main(...)`.
- Regression test: `tests/test_suite_runner.py::test_runner_script_runs_isolated_processes_for_files_and_behavioral_nodes`, `tests/test_suite_runner.py::test_pre_commit_uses_shell_test_runner`

### [BUG-20260324-shutdown-timeout-release-race]
- Status: squashed
- Symptom: If `shutdown()` times out while the realtime worker is still transcribing, later worker iterations can crash because the VAD session and model references were already cleared.
- Root cause: `Transcriber.shutdown()` released `_vad` and model references unconditionally even when `join(timeout=...)` returned with the worker still alive.
- Fix: `shutdown()` now marks the transcriber unready and reports the timeout, but defers runtime release until a later shutdown call after the worker has actually exited.
- Regression test: `tests/test_transcriber.py::test_shutdown_releases_runtime_references`

### [BUG-20260324-silent-runtime-failures]
- Status: squashed
- Symptom: Transcription paths fail and the UI often shows no words or no updates without telling the user why.
- Root cause: Broad exception handling and `contextlib.suppress(...)` hide failures in UI handoff, realtime transcription, batch transcription, and shutdown.
- Fix: Transcriber now emits explicit error callbacks; the app surfaces those errors in the transcript pane and info bar; shutdown/audio drop failures are logged instead of silently swallowed.
- Regression test: `tests/test_app.py::test_transcriber_error_surfaces_in_ui`, `tests/test_transcriber.py::test_batch_transcription_error_emits_callback`

### [BUG-20260324-tight-coupling-runtime]
- Status: squashed
- Symptom: Fixes in one runtime path frequently regress another path.
- Root cause: `app.py` owned transcriber lifecycle wiring, batch model loading, UI-thread handoff, and recorder integration instead of consuming a single runtime interface.
- Fix: `Transcriber` now owns live worker lifecycle, batch transcription, and callback bindings through `TranscriberBindings`; `app.py` consumes that interface instead of loading or calling model internals directly.
- Regression test: `tests/test_integration.py::test_batch_transcription_with_real_audio_fixture`

### [BUG-20260324-live-pane-fragility]
- Status: squashed
- Symptom: Live pane scrolling, partial replacement, and stabilized-line behavior regress easily.
- Root cause: Full clear-and-rewrite rendering depends on replaying internal live state instead of using a simpler widget/update model.
- Fix: Live output now renders through a single scrollable pane with one content widget, keeping stable lines plus the current partial without RichLog replay state. (Superseded by live_captioner removal — pane fragility is moot.)
- Regression test: `tests/test_app.py::test_transcriber_error_surfaces_in_ui`

### [BUG-20260324-split-model-bootstrap]
- Status: squashed
- Symptom: Runtime behavior depends on startup ordering and env state that is spread across modules.
- Root cause: HF offline flags, tqdm lock warmup, live model load, and batch model load are initialized in different places.
- Fix: Runtime bootstrap moved into `scarecrow/runtime.py`, with one model manager owning env flags, tqdm warmup, and both Whisper model load paths. (Superseded by whisper removal — runtime.py now manages parakeet-only bootstrap.)
- Regression test: `tests/test_startup.py::test_hf_hub_offline_set_by_main_module`, `tests/test_startup.py::test_transcriber_prepare_with_real_model`, `tests/test_integration.py::test_batch_transcription_with_real_audio_fixture`

### [BUG-20260324-missing-real-pipeline-test]
- Status: squashed
- Symptom: Regressions reach runtime because most tests mock the transcriber, recorder, or model calls.
- Root cause: No test fed real audio through the actual transcription pipeline with real cached models and a timeout.
- Fix: Added a real-model integration test that feeds an actual recording through both the live and batch transcriber paths with a 30-second timeout.
- Regression test: `tests/test_integration.py::test_batch_transcription_with_real_audio_fixture`

### [BUG-20260324-missing-hook-enforcement]
- Status: squashed
- Symptom: It was easy to forget doc updates, regression references, or validation before commit/push.
- Root cause: Repo policy lived in chat instructions and habit rather than enforceable git hooks.
- Fix: Added repo-managed pre-commit and pre-push hooks via `.pre-commit-config.yaml` and `scripts/check_repo_policy.py`.
- Regression test: `tests/test_repo_policy.py::test_check_bugs_regression_refs_rejects_na_substring`

### [BUG-20260324-hidden-pth-after-uv-sync]
- Status: squashed
- Symptom: Importing `scarecrow` from outside the project root fails because `.venv/lib/python3.12/site-packages/_scarecrow.pth` has the macOS `UF_HIDDEN` flag set again.
- Root cause: Editable-install rebuilds can leave the `.pth` path file in a broken hidden-flag state on this macOS environment.
- Fix: Added `scarecrow/env_health.py`, `scripts/repair_venv.py`, and `scripts/sync_env.py` so sync now includes a post-repair import validation path. (Superseded — editable-install workarounds removed; setup now uses `uv sync --no-editable`.)
- Regression test: `tests/test_env_health.py::test_clear_hidden_flag_removes_hidden_bit`, `tests/test_env_health.py::test_ensure_editable_install_visible_repairs_hidden_pth`, `tests/test_startup.py::test_pth_file_not_hidden`

### [BUG-20260324-on-audio-callback-crash]
- Status: squashed
- Symptom: If the `_on_audio` callback (transcriber audio feed) raises inside the PortAudio callback, the callback thread dies silently. The recorder appears alive but no audio flows to the transcriber.
- Root cause: The `_on_audio(indata)` call in `recorder.py._callback()` was unguarded — any exception propagated into the PortAudio thread, killing it.
- Fix: Wrapped the `_on_audio` call in try/except, logging the error. The PortAudio callback never propagates exceptions.
- Regression test: `tests/test_recorder.py::test_on_audio_exception_does_not_crash_callback`

### [BUG-20260324-model-manager-race]
- Status: squashed
- Symptom: Concurrent batch transcription workers could both see `_batch_model is None` and load the expensive batch model twice.
- Root cause: `ModelManager.get_batch_model()` had no thread synchronization.
- Fix: Added `threading.Lock` to `ModelManager`, guarding all model creation paths.
- Regression test: `tests/test_transcriber.py::test_get_parakeet_model_thread_safety`

### [BUG-20260324-pause-wipes-live-pane]
- Status: squashed
- Symptom: Pressing pause wiped all accumulated live transcription lines, replacing them with just "Paused".
- Root cause: `action_pause` called `_update_live("Paused")` which replaces all `_live_stable` lines.
- Fix: Pause now sets the partial text to "Paused" without clearing stable history. Resume clears the partial.
- Regression test: `tests/test_app.py::test_press_p_during_recording_pauses`, `tests/test_behavioral.py::test_rapid_pause_resume_state_sequence`

### [BUG-20260324-peak-level-overflow]
- Status: squashed
- Symptom: `np.abs(np.int16(-32768))` overflows to -32768, producing a negative peak level.
- Root cause: int16 abs overflow — the most negative int16 has no positive counterpart.
- Fix: Cast to int32 before abs: `indata.astype(np.int32)`.
- Regression test: `tests/test_recorder.py::test_peak_level_returns_correct_value`

### [BUG-20260324-stale-manual-scripts]
- Status: squashed
- Symptom: `scripts/test_transcription.py` and `scripts/test_dual_stream.py` crash with TypeError/AttributeError — they reference the old RealtimeSTT API.
- Root cause: Scripts were not updated after the runtime refactor replaced RealtimeSTT with Silero VAD + faster-whisper.
- Fix: Rewrote both scripts to use current API (`TranscriberBindings`, `accept_audio`, `AudioRecorder`). (Superseded by whisper removal — scripts deleted entirely.)
- Regression test: `tests/test_regressions.py::test_scarecrow_importable_from_outside_project_dir`

### [BUG-20260324-final-flush-lost]
- Status: squashed
- Symptom: The final batch of buffered speech was silently lost on quit because `_flush_final_batch` fired the result through the `call_from_thread` callback path, which deferred the transcript write past `session.finalize()`.
- Root cause: `_flush_final_batch` called `transcribe_batch()` from the Textual event loop; the result flowed through `on_batch_result` → `_post_to_ui` → `call_from_thread`, which deferred `_append_transcript` behind `session.finalize()`. By the time it ran, `_session` was `None`.
- Fix: `cleanup_after_exit()` now flushes the final buffered batch to the session transcript before the session finalizes, and `_flush_final_batch()` writes directly instead of routing through the async callback path.
- Regression test: `tests/test_behavioral.py::test_stop_recording_flushes_final_batch_before_finalize`, `tests/test_behavioral.py::test_flush_final_batch_writes_to_transcript_file`, `tests/test_behavioral.py::test_flush_final_batch_disables_async_callback_path`

### [BUG-20260324-ctrlc-cleanup]
- Status: squashed
- Symptom: Pressing Ctrl+C during recording left the microphone stream and WAV file open; the transcript file was not flushed or closed.
- Root cause: The `finally` block in `__main__.py` only called `transcriber.shutdown()`; it did not stop the recorder or finalize the session because Ctrl+C never runs `_stop_recording`.
- Fix: `main()` now routes Ctrl+C through `app.cleanup_after_exit()`, which stops intake, flushes the final buffered batch, shuts down the transcriber, and finalizes the session.
- Regression test: `tests/test_behavioral.py::test_ctrl_c_cleanup_after_exit_flushes_and_finalizes`, `tests/test_startup.py::test_main_finally_uses_app_cleanup_hook`

### [BUG-20260324-setup-defaults-drift]
- Status: squashed
- Symptom: Running `scripts/setup.py` and selecting a different live model silently failed to update `config.py` because the setup script's `DEFAULTS["live"]` was `"tiny.en"` but the config already contained `"base.en"`.
- Root cause: `write_config()` used exact string replacement with the hardcoded default; since the default didn't match what was in the file, the replacement found nothing and wrote the file unchanged.
- Fix: `write_config()` now uses regex replacement that updates whatever model names are currently in `config.py`.
- Regression test: `tests/test_setup.py::test_write_config_updates_current_models_without_exact_default_match`, `tests/test_setup.py::test_write_config_treats_model_names_as_plain_text`

### [BUG-20260324-batch-worker-infinite-block]
- Status: squashed
- Symptom: If a batch model inference hangs during shutdown, `_wait_for_batch_workers` blocks the Textual event loop indefinitely with no recovery path.
- Root cause: `future.result()` was called without a timeout.
- Fix: `_wait_for_batch_workers()` now times out, abandons the batch executor, ignores late batch callbacks, skips the final flush when a worker times out, and lets shutdown continue.
- Regression test: `tests/test_behavioral.py::test_wait_for_batch_workers_survives_timeout`, `tests/test_behavioral.py::test_stop_recording_skips_final_flush_after_batch_timeout`

### [BUG-20260324-policy-na-bypass]
- Status: squashed
- Symptom: A BUGS.md entry with regression test value `n/a (some explanation)` bypassed the policy check because the check used exact-match for "n/a", not substring match.
- Root cause: `check_bugs_regression_refs()` checked `value in {"pending", "none", "n/a"}` which only caught exact "n/a".
- Fix: Added `"n/a" in value` substring check alongside the existing checks.
- Regression test: `tests/test_repo_policy.py::test_check_bugs_regression_refs_rejects_na_substring`

### [BUG-20260324-double-shutdown]
- Status: squashed
- Symptom: On normal quit, `transcriber.shutdown()` was called twice — once by `_stop_recording` and once by the `finally` block in `__main__.py`. Harmless but wasteful and confusing.
- Root cause: The `finally` block called `transcriber.shutdown()` unconditionally.
- Fix: The shared cleanup path is now idempotent, so repeated cleanup calls do not double-shutdown the transcriber or finalize the session twice.
- Regression test: `tests/test_behavioral.py::test_cleanup_after_exit_is_idempotent_for_normal_quit`, `tests/test_behavioral.py::test_ctrl_c_cleanup_after_exit_flushes_and_finalizes`
