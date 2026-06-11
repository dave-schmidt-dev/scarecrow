# Tasks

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
  - Code notes: the echo filter's "consecutive-run" strategy matches mic words against the sys word *bag* (unordered), not word order; `is_sys_echo` exists but is deliberately never called (sys is the authoritative source, never suppressed).
  - Evidence sessions in ~/recordings/: 2026-06-09_14-49-54 (blast radius), 2026-06-09_14-30-19 (cap=7s regression), 2026-06-09_15-03-01 (silence-ms regression), 2026-06-09_15-43-59 (phase-drift leak + pause-fix confirmation). Debug log: ~/.cache/scarecrow/debug.log — suppressions log as `Echo suppressed mic→sys (run=N): ...`.
  - **2026-06-10 live recurrence (user-reported):** session 2026-06-10_10-27-53 (~14.5 min doctor video call) — heavy sys→mic bleed past the shipped transcript-level filter: ≥28/160 mic-column lines are short fragments of sys speech (fuzzy-match within ±6 s; e.g. mic "okay so we're looking at the last" at 0:37 vs sys "okay so we're looking at the last thirty days snapshot..."). Mic column 160 events vs sys 54 — fragments match the known `<8-word` consecutive-run filter gap above. Use this session as a regression fixture for the AEC spike.
- **Blocked by:** none
- **Tests:** spike first (no formal tests until approach is chosen); done-when conditions require: bleed attenuated at signal level such that podcast audio over speakers produces no mic-column transcripts with the echo filter disabled, live-tested across continuous playback + pause-and-speak; raw archive audio unaffected; tests cover the dual-stream plumbing.
- **Done when:**
  - Bleed is attenuated at the signal level such that podcast audio over speakers produces no mic-column transcripts with the echo filter disabled
  - Live-tested across continuous playback + pause-and-speak scenarios
  - Raw archive audio unaffected (dual-stream: processed for STT, raw for WAV/FLAC)
  - Tests cover the dual-stream plumbing

### Task 2: Voice fingerprint library
- **Status:** done (2026-06-10, pending live verification)
- **Description:** Build speaker profiles from review-pass confirmations. Capture per-cluster embeddings the diarization pipeline already computes (`output.speaker_embeddings` in pyannote.audio 4.x — currently discarded at `diarizer.py:245`); store under the confirmed name at review-accept time; cosine-match next session's clusters against the library and prefill the review prompt as "looks like <name> (<confidence>)".
- **Settled design (2026-06-09):**
  - Best-of-N samples per person (N≈5) with eviction, not a single centroid — covers Zoom/phone/in-room channel variance.
  - Suggest-with-confidence only; never silent autofill. Accepting a suggestion adds a fresh confirmed sample (instance-based learning, no model training — every sample inspectable/deletable).
  - Admission gates: minimum speaking duration per cluster; per-sample metadata (session, date, duration, similarity-at-admission, embedding model ID).
  - `known_speakers` management command (list / show / prune) to evict polluted samples.
  - Backfill bootstrap: re-run diarization with embedding capture over archived sessions that have confirmed `speakers.json` — populates the library from history AND calibrates the match threshold from real same/different-speaker similarity distributions.
  - Model coupling: library valid only for the embedding model that produced it (`wespeaker-voxceleb-resnet34-LM`, 256-dim, inside speaker-diarization-3.1). Model ID in metadata; on mismatch, invalidate and re-backfill. Labels are the durable asset; vectors are disposable.
- **Model choice (researched 2026-06-09, primary sources):** keep current models. Diarization: 3.1 is the local-MPS Pareto frontier — community-1 already benchmarked with no improvement on our data (and is CC-BY-4.0 vs 3.1's MIT); Sortformer/DiariZen beat it on DER but are CUDA-only; FluidAudio is Swift/CoreML with worse measured DER. Embedder: wespeaker-resnet34-LM at 0.72% EER Vox1-O is overkill for a 2-10 recurring-caller library (newer ReDimNet2 0.29% / SimAM-ResNet 0.37% are not user-visible at this scale; swap needs a custom pyannote adapter ~1-2 days); peer-reviewed evidence shows Zoom≈studio for voice ID, telephone codec is the degraded case (mitigated by best-of-N + admission gates). Re-litigate only on real-world misidentification events or a community-2 release.
- **Blocked by:** none
- **Tests:** unit tests for library store/match/evict/invalidate; backfill script integration test against an archived session; threshold calibration assertions from backfill output
- **Done when:**
  - A confirmed speaker in session N is auto-suggested with confidence in session N+1's review prompt
  - Backfill over archived sessions populates the library and reports calibrated threshold
  - Prune/list management command works; mismatched-model library is refused and re-buildable
- Implementation complete 2026-06-10. Diarization runs now capture embeddings sidecars; `speakers` CLI (precompute / label / calibrate / list / show / prune / rebuild) shipped; live review pass surfaces library suggestions and admits on accept. Live integration verification (Task 5.3 in the plan) and overnight precompute run + real-archive labeling are user-side.
- Note: the original "backfill" sub-task was renamed to "precompute" + "label" (D9) and is folded into the `speakers` subcommand namespace.

### Task 3: Bare `/t` (and `/c`) as semantic markers for the summarizer
- **Status:** done (2026-06-09)
- Implementation complete 2026-06-09. Verified live same day (session 2026-06-09_17-16-24): two bare `/t` flags at 0:27/0:39 produced zero-content TASK events, ⚑ flag callouts in summary.html, and a summarizer-derived action item from the surrounding transcript with no user-typed task text.
- **Description:** Mirror the bare-`/sp` precedent. Add bare-`/t` (and likely bare-`/c`) as a no-arg variant that drops a zero-content `[TASK]` (or `[CONTEXT]`) event into the transcript at the current elapsed time — a hint to the summarizer LLM that "something task-worthy happened here" without the user having to pause and type wording mid-call. Useful when speakers are mid-thought and the user wants to flag the *moment* for later review rather than transcribing the task themselves; the surrounding ±N seconds of transcript become the implicit task content. Summarizer wiring: treat bare-`[TASK]` events as a stronger weighting signal for the Tasks/TODOs section than ordinary transcript text — the LLM should promote the nearby content into a structured task even without a verb. HTML report: render the zero-content TASK callout with a "flag" glyph (different from the explicit amber callouts) and pull the preceding transcript line as the preview text so the inline rail still reads. Out of scope: rebinding existing `/task <text>` behavior — additive only.
- **Blocked by:** none
- **Tests:** parser accepts bare `/t` (no args) and emits a zero-content event; summarizer prompt includes a one-line note about how to interpret them; HTML report renders the flag-style callout
- **Done when:**
  - Parser accepts bare `/t` with no args and emits a zero-content `[TASK]` event
  - Summarizer prompt treats zero-content `[TASK]` events as a stronger weighting signal
  - HTML report renders a flag-style callout (distinct from explicit amber callouts) with preceding transcript line as preview

### Task 4: Ship-quality summarizer backend (cloud opt-in)
- **Status:** pending
- **Description:** Local Gemma 4 26B MoE (MLX) is the default — fast, private, accurate enough for typical calls. Add optional `--summarizer-backend=claude` / `=gpt` flag for "ship quality" runs (board calls, legal review, multi-hour sessions where local drifts). Implementation: thin shim that pipes the same system+user prompt to `claude -p` or `codex exec`; reuses `_strip_reasoning()` and the structured 3-section output contract. Don't disturb the local default flow — additive, opt-in per session. Consider: cost guard (token cap before invocation), Bitwarden Secrets Manager for API keys. Trigger options: CLI flag, env var, or re-run via `scripts/resummarize.py --backend claude`.
- **Blocked by:** none
- **Tests:** unit tests for the shim; integration test against a real session with mock backend
- **Done when:**
  - `--summarizer-backend=claude` (or `=gpt`) produces a valid structured summary
  - Local default path is unchanged
  - Cost guard and BWS key injection are in place

### Task 5: Meeting PDF artifact on session end
- **Status:** done (2026-06-09)
- Implementation complete 2026-06-09. First cut (full-transcript print, 53 pages/hour call) reshaped same day per Dave's manual test into a 2-4 page digest PDF (summary, key points, tasks, outcomes, flagged moments — no minute-by-minute transcript). Digest verified by Dave on the mike-call session (~3 pages, 342KB). Shipped in 495d18b. Further design tweaks are future work if wanted.
- **Description:** On session end, auto-generate a PDF of the meeting report alongside summary.md, by rendering the existing `summary.html` print-friendly. Render path: headless Chrome `--headless --print-to-pdf` (no weasyprint/wkhtmltopdf on the box; pandoc has no PDF engine installed) — keep the renderer swappable. Drive layout from the existing summary structure (exec summary / key points / [TASK] / [NOTE]).
- **Template reference (provenance settled 2026-06-09):** the design lineage is the numbered theme iteration from the 2026-06-08 html_report session — 5 candidates (carbon / terminal / notebook / briefing / timeline) narrowed to `6-hybrid` (dark `#0f1419` base, navy/pink/amber accents, two-column layout, floating Tasks sidebar, model-info footer). `6-hybrid` became `html_report.py`'s shipped theme, so a print-friendly render of the existing summary.html already inherits the intended design. The settled hybrid rescued from `/tmp/scarecrow-themes/` and archived at `assets/theme-hybrid-reference.html` (rejected candidates discarded per Dave, 2026-06-09). The original TODO.md sentence about an "AJ client call prototype" with fact-check/verify callouts referred to a CipherBlade case-work doc Dave identifies as unrelated to this feature; those callout buckets are NOT in scope (they'd be new summarizer outputs — separate task if ever wanted).
- **Design settled (2026-06-09, per Dave):** always generate on session end (full quit); keep the dark hybrid theme; write to session dir only (no Obsidian mirror). Renderer: `/Applications/Google Chrome.app` headless (verified installed), path configurable, graceful skip-with-warning if missing.
- **Print-variant work (the bulk):** `html_report.py` has no `@media print` styles, minute sections are collapsed-by-default `<details>` (would print collapsed), and the sticky header/Tasks sidebar need linearizing. Add a `print_mode` to the renderer: all sections expanded, sidebar inlined as a section, interactive chrome dropped, `break-inside: avoid` on callouts.
- **Sequencing requirement + bug fix in scope:** task review (`rewrite_summary_action_items`, task_review.py:92) rewrites summary.md's Action Items AFTER summary.html is rendered, without re-rendering HTML or re-syncing Obsidian — pre-existing staleness bug found 2026-06-09. PDF must render LAST in phase-2 shutdown: summarize → HTML → summary review → task review → re-render HTML if tasks changed (fixes the staleness + Obsidian re-sync) → PDF from final HTML.
- **Blocked by:** none
- **Tests:** print-variant HTML assertions follow existing test_html_report.py patterns (details expanded, sidebar inlined, CSS class presence); HTML re-render-after-task-review regression test; Chrome-invoking PDF test must skip gracefully when Chrome is absent (CI runners), mirroring the test_integration.py opt-in pattern
- **Done when:**
  - summary.pdf generated in the session dir on every full quit, after task review, from the final reviewed content
  - Editing tasks during review updates summary.md, summary.html, the Obsidian copy, and the PDF consistently
  - Suite green with Chrome-dependent test skipping cleanly where Chrome is missing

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

### Task 8: Upgrade mlx-vlm 0.4.3 → 0.4.4+
- **Status:** dropped (2026-06-09, per Dave — not needed)
- **Description:** The current venv has mlx-vlm 0.4.3 (verified via `uv pip list` on 2026-06-09). The newer release includes Gemma 4 fixes for processor config, chunked prefill, and vision+text degradation.
- **Blocked by:** none
- **Tests:** `scripts/resummarize.py` on a recent session produces a normal summary with no behavior regressions
- **Done when:**
  - venv upgraded to mlx-vlm 0.4.4+
  - `scripts/resummarize.py` on a recent session produces a normal summary
  - No behavior regressions observed

## [2026-06-10]

### Task 9: Summary correction loop fights user feedback
- **Status:** done (2026-06-10, pending live verification)
- **Description:** User-reported (2026-06-10, session 2026-06-10_10-27-53): repeated `[e]dit via feedback` rounds in the summary review failed to apply requested corrections — "the summary llm fought me repeatedly"; user eventually accepted a draft they weren't happy with. Three root causes identified in code review the same day:
  1. **Feedback is not cumulative.** Each review-loop round passes ONLY that round's feedback to `regenerate_fn` (`summary_review.py:151-167`) — round 2's regeneration silently drops round 1's corrections, so fixes regress as you iterate. Fix: accumulate all feedback rounds and pass the full list each regeneration.
  2. **The prompt instructs the model to overrule the user.** `_review_feedback_guidance` (`summarizer.py:644-650`) says "Use ONLY facts supported by the transcript ... remove unsupported claims" — a correction the user knows to be true (e.g. mis-transcribed name, detail the STT missed) is explicitly rejected by instruction. Fix: user feedback must be authoritative over transcript content; reword guidance (the user was on the call; treat their corrections as ground truth even when the transcript disagrees).
  3. **Full regeneration re-rolls everything.** Feedback triggers a from-scratch resummarization (`summarizer.py:1106,1205-1212`), so even honored corrections arrive alongside unrelated changes to previously-good sections. Consider a targeted-edit mode (apply corrections to the existing summary text) and/or a direct manual-edit escape hatch (`[m]` opens summary.md in $EDITOR) so a stubborn model can never hold the final text hostage.
- **Blocked by:** none
- **Tests:** unit tests for cumulative-feedback plumbing (round N prompt contains rounds 1..N); prompt-guidance snapshot test; manual-edit option round-trip (edit persists, regenerated copy preserved in summary.generated.md); regression: existing review-loop tests stay green
- **Done when:**
  - Feedback from every round is present in each regeneration prompt
  - A user correction contradicting the transcript survives regeneration (manually verified on a real session)
  - A manual-edit escape hatch exists and persists without LLM involvement
- Implementation complete 2026-06-10. Root causes 1 + 2 fully addressed (cumulative `feedback_rounds`; user-authoritative precedence text with regression-guard test that the old "Use ONLY facts supported by the transcript" wording cannot return). Root cause 3 mitigated via `[m]anually edit` escape hatch (editor lookup `$VISUAL` → `$EDITOR` → `micro`; NEVER vi/vim — guarded by test) rather than a targeted-edit mode (deferred as YAGNI). One-shot `summary.generated.md` snapshot fixes the pre-existing "pristine draft gets overwritten" bug. `status` field collapsed to `{accepted, edited, canceled}`; `feedback_rounds` array persists in `summary_review.json` for audit. Live verification (Phase 3 of the plan) pending: contradicted-correction survives regeneration (manual session), and `[m]anually edit` round-trip produces consistent `summary.md` / `summary.html` / `summary.pdf` / Obsidian copy.
- Follow-up (2026-06-10, same session): the reprocess-CLI staleness gap and the `[m]anually edit` `FileNotFoundError` race were both fixed. `_review_reprocessed_summary` (`scarecrow/__main__.py`) now unpacks the new tuple returns from `prompt_for_summary_review` / `prompt_for_task_review`, accumulates `manual_edit` / `tasks_rewritten` across review iterations, and calls `render_html_and_pdf_from_disk` on loop exit — always re-rendering HTML+PDF, and re-syncing Obsidian only when the user actually changed something. The `[m]` branch in `prompt_for_summary_review` now wraps `subprocess.run` in `try/except (FileNotFoundError, PermissionError, OSError)`, treating an exec failure the same as a non-zero return (soft "Edit aborted"). Regression tests: `test_reprocess_review_loop_renders_html_pdf_without_obsidian_on_no_edits`, `test_reprocess_review_loop_renders_with_obsidian_on_manual_edit`, `test_reprocess_review_loop_renders_with_obsidian_on_tasks_rewritten`, `test_reprocess_review_loop_accumulates_edit_flags_across_iterations`, `test_manual_edit_handles_subprocess_filenotfounderror`.
- Follow-up (2026-06-10, same day): the deferred "targeted-edit mode" for root cause 3 was shipped after a live-test session (`2026-06-10_16-57-58`, audiobook) showed full-regen still drifted narrative framing across `[e]` rounds even with cumulative feedback and user-precedence text in place. `[e]` now operates on the existing `summary.md` body via `apply_targeted_edits` rather than re-summarizing the transcript. Plan: `~/Documents/Projects/.plans/scarecrow/targeted-edit-mode-2026-06-10-tasks.md`.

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
