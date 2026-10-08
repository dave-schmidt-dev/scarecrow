<p align="center">
  <img src="assets/scarecrow-icon.svg" width="128" alt="Scarecrow">
</p>

# Scarecrow

Always-recording TUI for transcription and inline notes.

Scarecrow sends batch transcription to the resident speech-stack daemon. You can attach timestamped notes inline by typing prefix commands (`/task`) or plain text. Audio and transcripts are saved per-session.

**Backend:** resident speech-stack daemon running Parakeet TDT 1.1B on Apple Silicon GPU — VAD-based chunking (drains at 1250ms speech pauses), ~0.010x RTF

## Bug Tracking

Bug history is maintained in the local-only, gitignored `HISTORY.md`; it is
intentionally absent from public clones. Two heading forms are used in practice:

- `### [BUG-<slug>]` — formal bug entries; the pre-commit hook enforces that any such entry marked `- Status: squashed` must include a `- Regression test:` line referencing a test path (`tests/`) or test node (`::`).
- `### [bug] <description>` — lightweight bug entries (lowercase); not enforced by the hook but follow the same documentation conventions.

The project is closed-loop: [`INVARIANTS.md`](INVARIANTS.md) holds the system contracts (INV-1…INV-8 plus INV-9 — exactly one live CoreAudio Process Tap per session, added 2026-08-07) and [`ledger.yaml`](ledger.yaml) tracks their gate-test coverage. A bug entry in an invariant's `area:` should cite it as `inv: INV-<id>` alongside `| files:` so the harvest tool can map it.

Future fixes in a maintainer checkout must follow these rules:

- Add a bug entry under the current date in `HISTORY.md` whenever a bug is found, investigated, worked around, or fixed.
- A bug is not considered squashed until a regression test exists for the exact failing logic path and that test passes.
- Do not rely on heavily mocked alternate paths to declare a bug fixed.
- Record temporary mitigations as workarounds until the root cause is actually fixed.

## Recording reader compatibility

Accepted mutations write document schema 2; schema 1 reads remain compatible and
reads never migrate or rewrite sidecar bytes. Unsupported bounded overlay/history
versions preserve sidecar bytes and expose original text and available original
summary read-only, with correction state unavailable. Editing, undo and corrected
export are disabled; corrected search reports incomplete. Rollback requires the
compatibility reader baseline or a capable successor. See
[the compatibility contract](docs/voice-correction-contract.md).

## Component observation interface

Mac Settings mounts the standalone Models view beside Appearance through an
injected `ScarecrowComponentServing` client. Shared Settings cards, iOS, Voices,
device navigation and capture controls retain their existing contracts. Without
an injected runtime observation source, readiness and loaded identity are unknown.

`RuntimeCoordinator(readiness_service=...)` uses the same Task 11.1
`ReadinessService`. `component_list` reads its four-role rows without probing;
`component_status` refreshes them on an independent bounded observation lane.
Payloads accept only `generation` (integer below 2^53) and `deadline` (finite
positive seconds, at most 30; default 1). Status generations strictly increase;
list generation must match the current generation, initially zero. Request IDs
and generations bind responses; expired or superseded requests cannot report
success. At most four requests and four role probes are outstanding.

Responses serialize the original `ComponentRow` values under `rows`, together
with `request_id` and `generation`; the Mac decoder validates bounds and identity
receipts and recomputes freshness using the existing evidence types. Configured,
asset-observed and runtime-observed identities remain independent. Only a fresh
explicit loaded runtime receipt establishes loaded identity. These commands do
not load models, install/download assets, perform inference, change defaults or
modify daemon protocols. The injected probe must yield; capture never waits for
its observation or cancellation. Existing bridge handlers remain unchanged.

The default `NativeBridgeServer` composes this service with installed-package
metadata checks and the selected-GGUF processing owner. Missing dependencies
are reported by package name; installed packages remain `unknown` until runtime
identity can be observed. A saved selection and its verification receipt remain
separate from loaded runtime evidence. Explicit verification loads and closes
only the selected GGUF, while summary jobs keep the admitted asset and generation.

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
| `SCARECROW_PDF_RENDER_TIMEOUT_SECONDS` | Hard timeout (positive float, seconds) for the isolated WeasyPrint render subprocess; on expiry the render is killed, incomplete output for that attempt is removed, originals are preserved and failure is surfaced | `60.0` |
| `SCARECROW_SEGMENT_DURATION_SECONDS` | Auto-segmentation rotation interval, in seconds | `3600` (60 min) |
| `SCARECROW_SUMMARIZER_GGUF_REPO_ID` | HuggingFace repo ID for the GGUF summarizer model (legacy HF-cache fallback) | `google/gemma-4-26B-A4B-it-qat-q4_0-gguf` |
| `SCARECROW_SUMMARIZER_GGUF_FILENAME` | GGUF filename resolved from that repo (legacy HF-cache fallback) | `gemma-4-26B_q4_0-it.gguf` |
| `SCARECROW_SUMMARIZER_GGUF_STD_FILENAME` | GGUF filename in the standard local-models directory — the primary summarizer-GGUF source, resolved at `LOCAL_MODELS_DIR/gemma-4-repaired/<this>` | `gemma-4-26B_q4_0-it-2026-07-15-repaired.gguf` |
| `LOCAL_MODELS_DIR` | Root directory for locally-stored models, used to locate the standard-dir GGUF above | `~/models` |
| `SCARECROW_SUMMARIZER_MLX_MODEL_ID` | MLX summarizer model ID (used when `SCARECROW_SUMMARIZER_BACKEND=mlx`) | `mlx-community/gemma-4-26b-a4b-it-4bit` |
| `SCARECROW_TWO_COLUMN_BUCKET_SECONDS` | Two-column transcript view bucket width, in seconds | `5` |
| `SCARECROW_VAD_MIC_ABS_ENERGY_FLOOR` | Absolute per-buffer mean-energy floor for the mic VAD gate. Buffers whose mean chunk energy is below this value are suppressed as near-silence. The shipped default `0.002` is an **active** gate (A1.4/A1.5/A2.6); it is not an inert default. Set to `0.0` to disable | `0.002` |
| `SCARECROW_AEC_RESIDUAL_LEAK_RATIO` | Residual-echo discount for the mic VAD energy while AEC is active. Each post-AEC chunk is scored by `max(0, cleaned_rms − ratio × trailing_max(far_rms))` before the silence scan and the gates above run, so speaker bleed that AEC3 leaves behind no longer counts as speech. Recalibrated from the 2026-09-06 owner playback test so speech over playback remains eligible while the original delayed, time-varying echo regression stays suppressed. Non-negative number; `0.0` disables the discount | `0.25` |
| `SCARECROW_AEC_RESIDUAL_TAIL_MS` | Window over which the far-end envelope is held for the discount above. Must cover the acoustic delay plus reverberant tail (117 ms bulk delay measured on the same session). Integer, at least 10 | `200` |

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
- `Ctrl+Q` — quit (full cleanup and supported summary attempt; unavailable output is reported)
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
| `Ctrl+Q` | Full quit — preserves transcript/audio, compresses audio and attempts the supported initial summary path; unavailable qualification is reported |
| `Ctrl+Shift+Q` | Quick quit — saves transcript + audio, skips summary |
| `Ctrl+Shift+D` | Discard — moves session to `.discarded/` (confirmation required) |

On quit, Scarecrow prints session metrics (duration, word count, file sizes) to the terminal.

Shutdown runs in two phases for a responsive TUI:
- **Phase 1** (in-TUI, fast): stop microphone, flush final audio batch, close session files
- **Phase 2** (post-TUI, terminal output): attempt lossless compression, speaker diarization (if `/speakers` was used), supported summary generation and summary/task review, then render the final digest PDF. The legacy compatibility path preserves original WAV and established summary artifacts; repeated processing writes contained derived output and reports its actual location. `PCM_16` and `PCM_24` retain their subtype in FLAC; FLOAT or unsupported audio reports unavailable rather than silently converting or deleting the source. PDF rendering uses an isolated WeasyPrint subprocess with `SCARECROW_PDF_RENDER_TIMEOUT_SECONDS` (default 60s). Timeout or failure removes only incomplete output for that attempt, preserves existing originals and reports the failure. No unavailable summary or export is reported as successful.

If phase 2 is interrupted before it finishes (crash, force-kill, power loss), the session's `.active` marker records which stage it reached; Scarecrow reports this at the next launch so the incomplete work isn't silently lost — run `scarecrow reprocess <session-dir>` explicitly to finish legacy work (see **Session files** below). Native discovery preserves legacy markers and never starts their old processing automatically; native checkpoints retain their existing recovery path.

Ctrl+C uses the same cleanup path as Ctrl+Q.

### 2.0 output compatibility

Package **2.0.0** and Mac **0.2.0** identify this source checkpoint; iOS remains
**0.1.0** and native build numbers remain **1**. Final shipment validation is
pending for the resulting candidate.

Schema 1 reads preserve their bytes; accepted mutations write schema 2. Edit
receipt retries must match the exact original request intent. Original recording
artifacts and completed immutable summary bundles remain unchanged.

Supported initial legacy workflows use original transcript semantics. Repeated
summary, review and export create contained `legacy_derivatives/legacy-*` output;
`legacy-provenance.json` records original hashes with `unknown-legacy` provenance,
`canonical_corrections_applied: false` and `qualified: false`. The accepted
`run_legacy_export` contract returns the destination/output-name **Path** on success
and **False** on failure, despite its historical boolean annotation. Callers must
use that returned address instead of assuming the root filename was updated.
Qualified re-export uses a preserved child version and is a separate API.

Future native version-list/selection controls, templates/tokenizer inspection,
optional local services, model acquisition and full Voices workflows remain
pending. Synthetic receipts do not establish installation, a real model load or
live owner acceptance.

### Auto-summarization

The supported initial configured legacy workflow attempts local summary generation
from the original transcript. It creates absent original output once; if summary
artifacts already exist, later generation writes a contained
`legacy_derivatives/legacy-*` output instead of replacing them. Canonical document
corrections are not applied by this transitional legacy producer. Its provenance
remains unknown and unqualified. A successful summary includes:
- Prose summary of the transcript with `/note` entries woven in naturally
- `/task` entries listed as a Markdown checklist at the bottom
- Footer with model name, word counts, token usage, and summarization time

`/context` entries provide background information (names, spelling, domain terms) that improves summary quality without appearing in the output.

For names, roles, and spellings that recur across every session, drop them into `prompts/permanent-context.md` (gitignored, opt-in — create it if missing). The file is free-form Markdown and is appended to the summarizer and task-review system prompts, so it carries across sessions without re-typing `/context` each time. Treated like `/context`: never surfaced as standalone content.

A self-contained `summary.html` is also written alongside `summary.md` (rendered by `scarecrow/html_report/`, no extra LLM calls). It presents the same data with a sticky header, click-to-filter participant chips, a timeline-rail minute-by-minute view (collapsible per-minute `<details>`, fallback preview for non-transcript events), standalone `[TASK]` callouts between minute rows, a "Outcomes from this call" closing block for unanchored action items, and a sticky Tasks sidebar with bidirectional cross-links. Open in any browser; nothing external is fetched. The returned summary path identifies the output for subsequent review/export; a derived legacy path does not replace the original root `summary.md` or become a qualified selected version.

When supported generation and review succeed, the configured PDF export renders a
digest from the final returned summary path, alongside its current output rather
than overwriting an established original PDF. `PDF_REPORT_ENABLED` defaults to
`True` and can be overridden by `SCARECROW_PDF_REPORT_ENABLED`. Reprocess uses the
same contained output rules. Rendering failure is reported and preserves originals;
it does not establish a completed export.

Two summarizer backends are available:
- **GGUF** (default): llama-cpp-python with Google's Gemma 4 26B-A4B MoE QAT build. Resolved in order: (1) an explicit `SCARECROW_SUMMARIZER_GGUF_REPO_ID`/`_FILENAME` config, resolved from the HuggingFace cache by repo + filename (no snapshot-hash paths); (2) the **standard local-models directory** — `LOCAL_MODELS_DIR/gemma-4-repaired/<SCARECROW_SUMMARIZER_GGUF_STD_FILENAME>`, default `~/models/gemma-4-repaired/gemma-4-26B_q4_0-it-2026-07-15-repaired.gguf` — the primary on-disk source for the repaired build; (3) a case-insensitive glob over the HF cache (`SUMMARIZER_MODEL_PATTERN`), a legacy fallback for other builds. When that legacy fallback glob matches more than one candidate, selection is deterministic: full-precision weights (`bf16`/`f16`/`f32`) are deprioritized so a multi-GB file never wins over a quant, a filename containing `SUMMARIZER_GGUF_FILENAME` is preferred, then ties break alphabetically — and the ambiguity is surfaced to the user on stderr, not just logged. Part of the system-wide standardization on llama.cpp; same model as before, migrated MLX → GGUF.
- **MLX** *(deprecated, unsupported)*: mlx-vlm with Gemma 4 26B MoE (4-bit). Superseded by the llama.cpp standardization above; under the pinned mlx-vlm 0.6.4 this path does not load the Gemma family (audio-tower weight-shape mismatch / gemma3n loader bug, verified 2026-07-16), and it is not covered by tests. Selecting it logs a warning. Use the GGUF backend.

Both backends load the model in-process — no server needed. KV-cache sizing is driven by `n_ctx` (auto-computed from transcript length plus `SUMMARIZER_OUTPUT_BUDGET`); the GGUF backend uses llama.cpp's default f16 KV cache, the faithful map of the MLX default (no TurboQuant KV quantization).

If `OBSIDIAN_VAULT_DIR` is configured, supported legacy export copies the current
returned summary output to that destination. An unavailable generation/export does
not imply a fresh vault copy; the original root filename may still name an older
snapshot. Set it to `None` (or `SCARECROW_OBSIDIAN_VAULT_DIR` to empty / `none`) to
disable. The default path is inside iCloud Drive; any configured vault copy may
sync through the owner's iCloud account. This documentation update does not perform
or validate a vault transfer.

If the configured legacy model produces only reasoning with no structured output, it retries with a forced prefix. Failed attempts report error details without claiming a completed summary; use the actual returned/error output location. Retry commands preserve established originals and create derived output when necessary:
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

**Schema 2 (identities and references):** `migrate_library` explicitly upgrades a v1 library to schema 2 and keeps the exact v1 bytes as hash-checked rollback evidence plus an on-disk backup; `rollback_library` restores only the pristine migration by default, and restoring later confirmations needs the expected current hash. Migrated v1 centroids and samples without exact embedding provenance are kept as `legacy_ineligible` references. A schema-2 library makes no automatic suggestions until per-kind thresholds are calibrated (Task 32.1); `stats()` shows each reference status. No production path runs the migration yet.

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

After successful supported CLI/TUI legacy generation, Scarecrow offers two
terminal review steps on a copied derived summary, preserving the original:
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

Review artifacts are persisted in the current contained output directory; an
established original remains unchanged:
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

The `Loading Parakeet model…` label and the corresponding portion of the overall readiness timing describe Scarecrow's warm/readiness ping to the speech-stack daemon; Scarecrow does not load Parakeet in-process. The ping makes the first batch transcription ready without a cold-start delay. Local VAD, audio capture, and the TUI remain in Scarecrow; the daemon owns the resident Parakeet inference. Scarecrow-local summarizer and diarizer models run in offline mode (`HF_HUB_OFFLINE=1`) to avoid network stalls, while the daemon manages its Parakeet model separately. Debug logs are written to the project-local `.logs/scarecrow.log`. On first migration, if that file is absent and legacy `~/.cache/scarecrow/debug.log*` files exist, Scarecrow copies the full rotation into `.logs/`, leaves every source unchanged, and prints where the duplicates remain.

### Architecture

Scarecrow uses the resident speech-stack daemon as its sole transcription engine. A 16kHz audio stream is buffered locally and sent to the daemon using VAD-based chunking — audio drains at natural speech pauses (1250ms+ silence), with a 30-second hard cap for continuous mic speech (shortened to 12 seconds while system audio is active). When system audio is on, the mic is echo-cancelled at the signal level (WebRTC AEC3) before transcription, so speaker playback doesn't bleed into the mic column (see **Echo cancellation** below). Polling runs every 150ms. Audio capture and the TUI run in Scarecrow; Parakeet inference runs in the daemon.

**Hallucination prevention:** Before sending audio to the speech daemon, the local VAD checks the speech-frame ratio and mean adjusted energy of drained audio. Buffers with at least 15% speech frames (`VAD_MIN_SPEECH_RATIO`) pass; shorter bursts also pass when their mean clears `VAD_MIC_ABS_ENERGY_FLOOR` (default `0.002`). Near-silence below that floor remains suppressed. While system audio plays, each mic chunk's energy is first discounted by the far-end level (`AEC_RESIDUAL_LEAK_RATIO`, default `0.25`, held over an `AEC_RESIDUAL_TAIL_MS` window) so the residual speaker bleed AEC3 leaves behind can neither stop the VAD from finding a pause nor pass the gates as speech; the audio itself is not modified. The discount is a fixed fraction of the far level, so very quiet speech during loud playback can still be discounted to silence and dropped; lower the ratio (or set it to `0`) if that occurs. After the daemon returns a transcription, a post-inference filter catches repeated-word hallucinations (e.g., "the the the the").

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
    summary.md           # initial original-source summary, created only when absent
    summary.html         # self-contained HTML report rendered from summary.md
    summary.pdf          # initial digest PDF; established original remains unchanged
    summary.generated.md # raw LLM draft preserved if summary review is used
    summary_review.json  # summary review metadata (if reviewed/canceled)
    task_review.json     # reviewed task list metadata (if reviewed)
```

While a session is recording, a `.active` liveness marker (owner PID + the owner's process start time) sits in its directory; during phase-2 post-processing (compress → diarize → summarize → render) it is additionally stamped with the current stage via `Session.stamp_active_phase()`. `cleanup.py` and `report.py` skip any session whose `.active` marker still names the original live process (PID plus matching process start time, so a reused PID cannot protect a crashed session). Unreadable markers fail safe toward protection. On a clean finalize the marker is removed; if phase 2 is interrupted (crash, `kill -9`, power loss) it is left behind with the stage it died in, and Scarecrow surfaces every stale-PID marker it finds at the next launch so a half-processed session isn't lost silently. Running `scarecrow reprocess <session-dir>` explicitly against that legacy session clears the marker on success and retains it on failure. Native recovery reports legacy phases, including `awaiting-decision`, as requiring maintenance recovery; live or unreadable ownership remains protected. It is gitignored (`*.active`).

**Permissions:** session directories and the recordings root are created owner-only (`0o700`); the speaker library (`known_speakers.json`) and `.logs/scarecrow.log` are created owner-only (`0o600`). New destination Obsidian `Reports/` directories are owner-only (`0o700`), and copied report/summary files are owner-only (`0o600`). Existing vault directory modes are left alone. Startup idempotently re-applies these modes to the recordings root and the speaker library if either already exists from before this hardening landed.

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

Event types: `session_start`, `session_end`, `recording_start`, `transcript`, `divider`, `pause`, `resume`, `note`, `annotation_update`, `annotation_delete`, `warning`, `session_metrics`, `session_renamed`, `segment_boundary`, `input_device_changed`. All events carry a `timestamp`; most carry `elapsed`. `transcript` events may include an optional `source` field (`"mic"` or `"sys"`). This format is designed for automated processing (summarization, task extraction) — filter by type, parse fields, no regex needed.

### Long sessions (auto-segmentation)

For sessions longer than 60 minutes, Scarecrow automatically rotates audio files at the boundary without interrupting recording or transcription. Supported legacy summarization can produce per-segment summaries (`summary_seg1.md`, `summary_seg2.md`, …) and a combined `summary.md`. Initial absent outputs are created once; repeated processing returns contained derived paths and preserves established originals.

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

Native INV-3 is qualified by `tests/test_native_inv3_responsiveness.py`: actual capture teardown is held at a synthetic source-close boundary while the real bridge answers heartbeats and correlated busy responses, then exposes and retains a failed close without retry. `ScarecrowCaptureControlsTests.testINV3HeldRealStopResponseLeavesMainActorResponsiveAndFailureVisible` uses the actual Swift client and recorder view model with a held synthetic transport response, proving MainActor progress and visible failure. Existing bridge Stop-ordering and endpoint-teardown suites remain complementary checks; this does not qualify physical hardware or retire the remaining TUI paths.

`tests/test_functional_transcription.py` uses `tests/native_pipeline_harness.py` to construct the actual native `HeadlessCaptureExecutor`, session, recorder/system writers, AEC lifecycle, batching, transcriber and VAD/`ChunkBuffer`. Synthetic InputStreams, aggregate handles, identity APM and content-keyed neural RPC replace hardware/model access; production start, pause, stop, transcript persistence and writer close remain intact. Its eight synthetic cases cover text/source routing, mute/pause, hallucination filtering, near-silence submission gating and dead-AEC raw-mic fallback. `tests/test_native_pipeline_harness.py` adds persisted WAV/teardown evidence and negative controls for swapped source routing and actual mic/system writer-close errors. Writer-close regressions now prove retained `.incomplete` and session markers, owner failure replay, and no finalization or post-processing when an archive explicitly reports failed closure. Both files are registered in the default runner. This qualifies software behavior only; physical hardware, real model accuracy and owner acceptance remain separate. The older Textual `tests/functional_harness.py` stays available for suites awaiting migration.

The native migration suites exercise actual count/UID topology refresh, source termination proof before replacement, and one live aggregate across startup and swaps. Raw-to-ready-AEC handoff submits fallback audio once with its frozen source spans. Cold starts, resume, mute and recovery restart the logged warmup clock; failed source close retains ownership and markers, and rotation waits for unfinished jobs with visible status. These registered synthetic cases qualify software behavior; physical hardware, real model performance and owner acceptance remain separate.

`tests/test_native_runtime_raw_recovery.py` exercises native raw-microphone reconnects through the existing `RAW_DEVICE_RESTART` lifecycle worker and actual recorder reopen. Invalid pointers recover immediately; active callback stalls recover after the recorder's own warmup. Recovery retains archive/writer, source-clock binding, segment and AEC/system identities, fences stale or overlapping work, and reports failures. A standalone owner without runtime lifecycle admission declines reconnect with one diagnostic per episode. These synthetic tests qualify software decisions and resource ownership, not physical hardware.

AEC source teardown now returns `AECTerminalOutcome` from `scarecrow.aec_capture.components`, or raises `AECTerminalError` carrying that outcome when termination/close is unproven or fails. `stop(deadline=...)` and `detach_mic_tap_handle(deadline=...)` accept one absolute monotonic deadline; the default is a shared four-second budget. Callback effects (including the far tee), pending opens, accepted DSP work and the corpus worker are fenced before dependent resources are released. Failed teardown retains unresolved ownership and replays its failure; hardware calls cannot be force-cancelled. Near/far residual counts are known only after DSP exit and remain unprocessed, without padding or timestamps; cleaned buffers remain drainable. Optional corpus-hook failures stay nonfatal after proven worker termination and are reported separately from corpus archive closure. The registered `tests/test_aec_terminal_integrity.py` exercises these source contracts with synthetic hardware/APM. The `audio_tap.py` destroy facade now raises on missing CoreAudio, failed aggregate destruction or a nonzero process-tap OSStatus, and preserves the exact active/source handle on failure. Aggregate destruction precedes tap destruction; a failed aggregate prevents dependent tap destruction. A tap failure after aggregate success records uncertain partial closure, without retrying or claiming both resources remain live. Registered `tests/test_audio_tap.py` drives the actual source and destroy facade with synthetic HAL results. Partial construction now retains acquired IDs and setup/cleanup errors through `PartialTapAllocationError`; direct AEC startup retains that identity before releasing open admission. Native factory-startup and topology callers now retain partial-allocation proof and quarantine unresolved ownership. Native Stop/discard consumes source proof before retiring the far sink, system writer or final tail drain; source, join, retirement and explicit archive-close failures retain the graph and session markers and replay once. Poll and pause-drain joins share the admitted deadline. Hardware-open admission and native consumption of independent system proof are now adopted and verified synthetically. Typed batch-owner adoption and finalization propagation remain planned for phase 64; this does not establish full shutdown qualification.

SystemAudioCapture composes ingestion, terminal and writer methods from dedicated modules. Its `stop(deadline=...)` returns the archive path on proven success or raises retained `SystemAudioTerminalError` with independent open, ingestion, writer, physical file-close and archive-completeness facts. One absolute deadline covers pending construction, full public ingestion and writer termination. Failed or unknown closure retains exact resources and the incomplete marker, rejects new starts/ingestion and replays the same failure; late worker completion cannot promote it to success. The registered system terminal suite exercises blocked callbacks, pending file/writer starts, write/drop/close errors and shared deadlines with synthetic boundaries. Native owner deadline forwarding and bounded system-routing retirement are now implemented and verified synthetically; physical source-clock and real model qualification remain separate.

Separately, opt-in hardware-touching diagnostics live under `scripts/repro_*.py` (e.g. `repro_portaudio_reinit_kills_streams.py`, `repro_25_raw_mic_dies_on_aec_tier2_reinit.py`) — human-run, never asserting/failing, and not part of the pytest gate.

### Native Swift MVP foundation

The unsigned native foundation lives under `native/ScarecrowMVP.xcodeproj`.
It freezes the Development CloudKit custom-zone (`ScarecrowZone`) transport,
`SessionManifest`/`SessionChunk`/`SessionEvents`/`SessionAck` records,
canonical manifest asset, versioned canonical JSONL events asset (notes,
context, tasks, speaker hints, lifecycle events), deterministic `phone_import.json`
receipts, durable cursor persistence, and protocol-backed sync and upload seams.
The contract requires no manual session ID, latest-only pointer, or query index,
and accepts multiple pending packages while preserving legacy-package compatibility.
Phone-originated event bytes are retained verbatim as `iphone_events.jsonl`.
Mac consumers receive a deterministic, one-way `transcript.jsonl` compatibility
projection; that view never becomes receipt or replay identity. A terminal Mac
content rejection retains phone bytes and never falls through to CloudKit retry.
With the legacy Mac CloudKit consumer retired, phone fallback uploads have no active
production Mac cloud consumer (the no-consumer retention gap); exact receipts remain
required before purge, and retirement does not qualify fallback or authorize deleting uploads.
The project predeclares synchronized Shared, iOS, Mac, and matching test folders
so app lanes do not edit the project file. The shared contract performs no Apple-side
writes without entitlements.
The Mac app code is split by role under `native/ScarecrowMac/` (`App/`, `Models/`,
`Services/`, `ViewModels/`, `Views/`). Contract tests scan it through `mac_source()` in
`tests/mac_source.py`, which joins those files in their original order. The microphone
permission protocol/state/provider live in `Services/ScarecrowMicrophonePermission.swift`,
and the session-ID validator lives in `Models/ScarecrowMacCoreTypes.swift`. Legacy Mac CloudKit
coordinator, STT daemon, and associated test fixtures are retired.

Use the bounded native gate for the shared foundation:

```bash
python3 scripts/native_mvp_gate.py shared
python3 tests/test_native_mvp_contract_cloudkit_gate.py
```

#### Native Mac checks and milestone UI gate

Routine `mac` and `all` checks run the native unit/render suites without the
synthetic root XCUI journeys. Commit and publication hooks never run those
screen-seizing journeys. Run the explicit major-milestone UI gate only when the
host is available for exclusive UI testing:

```bash
.venv/bin/python scripts/native_mvp_gate.py mac
.venv/bin/python scripts/native_mvp_gate.py mac-ui
```

`mac-ui` requires the exclusive `apple-ui-test-lock` and the project's existing
Apple Development signing configuration. It does not require developer mode to
be enabled or change host security settings. Xcode or macOS may still request
runtime authorization; the finite gate timeout and cleanup preserve the actual
outcome without treating disabled developer mode as a test failure in advance.

The gate builds in the reusable project cache, verifies the signed fixture,
runner and shared framework, then copies only those owned products into `$TMPDIR`.
The generated `.xctestrun` uses Xcode's supported relative `__TESTROOT__` paths,
so the runner loads its fixture and frameworks from temporary staging instead of
Documents. Signatures are verified again after copying; no security metadata is
removed. The staging root must resolve outside the account's Documents directory;
a redirected `$TMPDIR` is rejected before launch. Staging is deleted on exit.
No undocumented debugger launch override is used. These checks need host runtime qualification before claiming prompt-free UI.

The fixture uses a synthetic fake bridge, fake permissions, isolated defaults and
a volatile Keychain store; it performs no live capture or real-model inference.
Each run requires its exact three case receipts and nonce ownership evidence.
Cleanup targets only the exact `ScarecrowRootUI.<UUID>` preferences suite and
accepts an absent domain or a structurally empty plist. Owned process and scratch
cleanup evidence, `root.xcresult`, `scratch-evidence`, `preferences-ledger.json` and
`cleanup.json` are retained under `.logs/native-root-ui/<run-id>/`.

### iOS foreground capture and transcription

The iOS app targets iOS 26 (the shared framework remains at iOS 17). Its foreground microphone engine keeps exactly one `AVAudioEngine` input tap. The render callback only copies PCM into a preallocated bounded handoff; a dedicated worker converts it to 16 kHz mono Int16, writes and durably closes the WAV, holds the level peak, and fans out frames to the on-device `SpeechAnalyzer`/`SpeechTranscriber` stream. Model-download progress and progressive time-indexed transcript replacements are surfaced by the engine.

#### Local native alpha handoff — 2026-08-28

The current native pass is local and unsigned for acceptance purposes. Automated
evidence is 48 shared tests, 67 iOS tests, 54 Mac tests, and 90/90 Python test
files through the repository runner. A Development-signed physical iPhone run
also confirmed foreground capture and live transcription; it did not validate
transfer, import, or CloudKit receipts.

The native clients now use the reviewed adaptive shell. Both clients expose
Capture, Recordings, and Settings, with microphone/access and nearby pairing
consolidated under Settings on iPhone and local-library controls under Settings
on Mac. A balanced three-zone header extends through the hidden titlebar safe
area instead of reserving an empty top band: the
Scarecrow mark and product name lead, destinations stay centered, and recorder
state remains visible at the trailing edge. Capture is
transcript-first: idle shows telemetry and Name / Context / Task / Speakers /
Notes with a prominent 92-point Start that collapses to a 64-point active
control. Those annotation controls dock an editor beneath the scrolling live
transcript, so incoming speech never moves the input. Saved items appear as
slim timestamped rows within the transcript;
select a row to edit or delete it. The sidebar keeps its chosen width while
the editor is open. The transcript follows new lines even after old rows leave
its bounded memory window, while a manual scroll holds the reader's position.
The Active mic label waits for fresh recorder inventory after a reconnect.
The always-visible timer, word-count, and metadata labels use
scalable semantic type. The two capture meters are segmented ladders led by a
microphone and a speaker symbol rather than the words Mic and System, stacked
over one another with the elapsed time and word count beside them; unlit
segments stay visible with no signal, and the top two segments are the clip
zone, so clipping is a fixed position rather than a color change. The spoken
labels survive on the meters' accessibility elements.

Every reachable Mac action now uses the app's own warm action-button treatment,
including artifact sharing, recorder recovery, audio controls, processing
decisions, and annotation save/delete actions. Nonzero stack and grid spacing
comes from `ScarecrowDesign.Spacing`; only named transcript/meter geometry keeps
finer values. The live-transcript heading uses primary label typography instead
of muted monospaced caption text.

On Mac the destination list is a sidebar whose divider drags: release it below
150 points and it snaps to a 64-point icon-only rail, in the manner of Signal
or Messages, and anywhere above that it rests at the dragged width up to 220.
The width persists across launches alongside the show/hide preference, and at
rail width each destination keeps its title as a tooltip and as its
accessibility label. Recording reveals a responsive second row of audio controls;
processing substitutes its Skip and Discard actions. The transcript begins
immediately below with no bottom control band. Settings fills the desktop with
adaptive cards that collapse naturally as the window narrows. Its Appearance
card persists a Standard, Large, or Extra Large text size and applies that one
choice to Capture, Recordings, Settings, sheets, cards, and controls. Recordings expose a
durable catalog and retry state. Nearby transfer uses authenticated paired-peer
Bonjour with peer-to-peer links, exact durable receipts before purge, relaunch
cleanup, and CloudKit fallback. The Mac bridge reports heartbeat liveness and a
single degraded surface. Shared native UI tokens use scalable semantic roles
and the soil/straw dark scheme.

Closing the Mac window leaves the recorder running. Clicking the Dock icon
reopens the window; quitting while recording, paused, or processing asks for
confirmation so Cancel keeps the session active.

Native Stop acknowledges only after capture assets are durably closed, then
keeps the runtime in `processing` while an owned worker runs the same ordered
compression, diarization, speaker review, summary/task review, and HTML/PDF
pipeline as the TUI. Speaker, summary, and task choices are typed bridge
requests, not terminal/editor prompts. Unresolved requests are journaled in the
session, replay once per reconnect with their original IDs, and retain `.active`
protection until resolution or explicit archive; `pipeline_finished` is a
separate event from the Stop response. A versioned `.native-pipeline.json`
records completed post-processing steps. On bridge relaunch, Scarecrow resumes
only when exactly one valid `local-capture` marker and checkpoint agree; malformed
or ambiguous recovery candidates fail closed, and already-completed destructive
steps are not repeated.

While that native worker is active, the Mac Capture rail keeps **Skip
Processing** and **Discard Recording** available through compression,
diarization, summarization, and every speaker/summary/task decision. Skip ends
the remaining pipeline at the next safe stage boundary while preserving audio,
transcript, and any artifacts already produced. Discard waits for the current
writer to unwind, then moves the whole session into `.discarded`. Both intents
are persisted before acknowledgement so a bridge relaunch completes the same
choice instead of reopening review.

Recording-time behavior matches the TUI. The headless owner rotates audio
files on the same `SEGMENT_DURATION_SECONDS` boundary (boundary drain, bounded
flush wait, replacement recorders through the shared `capture` seams, a
`segment_boundary` event, and an `event`-lane `segment N (Mm)` transcript
line) without rebuilding AEC. `stop_without_summary` (capability `quick_stop`)
closes capture exactly like `stop`, then runs compression only and finishes
with `summary_skipped: true`; the checkpoint records `skip_summary` for
provenance, and a recovered pipeline always resumes into the summary steps.
`task` and `context` accept empty text as bare moment flags; `name`, `note`,
and `speaker` still reject it. Meter events carry a running `word_count`, and
`stop` appends the TUI's `session_metrics` event immediately before
`session_end` (never on discard). `speaker_recall` (capability
`speaker_recall`) returns the prior same-tag session's `/sp` names and slug,
or nulls, and native speaker decisions carry the same library `suggestion`
and position-order `prefill` the terminal prompt renders; an accepted name
admits the cluster embedding to the library exactly as the terminal path
does. The Mac Capture screen exposes each of these behind the advertised
capability: Stop Without Summary, Flag This Moment for empty Task/Context
drafts, an `N words` label, Recall in the Speakers editor, segment banners,
and Accept Suggestion on the speaker decision card.

New annotations receive stable IDs before they are sent to the recorder. Edits
and deletes append `annotation_update` and `annotation_delete` events to the raw
session history; the active projection feeds summaries, task review, reports,
speaker recall, and the pending recording name. Editing preserves the original
creation timestamp and source, while deleting removes the item from those
derived views without erasing its audit history. Legacy notes without IDs remain
readable and are intentionally immutable. While a create, edit, or delete is
waiting for recorder acknowledgement, the inline editor shows Saving, Updating, or
Deleting progress and disables annotation mutations so one click produces one
append-only operation.

When no recording is active, an annotation utility shows a `Start a recording`
alert explaining that annotations attach to the active recording; the editor
stays closed. Entering processing also closes an open editor. Recording and paused
states keep the inline editor available.

Each Recordings row leads with the session's own date and time; the canonical
folder name stays below it in muted monospace, because that name is the session
key recovery takes and the name the folder carries in Finder. Artifact links
open as accent chips rather than system-blue links, and the list uses a tighter
card inset than the capture surface so a long catalog stays scannable. Mac
Settings shares one label column across its detail rows, and every control on
it -- including the text-size choice -- uses the app's own button treatment
rather than the macOS accent. Re-pair and Forget iPhone ask before removing the
saved pairing; Cancel leaves it unchanged. Audio controls distinguish saved app
preferences from unsupported capture filtering and show microphone permission
alongside level-meter guidance.

The Mac Recordings catalog opens saved Transcript and Summary artifacts inside
the app with bounded loading and visible failure state. Saved summaries are
displayed with native Markdown formatting and an always-visible Done control;
the active post-processing review page remains editable and exposes Accept and
Send for Revision controls while a summary decision is
pending. This is local functional evidence only; signed physical-device,
installation, transfer, and publication acceptance remain separate gates.

The signed physical-device acceptance remains open for both clients, including
screen-by-screen visual/accessibility review, reconnect/degraded states, a direct
package larger than 1 MiB, and out-of-range CloudKit fallback. Signing,
entitlements, Production, TestFlight, and physical-device acceptance remain
separate owner gates. The approved field-hat mark now supplies the iPhone light,
dark, and tinted icons, the complete Mac icon matrix, and the in-app brand mark.
Editable masters and usage rules live in [`design/brand/`](design/brand/).

Each capture creates a sibling `.wav.incomplete` marker before audio starts. The marker remains through interruption, route change, suspension, or crash, and is cleared only after the worker flushes, patches, synchronizes, and closes the WAV. Recovery offers explicit resume, finalize, or discard; no reader may consume an artifact while its marker exists.

If the native recorder reconnects after a live worker disappears, the live
transcript and drafts remain on screen with an interruption notice instead of
being cleared by the replacement worker's initial idle state. The Recordings
catalog shows a dead-owner local-capture marker with no phase as **Interrupted
during recording**. Its Review Recovery action creates a minimal pipeline
checkpoint only when every WAV is structurally readable, contiguous, and has
no `.incomplete` or `.partial` sentinel; otherwise the row remains visible and
is labeled manual recovery required. A marker still owned by
a live process is shown as Active or Processing with no mutation or recovery action.

Every native `xcodebuild` invocation must include
`-project native/ScarecrowMVP.xcodeproj` and an explicit `-derivedDataPath`
inside a disposable project-owned or temporary root, including ad-hoc
invocations typed at a shell. The Mac deployment wrapper uses the shared
app-only `ScarecrowMac` scheme and sets `CONFIGURATION_BUILD_DIR` to its
temporary candidate root. `tests/test_xcodebuild_derived_data_policy.py`
rejects scripted invocations that omit the derived-data flag.
The native iOS gate selects a shut-down iPhone on the newest installed iOS
26.x Simulator runtime. It skips booted devices that another project may own
and stops if that runtime has no eligible iPhone; it does not select iOS 27.x.
Xcode keys its shared `~/Library/Developer/Xcode/DerivedData` on the project's
absolute path, so an invocation without the flag mints a permanent entry for
every copy of the tree it is ever run from; a mutation-testing campaign against
throwaway copies once left 86 uncollectable entries holding 11 GiB.
`xcodebuild -list` rejects `-derivedDataPath` unless `-scheme` is also given,
so the gate's preflight passes both. Give that path, `OBJROOT` and `SYMROOT`
absolute values and run from the repository root: a relative path resolved from
inside `native/` is what once created a second `native/native/build` tree, and
`.gitignore`'s unanchored `build/` rule hid 1.9 GB of it from `git status` for a
fortnight. `tests/test_xcodebuild_derived_data_policy.py` enforces the flags for
everything under `scripts/`, and `tests/test_no_stray_build_artifacts.py` fails
if build output appears inside the source tree anyway. Signing, entitlements, Production,
TestFlight, and physical-device acceptance remain separate owner gates.
Native iOS gates hold `apple-ui-test-lock`, shut down only the simulator they boot, and remove only their newly created XCTest clones.

#### Install a signed Mac candidate

Use the repository installer for an already-built, signed candidate:

```bash
scripts/install_mac_app.sh --candidate /path/to/ScarecrowMac.app
scripts/install_mac_app.sh --candidate /path/to/ScarecrowMac.app --replace
```

The first form installs only when `/Applications/ScarecrowMac.app` is absent.
Replacing the existing matching app requires `--replace`; a foreign bundle at
that path is always refused. The installer verifies the
`com.zerodelta.scarecrow.mac` identity and signature, stops running copies by
bundle identity, moves duplicate build products from repository, DerivedData,
and temporary build roots into `.logs/mac-app-quarantine` under recoverable
non-`.app` names with their identifying plist disabled. It removes duplicate
LaunchServices registrations before registering exactly one copy at
`/Applications/ScarecrowMac.app`. Each potentially slow phase reports progress
on stderr. Installation changes host application
and LaunchServices state and therefore remains an attended, owner-authorized
step. The local quarantine retains the two newest full recoverable app copies;
receipt and evidence files remain available after that retention pass.

For normal local development, build, replace the canonical app, normalize
LaunchServices, and open the installed copy in one command:

```bash
scripts/build_install_mac_app.sh
```

#### Native logging and device diagnostics

`ScarecrowShared/ScarecrowLog.swift` is the log both clients use. Each app calls
`ScarecrowLog.bootstrapForApp(_:)` once at launch, which installs two sinks:

- an `os.Logger` mirror, readable live in Console.app or via
  `log stream --predicate 'subsystem == "com.zerodelta.scarecrow"'`;
- a size-rotated file at `Library/Application Support/Scarecrow/Logs/scarecrow.log`
  inside the app container (2 MB, three generations retained).

The file exists because the unified log cannot be pulled off a physical iPhone
without a sysdiagnose. Application Support rather than Caches, because the
system may purge Caches at exactly the memory pressure worth investigating.
Records at `warning` and above flush before the next statement runs, so a crash
cannot swallow the line explaining it.

`ScarecrowLog` is deliberately neither an actor nor `@MainActor`: it is called
from the audio drain queue, the outbox actor, and the main actor, and an
isolated logger would force an `await` at every call site. Nothing logs from
AVFAudio's realtime thread — that path only bumps `ScarecrowTapCounters`, and
the drain queue turns them into lines every ~5 s and at session end.

Retrieve the file from a Development-signed build (`get-task-allow` is what
exposes the container):

```bash
scripts/pull_device_log.sh                 # single connected device -> .logs/device/
scripts/pull_device_log.sh <udid> <dest>
```

The script prints every `WARN`/`ERROR` line after copying. A capture that
records no audio shows up there as a `session end delivered=... accepted=0`
line naming the specific rejection — `frames_exceed_capacity`, `queue_full`,
`no_channel_data`, and so on — rather than as a silent, well-formed WAV.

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

When fixing bugs, add a bug entry under the current date in the local-only
`HISTORY.md` (either `### [BUG-<slug>]` or `### [bug] <description>`) and add or
extend the matching regression test in the same change.

### Commit discipline

Changes that affect **observable behavior** — audio quality, TUI rendering, hardware/device interaction — are not committed until they have been validated in a live `--debug` hardware session. Hermetic (non-observable) changes commit once the test suite is green. Roadmap and future work live in `TASKS.md`, never in scattered notes or memory files.

### Git hooks

Install the repo hooks after syncing the environment:

Run `python scripts/setup.py`. It installs pre-commit's generated commit hook
and a custom pre-push launcher that does not stash or temporarily revert the
shared working tree. An unrecognized commit hook is kept and the install is
skipped, because `pre-commit install` would migrate it behind the generated
tree-reverting runner; confirm such a hook still runs every commit-stage entry
in `.pre-commit-config.yaml`. An unrecognized pre-push hook is preserved and
setup stops with backup instructions.

The hooks enforce these repo rules:

- fail the commit if `README.md` or `INVARIANTS.md` is missing
- `scripts/check_file_size.py` warns when a staged `.py`, `.swift`, or `.sh` file exceeds 500 lines and fails the commit above 800 lines unless `.file-size-exceptions` lists it with a reason
- validate `HISTORY.md` bug entries when that local-only file is present
- run the local sensitive-content provenance/path gate on staged files at commit time
- run `ruff` and `vulture` on pre-commit
- run the sensitive-content provenance/path gate across every commit and path in the push range
- run the full Python suite and only the native lanes selected by changed paths on pre-push

The sensitive-content gate is a local provenance and path-enforcement check. It
does not decode audio or semantically determine whether a recording contains
PII; secret scanning and human review remain separate responsibilities.

## Troubleshooting

### Model download failures / offline mode

Scarecrow runs with `HF_HUB_OFFLINE=1` to avoid network stalls on launch. This applies to the local summarizer and diarizer models, which must already be cached locally. The speech daemon manages its own Parakeet model separately. If you see a local model-not-found error:

1. Run once without offline mode to download the local models: `HF_HUB_OFFLINE=0 scarecrow` (or set the env var before launching).
2. Or download manually to `~/.cache/huggingface/hub/`.

### Microphone permission errors (macOS)

If the mic fails to open, grant Terminal or iTerm2 microphone access:

**System Settings > Privacy & Security > Microphone** — enable the terminal app you use.

### Debug logs

Detailed error output is written to `.logs/scarecrow.log`. Check this file if Scarecrow exits unexpectedly or transcription stops producing output. On first migration from the legacy `~/.cache/scarecrow/debug.log*` location, the full rotation is copied into `.logs/` and every source is left in place.

The Mac app runs its Python half as a separate bridge process whose stderr the app discards, so it writes its own logs: `.logs/scarecrow-bridge.log` (the worker, which owns capture) and `.logs/scarecrow-bridge-supervisor.log`. They are separate files because two rotating handlers on one path race on rotation. WARNING and above are always recorded; set `SCARECROW_DEBUG=1` in the app's environment (or pass `--debug` when running the bridge directly) to add the verbose watchdog lines — a GUI launch has no command line of its own, so the environment variable is the only channel. `SCARECROW_DEBUG=1 ./scripts/build_install_mac_app.sh` forwards it to the launch, so an attended debug session still starts the app the way a Dock click does.

Slow capture diagnostics in those logs identify the source and duration of buffering before STT submission, FIFO queue wait, inference, result callback/delivery, and each Pause resource stop. With debug logging enabled, `mic_vad_drain` records content-free adjusted-energy and silence-run measurements for each mic drain. The Mac log records `transcript_delivery` ages at bridge receipt, model apply, and SwiftUI observation, plus bounded refused-command codes. Active lifecycle leases that hold VAD polling are rate-limited. These records contain timing plus numeric, content-free VAD measurements, not transcript text or audio.

## Architecture

```
scarecrow/
  __main__.py           # entry point (`python -m scarecrow`), daemon readiness bootstrap, startup output
  _coreaudio.py         # low-level CoreAudio/CoreFoundation ctypes helpers (process tap, device config)
  _pdf_render_worker.py # subprocess worker for WeasyPrint PDF render (timeout + resource isolation)
  aec_capture.py        # signal-level AEC: mic+tap aggregate + WebRTC AEC3 echo cancellation
  app.py                # Textual TUI application, VAD scheduling, AEC/STT source routing, notes pane
  app.tcss              # TUI stylesheet
  audio_plane.py        # far-sink tee wiring, aggregate gap accounting, device-topology identity (from app.py)
  audio_tap.py          # macOS Process Tap API — system audio capture + mic+tap AEC aggregate
  audio_util.py         # shared audio finalize (resample) + ChunkBuffer VAD-drain buffer
  batch_policy.py       # VAD windows, speech gates, and circuit-breaker policy
  batch_jobs.py         # single-worker executor, FIFO futures, result/loss ordering
  batching.py           # narrow BatchCoordinator construction facade
  capture.py            # builds mic recorder + sys capture per segment and across rotation (from app.py)
  config.py             # constants and default configuration (VAD, summarizer, session settings)
  devices.py            # audio-device enumeration, input-device switching, device-refresh (from app.py)
  diarizer.py           # post-session speaker diarization via pyannote-audio; label_events()
  html_report.py        # renders summary.html from summary.md + transcript events (no LLM calls)
  native_bridge.py      # versioned bidirectional Unix-socket bridge for the headless runtime (Mac shell control plane)
  native_import.py      # crash-safe import of immutable phone recording packages into canonical sessions
  native_runtime.py     # headless capture/session/pipeline owner shared by the TUI and the native bridge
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
  scarecrow-icon.svg # generated compatibility copy of the brand mark
scripts/
  setup.py                         # bootstrap: checks prereqs, installs deps, shows config + launch options
  resummarize.py                   # re-run diarization (--diarize) and/or summarization on an existing session
  report.py                        # generate daily or weekly session roll-up reports
  run_test_suite.sh                # isolated per-file test runner (always use this, never raw pytest)
  replay_test.py                   # feed a recorded WAV through the VAD pipeline for offline regression testing
  vad_sweep.sh                     # multi-session VAD parameter sweep with WER as primary metric
  cleanup.py                       # bulk-discard brief sessions to .discarded/ (recoverable; skips live .active sessions)
  launch.sh                        # iTerm2 launcher shim (workaround for Python 3.12 .pth regression)
  analyze_aec_warmup.py            # measure AEC warm-up duration from debug.log (diagnostic)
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

### Revisioned recording library candidate

Recordings provides title and corrected transcript search, lifecycle filters, and
Transcript/Summary detail. Archived wording and Note/Task additions save through
the revisioned Python document service; failed or uncertain saves retain drafts
and require reload reconciliation. Change history supports additive undo. Export
text uses the accepted document corrections. Summary Markdown, HTML, PDF and
reports from legacy producers remain original-source snapshots. A selected
immutable summary instead exposes its verified input identity and stale state.
Active, processing and recovery rows remain read-only. A confirmed hello that
lacks the `recording_documents` capability permits read-only legacy text only
when no correction sidecar exists. Disconnected peers, unconfirmed capabilities,
and document errors remain unavailable; corrections never silently fall back to
raw export. Cleanup protects archived
Tasks at proposal and again before move; `--force` includes known Tasks while
unreadable correction evidence remains protected.

The bridge commands `recording_edit` and `recording_undo` require
`expected_revision` and `expected_source_sha256` from the loaded document; an
existing-entry edit also includes its `expected_digest`. Retry an operation with
the same `mutation_id` and original preconditions. The store checks persisted
receipts before revision guards. An edit receipt binds the action, exact edits,
original guards and explicit history acknowledgement in a request digest. A retry
returns the accepted receipt only for the same verified intent; conflicting or
unprovable legacy intent fails closed. Native reconciliation compares that digest
with the original frozen request before treating an uncertain save as accepted. A timeout is an unknown outcome:
reread the document and reconcile its receipts before another write. An accepted
receipt followed by a failed reread still requires reconciliation and retains the
draft and mutation identity. Retry save reuses the frozen mutation identity,
preconditions and edits; a reread without a receipt never creates a fresh retry.
Pending outcomes disable export. Discard draft abandons only local text and
requires a reread before further editing/export. Expired or stale retry rejection
retains the draft for copying or discarding; do not retry an expired receipt.

`document_validation` reports invalid guards, entry data or correction evidence;
`document_capacity` reports document/history/receipt limits. Neither is `busy`,
which indicates transient archive admission/backpressure. Show these failures
explicitly and retain the draft; do not treat them as unsupported capabilities or
silently export raw text.

Automated gate receipts must identify the exact accepted source candidate.
Synthetic normal/narrow renders establish fixture presentation only; installation,
real model qualification and live owner acceptance remain separate. Native
synthetic offscreen tests can preserve PNG evidence by setting
`SCARECROW_RECORDINGS_RENDER_DIR`; otherwise test temporary images are removed.

The integrated human-history source checkpoint writes document schema **2** on accepted
mutations, keeping one effective correction state, a compacted checkpoint and
changed-field before/after deltas. At most 100 recent human operations fit inside
2 MiB of encoded history; the entire sidecar remains capped at 10 MiB. Reads of
schema 1 remain compatible and never rewrite sidecar bytes. Bounded producer
state has a separate machine revision and never consumes human undo slots.
The detail history shows actual retained count, earliest undoable revision and
older-history/byte-horizon compaction. An oversized individual delta is rejected
without publication until its nonundoable explanation is explicitly acknowledged;
acknowledgement saves the current correction as a checkpoint with no undo claim.
Expired undo targets return unavailable/resync; stale cursors require rereading.
`tests/test_recording_revision_capacity.py` is runner-registered. Native history
metadata, pagination and normal/narrow label fixtures require candidate-bound
semantic/render receipts; final shipment gates must cover the resulting source.
Installed and live behavior remain separate. Reads do not migrate recordings.

### Canonical voice and job snapshot source checkpoint

The source checkpoint provides one pure recording projection, scoped guarded
human voice assignments, immutable job snapshots and contained digest-verified
summary-version metadata selection. See [the callable/wire contract](docs/voice-correction-contract.md#provisional-task-12-callable-contract)
for exact APIs, producer provenance requirements and representative synthetic
digests. Selection never regenerates or rewrites original summaries. Unknown
legacy runs and elapsed-only membership remain unknown. Remember defaults ON in
the assignment/review APIs; global or explicit per-confirmation OFF prevents
enrollment. Full Voices native playback, inference and calibration remain pending;
these source APIs do not establish their UI or real-model qualification.

#### Isolated voice inference (Task 3.2, headless)

`scarecrow/voice_inference_{protocol,worker,supervisor}.py` run excerpt embedding
in a local child process that loads a pinned adapter cached-only (offline env is
set in the child; the serving process never loads a model, infers or waits).
`scarecrow/diarizer/excerpt_embeddings.py` embeds the exact 3.1 canonical PCM
(same buffer and digest as playback), never a cluster centroid.
`scarecrow/voice_reference_store.py` keeps names always and at most one pending
reference per name; pending, cross-kind or uncalibrated vectors never match
without an exact 32.1 calibration receipt. Runtime commands
`voice_inference_{submit,status,cancel,stop}` and `recording_voice_reference`
live in `native_runtime/voice_inference.py`; status/cancel/stop stay responsive
during slow inference. Tests use a synthetic adapter only.

#### Voices Settings (Task 4.1, headless)

A Mac-only Voices card (`Models/ScarecrowMacSettingsTypes.swift`, `ScarecrowVoicesView`)
sits beside the shared Settings cards; shared `SettingsCard` and iOS are unchanged.
It reads and edits the canonical reference store through extra
`recording_voice_reference` actions (`native_runtime/voice_management.py`): rename,
color, Remember preference (default ON), confirmed reassignment/removal (future
suggestions only; names and a removal revision tombstone stay), and historical-name
import as preview then confirm. Playback needs the 32.0 real-wire receipt and
Confirm needs complete verified PCM; unmet gates stay visible. With Voices
disabled every mutation is refused and the library file is left byte-identical.
#### Live speaker and echo suggestions (Task 6.1, shadow only, headless)

`live_diarization_{ipc,worker,supervisor}.py` adapt `live_speaker_embed` jobs
inside the shared 3.2 inference child (one inference owner; the scheduler only
owns the bounded backlog, an offer-counted deadline, cancel, crash-recovery
count and visible device/failure status). Capture callbacks only enqueue; load,
wait and environment/network changes are rejected from them. `live_speaker_reconciliation.py`,
`transcript_echo_review.py` and `live_speaker_shadow.py`
turn results into read-only `suggestion` / `echo_suggestion` machine fields that
are never applied: no automatic naming, hiding or enrollment, protected human
fields win, echo candidates stay visible and restore pins visibility. Runtime
failure becomes an `unavailable` suggestion. `live_speaker_activation.py` rejects
activation without candidate, configuration, held-out, live and authority
receipts; `LiveSpeakerShadow.rollback()` stops owned live jobs and proves the
candidate/evidence/visibility digests unchanged. The shadow observer is not
wired by default and real source spans stay unavailable until a trusted provider
exists. The Mac views show "Suggestion — not applied" read-only.

### Pinned native summary jobs

The launcher injects `SCARECROW_COMPONENT_PROJECT_ROOT` and project-contained
`SCARECROW_COMPONENT_STATE_ROOT` (`.state/components`). Component settings never
scan or download models. `component_settings` refreshes the cached reference;
`component_select` requires an absolute named GGUF path and `expected_revision`.
Both use increasing `generation`, a unique request ID and a 0–30 second deadline.
Optional `verify: true` requires the explicitly injected processing owner; synthetic
receipts retain `synthetic: true` and do not prove a real model load.

Capture admission records the cached selection without file I/O. Summary admission
freezes the then-current asset/revision and generation budget before starting the
existing post-session worker. Its admitted semantic transcript contains all visible
canonical sidecar notes/tasks as well as corrected source events. Annotation
update/delete history is resolved before canonical corrections, so older controls
cannot replay over accepted wording. Later selections affect future jobs. The pipeline
checkpoint retains the admitted identity for retry/recovery; content validation
runs on the existing worker before a pinned backend loads. Native summary generation requires a qualified existing owner and a version-2
checkpoint with a digest-bound immutable admission. The configured native legacy
default is permitted only when job, admission, admission error and processing owner
are absent, selection has no asset/receipt/invalidation, and a recovery checkpoint
is absent or is version 1 without admission. A selected, invalidated or unqualified
pinned job never silently falls back. Qualified production ownership and actual
model generation remain separate qualification work. `summary_requests/<id>.admission.json` captures projected
transcript, context, guidance and settings before worker launch; `<id>.jsonl` records
actual calls. Completed checkpoint steps carry verified version/manifest/summary
references, never a raw `summary.md` path. Recovery reuses those bytes and identity.

Summary and task review publish children, with the task mutator receiving only a
disposable draft and frozen projected transcript. Markdown/HTML/PDF share the same
input digest. Selection by the current processing owner is authorized by its
existing processing lease and retains source/input/revision guards; it does not
permit archive editing of active recordings or clear the active marker early.
Guard failure preserves a good unselected bundle and the active marker.
Archive `recording_summary_admit/list/read` use the existing executor: bounded pages,
revision/input guards and version digests; listing and reading do not run inference.
Synthetic receipts remain synthetic. Selection uses `recording_summary_select`.
Native Summary presentation resolves the selected immutable bundle and verifies
its manifest, summary and input identity, including stale state. It shows an
explicitly labeled legacy original summary only when no version is selected; an
unreadable or invalid selected bundle is unavailable rather than silently falling
back to older root summary text.
Initial CLI/TUI/reprocess summary workflows remain available on their supported
legacy branch. Repeated summary, review and export operations preserve established
originals and create contained derived output; callers use the accepted returned
location rather than assuming the original root filename was replaced. Original
legacy output, derived legacy output, and a qualified selected immutable version
are distinct. A legacy result without qualification remains explicitly unqualified;
an unsupported branch reports unavailable without claiming success. Exact export
return type and output containment are defined by the accepted compatibility
implementation. Swift version selection transport, real-model qualification and
future features remain separate acceptance work.

### Summary templates, request inspection and context planning

Summary system prompts render from an allowlisted one-pass template
(`scarecrow/summarizer/templates.py`): only `{summary_guidance}` and
`{key_points_guidance}` are accepted, `{{`/`}}` are literal braces, and values are
inserted verbatim without rescanning. Unknown variables, blank templates and stray
braces are rejected before admission. `SettingsStore.save_template` persists one
template (revision-guarded, `summary-template.json` under the component state
root); `None` restores the built-in default, and the saved template is frozen
into each admission. `scarecrow/summarizer/context_plan.py` rejects overflow
first, then chunks oversized input losslessly and synthesizes in deterministic
levels; it never truncates. `recording_summary_read` with `view: "request"`
pages the exact stored request text (4096 codepoints per page) for any retained
version, bound by version, manifest and `request_digest`; drift is a stale error.
The Mac detail version list shows these under "Exact requests". Models shows a template editor over
`component_settings` (`template_action` read/save, revision-guarded); the recorder
validates with `templates.py` and reports `saved`/`stale`/`rejected` inline.

Gate: tests/test_summary_templates.py, tests/test_summary_context_plan.py,
tests/test_summary_snapshot_paging.py.

### Optional loopback model services (Ollama, LM Studio)

The embedded GGUF backend stays the default; `_create_backend("ollama" | "lmstudio")`
is explicit opt-in (`SCARECROW_SUMMARIZER_SERVICE_ENDPOINT` / `_MODEL`, or a saved
connection). Adapters bind only the native APIs in the pinned compatibility contract
`docs/local-model-service-contract.md` (content digest in
`scarecrow/components/connections.py`); a missing or changed contract makes every
adapter unavailable. `components/endpoint_policy.py` accepts only literal
`http://127.0.0.1[:port]` or `http://[::1][:port]` (no names, credentials, paths,
redirects, or proxies) and bounds time, size and cancellation. Discovery is GET-only
with no transcript; `summarizer/service_backends.py` generates non-streaming, freezes a
request snapshot per attempt, and refuses unsupported context/output/tool responses
rather than falling back. Models shows a "Local model service" section over
`component_settings` (`connection_action` read/save/probe, revision-guarded). Nothing is
imported into server stores.

Gate: tests/test_local_model_connections.py, tests/test_service_summarizer.py,
tests/test_service_job_snapshots.py, native ScarecrowModelConnectionTests.
