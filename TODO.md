# Roadmap

## System audio (Phase 1 + 2 + 3 done)
- [x] Capture system audio via BlackHole to separate WAV (on by default, `--no-sys-audio` to disable)
- [x] Dual InfoBar level meters (mic + sys)
- [x] Streaming FLAC compression on shutdown
- [x] Auto-switch to Scarecrow Output on startup, restore on exit
- [x] Transcribe both channels via Parakeet (shared executor, mic priority)
- [x] Left-aligned mic, right-aligned italic sys transcripts in TUI
- [x] JSONL `"source": "mic"|"sys"` field on transcript events
- [x] Per-source mute (Ctrl+M mic, Ctrl+Shift+S sys)
- [x] Tune VAD thresholds via multi-session WER benchmark
  - Fixed FLAC pre-gain bug, upgraded primary metric to WER (token-level alignment)
  - Swept across 3 diverse recordings (lecture, group call, phone call)
  - Sys: threshold 0.003→0.004, silence 750→1500ms, buffer 5→7s (WER -18–23%)
  - Mic: threshold 0.01→0.003, silence 750→1250ms (WER -8–24%)
  - Results: `benchmarks/vad_sweep_2026-04-05.md`
- [x] Wire up `EchoFilter.record_mic()` / `is_sys_echo()` — bidirectional suppression wired in app.py (2026-04-02)
- [x] **Phase 3: Replace BlackHole with CoreAudio Process Tap API (macOS 14.2+)** (2026-04-07)
  - `audio_tap.py` — PyObjC for CATapDescription, ctypes for aggregate device
  - `_coreaudio.py` — shared CoreAudio/CoreFoundation helpers
  - Private aggregate device with tap auto-start
  - App owns tap lifecycle (in `_start_recording()`/`_cleanup_stop_recorder()`)
  - Deleted `audio_routing.py` and BlackHole device switching
  - `pyobjc-framework-CoreAudio` dependency added
  - Requires System Audio Recording permission (Privacy & Security)
  - Eliminates: BlackHole install, Audio MIDI Setup, device routing complexity
  - [x] Fixed 3x sample rate mismatch: tap-only aggregate (no sub-devices), explicit rate/buffer config
  - [x] Fixed silence hallucination: enabled SYS_VAD_MIN_SPEECH_RATIO (0.05)
  - [x] Full sys VAD re-sweep (2026-04-09): threshold 0.04→0.01, silence 300→1250ms
    - Swept across 2-hour lecture + 40-min multi-speaker huddle (both Process Tap)
    - Fixed replay_test.py bug: was using 30s mic max_buffer instead of 10s sys max_buffer
    - Lecture WER: 0.075→0.036 (52% reduction), Huddle WER: 0.174→0.104 (40% reduction)
    - Results: `benchmarks/vad_validation_2026-04-09.md`

## Launch-time audio source flags
- [x] `--mic-only` / `--sys-only` CLI flags to start with one source muted
- [x] Still configurable at runtime via existing mute toggles

## Level meter interaction
- [x] Left-click on mic/sys level meter to toggle mute
- [x] Ctrl+V opens VAD / mute menu: mute toggle + Low/Normal/High sensitivity (input gain) for mic and sys

## Auto-segmentation for long sessions
- [x] Automatically create segment boundaries at ~60 minute marks
- [x] Each segment gets its own summary while maintaining full transcript continuity
- [x] Supports 2-3 hour lectures/classes without manual splitting
- [x] BUG: transcription drops after segment rotation — _rotate_segment() discarded drain results instead of submitting for transcription
- [x] BUG: summary file numbering skips segment 3 — empty segments now get a placeholder summary

## TurboQuant KV-cache compression (evaluated — not worth enabling)
- [x] Evaluate TurboQuant (mlx-vlm `kv_bits` parameter) for summarizer inference
  - Fixed bug: kv_bits was passed to `load()` (ignored) instead of `generate()` (where mlx-vlm uses it)
  - Fixed: must use `kv_quant_scheme="turboquant"` — default "uniform" crashes on Gemma 4's RotatingKVCache
  - Benchmarked kv_bits=4 and kv_bits=8 across 3 transcripts (2K/8K/19K words)
  - Result: negligible memory savings (<0.1 GB on 18 GB footprint), kv_bits=8 is 14% slower
  - KV cache is tiny relative to model weights at these context lengths — not worth enabling
  - Leave `SUMMARIZER_MLX_KV_BITS = None`; results in `benchmarks/kv_eval_results/`

## Summarizer model swap
- [x] Replace Nemotron-3-Nano with Gemma 3 27B IT (Google) for summarization
- [x] Nemotron had 57% failure rate: CoT leaking, repetition loops, unreliable structured output
- [x] Gemma 3 27B: best structured output compliance, 128K context, strong summarization benchmarks
- [x] Length-scaled prompts: short recordings get concise summaries, long sessions get comprehensive coverage
- [x] Replace Gemma 3 27B (GGUF) with Gemma 4 26B MoE (MLX) — 8x faster, 2.4x less RAM, comparable quality
- [x] Remove SUMMARIZER_MIN_CTX (128K floor) — dynamic sizing handles this correctly

## Diarization (core integration done)
- [x] Benchmark pyannote-audio 4.0 with speaker-diarization-3.1 model
  - 95.2% accuracy on compressed mono Signal call audio (2 speakers, human-annotated ground truth)
  - MPS acceleration: 0.04x RTF (38-min file in 91s), identical accuracy to CPU
  - community-1 model tested: no improvement over 3.1
  - Results: `benchmarks/diarization_eval/`
- [x] Integration: `/speakers` command, post-session diarization, speaker-attributed summaries
  - Plan: `~/.claude/plans/majestic-noodling-toast.md` (reviewed by contrarian x2 + Codex)
  - New `scarecrow/diarizer.py` module, summarizer prompt changes, MPS default with CPU fallback
  - Live format hints in Notes label when typing `/sp` or `/speakers `
  - Parser tolerates common prefix-glue mistakes (auto-spaces `mic:Dave,sys:Mike` → `mic:Dave sys:Mike`)
  - Bare `/sp` opts into diarization-with-review (pyannote auto-detects clusters, user names from samples)
  - Speaker mappings persist to `<session>/speakers.json` (wins over position-order fallback)
  - Post-diarization stdin prompt with sample utterances, prefill suggestions, injectable I/O for testing
  - TTY guard prevents hangs in headless/cron environments (2026-06-08)
- [ ] Voice fingerprint library — build speaker profiles from review-pass confirmations
  - Store confirmed speaker samples to `~/Documents/Projects/scarecrow/known_speakers/<name>.npy`
  - Use learned embeddings for next-session prefill (faster speaker ID, fewer user corrections)
  - Fallback: LLM self-intro extraction from transcript if fingerprint match is low-confidence
    (leverage already-loaded Gemma for "extract all self-introductions" as a post-diarization step)

## Auto-summarization (done)
- Local LLM summarization on shutdown via Gemma 4 26B MoE (MLX default, GGUF fallback)
- Prompt extracts: executive summary, key points, action items (explicit [TASK] + implicit follow-ups)
- Handles [NOTE], [TASK], [CONTEXT] tags
- Auto-syncs summaries to Obsidian vault
- Manual re-run via scripts/resummarize.py

## TUI transcript batching lag
- [x] UI appeared to dump 10-15 individual transcript lines at once after 20-30s delay
  - Root cause: VAD fragmentation (300ms silence / 2.0s buffer) produced ~2s segments with 2-5 words each — many tiny lines scrolling fast gave the appearance of batching
  - Transcript JSONL analysis confirmed median latency was only 3.0s (P95: 6.0s) — no actual UI batching
  - Fixed by VAD re-sweep: 1250ms silence produces 5-8s segments with complete thoughts

## Live captions (speculative)
- Short-buffer preview via Parakeet, replaced by VAD-final text
- Parakeet at 0.010x RTF makes less than 1s preview latency feasible
- Speculative text visually distinct from committed transcript
- No Apple Speech dependency — pure Parakeet path

## Obsidian sync (done)
- Summaries auto-copied to Obsidian vault after generation
- Destination: ~/Library/Mobile Documents/iCloud~md~obsidian/Documents/Transcriptions Summaries/
- Files named by session timestamp (e.g. 2026-03-29_14-30-00.md)

## Todoist integration
- Push [TASK] items to Todoist

## Meeting PDF artifact on session end (idea)
- On session end, auto-generate a readability-formatted HTML → PDF of the meeting alongside summary.md
- Prototype done by hand for the 2026-05-27 AJ client call: themed sections + scannable callout
  boxes (e.g. "possible hallucinations / mistakes to fact-check", "numbers to verify"), colour pills
  per item type (verify / add / reframe / fix), speaker-attribution header
- Render path: headless Chrome `--headless --print-to-pdf` (no weasyprint/wkhtmltopdf on the box;
  pandoc has no PDF engine installed) — keep the renderer swappable
- Drive layout from the existing summary structure (exec summary / key points / [TASK] / [NOTE]);
  the callout buckets map naturally onto tags
- Open Qs: default on or opt-in flag? where to write (session dir vs Obsidian)? template theming

## HTML session report (v1 done)
- [x] `scarecrow/html_report.py` renders `summary.html` alongside `summary.md` after summarization
  - Derives from existing summary.md + transcript events; no extra LLM calls
  - Sticky header (subject, participants chips, session window) on top
  - Summary of events + numbered Key Points (badge counter style)
  - Minute-by-minute timeline rail with collapsible per-minute `<details>` and
    fallback preview text (notes/pauses surface when no transcript line exists)
  - TASK notes promoted to standalone amber callouts on the rail between minutes
  - LLM-derived action items render as a closing "Outcomes from this call" block
    with a hint pointing users at mid-call `[TASK]` tagging
  - Tasks & TODOs sidebar (sticky, numbered, bidirectional ↗ ↔ → #N cross-links)
  - Data band as full-width footer (model, tokens, duration, segments)
  - Click participant chips to filter the transcript by speaker
  - Expand all / Collapse all toggle for minute sections
  - Self-contained HTML (embedded CSS + JS), dark hybrid theme, mobile-friendly
- Tests: `tests/test_html_report.py` (17 cases — section parsing, bucketing,
  task correspondence, outcomes block, JS hooks, escape safety)

## Mic dropouts when sys audio bleeds continuously (fixed 2026-06-09)
- [x] Symptom (observed during two_column manual test, 2026-06-09): mic side
  silent for 10–15s after sys audio (podcast) stops playing, even though mic
  level shows active speech. Real Dave-voice transcripts dropped.
- [x] Real root cause (verified from `~/.cache/scarecrow/debug.log` of the
  bug session, 2026-06-09 12:12-12:14):
  - Two mic batches in that window were suppressed by the **consecutive-run**
    strategy (not Jaccard): `run=39` and `run=45`. Both suppressed text was a
    near-verbatim transcription of the playing podcast audio bleeding into
    the mic — i.e. echo suppression was *correct*, not a false positive.
  - The real bug is the **blast radius** of correct suppression: while sys
    plays continuously, mic VAD never sees silence (speaker bleed = continuous
    "speech"), so the mic buffer hits the 30s `VAD_MAX_BUFFER_SECONDS` cap and
    force-flushes one giant batch. Any Dave speech mixed into that 30s window
    gets discarded along with the echoed content (all-or-nothing).
- [x] Fix: dynamic mic max-buffer driven by sys activity (`scarecrow/app.py`,
  `scarecrow/config.py`):
  - New config `VAD_MAX_BUFFER_SECONDS_WHEN_SYS_ACTIVE = 12` (down from 30,
    up from initial-attempt 7 — see iteration note below)
  - New config `SYS_ACTIVE_GRACE_SECONDS = 5.0` (post-batch grace window)
  - App tracks `_last_sys_active_ts`; sys is "active" if the sys recorder's
    current buffer has >0.5s of audio (real-time, covers cold start) OR a sys
    batch passed the speech-ratio gate within the grace window.
  - `_vad_transcribe` passes a dynamic `max_buffer_seconds` to mic
    `drain_to_silence` via new `_mic_max_buffer_seconds()` helper.
  - Tests: 8 new across `tests/test_app_vad_events.py`,
    `tests/test_app_sys_vad.py`, `tests/test_config.py` (last enforces the
    invariant `VAD_MAX_BUFFER_SECONDS_WHEN_SYS_ACTIVE > SYS_VAD_MAX_BUFFER_SECONDS`).
- [x] Iteration note: first attempt set mic cap to 7s. Live test showed mic
  transcripts duplicating into both columns — when mic cap < sys cap, mic
  drains *before* sys and the echo filter has nothing in `_recent_sys` to
  match against. The original 30s mic / 10s sys design encoded an invariant
  (mic > sys) that I missed. Corrected to 12s and locked in by the new
  `test_mic_cap_exceeds_sys_cap` invariant test.
- Note about the original TODO entry: diagnosed Jaccard as cause based on
  reasoning, not log evidence. Log evidence proved consecutive-run fired on
  real echo; Jaccard never fired in the bug session. The prior fixes (raise
  Jaccard, drop window, etc.) target a different bug class.

## SHIPPED (2026-06-09): Dave's first ~4s of speech drops after podcast pause — approach 1 final

**Status:** Approach 1 shipped in its final every-sys-batch form. Live-test results:
- **Pause case verified:** Session 2026-06-09_15-43-59 — forced 4.2s mic batch suppressed `run=9` at 15:45:16, 61ms after the sys silence batch; user's counting speech transcribed fully. The forced flush works.
- **Phase-drift leak found and fixed same day:** At 15:44:47 in the same session, mic 12s / sys 10s cap cadences drifted 2s/cycle, run-match decayed 26→13→8→no-match, and a full 12s bleed batch leaked into the mic column. The old 30s cap had been accidentally phase-locked (30=3×10). Trigger widened from silence-boundary-only to every speech-gated sys batch; `hit_silence` return-value change reverted as no longer needed.

**Known limitations (residual open work):**
- ~1.25s pause window: speech inside sys's 1250ms silence-detection window is still bundled with bleed in the forced batch.
- Small-fragment trade-off: short mic bleed flushes (<8 matching words) can slip the consecutive-run filter as small fragments rather than full 12s sections leaking.

**Next milestone: signal-level echo cancellation (AEC)**
Approach 3 (Apple voice-processing I/O) is the structural fix to plan later:
`setVoiceProcessingEnabled` on AVAudioEngine input, dual-stream (processed for STT / raw for archive). Eliminates bleed at the audio level rather than the transcript level.

**Historical context (attempts, regressions, mechanism):**

**Why it happened (mechanism):**
1. While podcast plays, mic VAD never sees 1250ms silence (speaker bleed is
   continuous "speech"), so mic buffer hits its 12s hard cap and drains as
   one giant batch.
2. The batch text is dominated by echoed podcast content → consecutive-run
   matches (`run >= 8`) against `_recent_sys` → whole batch suppressed.
3. If Dave starts speaking inside this 12s window (e.g., as the podcast
   fades out), his first few seconds are in the suppressed batch and lost.
4. Once the bleed-dominated batch finally drains, the NEXT mic batch is
   pure Dave (no bleed) and passes through fine.

**The critical invariant (DON'T VIOLATE):**

> **Mic batches must not complete faster than the matching sys batch.**

If mic finishes before sys, `is_echo()` checks against an empty (or stale)
`_recent_sys` and mic bleed leaks through as a "real" transcript —
duplicate text appears in BOTH columns. This is the failure mode of all
regressed attempts.

**Attempts that REGRESSED (reverted):**

1. **Mic cap = 7s** (initial attempt). Made mic drain BEFORE sys when both
   hit their caps under continuous bleed. Mic leaked through. Verified in
   `debug.log` 2026-06-09 14:30:00, 14:30:26 — 7.1s mic batches completed
   with NO suppression log; matching 10s sys batches arrived 3s later.

2. **Mic `min_silence_ms = 400` while sys active** (second attempt). The
   400ms threshold caused mic VAD to fragment on the podcast's natural
   micro-pauses (breaths, speaker switches) that sys's 1250ms threshold
   didn't catch. Mic produced many short (1-4s) batches before sys's first
   10s batch landed. Verified in session `~/recordings/2026-06-09_15-03-01/`:
   ```
   15:03:05 mic: "reading the audiobook it's like oh hm you don't sound horse at all"
   15:03:11 sys: "recording the audiobook this last oh you don't sound hoarse at all..."
   ```
   Mic beat sys by 6 seconds → leaked through. (Same invariant violation,
   different mechanism.)

**Approach 1 (shipped):** `_force_mic_drain_pending` flag set after every
   speech-gated sys batch. Next `_vad_transcribe` call passes
   `max_buffer_seconds=0.0` to force-flush. Ordering invariant preserved:
   flag only set after sys batch is submitted to the executor; mic's forced
   drain arrives later on the shared single-worker queue. The mic flush is
   queued behind every sys batch, so mic batch boundaries become phase-locked
   to sys batch boundaries by construction.
   - Test coverage: 9 tests in `test_app_sys_vad.py` and `test_app_vad_events.py`
     (see HISTORY.md 2026-06-09 second bug entry).

**Approach 2 (future option): Partial sub-batch suppression.** When
   consecutive-run finds a match of length N starting at mic-word index I,
   suppress only `mic_words[I:I+N]` and emit `mic_words[:I]` and
   `mic_words[I+N:]` as separate transcripts (each subject to its own echo
   check). Fundamentally fixes the all-or-nothing problem.
   - Implementation: modify `_is_duplicate` in `scarecrow/echo_filter.py` to
     return `(suppress: bool, kept_prefix: str | None, kept_suffix: str | None)`
     instead of just bool. Caller (`_on_batch_result` in app.py) then writes
     the prefix/suffix as separate transcripts.
   - Risks: mid-sentence splits read awkwardly; needs minimum-length guards
     (e.g., only emit kept fragments >= 3 words); needs deterministic word-
     offset reconstruction from `text.split()` which loses original spacing.
   - Test plan: extend `tests/test_echo_filter.py` with prefix-only,
     suffix-only, prefix+suffix, and "whole batch is echo" cases.

**Approach 3 (future — structural fix): Signal-level AEC.** See "Next
   milestone" above. Out of scope for now.

**Files of interest:**
- `scarecrow/echo_filter.py` — `EchoFilter`, `is_echo`, `_is_duplicate`,
  consecutive-run logic (line 89-107). Note: the "consecutive-run" check
  uses `other_word_set` (unordered bag), not word order. The strategy name
  is a slight misnomer — it means "N consecutive mic words each appear
  somewhere in sys's word bag," not "N words in the same order."
- `scarecrow/app.py:1110-1145` — `_on_batch_result` and `_on_sys_batch_result`
  (the echo filter wiring). Note that `is_sys_echo` is defined but never
  called — sys is never suppressed by design (it's the authoritative
  source).
- `scarecrow/app.py:1369-1437` — `_is_sys_active`, `_mic_max_buffer_seconds`,
  `_vad_transcribe`, the drain call.
- `scarecrow/app.py:1613-1627` — `_on_vad_poll`, which enforces sys-first
  drain order within a single poll tick.
- `scarecrow/recorder.py:246-342` — `drain_buffer` (unconditional drain)
  vs. `drain_to_silence` (silence-boundary or hard-cap drain).
- `scarecrow/sys_audio.py:42-290` — `SystemAudioCapture`, `buffer_seconds`,
  `drain_to_silence`.

**Sample sessions for reference:**
- `~/recordings/2026-06-09_14-49-54/` — 12s blast radius case (Dave's
  first ~4s lost after podcast pause). FLAC audio + JSONL preserved.
- `~/recordings/2026-06-09_15-03-01/` — silence-ms regression evidence
  (mic leaking duplicate podcast transcripts).
- `~/recordings/2026-06-09_14-30-19/` — cap=7s regression evidence.
- `~/recordings/2026-06-09_15-43-59/` — phase-drift leak evidence (run=26→13→8→leak)
  and pause-fix confirmation (forced flush at 15:45:16).

**Debug log:** `~/.cache/scarecrow/debug.log` (rotating, currently has all
2026-06-09 sessions). Echo suppressions log as
`scarecrow.echo_filter DEBUG Echo suppressed mic→sys (run=N): <text>`.
Parakeet inferences log with duration: `scarecrow.transcriber DEBUG
parakeet: N.Ns audio → Nms wall (RTF 0.XXXX)`. Cross-reference the
inference completion times against the JSONL `transcript` events.

## Bare `/t` (and `/c`) as semantic markers for the summarizer
- Mirror the bare-`/sp` precedent (which signals "speakers exist, run diarization
  at session end" even with no name hint). Add bare-`/t` (and likely bare-`/c`)
  as a no-arg variant that drops a zero-content `[TASK]` (or `[CONTEXT]`) event
  into the transcript at the current elapsed time — a hint to the summarizer
  LLM that "something task-worthy happened here" without the user having to
  pause and type wording mid-call
- Useful when speakers are mid-thought and the user wants to flag the *moment*
  for later review rather than transcribing the task themselves; the
  surrounding ±N seconds of transcript become the implicit task content
- Summarizer wiring: treat bare-`[TASK]` events as a stronger weighting signal
  for the Tasks/TODOs section than ordinary transcript text — the LLM should
  promote the nearby content into a structured task even without a verb
- HTML report: render the zero-content TASK callout with a "flag" glyph
  (different from the explicit amber callouts) and pull the preceding
  transcript line as the preview text so the inline rail still reads
- Test plan: parser accepts bare `/t` (no args) and emits a zero-content event;
  summarizer prompt includes a one-line note about how to interpret them;
  HTML report renders the flag-style callout
- Out of scope: rebinding existing `/task <text>` behavior — additive only

## Ship-quality summarizer backend (cloud opt-in)
- Local Gemma 4 26B MoE (MLX) is the default — fast, private, accurate enough for typical calls
- Add optional `--summarizer-backend=claude` / `=gpt` flag for "ship quality" runs
  (board calls, legal review, multi-hour sessions where local drifts)
- Implementation: thin shim that pipes the same system+user prompt to `claude -p` or
  `codex exec`; reuses `_strip_reasoning()` and the structured 3-section output contract
- Don't disturb the local default flow — additive, opt-in per session
- Consider: cost guard (token cap before invocation), Bitwarden Secrets Manager for API keys
- Trigger options: CLI flag, env var, or re-run via `scripts/resummarize.py --backend claude`

## Transcript footer
- [x] Add session duration to summary.md footer (e.g. `· session: 42 min`)

## Startup mic selection
- [x] Warn on launch if Bluetooth device is active input (system_profiler + keyword fallback)
- [x] Input source selector in Ctrl+V menu — switch mic device mid-session
- [x] Input picker discoverability — `Ctrl+V` label renamed to "Audio menu"; right-click mic/sys meter opens the menu (2026-05-13, superseded 2026-05-15)
- [x] Input picker discoverability v2 — bracketed `[mic …] [sys …] [⚙ Inputs]` chips in the InfoBar; left-click Inputs chip opens the audio menu (right-click dropped — iTerm2 intercepts it) (2026-05-15)
- [x] Sys process focus — single-target whitelist via Audio menu, `─ Sys source ─` section listing audio-capable apps; 2s-poll watcher falls back to system-wide on focused-app exit; create-new-then-destroy-old rebuild on failure preserves the previous tap (2026-05-15)

## Daily/weekly reporting
- [x] `scripts/report.py` — CLI aggregates sessions, syncs to Obsidian; `--today`, `--day`, `--this-week`, `--week YYYY-WNN`
- [x] Redesign report output: notable/brief classification (>=200 words), brief sessions collapsed, consolidated action items section, findall fix for multi-section action items

