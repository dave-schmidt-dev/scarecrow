<p align="center">
  <img src="assets/scarecrow-icon.svg" width="128" alt="Scarecrow">
</p>

# Scarecrow

Always-recording TUI for transcription and inline notes.

Scarecrow sends batch transcription to the resident speech-stack daemon. You can attach timestamped notes inline by typing prefix commands (`/task`) or plain text. Audio and transcripts are saved per-session.

**Backend:** resident speech-stack daemon running Parakeet TDT 1.1B on Apple Silicon GPU — VAD-based chunking (drains at 1250ms speech pauses), ~0.010x RTF

## Bug Tracking

Bug entries live inline in [HISTORY.md](HISTORY.md) under their date heading. Two heading forms are used in practice:

- `### [BUG-<slug>]` — formal bug entries; the pre-commit hook enforces that any such entry marked `- Status: squashed` must include a `- Regression test:` line referencing a test path (`tests/`) or test node (`::`).
- `### [bug] <description>` — lightweight bug entries (lowercase); not enforced by the hook but follow the same documentation conventions.

The project is closed-loop: [`INVARIANTS.md`](INVARIANTS.md) holds the system contracts (INV-1…INV-8 plus INV-9 — exactly one live CoreAudio Process Tap per session, added 2026-08-07) and [`ledger.yaml`](ledger.yaml) tracks their gate-test coverage. A bug entry in an invariant's `area:` should cite it as `inv: INV-<id>` alongside `| files:` so the harvest tool can map it.

Future fixes must follow these rules:

- Add a bug entry under the current date in `HISTORY.md` whenever a bug is found, investigated, worked around, or fixed.
- A bug is not considered squashed until a regression test exists for the exact failing logic path and that test passes.
- Do not rely on heavily mocked alternate paths to declare a bug fixed.
- Record temporary mitigations as workarounds until the root cause is actually fixed.

## Requirements

- Python 3.12+
- [uv](https://docs.astral.sh/uv/) (recommended)
- macOS with microphone access
- PDF reports use WeasyPrint. On Apple Silicon macOS, install Homebrew GLib (`brew install glib`); Scarecrow automatically sets `DYLD_FALLBACK_LIBRARY_PATH=/opt/homebrew/lib` at launch when the variable is not already set, so WeasyPrint can find Homebrew's libraries. `uv sync` installs the Python dependencies.

## Setup

```bash
git clone <repo-url> && cd scarecrow
python3 scripts/setup.py   # checks prereqs, installs deps, shows launch options
```

> **Maintainer note:** `scripts/setup.py` is the first thing new users run. Keep it in sync with README.md and pyproject.toml — if you change requirements, launch methods, or architecture, update the setup script too.

## Launch Contract

The speech daemon is mandatory. Before launching Scarecrow, install it from
the sibling repository:

```bash
make -C ../speech-stack install-daemon
```

The canonical no-argument launch chain is:

```text
sc -> iTerm2 dynamic profile (scarecrow.json) -> /bin/zsh -lc -> scripts/launch.sh -> .venv/bin/python -m scarecrow
```

The iTerm2 profile is recommended because it also controls font sizing and
auto-close behavior. Non-iTerm aliases call `scripts/launch.sh` directly. The
launcher changes into the repository and uses that repository's exact `.venv`;
do not call a global `scarecrow` entry point.

Today, `sc` with no arguments follows the canonical iTerm2 chain. `sc <args>`
currently invokes `.venv/bin/scarecrow` directly outside the repository; it
uses the same exact project venv but bypasses the launcher. Any launcher, STT
backend, or launch-venv change must update this section, the dynamic profile,
and `scripts/launch.sh` together.

### iTerm2 profile (recommended)

Scarecrow includes a dynamic iTerm2 profile (`Scarecrow`) with a larger font (Monaco 16pt) for readability. Copy the example profile to iTerm2's dynamic profiles directory:

```bash
cp examples/scarecrow-iterm-profile.json \
   ~/Library/Application\ Support/iTerm2/DynamicProfiles/scarecrow.json
```

Edit the file to update the path to your scarecrow project (replace `$HOME/path/to/scarecrow` with the actual path).

Then add this function to `~/.zshrc` (replace `/path/to/scarecrow` with the
repository path):

```bash
sc() {
  local repo="/path/to/scarecrow"
  if (( $# )); then
    "$repo/.venv/bin/scarecrow" "$@"
  else
    open -a iTerm && osascript -e 'tell application "iTerm2" to create window with profile "Scarecrow"'
  fi
}
```

With no arguments, `sc` opens a dedicated iTerm2 window that auto-runs
`scripts/launch.sh`, shows errors on failure, and closes 3 seconds after a
clean exit. With arguments, it executes the repository's `.venv/bin/scarecrow`
directly, passing them through unchanged.

### Shell alias (alternative)

If you don't use iTerm2, add to `~/.zshrc` (or `~/.bashrc`):

```bash
alias sc="/path/to/scarecrow/scripts/launch.sh"
```

## Configuration

Defaults live in `scarecrow/config.py`. Each of the following can also be overridden at runtime via an environment variable — no rebuild needed, since the install is editable (see Development):

| Env var | Effect | Default |
|---|---|---|
| `SCARECROW_DEFAULT_RECORDINGS_DIR` | Root directory where session directories are created | `~/recordings` |
| `SCARECROW_OBSIDIAN_VAULT_DIR` | Obsidian vault dir to copy summaries into; empty string or `none` (case-insensitive) disables Obsidian sync | `~/Library/Mobile Documents/iCloud~md~obsidian/Documents/Transcriptions Summaries` |
| `SCARECROW_SUMMARIZER_BACKEND` | Summarizer backend — `gguf` (supported) or `mlx` (deprecated/unsupported) | `gguf` |
| `SCARECROW_PDF_REPORT_ENABLED` | Generate `summary.pdf` on full quit — boolean (`true`/`false`, `1`/`0`, `yes`/`no`, `on`/`off`) | `true` |
| `SCARECROW_AEC_CAPTURE_CORPUS` | Diagnostic opt-in: when AEC is active, additionally write each post-AEC 16 kHz mono frame to a per-session `.logs/aec-corpus/aec-corpus-<timestamp>.wav` for offline echo-cancellation efficacy analysis — boolean (`true`/`false`, `1`/`0`, `yes`/`no`, `on`/`off`). Off by default with zero added overhead; the sink writer runs on its own dedicated thread and never blocks or degrades the live AEC/transcription path (a slow or failed write disables only the capture, never the recording). Files are finalized atomically (a `.wav.tmp` is renamed to `.wav` only on clean close) so a crashed session never leaves a partial recording under the final name | `false` |
| `SCARECROW_PDF_RENDER_TIMEOUT_SECONDS` | Hard timeout (positive float, seconds) for the isolated WeasyPrint render subprocess; on expiry the render is killed, any stale/partial `summary.pdf` removed, and the failure surfaced | `60.0` |
| `SCARECROW_SEGMENT_DURATION_SECONDS` | Auto-segmentation rotation interval, in seconds | `3600` (60 min) |
| `SCARECROW_SUMMARIZER_GGUF_REPO_ID` | HuggingFace repo ID for the GGUF summarizer model (legacy HF-cache fallback) | `google/gemma-4-26B-A4B-it-qat-q4_0-gguf` |
| `SCARECROW_SUMMARIZER_GGUF_FILENAME` | GGUF filename resolved from that repo (legacy HF-cache fallback) | `gemma-4-26B_q4_0-it.gguf` |
| `SCARECROW_SUMMARIZER_GGUF_STD_FILENAME` | GGUF filename in the standard local-models directory — the primary summarizer-GGUF source, resolved at `LOCAL_MODELS_DIR/gemma-4-repaired/<this>` | `gemma-4-26B_q4_0-it-2026-07-15-repaired.gguf` |
| `LOCAL_MODELS_DIR` | Root directory for locally-stored models, used to locate the standard-dir GGUF above | `~/models` |
| `SCARECROW_SUMMARIZER_MLX_MODEL_ID` | MLX summarizer model ID (used when `SCARECROW_SUMMARIZER_BACKEND=mlx`) | `mlx-community/gemma-4-26b-a4b-it-4bit` |
| `SCARECROW_TWO_COLUMN_BUCKET_SECONDS` | Two-column transcript view bucket width, in seconds | `5` |

Invalid values (bad integers, an unrecognized `SUMMARIZER_BACKEND`, an unparseable `PDF_REPORT_ENABLED`) raise a `ValueError` at startup rather than silently falling back.

## Usage

```bash
sc                   # launch Scarecrow (auto-starts recording + sys audio)
sc --no-sys-audio    # launch without system audio capture
sc --mic-only        # mic only (no system audio)
sc --sys-only        # system audio only (no mic)
```

**Keybindings** inside the TUI:
- `Ctrl+P` — pause / resume (releases microphone while paused)
- `Ctrl+V` — Audio menu (mute toggles, gain presets, mic input-device switch). Also reachable by clicking the `[⚙ Inputs]` chip in the InfoBar.
- `Ctrl+M` or click mic label — mute / unmute mic
- `Ctrl+Shift+S` or click sys label — mute / unmute system audio
- `Ctrl+Shift+Q` — quick quit (skip summary, still saves transcript + audio)
- `Ctrl+Q` — quit (full cleanup + summary)
- `Ctrl+Shift+D` — discard session & quit (moves session to `.discarded/`)
- `Enter` — submit note (or, at startup, start recording)

**Commands** (type at the start of your note, then press Enter):
- `/task <text>` or `/t <text>` — submit note tagged `[TASK]`
- `/t` or `/task` (bare, no args) — drop a zero-content `[TASK]` moment-flag at the current elapsed time; the summarizer uses surrounding transcript as the implied task
- `/context <text>` or `/c <text>` — add background context (spelling, names — improves summary accuracy, not surfaced directly)
- `/c` or `/context` (bare, no args) — drop a zero-content `[CONTEXT]` moment-flag; surrounding transcript is treated as background context
- `/flush` or `/f` — force-flush the audio buffer (transcribe immediately)
- `/speakers` or `/sp` — opt in to speaker diarization with optional name hints (see Speaker Review section below); bare `/sp` (no args) first checks the most recent prior session sharing the same class tag (the leading hyphen-segment of the session slug, e.g. `itn260` from `itn260-week3`) and prefills the input with the recalled hint so you can review and press Enter again to commit — useful for recurring classes where the instructor's name is the same every week
- no prefix — submit note tagged `[NOTE]` (default)

**Help:**
- `/help`, `/h`, or `?` — show available commands and keybindings inline in the transcript pane

### TUI layout

The TUI shows:
- **Info bar** — recording state (`REC` / `PAUSED`), mic indicator with level label (quiet/low/med/high), elapsed time, word count, buffer/batch countdown, and an audio level meter (▁▂▃▄▅▆▇█) with color coding (green/yellow/red) using a log scale with peak-hold decay
- **Transcript pane** — time-bucketed two-column live view: mic on the left, sys-audio on the right, rows aligned on a shared elapsed-time index (5-second buckets). Banners (pause/resume/mute/segment rotation) render as centered dim text between sub-tables. An auto-shrinking overlay panel underneath captures help dumps, errors, warnings, and note-confirmation lines without disrupting the transcript flow. Bucket width is tunable via `SCARECROW_TWO_COLUMN_BUCKET_SECONDS=N` (default 5).
- **Notes pane** — text input for inline annotations; `/task` or `/t` prefix tags as `[TASK]`; plain text defaults to `[NOTE]`; `/context` or `/c` provides background info for the summarizer; notes are written to the transcript pane and transcript file with a wall-clock timestamp
- **Footer** — keybindings

### Pause behavior

- Microphone is released (system mic indicator turns off)
- Buffered audio is transcribed immediately before pausing
- A "Recording paused" marker is written to the transcript pane and file
- Elapsed timer continues running (tracks total session time)
- On resume, batch countdown resets for clean intervals

### Shutdown output

Scarecrow has three quit modes:

| Shortcut | What happens |
|---|---|
| `Ctrl+Q` | Full quit — saves everything, compresses audio, generates summary |
| `Ctrl+Shift+Q` | Quick quit — saves transcript + audio, skips summary |
| `Ctrl+Shift+D` | Discard — moves session to `.discarded/` (confirmation required) |

On quit, Scarecrow prints session metrics (duration, word count, file sizes) to the terminal.

Shutdown runs in two phases for a responsive TUI:
- **Phase 1** (in-TUI, fast): stop microphone, flush final audio batch, close session files
- **Phase 2** (post-TUI, terminal output): compress WAV→FLAC, speaker diarization (if `/speakers` was used), generate summary, summary/task review, then render `summary.pdf` last from the final reviewed content — a digest PDF (summary, key points, tasks, outcomes, flagged moments — not the full transcript). PDF rendering runs WeasyPrint in an isolated subprocess with a hard timeout (`SCARECROW_PDF_RENDER_TIMEOUT_SECONDS`, default 60s) so a pathological/slow render can't block shutdown or corrupt in-process GLib state; on timeout or a non-zero exit the stale/partial PDF is removed, a warning is logged, and a user-facing line is printed — never fatal. (On Linux the worker also caps address space via `RLIMIT_AS`; on macOS that is a no-op and the timeout+kill is the guard.)

If phase 2 is interrupted before it finishes (crash, force-kill, power loss), the session's `.active` marker records which stage it reached; Scarecrow reports this at the next launch so the incomplete work isn't silently lost — run `scarecrow reprocess` against that session directory to finish it (see **Session files** below).

Ctrl+C uses the same cleanup path as Ctrl+Q.

### Auto-summarization

When a session ends, Scarecrow generates `summary.md` in the session directory using a local LLM. The summary includes:
- Prose summary of the transcript with `/note` entries woven in naturally
- `/task` entries listed as a Markdown checklist at the bottom
- Footer with model name, word counts, token usage, and summarization time

`/context` entries provide background information (names, spelling, domain terms) that improves summary quality without appearing in the output.

For names, roles, and spellings that recur across every session, drop them into `prompts/permanent-context.md` (gitignored, opt-in — create it if missing). The file is free-form Markdown and is appended to the summarizer and task-review system prompts, so it carries across sessions without re-typing `/context` each time. Treated like `/context`: never surfaced as standalone content.

A self-contained `summary.html` is also written alongside `summary.md` (rendered by `scarecrow/html_report.py`, no extra LLM calls). It presents the same data with a sticky header, click-to-filter participant chips, a timeline-rail minute-by-minute view (collapsible per-minute `<details>`, fallback preview for non-transcript events), standalone `[TASK]` callouts between minute rows, a "Outcomes from this call" closing block for unanchored action items, and a sticky Tasks sidebar with bidirectional cross-links. Open in any browser; nothing external is fetched. `summary.md` remains the source of truth for downstream tooling (task review, summary review, weekly reports, Obsidian sync).

On full quit, a 2-4 page digest `summary.pdf` is also generated in the session directory (summary, key points, tasks, outcomes, flagged moments — not the full transcript; same dark theme), rendered via WeasyPrint after task review so it reflects the final reviewed Action Items. Config: `PDF_REPORT_ENABLED` (default `True`) in `scarecrow/config.py`, overridable via `SCARECROW_PDF_REPORT_ENABLED` (see Configuration). If PDF rendering fails, Scarecrow logs a warning and continues. Reprocess also regenerates the PDF.

Two summarizer backends are available:
- **GGUF** (default): llama-cpp-python with Google's Gemma 4 26B-A4B MoE QAT build. Resolved in order: (1) an explicit `SCARECROW_SUMMARIZER_GGUF_REPO_ID`/`_FILENAME` config, resolved from the HuggingFace cache by repo + filename (no snapshot-hash paths); (2) the **standard local-models directory** — `LOCAL_MODELS_DIR/gemma-4-repaired/<SCARECROW_SUMMARIZER_GGUF_STD_FILENAME>`, default `~/models/gemma-4-repaired/gemma-4-26B_q4_0-it-2026-07-15-repaired.gguf` — the primary on-disk source for the repaired build; (3) a case-insensitive glob over the HF cache (`SUMMARIZER_MODEL_PATTERN`), a legacy fallback for other builds. When that legacy fallback glob matches more than one candidate, selection is deterministic: full-precision weights (`bf16`/`f16`/`f32`) are deprioritized so a multi-GB file never wins over a quant, a filename containing `SUMMARIZER_GGUF_FILENAME` is preferred, then ties break alphabetically — and the ambiguity is surfaced to the user on stderr, not just logged. Part of the system-wide standardization on llama.cpp; same model as before, migrated MLX → GGUF.
- **MLX** *(deprecated, unsupported)*: mlx-vlm with Gemma 4 26B MoE (4-bit). Superseded by the llama.cpp standardization above; under the pinned mlx-vlm 0.6.4 this path does not load the Gemma family (audio-tower weight-shape mismatch / gemma3n loader bug, verified 2026-07-16), and it is not covered by tests. Selecting it logs a warning. Use the GGUF backend.

Both backends load the model in-process — no server needed. KV-cache sizing is driven by `n_ctx` (auto-computed from transcript length plus `SUMMARIZER_OUTPUT_BUDGET`); the GGUF backend uses llama.cpp's default f16 KV cache, the faithful map of the MLX default (no TurboQuant KV quantization).

If `OBSIDIAN_VAULT_DIR` is set in `scarecrow/config.py` (defaults to `~/Library/Mobile Documents/iCloud~md~obsidian/Documents/Transcriptions Summaries`), summaries are automatically copied into that directory. Set it to `None` (or `SCARECROW_OBSIDIAN_VAULT_DIR` to an empty string / `none`, see Configuration) to disable. **Note:** the default path is inside iCloud Drive, so summaries will sync to the cloud if that vault exists on your machine.

If the model produces only reasoning with no structured output, the summarizer automatically retries with a forced prefix. If both attempts fail, `summary.md` contains error details and a retry command:
```bash
scarecrow reprocess --latest              # re-diarize + re-summarize most recent session
scarecrow reprocess ~/recordings/<dir>    # explicit session directory
scarecrow reprocess --latest --no-diarize # re-summarize only (skip diarization)
```

### Speaker review and diarization

When you use the `/speakers` (or `/sp`) command, the Notes label morphs into a live format hint that shows you the expected syntax in real time as you type. The parser is tolerant of the common mistake of running prefixes together (e.g., `mic:Dave,sys:Mike` gets auto-corrected to `mic:Dave sys:Mike`). Multi-word names are supported by double-quoting them so their spaces survive: `/sp sys:"Dr. Smith",Jane` → sys speakers `Dr. Smith` and `Jane`. Commas separate names (a name cannot contain a comma); only spaces need quoting. An unbalanced quote falls back to plain whitespace splitting rather than erroring.

Bare `/sp` with no arguments recalls speaker hints from your most recent prior session sharing the same class tag (the leading hyphen-segment of the slug) and prefills the input for you to review and commit. If there is no matching prior session it is a no-op — bare `/sp` does not start a nameless diarization pass on its own. To diarize an existing session without upfront names (pyannote auto-detects the cluster count), use `scarecrow reprocess --latest`. Whenever diarization runs, a stdin prompt then walks you through naming each detected speaker cluster:

```
Cluster 1 (SPEAKER_00) - speaking time: 4m 23s
  Sample: "Well, let's talk about the product roadmap…"
  
Enter speaker name (or press Enter to skip): Dave
```

The system shows you up to 2 longest sample utterances per cluster so you can confirm identities, and pre-fills suggestions from any `/sp` note you entered during recording. Your answers persist to `<session>/speakers.json`, which the summarizer reads in preference to fallback position-order mapping. This fixes the long-standing issue where pyannote's arbitrary `SPEAKER_00`/`SPEAKER_01` ordering landed names on the wrong clusters roughly half the time.

The review prompt is injected safely (stdin/stdout are injectable for testing) and includes a TTY guard to prevent hangs in headless or cron environments.

If you'd rather provide explicit name mappings upfront, the old syntax still works: `/sp mic:Dave sys:Mike,Justin` will use those hints as prefill suggestions during review.

### Voice fingerprint library (recurring callers)

Scarecrow can build a persistent library of voice samples so a confirmed speaker in session N is auto-suggested by name in session N+1's review prompt. The library is entirely optional — if the file is absent, live behavior is unchanged.

**Data location:** `~/recordings/known_speakers.json`. Stores best-of-N=5 voice samples per person (~256 floats × 5 × N persons ≈ 150 KB at full size). **Biometric-data sensitivity:** this file holds voice biometric data, same sensitivity class as the recordings beside it. Do not share or sync it without considering that.

**CLI verbs:**

- `scarecrow speakers precompute --all` — re-runs diarization with embedding capture on archived sessions (overnight; renames old sidecars to `.pre-voiceprint.bak` for rollback; per-session error isolation; resumes automatically via coherent-artifacts check)
- `scarecrow speakers label [DIR... | --all-pending]` — interactive per-(segment, cluster) labeling; runs calibration at the end (`--no-calibrate` to skip)
- `scarecrow speakers calibrate` — re-run threshold calibration from current on-disk labeled embeddings; `--dry-run` to preview without writing
- `scarecrow speakers list` / `scarecrow speakers show <name>` — inspect library state (both support `--json`)
- `scarecrow speakers prune <name> [--sample <id>]` — drop samples; confirms by default, `--yes` skips
- `scarecrow speakers rebuild` — regenerate library from on-disk labeled data (use after upgrading the embedding model or to clear a mismatched library)

**Workflow on first use:** `precompute --all` (overnight) → `label --all-pending` → calibration runs automatically at the end of `label`. Subsequent sessions surface library suggestions in the post-diarization review prompt with confidence scores ("looks like X (0.NN)" / "possibly X (0.NN)"). Accepting a suggestion admits a fresh sample to the library.

**Multi-segment naming:** each audio segment is diarized independently, so pyannote's `SPEAKER_xx` numbering is per-segment. Correct per-segment names come from `speakers label` (offline), which writes a `speakers_segments.json` provenance file that the summary renderer consumes. For a multi-segment session that has only had the live post-session review (flat `speakers.json`), names are applied to the first segment and later segments show generic "Speaker N" labels rather than confidently-wrong (swapped) names — run `speakers label` to get correct names throughout.

### Daily and weekly reports

Scarecrow can roll up completed sessions into a Markdown report:

```bash
python3 scripts/report.py                 # this week
python3 scripts/report.py --today
python3 scripts/report.py --day 2026-04-20
python3 scripts/report.py --week 2026-W17
python3 scripts/report.py --last-week
```

Weekly reports group sessions by day, collapse brief recordings, consolidate action
items, generate a 1-2 paragraph top-level weekly overview with the local LLM,
and then list each session with a short 1-2 sentence brief.

On full quit, Scarecrow now opens two terminal review steps after summary
generation:
- summary review: `[a]ccept` the draft, `[e]dit via feedback` (each round
  applies your corrections to the existing summary rather than re-summarizing
  from the transcript — preserves character names, structure, and wording
  everywhere you didn't ask to change; corrections are cumulative across
  rounds and treated as authoritative), or `[m]anually edit` the summary
  directly in your text editor (lookup order: `$VISUAL` → `$EDITOR` →
  `micro`; never falls back to `vi`/`vim`). The task section is hidden
  during summary review to keep it focused.
- task review: review tasks separately with freeform correction feedback,
  additions, and removals; task edits are refined by the local model before
  you accept the final list

Review artifacts are persisted in the session directory:
- `summary.generated.md` — pristine pre-review LLM draft (snapshot once;
  survives all feedback rounds and manual edits)
- `summary_review.json` — summary review metadata (`status` ∈
  `{accepted, edited, canceled}`; `feedback_rounds` captures the verbatim
  text of every `[e]` round for audit)
- `task_review.json` — reviewed task metadata

### Startup output

On launch, Scarecrow prints:
- `Loading Parakeet model…`, followed by the overall `Ready (<seconds>s)` timing
- Where recordings and transcripts are saved
- A recovery notice for any prior session whose phase-2 post-processing was interrupted, naming the stage it reached (see **Shutdown output** above)

The `Loading Parakeet model…` label and the corresponding portion of the overall readiness timing describe Scarecrow's warm/readiness ping to the speech-stack daemon; Scarecrow does not load Parakeet in-process. The ping makes the first batch transcription ready without a cold-start delay. Local VAD, audio capture, and the TUI remain in Scarecrow; the daemon owns the resident Parakeet inference. Scarecrow-local summarizer and diarizer models run in offline mode (`HF_HUB_OFFLINE=1`) to avoid network stalls, while the daemon manages its Parakeet model separately. Debug logs are written to the gitignored `.logs/scarecrow.log` (rotating, 1 MiB x 2 backups). Runs before 2026-08-22 logged to `~/.cache/scarecrow/debug.log`; the first launch after the move copies that history across, so nothing is lost. It is a copy, not a move: the originals stay in `~/.cache/scarecrow/` and that launch prints a one-line note saying so. Deleting them is yours to do -- Scarecrow will not remove the only record of past runs on its own.

### Architecture

Scarecrow uses the resident speech-stack daemon as its sole transcription engine. A 16kHz audio stream is buffered locally and sent to the daemon using VAD-based chunking — audio drains at natural speech pauses (1250ms+ silence), with a 30-second hard cap for continuous mic speech (shortened to 12 seconds while system audio is active). When system audio is on, the mic is echo-cancelled at the signal level (WebRTC AEC3) before transcription, so speaker playback doesn't bleed into the mic column (see **Echo cancellation** below). Polling runs every 150ms. Audio capture and the TUI run in Scarecrow; Parakeet inference runs in the daemon.

**Hallucination prevention:** Before sending audio to the speech daemon, the local VAD checks the speech-frame ratio of drained audio — if fewer than 15% of chunks contain speech energy (`VAD_MIN_SPEECH_RATIO`), the buffer is silently dropped. After the daemon returns a transcription, a post-inference filter catches repeated-word hallucinations (e.g., "the the the the").

Inline notes are typed in the notes pane and submitted with Enter. The tag is determined by an optional prefix at the start of the text: `/task` or `/t` for `[TASK]`, or no prefix for `[NOTE]`. Each note is written to the transcript pane and the transcript file with a wall-clock timestamp and tag prefix. Notes work in any app state (recording, paused, or idle).

Transcript dividers show the start time of each audio batch window (not the time the model finishes processing). Dividers appear at most every 60 seconds. Consecutive batch results are joined into flowing paragraphs between dividers.

**System audio capture (on by default):** Scarecrow creates one macOS Process Tap (macOS 14.2+) inside the mic+tap aggregate. The aggregate's mono far channel feeds both the system-audio archive and system transcription; no independent system-audio stream or second tap exists. No third-party software or Audio MIDI Setup needed. First launch prompts for System Audio Recording permission via your terminal. Mic transcripts display normally; sys transcripts show with a dim `◁` prefix. Speaker echo is removed from the mic at the signal level by AEC (see **Echo cancellation** below), so playback doesn't bleed into the mic transcript. Per-source mute via the Audio menu (`Ctrl+V` or the `[⚙ Inputs]` chip), or by clicking the bracketed `[mic …]` / `[sys …]` meter chips in the InfoBar. Use `--no-sys-audio` to disable.

**Echo cancellation (AEC, on by default):** When you play audio out loud while recording, the mic picks up that speaker output and would otherwise transcribe it into the mic column as a duplicate of the system-audio transcript. Scarecrow removes this at the **signal level** with WebRTC's AEC3 canceller (via `livekit`):

- The built-in mic and one system-audio Process Tap are combined into one clock-unified CoreAudio aggregate. AEC3 uses the far channel — what's actually playing — as its reference to cancel the echo from the mic *before* the cleaned mic audio is transcribed. The same far frames feed system-audio archival and transcription.
- AEC is always enabled when the aggregate is available. If it fails to start, Scarecrow falls back to the raw mic without blocking recording and surfaces the degraded state. If AEC becomes unresponsive mid-session, Scarecrow detects the failure and recovers automatically — first with a lightweight in-place stream restart, falling back to a full pipeline rebuild only if that isn't enough. If recovery keeps failing, it gives up cleanly after a few attempts and stays on the raw mic for the rest of the session, warning once, rather than retrying in an endless loop. The raw mic archive (`audio.flac`) is always the unprocessed signal; AEC only cleans the transient copy sent to transcription.
- **Bluetooth-speaker limitation:** AEC works for the **built-in speakers**. It cannot cancel echo from a **Bluetooth speaker** — BT output latency is invisible below the audio HAL, so AEC has no accurate reference there. Use the built-in speakers, or Bluetooth **headphones** (which the mic can't hear), for echo-free capture. AEC also targets the built-in mic and does not follow a `Ctrl+V` switch to a different input device.

> **Office Mode Phase 0 (experimental):** `companion/` and `scripts/tcc_spike/` contain a signed-companion TCC proof harness. They are not an Office Mode service and do not change the foreground TUI. A Developer ID target-Mac lifecycle verdict is still required before Office Mode can ship.

## Session files

Each recording session creates a timestamped directory:

```
recordings/
  2026-03-24_07-48-36/
    audio.flac           # mic recording, lossless FLAC (compressed from WAV on shutdown)
    audio_sys.flac       # system audio (mono far channel from the aggregate)
    transcript.jsonl     # JSON Lines transcript — one event per line
    diarization_sys.json # speaker diarization sidecar (if /speakers was used)
    embeddings_sys.json  # voice embeddings sidecar written alongside the diarization sidecar (256-float vectors per cluster, ordered by label)
    summary.md           # LLM-generated session summary (auto-created on shutdown)
    summary.html         # self-contained HTML report rendered from summary.md
    summary.pdf          # digest PDF — summary/key points/tasks/outcomes/flagged moments (WeasyPrint; non-fatal on render failure)
    summary.generated.md # raw LLM draft preserved if summary review is used
    summary_review.json  # summary review metadata (if reviewed/canceled)
    task_review.json     # reviewed task list metadata (if reviewed)
```

While a session is recording, a `.active` liveness marker (owner PID + start time) sits in its directory; during phase-2 post-processing (compress → diarize → summarize → render) it is additionally stamped with the current stage via `Session.stamp_active_phase()`. `cleanup.py` and `report.py` skip any session whose `.active` PID is still alive (`os.kill(pid, 0)`), so an in-progress recording is never moved or rolled up out from under the running process. On a clean finalize the marker is removed; if phase 2 is interrupted (crash, `kill -9`, power loss) it is left behind with the stage it died in, and Scarecrow surfaces every stale-PID marker it finds at the next launch so a half-processed session isn't lost silently. Running `scarecrow reprocess` against that session clears the marker on success. It is gitignored (`*.active`).

**Permissions:** session directories and the recordings root are created owner-only (`0o700`); the speaker library (`known_speakers.json`) and `.logs/scarecrow.log` are created owner-only (`0o600`). Startup idempotently re-applies these modes to the recordings root and the speaker library if either already exists from before this hardening landed.

On an unclean shutdown (crash, force-kill, disk full), three additional artifacts can appear next to a segment's audio files:
- `<name>.wav.incomplete` — sits beside a WAV whose writer thread never flushed and durably closed it (INV-1). Its presence, not its content, marks the segment incomplete; downstream steps (compression, diarization, summarization) refuse to read a WAV under this marker.
- `<name>.wav.partial` — the raw WAV renamed aside during segment compression because its `.incomplete` marker was present — preserved rather than risking a truncated FLAC.
- `<name>.flac.tmp` — the in-progress target of an atomic FLAC compression; committed into the final `<name>.flac` via `os.replace` on success, and removed on failure so a partial write can never shadow a good file (INV-6).

### Transcript format (JSON Lines)

Each line in `transcript.jsonl` is a JSON object with a `type` field:

```jsonl
{"type":"session_start","schema_version":1,"timestamp":"2026-03-28T14:30:00","session_dir":"/path/to/session","aec_enabled":true}
{"type":"recording_start","elapsed":0,"timestamp":"2026-03-28T14:30:01"}
{"type":"transcript","elapsed":5,"timestamp":"2026-03-28T14:30:05","text":"Transcribed speech appears here."}
{"type":"transcript","elapsed":10,"timestamp":"2026-03-28T14:30:10","text":"System audio text.","source":"sys"}
{"type":"note","tag":"TASK","elapsed":20,"timestamp":"2026-03-28T14:30:20","text":"follow up on X"}
{"type":"warning","elapsed":25,"timestamp":"2026-03-28T14:30:25","text":"Audio input overflow"}
{"type":"divider","elapsed":60,"timestamp":"2026-03-28T14:31:00"}
{"type":"pause","elapsed":75,"timestamp":"2026-03-28T14:31:15"}
{"type":"resume","elapsed":80,"timestamp":"2026-03-28T14:31:20"}
{"type":"session_metrics","elapsed":90,"timestamp":"2026-03-28T14:31:30","word_count":42}
{"type":"session_end","timestamp":"2026-03-28T14:32:00"}
```

Event types: `session_start`, `session_end`, `recording_start`, `transcript`, `divider`, `pause`, `resume`, `note`, `warning`, `session_metrics`, `session_renamed`, `segment_boundary`, `input_device_changed`. All events carry a `timestamp`; most carry `elapsed`. `transcript` events may include an optional `source` field (`"mic"` or `"sys"`). This format is designed for automated processing (summarization, task extraction) — filter by type, parse fields, no regex needed.

### Long sessions (auto-segmentation)

For sessions longer than 60 minutes, Scarecrow automatically rotates audio files at the boundary without interrupting recording or transcription. Each segment gets its own summary (`summary_seg1.md`, `summary_seg2.md`, …), and a combined `summary.md` is written at shutdown.

```
recordings/
  2026-03-28_09-00-00_lecture/
    audio.flac          # segment 1 mic audio
    audio_seg2.flac     # segment 2 mic audio (after 60-min mark)
    audio_sys.flac      # segment 1 system audio
    audio_sys_seg2.flac # segment 2 system audio
    transcript.jsonl    # single continuous transcript with segment_boundary events
    summary_seg1.md     # per-segment summary
    summary_seg2.md
    summary.md          # combined summary (all segments)
```

Segment boundaries are marked in `transcript.jsonl` as `segment_boundary` events:

```jsonl
{"type":"segment_boundary","segment":2,"elapsed":3600,"timestamp":"..."}
```

To change the segment length (default 60 min):

```bash
SCARECROW_SEGMENT_DURATION_SECONDS=7200 scarecrow  # 2-hour segments
```

### Audio format

Audio is recorded as WAV (raw PCM in the audio callback, zero CPU overhead). On shutdown, WAV is automatically compressed to lossless FLAC (~2:1 size reduction, ~0.9 MB/min) and the WAV is deleted.

New system-audio archives are mono and use the aggregate's configured sample rate. Existing sessions may contain stereo `audio_sys.flac`; the resolver, streaming compressor, playback helper, diarizer downmix, and corpus replay remain channel-agnostic.

## Development

```bash
uv sync                               # install deps (editable)
bash scripts/run_test_suite.sh       # run tests
uv run ruff check scarecrow/ tests/  # lint
uv run vulture scarecrow/ vulture_whitelist.py --min-confidence=80 --ignore-names=inter_op_num_threads,intra_op_num_threads,log_severity_level  # dead code check (matches pre-commit hook)
```

`uv sync` installs `scarecrow` in editable mode — source edits take effect immediately, no reinstall or rebuild step needed.

**Do not run `pytest` directly** — always use `bash scripts/run_test_suite.sh`. The suite runner isolates each test file in its own subprocess to handle PortAudio teardown cleanly and mirrors the macOS Homebrew GLib loader fallback used at application startup.
Some MLX-backed dependencies can abort the interpreter during Metal device initialization on misconfigured hosts; setup smoke tests avoid importing those modules in-process and verify package discoverability instead.

`tests/test_functional_transcription.py` drives the real audio→transcript pipeline headlessly by injecting synthetic PCM through the actual PortAudio callbacks, so the real VAD/`ChunkBuffer`/hallucination-filter/source-routing logic runs unmodified — only the neural RPC seam (`speech_stack.client.stt_pcm`) is stubbed. It validates the software pipeline only (VAD, batching, hallucination filter, source routing, mute/pause, transcript schema) — never hardware failure modes. It's part of the default suite via `run_test_suite.sh`.

Separately, opt-in hardware-touching diagnostics live under `scripts/repro_*.py` (e.g. `repro_portaudio_reinit_kills_streams.py`, `repro_25_raw_mic_dies_on_aec_tier2_reinit.py`) — human-run, never asserting/failing, and not part of the pytest gate.

### Native live bridge (M5)

`scarecrow/native_bridge.py` implements the Python side of the live bridge: the
child process the native macOS app launches and speaks to over inherited
stdin/stdout pipes. It serves protocol versions 1 and 2, chosen once at the
handshake; every message it then reads or writes is stamped and checked against
*that* version rather than against the newest one the build knows, so a v1
client keeps working after the maximum moves. `scarecrow/native_protocol.py` holds the
envelope — 4-byte big-endian length prefix, UTF-8 JSON body, base64 PCM
payloads — kept separate because the protocol reserves the right to change the
payload encoding without changing envelope semantics.

Both modules are hardware-free and enforce it in their own tests: importing or
constructing either one cannot open a device, create a Process Tap, or write a
session file. The bridge owns processing state and its two pipe endpoints and
nothing else; the native process owns capture, the WAV/JSONL files, and
`.active`.

Two behaviours are worth knowing before reading the code:

- **The enqueue path never waits.** `LiveBridge.handle_message` (reader side)
  and `LiveBridge.process_next` (worker side) are separate synchronous calls
  and share only a lock-protected queue, so a slow or dead consumer produces a
  counted, surfaced drop rather than back-pressure on the native audio
  callback.
- **A run of dropped frames is reported once, not once per frame.** The run is
  closed by the first frame actually accepted, or by a heartbeat, flush, or
  stop if the producer goes quiet — so a drop storm cannot amplify itself into
  a status storm, and no loss goes unreported.
- **Speech-daemon backpressure is not a failure, and from v2 it does not read
  like one.** A `speech_stack.client.Busy` means "skip this tick, take the
  next"; anything else from the transcriber is a fault. v2 gives backpressure
  its own `speech_busy` status carrying a cumulative `skipped_ticks`, so a
  receiver can show a rate instead of an error. v1 has no such status and a v1
  reader rejects unknown ones, so under a negotiated v1 the bridge keeps
  reporting the skip as a recoverable `internal` error — a documented
  limitation of that version, and the reason for the bump.

Run the focused gates with:

```bash
uv run python -m unittest tests.test_native_protocol tests.test_native_bridge
```

Both files are in `scripts/run_test_suite.sh`, which remains the mandated gate.
Live transcription is not wired to the bridge yet: `LiveBridge` takes
`frame_transform` and `transcribe` seams that M8 supplies. What ships here is
the protocol, lifecycle, bounded delivery, and discontinuity recovery.

### Native macOS shell (M6)

The shell-only native macOS target lives in [`native/ScarecrowMac.xcodeproj`](native/ScarecrowMac.xcodeproj).
It provides a shared SwiftUI state model, a session `Window`, a `MenuBarExtra`, and
`Settings` with explicit ready, idle, recording, paused, degraded, and post-processing
states. Status text, errors, and post-processing progress are observable in both the
window and menu-bar surfaces. It intentionally contains no capture, TCC prompts,
Process Tap, bridge, session writer, post-processing worker, iOS target, signing, or
publication code; those are later milestones.

With Xcode installed, build and run the app target and its model tests with:

```bash
xcodebuild -project native/ScarecrowMac.xcodeproj -scheme ScarecrowMac -sdk macosx -configuration Debug build CODE_SIGNING_ALLOWED=NO
xcodebuild -project native/ScarecrowMac.xcodeproj -scheme ScarecrowMac -sdk macosx -configuration Debug test CODE_SIGNING_ALLOWED=NO
```

The target is pinned to macOS 14.2 and uses only system SwiftUI/Foundation/
Combine. These commands validate the native shell separately from the Python
suite; no hardware or permissions are required.

### iOS capture client

The iPhone target lives in the same project as the Mac shell
([`native/ScarecrowMac.xcodeproj`](native/ScarecrowMac.xcodeproj), scheme
`ScarecrowiOS`). Under the version 1 remote-producer rules in
[`docs/native/session-contract.md`](docs/native/session-contract.md), the phone is
its **own producer**: it records a complete, conforming session directory on
device and becomes eligible to transfer only after a durable close. It carries no
transcription stack and no system-audio source, and it does not attach to the
live bridge — a bridge frame requires paired near/far payloads, and iOS has no
far channel, so an iOS frame is unrepresentable in v1 rather than merely
unsupported. Live streaming is specified as protocol v2 and is not built.

Device-side details — framing, durability, the interruption/route-change policy,
launch recovery, and the list of what a simulator cannot prove — are in
[`docs/ios/capture-client.md`](docs/ios/capture-client.md).

How a session gets from the phone to the Mac is
[`docs/native/icloud-transfer.md`](docs/native/icloud-transfer.md) (**proposed,
not implemented**): a closed session is sealed, split into 45 MiB chunks with a
digest per chunk, and carried over the user's own iCloud account. The Mac
verifies each chunk, reassembles into a staging area **outside** the recordings
root, checks the whole-file digests and that the file set is complete, and only
then promotes by rename. There is no pairing step — both devices are signed into
the same account, and that account is the trust relationship.

The rules that bind whatever the transport is — closed-before-transfer, copy
never move, `*.incomplete` markers travel intact — and what iCloud may and may
not carry are in
[`docs/icloud/sync-boundary.md`](docs/icloud/sync-boundary.md). Voice
embeddings never cross the device boundary in either direction.

Build and test it with:

```bash
xcodebuild -project native/ScarecrowMac.xcodeproj -scheme ScarecrowiOS \
  -sdk iphonesimulator -destination 'platform=iOS Simulator,name=iPhone 17' build
xcodebuild -project native/ScarecrowMac.xcodeproj -scheme ScarecrowiOSTests \
  -sdk iphonesimulator -destination 'platform=iOS Simulator,name=iPhone 17' test
```

The test bundle is unhosted (no app launch) and touches no microphone, so it runs
headless. It proves framing, file durability, and every capture failure path;
it proves nothing about real microphone capture, real interruptions, or
background survival, which need a physical device.

### Receiver-side ingestion

`scarecrow/ingest.py` is the Mac half of `docs/native/session-contract.md`.
`inspect_session()` says whether a transferred session directory may be ingested
and what it actually contains. It repairs nothing: no file is opened for writing,
no marker is unlinked, no missing source is synthesised. A derived record comes
back in memory, and any sidecar belongs outside the directory it describes.

Three properties it is built around:

- **Presence, not liveness.** Eligibility turns on an `.active` marker *existing*,
  because a sweep whose `fsync` failed leaves one standing on purpose. Liveness is
  consulted only to word the finding, and a marker naming another device is
  reported as not evaluable rather than as alive or dead.
- **A terminal record is read for its existence, never its claims.** Exactly one
  field is taken from it — its `type` — and every quantity comes from re-measuring
  the files on disk.
- **Findings, not exceptions.** Every failure becomes a `Finding` with a severity;
  an `error` blocks ingestion and a `warning` is surfaced alongside a session that
  still ingests.

A file the *sender* could not read arrives as a zero-length
`<name>.unreadable.<reason>` marker where the file would have gone
(`docs/native/icloud-transfer.md` §T10). The session ingests as damaged rather
than being refused, because refusing it over one damaged file would cost whatever
audio is intact. The reason rides in the filename because the manifest that
carried it does not survive ingest, so an unrecognised reason from a newer sender
is recorded verbatim rather than mapped onto a value this build happens to know.
A marker whose name does not match `[a-z0-9_]{1,32}` is reported and given no
reason at all: substituting one would manufacture a specific claim about a
recording out of a name that could not be parsed.

`scarecrow inspect <session-dir>` is the reader's one consumer. It takes a
directory named on the command line rather than one handed over by a transfer,
which is the documented input: §P7 puts a transferred session in a staging area
outside the recordings root, so "some directory, stated" is the ordinary case.
The device is resolved from configuration and never from the inspected path —
inferring it from a staged directory would find no `.device_id` there and report
every `.active` marker as foreign.

Exit status is a tri-state, so it is usable from a script:

| status | meaning |
| ------ | ------- |
| `0` | the session can be ingested |
| `1` | it was inspected and something blocks ingestion |
| `2` | it could not be inspected (not a directory, or bad usage) |

`1` and `2` are kept apart deliberately. A path that does not exist would reach
`no_transcript` — "a start that failed before recording began" — which is true of
an empty session directory and false of a typo. Reporting a mistyped path that
way would assert a failed recording the user never named.

```bash
uv run python -m unittest tests.test_ingest
```

### AEC echo-cancellation efficacy analysis

The `SCARECROW_AEC_CAPTURE_CORPUS` flag plus `scripts/efficacy_hallucination_corpus.py` measure how often the speech model hallucinates filler tokens (`mm`/`mmhmm`/`mhm`) on post-AEC near-silence — the audio the live pipeline must avoid transcribing.

1. **Harvest** (owner hardware): run labeled sessions with capture on —
   `SCARECROW_AEC_CAPTURE_CORPUS=true .venv/bin/python -m scarecrow --debug` — which writes one post-AEC `.wav` per session to `.logs/aec-corpus/`. Then hand-label each clip in `.logs/aec-corpus/labels.json` as `EXPECTED_SILENCE` (no near-end speech; any transcript is a hallucination) or `EXPECTED_SPEECH`.
2. **Analyze** (opt-in, real speech daemon, not in the hermetic gate — mirrors `benchmarks/`):
   - `--mode a` (default): raw propensity. Replays each clip through `scripts/corpus_replay.py`'s `CorpusReplayMic` (a real `ChunkBuffer` fed at the live 150 ms VAD-poll cadence) and decodes every drained buffer **ungated** via the daemon. Counts non-empty transcripts on `EXPECTED_SILENCE` clips.
   - `--mode b [--streak S | --sweep]`: replays through the **real** `BatchCoordinator` VAD gate (`_soft_drain_mic`) so only submissions that survive the speech-ratio + `VAD_LOW_FLOOR_STREAK` gate are counted — the A/B for tuning the streak knob (`SCARECROW_VAD_LOW_FLOOR_STREAK`). At streak 1 (passthrough) mode (b) reproduces mode (a) exactly, confirming the replay seam is faithful.

The corpus-schema check refuses a degenerate corpus (zero clips, or a single label) before counting. The hermetic tests for the seam, schema check, and streak override are in the default gate; the analysis script itself is not (it loads the real model).

### Log-based diagnostic analyzers

Two read-only scripts triage archived `.logs/scarecrow.log*`/`transcript.jsonl` data without touching hardware, each with hermetic parser tests in the default gate:

- `scripts/analyze_aec_warmup.py [logs...] [--reason cold_start]` — pairs each `watchdog tag=aec event=start` with the earliest liveness evidence that follows (the watchdog's `alive_flip` or the finer-grained `STT mic source -> aec` line) to measure AEC warm-up duration, split out by reason (cold start, tier-1 restart, device switch, …).
- `scripts/analyze_device_switch.py <session_dir> [--latest] [--window N]` — reads a session's `transcript.jsonl` `device_switch_gap` events and flags filler-only mic entries and mic/sys word-overlap near each switch; reports measurements, not verdicts.

Pre-commit hooks run ruff (lint + format) and vulture automatically.

When fixing bugs, add a bug entry under the current date in `HISTORY.md` (either `### [BUG-<slug>]` or `### [bug] <description>`) and add or extend the matching regression test in the same change.

### Commit discipline

Changes that affect **observable behavior** — audio quality, TUI rendering, hardware/device interaction — are not committed until they have been validated in a live `--debug` hardware session. Hermetic (non-observable) changes commit once the test suite is green. Roadmap and future work live in `TASKS.md`, never in scattered notes or memory files.

### Git hooks

**Do not run `pre-commit install`.** `.git/hooks/pre-commit` and
`.git/hooks/pre-push` are hand-written, and that command overwrites both. Each
file carries a header explaining why: pre-commit's runner wraps every hook in
`staged_files_only`, which on a tree with unstaged changes writes them to a
patch and then runs `git -c submodule.recurse=0 checkout -- .`, reverting the
whole working tree for the duration of the run. Three agents share this
checkout, so that revert made the tree lie to whoever read it mid-run. The
behaviour is derived rather than configurable, so there is no flag that turns
it off — calling the linters directly is the fix. Overwriting the hook would
also drop the audit-doc snapshot below, which fails silently: the restore path
keeps working and starts serving stale content.

`.pre-commit-config.yaml` is still the record of *what* runs; the hand-written
hooks call the same tools with the same arguments in the same order.

Set up a fresh clone with:

```bash
scripts/audit_docs_guard.sh install    # writes .git/hooks/post-checkout
```

and copy `pre-commit`/`pre-push` from another clone, or re-create them from
their headers. The hooks enforce these repo rules:

- fail the commit if `README.md` or `HISTORY.md` is missing
- fail the commit if staged code changes do not include an update to `HISTORY.md`
- fail the commit if `HISTORY.md` contains a squashed `### [BUG-]` entry without a regression test reference
- run `ruff` and `vulture` on pre-commit
- run the full test suite on pre-push
- snapshot `HISTORY.md`/`TASKS.md` on pre-commit, and restore them on post-checkout

### Why the audit docs need a hook

`HISTORY.md` and `TASKS.md` are gitignored, but commits before `00ead68`
(2026-07-07) still **track** those paths. Git protects untracked files from
being clobbered by a checkout; it does not protect ignored ones. So checking
out a pre-July commit overwrites the live files with their months-old
committed contents, and returning to `main` deletes them outright — which is
how both were destroyed on 2026-08-14.

`scripts/audit_docs_guard.sh` snapshots them into `.git/audit-docs-snapshot/`
at each commit and restores them after a checkout that lost them. Restore
never discards: whatever it finds on disk is copied to a timestamped sidecar
first and both paths are printed, because the snapshot is only as fresh as the
last commit. Treat a restore as an invitation to diff, not as a completed
recovery.

A restore also checks its own freshness: the snapshot is written by
`pre-commit`, so it should never be much older than the commit you are
standing on. If it is, the restore message says so. That gap is the signature
of `pre-commit install` having replaced `.git/hooks/pre-commit` — which does
not touch the `post-checkout` stage, so the snapshot silently freezes while
restore keeps working and starts handing back month-old files.

What it covers, measured 2026-08-22 against throwaway repos shaped like this
one rather than reasoned about:

| verb | live file | `post-checkout` |
| --- | --- | --- |
| `checkout <sha> -- <path>` | clobbered | fires, flag 0 |
| `restore --source <sha> <path>` | clobbered | fires, flag 0 |
| `checkout --force <sha>` | clobbered | fires, flag 1 |
| `stash --all` | moved into the stash | does not fire |
| `stash`, `stash -u`, `clean -f`, `clean -fd` | intact | does not fire |
| `restore .`, `restore -SW .`, `checkout -- .` | intact | does not fire |

So every verb that overwrites a live audit doc with an old blob does fire the
hook — including `restore --source`, which an earlier version of this section
said was out of reach. Firing is not the same as being handled: the two
pathspec forms fired all along, and until `5b6d0a6` the handler answered them
by copying the freshly clobbered file over the good snapshot, losing the record
in both places at once. They arrive with the branch flag at `0` and `prev ==
new`, because a file checkout does not move `HEAD`, so the guard now decides by
content — the live file being byte-identical to some blob ever committed at its
own path — and refreshes the snapshot only after a whole-tree checkout.

`git stash --all` is the one verb that reaches these files without firing the
hook. That is displacement rather than destruction (`git stash pop` returns
them), but check `git stash show -p` for these paths before dropping a stash.
`clean` with an `x` in its flags and `reset --hard` are blocked for agents by
`~/.claude/hooks/block-destructive.sh` and are still owed a human at a terminal.

For archaeology, prefer `git worktree add <path> <rev>` or `git show
<rev>:<path>` — both leave the working tree alone.

## Troubleshooting

### Model download failures / offline mode

Scarecrow runs with `HF_HUB_OFFLINE=1` to avoid network stalls on launch. This applies to the local summarizer and diarizer models, which must already be cached locally. The speech daemon manages its own Parakeet model separately. If you see a local model-not-found error:

1. Run once without offline mode to download the local models: `HF_HUB_OFFLINE=0 scarecrow` (or set the env var before launching).
2. Or download manually to `~/.cache/huggingface/hub/`.

### Microphone permission errors (macOS)

If the mic fails to open, grant Terminal or iTerm2 microphone access:

**System Settings > Privacy & Security > Microphone** — enable the terminal app you use.

### Debug logs

Detailed error output is written to `.logs/scarecrow.log`. Check this file if Scarecrow exits unexpectedly or transcription stops producing output.

## Architecture

```
scarecrow/
  __main__.py           # entry point (`python -m scarecrow`), daemon readiness bootstrap, startup output
  _coreaudio.py         # low-level CoreAudio/CoreFoundation ctypes helpers (process tap, device config)
  _pdf_render_worker.py # subprocess worker for WeasyPrint PDF render (timeout + resource isolation)
  aec_capture.py        # signal-level AEC: mic+tap aggregate + WebRTC AEC3 echo cancellation
  app.py                # Textual TUI application, VAD scheduling, AEC/STT source routing, notes pane
  app.tcss              # TUI stylesheet
  audio_tap.py          # macOS Process Tap API — system audio capture + mic+tap AEC aggregate
  audio_util.py         # shared audio finalize (resample) + ChunkBuffer VAD-drain buffer
  batching.py           # BatchCoordinator: VAD batch drain/submit/reap orchestration (from app.py)
  capture.py            # builds mic recorder + sys capture per segment and across rotation (from app.py)
  config.py             # constants and default configuration (VAD, summarizer, session settings)
  devices.py            # audio-device enumeration, input-device switching, device-refresh (from app.py)
  diarizer.py           # post-session speaker diarization via pyannote-audio; label_events()
  html_report.py        # renders summary.html from summary.md + transcript events (no LLM calls)
  pdf_report.py         # digest summary.pdf via WeasyPrint (graceful skip on render failure)
  pipeline.py           # post-session cleanup sequence (stop, finalize, compress, diarize, summarize)
  recorder.py           # sounddevice InputStream audio capture + WAV writing
  runtime.py            # local process environment and HF offline setup
  segments.py           # segment-boundary enumeration and metadata consolidation (shared leaf)
  session.py            # timestamped session directories and transcript JSONL files
  shutdown.py           # cleanup/teardown step logic driving cleanup_after_exit (from app.py)
  speaker_bootstrap.py  # speaker library management (import/label/prune/rebuild from diarization)
  speaker_library.py    # voice fingerprint storage and threshold calibration (per-person embeddings)
  speaker_recall.py     # speaker recall helpers (prior-session hint lookup)
  speaker_review.py     # interactive post-diarization speaker-cluster review (stdin/stdout injectable)
  summarizer.py         # LLM summarization (GGUF/llama.cpp default, MLX fallback); permanent-context loading
  summary_review.py     # interactive post-call summary review helpers
  sys_audio.py          # aggregate-fed mono system audio archival + VAD drain buffer
  task_review.py        # interactive post-call task review with LLM-assisted refinement
  transcriber.py        # VAD batching and speech-stack daemon client for transcription
  two_column_view.py    # time-bucketed two-column transcript view (pure Rich rendering, no Textual)
assets/
  scarecrow-icon.svg # app icon
scripts/
  setup.py                         # bootstrap: checks prereqs, installs deps, shows config + launch options
  resummarize.py                   # re-run diarization (--diarize) and/or summarization on an existing session
  report.py                        # generate daily or weekly session roll-up reports
  run_test_suite.sh                # isolated per-file test runner (always use this, never raw pytest)
  replay_test.py                   # feed a recorded WAV through the VAD pipeline for offline regression testing
  vad_sweep.sh                     # multi-session VAD parameter sweep with WER as primary metric
  cleanup.py                       # bulk-discard brief sessions to .discarded/ (recoverable; skips live .active sessions)
  launch.sh                        # iTerm2 launcher shim (workaround for Python 3.12 .pth regression)
  analyze_aec_warmup.py            # measure AEC warm-up duration from scarecrow.log (diagnostic)
  analyze_device_switch.py         # triage mic hallucination/overlap around a device switch (diagnostic)
  efficacy_hallucination_corpus.py # measure hallucination propensity on labeled near-silence clips
  corpus_replay.py                 # replay a captured .wav through the live VAD/ChunkBuffer pipeline
examples/
  scarecrow-iterm-profile.json  # iTerm2 dynamic profile template
tests/
  One test file per module or feature area; shared mock factories in tests/helpers.py.
  Run via scripts/run_test_suite.sh (never raw pytest) — each file runs in its own subprocess
  for clean PortAudio teardown. Integration tests (@pytest.mark.integration) are opt-in and
  not included in the default suite.
```
