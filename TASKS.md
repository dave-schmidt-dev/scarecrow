# Tasks

> Active plan (crit/high review remediation, 2026-07-01): ~/Documents/Projects/.plans/scarecrow/crit-high-review-remediation-2026-07-01-tasks.md
> Completed plan (15 review findings, 2026-06-30, shipped 8ff4528): ~/Documents/Projects/.plans/scarecrow/implement-project-review-findings-2026-06-30-tasks.md
> Active plan: ~/Documents/Projects/.plans/scarecrow/voice-fingerprint-library-2026-06-10-tasks.md
> Completed plan (Task 9, 2026-06-10): ~/Documents/Projects/.plans/scarecrow/summary-review-correction-loop-2026-06-10-tasks.md
> Completed plan (Task 9 follow-up, 2026-06-10): ~/Documents/Projects/.plans/scarecrow/targeted-edit-mode-2026-06-10-tasks.md

Status key: `pending | in progress | done | blocked`

## Rules

- Never overwrite — always append.
- Update status as work progresses.
- Only mark `done` after verification (tests pass, behavior confirmed).
- New sessions get new timestamped sections.
- Keep tasks small and actionable — one unit of work each.

## [2026-06-09] — Migrated from TODO.md (doc restructure)

### Task 1: Signal-level echo cancellation (AEC)
- **Status:** pending
- **Description:** Structural fix for speaker-bleed echo; replaces transcript-level suppression races. Use Apple voice-processing I/O (`setVoiceProcessingEnabled` on AVAudioEngine input node; system output is the far-end reference), dual-stream capture (processed stream for STT, raw stream for the archived WAV/FLAC). Recommend a spike first: measure what voice processing does to mic character (band-limiting, AGC, noise suppression) and its interaction with gain presets and VAD thresholds.
- **Context:**
  - The critical invariant of the current transcript-level design: mic batches must never complete before the matching sys batch (echo filter can only match against already-transcribed sys text). Currently held by sys-first drain order in `_on_vad_poll` plus mic force-drains phase-locked to every speech-gated sys batch.
  - Known limitations of the shipped fix: ~1.25s pause window (speech inside sys's silence-detection window still bundles with bleed) and short bleed flushes (<8 matching words) can slip the consecutive-run filter as small fragments.
  - Fallback if AEC stalls — approach 2, partial sub-batch suppression: `_is_duplicate` in `scarecrow/echo_filter.py` returns (suppress, kept_prefix, kept_suffix); caller emits kept fragments (min-length guard >= 3 words). Risks: mid-sentence splits, word-offset reconstruction from text.split().
  - Code notes: the echo filter's "consecutive-run" strategy **used to** match mic words against the sys word *bag* (unordered) — **fixed 2026-06-30 (F10)**: it now matches the longest common *contiguous* run against the ordered word list, so scattered common words no longer trip the run counter (see HISTORY.md). The `<8-word` short-fragment leak remains the open part of this task. `is_sys_echo` exists but is deliberately never called (sys is the authoritative source, never suppressed).
  - Evidence sessions in ~/recordings/: 2026-06-09_14-49-54 (blast radius), 2026-06-09_14-30-19 (cap=7s regression), 2026-06-09_15-03-01 (silence-ms regression), 2026-06-09_15-43-59 (phase-drift leak + pause-fix confirmation). Debug log: ~/.cache/scarecrow/debug.log — suppressions log as `Echo suppressed mic→sys (run=N): ...`.
  - **2026-06-10 live recurrence (user-reported):** session 2026-06-10_10-27-53 (~14.5 min doctor video call) — heavy sys→mic bleed past the shipped transcript-level filter: ≥28/160 mic-column lines are short fragments of sys speech (fuzzy-match within ±6 s; e.g. mic "okay so we're looking at the last" at 0:37 vs sys "okay so we're looking at the last thirty days snapshot..."). Mic column 160 events vs sys 54 — fragments match the known `<8-word` consecutive-run filter gap above. Use this session as a regression fixture for the AEC spike.
- **Blocked by:** none
- **Tests:** spike first (no formal tests until approach is chosen); done-when conditions require: bleed attenuated at signal level such that podcast audio over speakers produces no mic-column transcripts with the echo filter disabled, live-tested across continuous playback + pause-and-speak; raw archive audio unaffected; tests cover the dual-stream plumbing.
- **Done when:**
  - Bleed is attenuated at the signal level such that podcast audio over speakers produces no mic-column transcripts with the echo filter disabled
  - Live-tested across continuous playback + pause-and-speak scenarios
  - Raw archive audio unaffected (dual-stream: processed for STT, raw for WAV/FLAC)
  - Tests cover the dual-stream plumbing

### Task 2: Voice fingerprint library — live verification
- **Status:** pending (implementation shipped 2026-06-10, recorded in HISTORY.md; only live verification remains)
- **Description:** The library (capture per-cluster embeddings → store on review-accept → cosine-match + suggest next session) is implemented and unit-tested; the `speakers precompute / label / calibrate / list / show / prune / rebuild` CLI shipped. What remains is user-side live verification.
- **Done when:**
  - Overnight precompute run + real-archive labeling completed against actual sessions.
  - A confirmed speaker in session N is auto-suggested with confidence in session N+1's live review prompt.

### Task 4: Ship-quality summarizer backend (cloud opt-in)
- **Status:** pending
- **Description:** Local Gemma 4 26B MoE (MLX) is the default — fast, private, accurate enough for typical calls. Add optional `--summarizer-backend=claude` / `=gpt` flag for "ship quality" runs (board calls, legal review, multi-hour sessions where local drifts). Implementation: thin shim that pipes the same system+user prompt to `claude -p` or `codex exec`; reuses `_strip_reasoning()` and the structured 3-section output contract. Don't disturb the local default flow — additive, opt-in per session. Consider: cost guard (token cap before invocation), Bitwarden Secrets Manager for API keys. Trigger options: CLI flag, env var, or re-run via `scripts/resummarize.py --backend claude`.
- **Blocked by:** none
- **Tests:** unit tests for the shim; integration test against a real session with mock backend
- **Done when:**
  - `--summarizer-backend=claude` (or `=gpt`) produces a valid structured summary
  - Local default path is unchanged
  - Cost guard and BWS key injection are in place

### Task 6: Live captions (speculative)
- **Status:** pending
- **Description:** Short-buffer preview via Parakeet, replaced by VAD-final text. Parakeet at 0.010x RTF makes less than 1s preview latency feasible. Speculative text visually distinct from committed transcript. No Apple Speech dependency — pure Parakeet path. An exploratory prototype already exists at `scripts/live_caption_prototype.py`.
- **Blocked by:** none
- **Tests:** exploratory / prototype phase; formal tests TBD when approach is chosen
- **Done when:**
  - Speculative captions appear in the TUI with <1s latency and are replaced by VAD-final text on commit

### Task 7: Todoist integration
- **Status:** pending
- **Description:** Push `[TASK]` items to Todoist at session end (or on demand).
- **Blocked by:** none
- **Tests:** mock Todoist API; verify task items are pushed with correct content
- **Done when:**
  - `[TASK]` items from a session are pushed to Todoist and visible in the inbox

## [2026-06-10]

### Task 10: pyannote 3.1 embedding extraction MPS→CPU fallback on long-form mic audio
- **Status:** pending
- **Description:** Discovered during 2026-06-10 archive bootstrap on M5 Max. Diarization RTF degrades super-linearly with mic-audio length: 5.8 min sys = 0.032×, 35.8 min mic = 0.138×, 56.3 min mic = 0.480×. `sample <pid> 1` on the live process showed hot frames in `at::native::slow_conv2d_forward_cpu` (literal `_cpu` symbol from `libtorch_cpu.dylib`); Activity Monitor showed GPU at ~0% while CPU stayed pegged. Stage 2 of pyannote's pipeline (wespeaker-resnet34 embedding extraction) appears to silently fall back to CPU on long inputs.
- **Investigation steps:**
  1. Reproduce on a single ≥45-min mic audio file in isolation (single-session precompute); confirm CPU-only frames via `sample` and GPU=0 via powermetrics or Activity Monitor.
  2. Read pyannote 4.0.4 source (`Pipeline`, `Inference`, `Audio` chunking) for the `.to(device)` and chunk-size decisions in the embedding path. Identify the demotion site.
  3. Check pytorch MPS backend for explicit CPU fallback on the Conv2D shapes wespeaker uses.
  4. Try forcing `embedding.to(torch.device("mps"))` after pipeline construction in `_load_pipeline` and measure RTF on the same long-form fixture.
- **Mitigation if root cause is structural:** chunk long mic audio before handing to pyannote in `precompute_session` (apply the live segmenter's `SEGMENT_DURATION_SECONDS = 3600` policy to files exceeding some threshold, e.g. 30 min). Live pipeline already segments at 1-hour boundaries, so the live path is unaffected.
- **Side question (embedding precision):** if pyannote's CPU fallback path produces numerically different embeddings than the MPS path (different float precision, different conv kernels), then library samples admitted from the slow mic-bootstrap sessions are subtly different from samples from MPS-path sys sessions. At the 0.55–0.70 cosine-similarity thresholds the library matches on, this is almost certainly noise-level — but if cross-session matching ever feels "off" between mic-bootstrap samples and sys-recorded samples for the same person, this is a candidate cause. Validate by computing cosine similarity between an MPS-extracted and CPU-extracted embedding from the same audio chunk; should be ≥0.99 for the fallback to be benign.
- **Blocked by:** none
- **Tests:** RTF regression test on a synthetic fixture (≥30 min mic audio); assertion that the embedder runs on the requested device (mock or introspect via pytorch device hooks).
- **Done when:**
  - Root cause identified (which line demotes to CPU, why)
  - Either the fallback is forced back to MPS, OR pre-chunking sidesteps it
  - Long-form mic precompute RTF improves to within 2× of short-form RTF

## [2026-06-25]

### Task 11: Harden audio device-refresh beyond the menu path (optional follow-up)
- **Status:** pending (optional) — core BT-unplug fix shipped + live-verified 2026-06-25 (see HISTORY.md); these are robustness extensions only.
- **Context:** The menu-open refresh (`app._sync_audio_devices_if_stale`) and the device-loss watchdog fix (`recorder.default_device_changed` / `restart_stream`) are done and verified. Two edges remain, neither blocking:
  1. **Unattended recovery:** wire the PortAudio refresh into `_check_device_loss` so background recovery (not just an explicit Ctrl+V open) sees the post-unplug table. Deferred originally to avoid cycling PortAudio from a timer while a live sys-tap stream is open — would need the same stop-recorders/re-resolve-by-name ordering, plus care around the tap aggregate.
  2. **Same-count swaps:** the staleness signal is a CoreAudio device *count* delta, so it misses a device swapped for another with no net count change. If this ever bites, switch to an identity signal (set of CoreAudio device UIDs) instead of a count.
- **Done when:** either edge is closed with a regression test, or the edge is confirmed not worth handling and this task is retired.

## [2026-06-30] — Project-review remediation follow-ups

The 2026-06-30 whole-project review (`reports/2026-06-30-project-review.html`) is fully remediated for its 15 itemized findings (see HISTORY.md 2026-06-30). These are the deferred follow-ups surfaced during that work.

### Task 12: Migrate live speaker review to per-segment provenance
- **Status:** pending
- **Description:** `diarizer.label_events` now consumes `speakers_segments.json` (per-segment `{label: name}`), but the live post-session review `speaker_review.prompt_for_speaker_review` still writes only the flat `speakers.json`. Consequence (intentional, safe): live multi-segment sessions show generic "Speaker N" names on segments >1 until an offline `speakers label` run produces `speakers_segments.json`. To restore real per-segment names live, migrate `prompt_for_speaker_review` to the per-(segment, cluster) approach `speaker_bootstrap.label_session` already uses (which writes `speakers_segments.json`), or have it call that path. Also addresses F9b's cross-segment cluster/centroid conflation in the review pass.
- **Blocked by:** none
- **Tests:** live-path test that a multi-segment review writes `speakers_segments.json` and names do not swap or degrade across the boundary.
- **Done when:** a live multi-segment session review yields correct per-segment names in `summary.html`/`summary.md` without an offline labeling pass.

### Task 13: Emit `segment_boundary` on every segment bump (or count source-change events)
- **Status:** pending
- **Description:** Pre-existing (not introduced by the review fixes, confirmed during F1/F5 work): sys-source switches and input-device switches bump `_current_segment` but write `sys_source_changed` / `input_device_changed`, not `segment_boundary`. The in-process pipeline (`post_exit_cleanup`) uses the live `_current_segment`, so a normal run diarizes those segments; but the standalone `resummarize`/reprocess path derives `n_segments` from `segment_boundary` counts (`__main__._count_segments`) and therefore under-counts, orphaning the post-switch `audio_seg{N}.wav` from diarization. Fix: write a `segment_boundary` on every segment bump, or make `_count_segments` also count source/device-change bump events.
- **Blocked by:** none
- **Tests:** reprocess a session that had a mid-session sys-source switch; assert every audio segment is diarized/summarized.
- **Done when:** `n_segments` on the standalone path matches the number of on-disk audio segments after any mid-session bump.

### Task 14: Release the soundfile handle when `AudioRecorder.start()` fails
- **Status:** pending (low priority)
- **Description:** Pre-existing: on a failed `start()` the code sets `_audio_recorder = None` without calling `stop()`, leaking the already-opened `SoundFile` handle and its writer thread (sites in `_finalize_rotation`/helper and `_switch_input_device`). Call `stop()`/close before dropping the reference.
- **Blocked by:** none
- **Done when:** a failed recorder start leaves no open file handle or live writer thread (assert via a mock or resource check).

### Task 15: Address the 81 un-itemized verified review findings + Chapter-4 cleanups
- **Status:** pending (backlog)
- **Description:** The review verified 96 findings but itemized only the top 15 (now fixed). The remaining 81 (crashes on corrupt input, NaN-corruption paths, event-loop edge cases, and the bulk of the cleanup/convention set) plus the "reasonable but refuted" cleanups from the report's Chapter 4 (cross-module private-import smells, footer-parsing duplication, `html_report.py:800` multi-word-name split) are real maintainability work. Not blocking; address after the data-integrity work has soaked. Source: `reports/2026-06-30-project-review.html` Chapters 3–4.
- **Blocked by:** none
- **Done when:** the list is triaged into concrete tasks or explicitly closed as won't-fix.
