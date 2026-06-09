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

## Echo filter false positives on common-word overlap
- Symptom (observed during two_column manual test, 2026-06-09): mic side silent
  for 10–15s after sys audio (podcast) stops playing, even though mic level
  shows active speech. Real Dave-voice transcripts dropped before reaching the
  view.
- Root cause: `scarecrow/echo_filter.py:109-120` — Jaccard similarity strategy
  fires at ≥60% word-set overlap between mic and recent sys text. Casual
  English with common words hits this threshold easily even when speech is
  fully original. The consecutive-run strategy (≥8 matching words in a row
  at `_MIN_CONSECUTIVE_RUN`) is what actually catches real echo; Jaccard is
  just a false-positive generator
- Cleanup window: 35s (`window_seconds=35.0` default) explains the delay —
  sys content stays in the suppression buffer for 35s after audio stops
- Fixes to consider, smallest first:
  - Raise Jaccard threshold to 0.85 (rare to genuinely hit unless echoing)
  - Add a minimum-distinct-word filter so common-word-only overlap doesn't
    count (Jaccard over `text_words - STOPWORDS`)
  - Drop the Jaccard strategy entirely and keep only consecutive-run
  - Drop the window to 10s (matches sys VAD `MAX_BUFFER_SECONDS`)
- Test plan: regression sample from a real session where mic dropouts were
  observed; assert the mic transcript survives the filter
- Out of scope for the two_column work — pre-existing behavior, just newly
  visible because the empty mic column is glaring vs. an interleaved feed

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

