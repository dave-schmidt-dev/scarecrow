<p align="center">
  <img src="assets/scarecrow-icon.svg" width="128" alt="Scarecrow">
</p>

# Scarecrow

A local-first meeting recorder for macOS. Scarecrow records your microphone and system audio, transcribes them live on the Mac's GPU, labels who is speaking, and writes summaries and task lists, without sending audio to a cloud service.

> **Status: pre-1.0 personal project.** Scarecrow is built for and tested on one Apple Silicon Mac. Interfaces, file formats and settings still change between releases. It also depends on `speech-stack`, a separate transcription service that is **not yet public**, so the project cannot currently be built outside the author's machine. The code is published for reference.

### What it does

- **Live transcription** of the microphone and system audio (calls, videos), with echo cancellation so your speakers are not transcribed twice.
- **Speaker labels** during and after recording, with an optional local voice library that recognizes people you have named before.
- **Notes and tasks** typed inline while recording (`/task`, plain text), saved with timestamps.
- **Summaries** from local language models, during the recording and after it stops, with links back to the transcript lines they came from.
- **Daily and weekly reports** across recordings.
- **iPhone capture** that sends recordings to the Mac over a nearby connection.

Each recording is a folder of audio, transcript and outputs. See [Session files](#session-files).

**Backend:** resident speech-stack daemon running Parakeet TDT 1.1B on Apple Silicon GPU: VAD-based chunking (drains at 1250ms speech pauses), ~0.010x RTF

The rest of this README is maintainer documentation: contracts, architecture and development workflow.

## Recording reader compatibility

Accepted mutations write document schema 2. Schema 1 reads remain compatible and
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
`ReadinessService`. `component_list` reads its four-role rows without probing.
`component_status` refreshes them on an independent bounded observation lane.
Payloads accept only `generation` (integer below 2^53) and `deadline` (finite
positive seconds, at most 30; default 1). Status generations strictly increase;
list generation must match the current generation, initially zero. Request IDs
and generations bind responses; expired or superseded requests cannot report
success. At most four requests and four role probes are outstanding.

Responses serialize the original `ComponentRow` values under `rows`, together
with `request_id` and `generation`. The Mac decoder validates bounds and identity
receipts and recomputes freshness using the existing evidence types. Configured,
asset-observed and runtime-observed identities remain independent. Only a fresh
explicit loaded runtime receipt establishes loaded identity. These commands do
not load models, install/download assets, perform inference, change defaults or
modify daemon protocols. The injected probe must yield. Capture never waits for
its observation or cancellation. Existing bridge handlers remain unchanged.

The default `NativeBridgeServer` composes this service with installed-package
metadata checks and the selected-GGUF processing owner. Missing dependencies
are reported by package name. Installed packages remain `unknown` until runtime
identity can be observed. A saved selection and its verification receipt remain
separate from loaded runtime evidence. Explicit verification loads and closes
only the selected GGUF, while summary jobs keep the admitted asset and generation.

## Requirements

- A Mac with Apple Silicon
- Python 3.12+
- [`speech-stack`](#setup) checked out beside this repository (not yet public)
- [uv](https://docs.astral.sh/uv/) (recommended)
- macOS with microphone access
- PDF reports use WeasyPrint. On Apple Silicon macOS, install Homebrew GLib (`brew install glib`); Scarecrow automatically sets `DYLD_FALLBACK_LIBRARY_PATH=/opt/homebrew/lib` at launch when the variable is not already set, so WeasyPrint can find Homebrew's libraries. `uv sync` installs the Python dependencies.

## Setup

```bash
git clone https://github.com/dave-schmidt-dev/scarecrow.git && cd scarecrow
python3 scripts/setup.py   # checks prereqs, installs deps, shows launch options
```

`speech-stack` is an editable dependency named by the gitignored link
`vendor/speech-stack`, so no absolute path is committed. `scripts/setup.py`
creates the link before `uv sync`, pointing at `SCARECROW_SPEECH_STACK_ROOT` when
set, otherwise at `speech-stack` beside the main checkout (linked worktrees find
the same one). A new worktree needs `python3 scripts/setup.py`, or the link, before
`uv sync`.

> **Maintainer note:** `scripts/setup.py` is the first thing new users run. Keep it in sync with README.md and pyproject.toml. If you change requirements, launch methods, or architecture, update the setup script too.

## Launch Contract

Recording uses the native macOS app, launched by its canonical bundle identity:

```bash
open -b com.zerodelta.scarecrow.mac
```

The resident speech-stack daemon supplies transcription. The maintenance CLI
keeps `reprocess` and `speakers`. No-argument or old recording-option invocations
report retirement and exit before configuration, audio, model, or session setup.
The repository launcher forwards maintenance arguments to its exact `.venv`:

```bash
scripts/launch.sh --help
scripts/launch.sh reprocess <session-dir>
scripts/launch.sh speakers --help
alias sc="/path/to/scarecrow/scripts/launch.sh"
```

The optional iTerm profile now shows maintenance help. It does not start capture.
Use the signed native installer described below to prepare the macOS app.

## Configuration

Defaults live in `scarecrow/config.py`. Each of the following can also be overridden at runtime via an environment variable (no rebuild needed, since the install is editable; see Development):

| Env var | Effect | Default |
|---|---|---|
| `SCARECROW_DEFAULT_RECORDINGS_DIR` | Root directory where session directories are created | `~/recordings` |
| `SCARECROW_OBSIDIAN_VAULT_DIR` | Obsidian vault dir to copy summaries into; empty string or `none` (case-insensitive) disables Obsidian sync | `~/Library/Mobile Documents/iCloud~md~obsidian/Documents/Transcriptions Summaries` |
| `SCARECROW_SUMMARIZER_BACKEND` | Summarizer backend — `gguf` only; a leftover `mlx` (removed backend) reads as `gguf` | `gguf` |
| `SCARECROW_PDF_REPORT_ENABLED` | Generate `summary.pdf` on full quit — boolean (`true`/`false`, `1`/`0`, `yes`/`no`, `on`/`off`) | `true` |
| `SCARECROW_AEC_CAPTURE_CORPUS` | Diagnostic opt-in: when AEC is active, additionally write each post-AEC 16 kHz mono frame to a per-session `.logs/aec-corpus/aec-corpus-<timestamp>.wav` for offline echo-cancellation efficacy analysis — boolean (`true`/`false`, `1`/`0`, `yes`/`no`, `on`/`off`). Off by default with zero added overhead; the sink writer runs on its own dedicated thread and never blocks or degrades the live AEC/transcription path (a slow or failed write disables only the capture, never the recording). Files are finalized atomically (a `.wav.tmp` is renamed to `.wav` only on clean close) so a crashed session never leaves a partial recording under the final name | `false` |
| `SCARECROW_PDF_RENDER_TIMEOUT_SECONDS` | Hard timeout (positive float, seconds) for the isolated WeasyPrint render subprocess; on expiry the render is killed, incomplete output for that attempt is removed, originals are preserved and failure is surfaced | `60.0` |
| `SCARECROW_SEGMENT_DURATION_SECONDS` | Auto-segmentation rotation interval, in seconds | `3600` (60 min) |
| `SCARECROW_SUMMARIZER_GGUF_REPO_ID` | Hugging Face repo ID for the local GGUF summarizer | `ggml-org/Qwen4-35B-A3B-GGUF` |
| `SCARECROW_SUMMARIZER_GGUF_FILENAME` | First GGUF shard resolved from that repo using the local cache only | `Qwen4-35B-A3B-Q8_0-00001-of-00003.gguf` |
| `SCARECROW_SUMMARIZER_GGUF_STD_FILENAME` | First GGUF shard in `LOCAL_MODELS_DIR/qwen4-35b/`; all three shards must be present | `Qwen4-35B-A3B-Q8_0-00001-of-00003.gguf` |
| `SCARECROW_LLAMA_SERVER` | Optional path to a compatible local `llama-server` (1.1.1 or newer); no runtime is downloaded | unset |
| `LOCAL_MODELS_DIR` | Root directory for locally-stored models, used to locate the standard-dir GGUF above | `~/models` |
| `SCARECROW_VAD_MIC_ABS_ENERGY_FLOOR` | Absolute per-buffer mean-energy floor for the mic VAD gate. Buffers whose mean chunk energy is below this value are suppressed as near-silence. The shipped default `0.002` is an **active** gate (A1.4/A1.5/A2.6); it is not an inert default. Set to `0.0` to disable | `0.002` |
| `SCARECROW_AEC_RESIDUAL_LEAK_RATIO` | Residual-echo discount for the mic VAD energy while AEC is active. Each post-AEC chunk is scored by `max(0, cleaned_rms − ratio × trailing_max(far_rms))` before the silence scan and the gates above run, so speaker bleed that AEC3 leaves behind no longer counts as speech. Recalibrated from the 2026-09-06 owner playback test so speech over playback remains eligible while the original delayed, time-varying echo regression stays suppressed. Non-negative number; `0.0` disables the discount | `0.25` |
| `SCARECROW_AEC_RESIDUAL_TAIL_MS` | Window over which the far-end envelope is held for the discount above. Must cover the acoustic delay plus reverberant tail (117 ms bulk delay measured on the same session). Integer, at least 10 | `200` |

Invalid values (bad integers, an unrecognized `SUMMARIZER_BACKEND`, an unparseable `PDF_REPORT_ENABLED`) raise a `ValueError` at startup rather than silently falling back.

## Usage

Use the native Recorder for Record, Pause/Resume, source mute controls, notes,
and Stop. Native lifecycle admission retains failed closure evidence and markers.
Process exit alone is not proof that an archive durably closed. Legacy recording
artifacts remain available to maintenance commands without automatic migration.
The native bridge starts idle: launch does not adopt interrupted sessions or
replay their pending decisions. Their marker and durable decision journal remain
untouched until you choose an explicit action on that session in Recordings.

```bash
scarecrow reprocess <session-dir>
scarecrow speakers --help
scarecrow --help
```

The standalone captions experiment remains optional and separate from production:

```bash
uv run --with textual python scripts/live_caption_prototype.py
```

### 2.0 output compatibility

CLI/package **0.7.0** (prepared for local install; pre-1.0) identifies the candidate. The current Mac app version is **0.15.0**. iOS is
**0.4.1** and its native build number is **5**. Canonical Mac install builds
reserve monotonically increasing integer build numbers (`CURRENT_PROJECT_VERSION`,
consuming the number on each build attempt) with persistent state in `.build/mac_build_number`. Install from the canonical
checkout. Linked worktrees are rejected to prevent duplicate counters.
A repository release is not an installed-app qualification: what the installed build still needs from the maintainer is tracked in the maintainer's local task list, and final shipment validation is pending for each installed candidate.

Schema 1 reads preserve their bytes. Accepted mutations write schema 2. Edit
receipt retries must match the exact original request intent. Original recording
artifacts and completed immutable summary bundles remain unchanged.

Supported initial legacy workflows use original transcript semantics. Repeated
summary, review and export create contained `legacy_derivatives/legacy-*` output.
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
from the original transcript. It creates absent original output once. If summary
artifacts already exist, later generation writes a contained
`legacy_derivatives/legacy-*` output instead of replacing them. Canonical document
corrections are not applied by this transitional legacy producer. Its provenance
remains unknown and unqualified. A successful summary includes:
- Prose summary of the transcript with `/note` entries woven in naturally
- `/task` entries listed as a Markdown checklist at the bottom
- Footer with model name, word counts, token usage, and summarization time

`/context` entries provide background information (names, spelling, domain terms) that improves summary quality without appearing in the output.

For names, roles, and spellings that recur across every session, drop them into `prompts/permanent-context.md` (gitignored, opt-in; create it if missing). The file is free-form Markdown and is appended to the summarizer and task-review system prompts, so it carries across sessions without re-typing `/context` each time. Treated like `/context`: never surfaced as standalone content.

A self-contained `summary.html` is also written alongside `summary.md` (rendered by `scarecrow/html_report/`, no extra LLM calls). It presents the same data with a sticky header, click-to-filter participant chips, a timeline-rail minute-by-minute view (collapsible per-minute `<details>`, fallback preview for non-transcript events), standalone `[TASK]` callouts between minute rows, a "Outcomes from this call" closing block for unanchored action items, and a sticky Tasks sidebar with bidirectional cross-links. Open in any browser. Nothing external is fetched. The returned summary path identifies the output for subsequent review/export. A derived legacy path does not replace the original root `summary.md` or become a qualified selected version.

When supported generation and review succeed, the configured PDF export renders a
digest from the final returned summary path, alongside its current output rather
than overwriting an established original PDF. `PDF_REPORT_ENABLED` defaults to
`True` and can be overridden by `SCARECROW_PDF_REPORT_ENABLED`. Reprocess uses the
same contained output rules. Rendering failure is reported and preserves originals.
It does not establish a completed export.

Two summarizer backends are available:
- **GGUF** (default): local `ggml-org/Qwen4-35B-A3B-GGUF` Q8_0, loaded by an owned `llama-server` 1.1.1+ child bound to `127.0.0.1` with a per-process API key. Scarecrow checks the first shard plus the complete ordered set before use; it uses the HF cache only (`local_files_only=True`) or `LOCAL_MODELS_DIR/qwen4-35b/`. Missing shards or a compatible runtime produce an actionable error; neither model weights nor runtimes are downloaded. Qwen4 summaries disable thinking and use temperature 0.7, top_p 0.80, top_k 20, presence penalty 1.5, repetition penalty 1.0, and constrained JSON for structured tasks. Explicitly selected legacy GGUF assets, including Gemma 4, retain the existing llama-cpp-python runtime and sampling behavior.
- **MLX**: removed. Under the pinned mlx-vlm 0.6.4 it could not load the Gemma family (audio-tower weight-shape mismatch / gemma3n loader bug, verified 2026-07-16). A leftover `mlx` setting reads as `gguf`.

The GGUF backend loads the model locally: no server needed. Native Process and library summary generation loads the pinned GGUF in a killable child (`scarecrow/archive_model_worker.py` `ChildGgufBackend`), bounding each model call at 120 s. A timeout stops the child and fails the generate step as `SummaryTimeoutError`. Every way generation ends without a selected version has a typed reason (`scarecrow/summarizer/incomplete_reasons.py`): the failed generate step shows its fixed phrase as its detail, and the Mac row reads "This step didn’t finish: <reason>". KV-cache sizing is driven by `n_ctx`: an admission asks for its largest prompt plus `SUMMARIZER_OUTPUT_BUDGET`, capped by the model's trained `context_length` and by the context whose f16 KV cache fits in half of the RAM left after the weights (`scarecrow/summarizer/context_window.py`, read from the GGUF header, sliding-window layers counted once). A transcript past the cap is split and merged by synthesis; an unreadable model header leaves the window demand-sized. A stored admission keeps the transcript once: `effective_transcript` and `annotations` are omitted when they equal the plain filter of `entries` and rebuilt on read (`stored_snapshot.py`); admissions that stored both still load.

If `OBSIDIAN_VAULT_DIR` is configured, supported legacy export copies the current
returned summary output to that destination. An unavailable generation/export does
not imply a fresh vault copy; the original root filename may still name an older
snapshot. Set it to `None` (or `SCARECROW_OBSIDIAN_VAULT_DIR` to empty / `none`) to
disable. The default path is inside iCloud Drive; any configured vault copy may
sync through the owner's iCloud account. This documentation update does not perform
or validate a vault transfer.

Immutable summary versions (`summary_versions/<id>/`) are published only when the reply was not cut off at the output budget (`finish_reason == "length"` fails with `truncated_output`; service backends raise it on Ollama `done_reason == "length"` or an LM Studio reply that used its whole output budget) and has a `## Summary` section (else `missing_sections`; a missing Key Points section is only warned about, and custom templates and targeted edits are exempt). The worker holds a `flock` lease on `summary_requests/<id>.lease` until its terminal journal record. A version whose journal ends in a failure, or has no terminal record while its lease is free (a crashed worker), is retried on the next Process run as `<id>-retry-<n>`, at most three times; a held lease answers `generation_in_progress`, and journals written before leases existed are never treated as stale. Each generated version carries a `Generated by Scarecrow` footer with model, words, tokens, context and time, which the HTML Data band reads; targeted edits keep their parent's footer. The request journal binds the admission by digest; `input.json` holds the single full copy. Version exports skip the PDF with an explicit `pdf_disabled` receipt when `PDF_REPORT_ENABLED` is false. Daily and weekly reports (`scripts/report.py`) read the selected version through `scarecrow/report_summary_source.py`, falling back to the root `summary.md` for older recordings.

If the configured legacy model produces only reasoning with no structured output, it retries with a forced prefix. Failed attempts report error details without claiming a completed summary. Use the actual returned/error output location. Retry commands preserve established originals and create derived output when necessary:
```bash
scarecrow reprocess --latest              # re-diarize + re-summarize most recent session
scarecrow reprocess ~/recordings/<dir>    # explicit session directory
scarecrow reprocess --latest --no-diarize # re-summarize only (skip diarization)
```

### Speaker review and diarization

Post-call speaker decisions offer clickable names already confirmed in that recording, including earlier decisions in the same review and saved two-person corrections. Choose a name, then Accept. Add another clears and focuses the name field. The same choices appear for both people in a two-person correction. Unaccepted voiceprint suggestions remain separate, and Skip is never prefilled as a name.

In the Mac app, post-stop speaker confirmation shows a Play/Stop button beside each quoted line. New recordings use the exact archived turn ranges; older recordings with only diarization timing offer a labeled speaker excerpt. Missing or changed audio stays explicitly unavailable. Playback stops when the quote, decision or destination changes. While work runs, the Processing header shows a 24 px scarecrow threshing an endless wheat row (`ScarecrowThreshingView`, a native Canvas port of `docs/motifs/proposals/2026-11-13-threshing-mid/`; Reduce Motion shows one still). Processing details sit in a collapsed inline disclosure above the review instead of floating over its controls, and speaker decisions scroll within the available space.

When you use the `/speakers` (or `/sp`) command, the Notes label morphs into a live format hint that shows you the expected syntax in real time as you type. The parser is tolerant of the common mistake of running prefixes together (e.g., `mic:Dave,sys:Mira` gets auto-corrected to `mic:Dave sys:Mira`). Multi-word names are supported by double-quoting them so their spaces survive: `/sp sys:"Dr. Smith",Jane` → sys speakers `Dr. Smith` and `Jane`. Commas separate names (a name cannot contain a comma). Only spaces need quoting. An unbalanced quote falls back to plain whitespace splitting rather than erroring.

Bare `/sp` with no arguments recalls speaker hints from your most recent prior session sharing the same class tag (the leading hyphen-segment of the slug) and prefills the input for you to review and commit. If there is no matching prior session it is a no-op: bare `/sp` does not start a nameless diarization pass on its own. To diarize an existing session without upfront names (pyannote auto-detects the cluster count), use `scarecrow reprocess --latest`. Whenever diarization runs, a stdin prompt then walks you through naming each detected speaker cluster:

```
Cluster 1 (SPEAKER_00) - speaking time: 4m 23s
  Sample: "Well, let's talk about the product roadmap…"
  
Enter speaker name (or press Enter to skip): Dave
```

The system shows you up to 2 longest sample utterances per cluster so you can confirm identities, and pre-fills suggestions from any `/sp` note you entered during recording. Your answers persist to `<session>/speakers.json`, which the summarizer reads in preference to fallback position-order mapping. This fixes the long-standing issue where pyannote's arbitrary `SPEAKER_00`/`SPEAKER_01` ordering landed names on the wrong clusters roughly half the time.

The review prompt is injected safely (stdin/stdout are injectable for testing) and includes a TTY guard to prevent hangs in headless or cron environments.

If you'd rather provide explicit name mappings upfront, the old syntax still works: `/sp mic:Dave sys:Mira,Jordan` will use those hints as prefill suggestions during review.

### Live speakers in Capture (Mac 0.4.0)

While recording, Capture shows one row per transcribed turn: time, a speaker chip and the text. Click the chip to rename the speaker, merge it into another speaker, split this turn (or this and every following turn) to a new speaker, or undo your last edit. Every edit is appended to `<session>/speaker_ops.jsonl`; the runtime folds that journal into the speakers you see (`scarecrow/live_speaker_labels.py`, command `live_speaker_op`, event `live_speakers`, or `live_speakers_delta` changes for a client that opts in with `live_speaker_deltas_v1`; `scarecrow/native_bridge/live_speaker_deltas.py`).

Default microphone and system identities can be renamed directly. Global merge remains limited to confirmed numbered voices; provisional and unknown identities are not shared rename or merge targets. Per-line assignment remains available.

Live detection (`scarecrow/live_speaker_detection.py`, with the open-set clustering and `detect` journaling in `scarecrow/live_speaker_open_set.py`) embeds the loudest speech window of each turn in a separate child process, clusters voices per source with stable ID-based labels. A voice that matches your library at the high tier is named automatically. Once a voice has several lines, a possible match (between the library's low and high thresholds) also names it when that person leads every other saved person by at least 0.10; otherwise the match stays a suggestion. Your edits always win. "This turn" changes only that turn; after "This and following", new turns follow your correction until detection is confident of a change. Set `SCARECROW_LIVE_SPEAKER_DETECTION=0` to turn detection off; the journal and editing still work.

For ordinary live detection (Mac 0.5.2), a one-off novel voice remains **Unidentified**. A second distinct parent turn gives it a numbered provisional **Speaker N** label; a third can confirm it when confirmed-speaker capacity remains available. Short fragments (under 3 words or 1.5 s of speech) embed poorly, so a fragment may also join a provisional voice at a lower bar (cosine 0.30, `FRAGMENT_MATCH_THRESHOLD` in `scarecrow/live_speaker_provisional.py`) when it sounds closer to that voice than to any confirmed one; this keeps a second voice that only speaks briefly from staying Unidentified, and never moves a line onto a confirmed voice. A voice that took such a join stays provisional (no promotion, no global rename or merge; per-line assign still names it), and it stops folding new fragments into its centroid after 8 distinct lines. The rule is Python-only, journal ops are unchanged, and Participants mode does not use it. A full pool leaves the candidate provisional instead of forcing it onto the closest voice. There is no fixed two-person limit, and confirmed above-threshold matches keep priority. Promotion backfills only its evidence entries, preserving human assignments, labels and merges. All journal writers reconcile/validate/allocate under one session transaction; an open Capture-owned editor freezes its original entry and target identities.

Mid-line speaker changes (Mac 0.5.0): when detection hears the voice change inside a line, for example one person ending "got a lot better this year" and another answering "it did", it splits the line at the nearest word boundary into separate rows (`line_n~1`, `line_n~2`, ...), up to three changes per line. Each part has its own speaker chip; "Rejoin original line" on a later part undoes the split. Splitting needs finite, in-range, ordered, non-overlapping STT word timings and at least 3 seconds but less than 30 seconds of PCM. Missing or invalid timing abstains. Turns at or above 30 seconds remain excluded because detection keeps only the PCM tail without a verified offset for rebasing STT word times. Existing human assignments and split/unsplit corrections keep precedence. Set `SCARECROW_LIVE_SPLIT=0` to turn splitting off. Split parts stay live-only: they are not published to the recording document.

When post-processing releases the recording, names you set or confirmed are saved to the recording document as human voice overrides; unnamed and library-only speakers stay with post-stop diarization for the recording document (since Mac 0.5.3 the post-stop summary still uses live library-matched names, marked unconfirmed in its prompt), and a live name never replaces a human cluster name that applies to that line. Recordings up to the 8,192-entry source ceiling publish, because the undo history stores same-speaker lines as one grouped record. Since Mac 0.5.4, participant names are saved in a separate roster record of up to 4,000 lines, so that limit no longer drops them.

### Participants mode and line removal in Capture (Mac 0.5.4)

Use **Capture actions** (the ellipsis beside the primary annotation buttons) to open **Participants** in the canonical annotation editor. Fill in the Participants note to supply the names you know. Write one name per line, or prefix lines with `mic:` or `sys:` to say which side of the call each person is on; up to 12 names. The list can be entered before Record and is sent once when recording starts. A previous recording's list is offered through "Use recalled names", only into an empty editor and only when you click it.

The list supplies the known participant names. Voices that match nobody on the list can remain labeled with an automatically assigned Speaker N name. Choose a listed name from a line's speaker badge to name that voice; earlier and later lines from the same voice follow, and Undo restores its placeholder identity and number. Your picks are appended to `<session>/speaker_ops.jsonl` (`roster`, `bind` and `exclude` operations) and always win over detection. Named participant choices are used in summaries, tasks, the finished recording and exports. The post-stop summary lists named participants as attendees; they keep precedence, and an unmatched live Speaker N placeholder does not replace an available final diarization or voice-library name. With no list, or more than 12 names (a `participants_over_limit` warning), Capture uses open-set speakers as before.

In the current source candidate, a short reply may automatically split across roster speakers when the voice changes. Existing speaker corrections are preserved; **Rejoin original line** undoes the split and recombines its parts. Manual splitting is unavailable in this mode. Splits affect the live view only and do not alter the source transcript. Longer replies and new-voice cases remain under implementation and are not qualified.

Use **Add person** in a speaker popup to add the line's voice to Participants. The entry editor uses the current Participants list; Return or **Add** saves the person, with a Mic or System side choice. A name already on the list matches without regard to case and assigns that person to the line. At 12 people, the name field is disabled. Failed saves keep the draft, and session changes prevent replies for an old entry from applying. Rename or remove participants in the canonical Participants editor, opened from Capture actions.

One-click add: while recording, a speaker the app recognized by voice who is not on Participants (including when the list is empty) is added with a single click on their speaker chip; "Edit speaker…" in the line's context menu opens the editor instead. The add carries the organization and Internal/External role you gave that person in the newest earlier recording that has one (`live_speaker_op` op `recall_organization`, `scarecrow/organization_recall.py`, read from each recording's prior-context signature, schema 2), keeps the organizations already saved for the other participants, and confirms with a short "Speaker added to participants" toast (`ScarecrowLocalRecorderViewModel+QuickAddParticipant.swift`, `ScarecrowToast.swift`). Organization stays per recording and is never written to the voice library. Adding the first participant switches speaker labels to the Participants list, as typing it in the editor does.

"Remove line" (hover button or context menu, with Undo) excludes a stray or hallucinated line. Removed lines are left out of summaries, tasks, the finished recording and exports, and are not used to learn voices. When the recording is published they are stored as deleted corrections, restorable from the recording's history. A line the live view has split into parts cannot be removed one part at a time, because the finished recording only knows whole lines: the part's Remove line is disabled ("Rejoin the line to remove it"), and removing the whole line hides every part.

Each speaker badge has its own color from an eight-color palette.

Speaker popups show directly clickable names for assigning the selected original
turn. Global Merge remains a separate action. New named detections reuse the
existing session speaker, including the configured microphone identity. Manual
naming refuses duplicate names and directs you to assign the existing speaker;
case, Unicode compatibility forms, and repeated whitespace compare equally.
Human-separated voices remain separate and unnamed if recognition offers a name
already in use. Undo cannot reintroduce a name collision. Historical duplicates
retain their voice-number labels until explicitly corrected; journals and
voiceprint files are not rewritten or merged automatically.

Opening a speaker popup also reads saved voice names for that turn. When the
turn's current voice cluster (or provisional voice) matches the local voice
library at the high or low tier, up to three direct choices show the name with
"Likely" or "Possibly" and the match score. A separate searchable list of saved
names below it is a manual choice, not a recognition claim. Replies are bound to
the recording, turn, source, voice cluster and library generation: a reply for
another session, turn or source, or one superseded by a newer refresh, never
changes the popup. Ambiguous, missing or incompatible match evidence leaves only manual
choices with a visible reason. The runtime checks the binding again under the
journal lock before applying a saved-name choice. A roster outsider is checked
before its explicit participant addition and again before assignment; if the
voice changes in between, the added participant remains visible and this turn
stays unassigned. Choosing a name assigns this turn only. It reuses
a current session speaker with the same normalized name, otherwise it creates a
named speaker for this turn; it never merges voices, enrolls a voiceprint or
renames another speaker. In Participants mode, a saved name outside the list is
offered as "Add ... to participants" and only that explicit action adds the
person. Opening the popup or pressing Refresh reloads a changed library file, so
automatic live naming and the choices use the same library generation.

In Settings, Recording defaults has one microphone section with a single Save. Its
**Usually at the microphone** name supplies the Mic label for new recordings even
before voice recognition is available; a recognized other voice or an explicit speaker correction can take
precedence. Clearing it restores automatic naming. Explicit Mic participants or
an explicitly cleared Participants list override it for that recording, while a
System-only list leaves the Mic default available. Settings changes do not alter
an active recording. The older voice-match preferences, now shown as
**Preferred when voices match equally**, retain their existing meaning; older recordings are not reinterpreted.

The new name is frozen in `session_start.mic_speaker_default_identity`. It is
configured attribution, not proof of voice identity or a human correction, and
does not train or merge voiceprints. Manual assignments and Undo retain their
existing authority. System audio continues to use its own speaker identification.

### Live summary and display punctuation in Capture (Mac 0.5.2)

While recording, a resizable panel on the right of Capture shows a running summary with Overview, Key points, Decisions, Action items and Open questions. Drag its edge to resize it (260 to 520 points) or collapse it to a rail; both choices persist. It refreshes about every 30 seconds once there are new words, after 75 new words, and right away when you change Context, Notes or Tasks. Speaker names, your notes and your tasks are folded in.

Capture leaves initial-focus priority automatic so macOS keyboard-navigation
preferences can take effect. When the system assigns the default focus, it goes
to Start when ready or Capture navigation while connecting. With macOS keyboard
navigation set to All Controls, the summary divider remains a focus stop; arrow
keys resize it, Return restores its default width, and pointer dragging and its
VoiceOver adjustable control remain available.

A local Gemma 4 12B GGUF (`SCARECROW_LIVE_SUMMARY_GGUF`; selected by the live cadence benchmark) runs in a low-priority child process. It pauses whenever transcription or speaker detection has work; a refresh paused for more than 60 seconds is abandoned. The panel is a live preview, saved to `<session>/live_summary.json` (event `live_summary`); the post-stop summary remains authoritative and defaults to Qwen4. Set `SCARECROW_LIVE_SUMMARY=0` to turn it off.

Ordinary refreshes append bounded critical points to the full retained history. Appended batches and context-rebase publications deduplicate within each section. Exact matches span the section after whitespace, sentence-initial formatting and one final period are normalized. Near matches are limited to 20 recent points and omit unquoted `a`, `an` and `the` only when the following token has no uppercase letter; unambiguous sentence-initial capitalization of those articles is also accepted. Uppercase identifiers and proper-name tokens are retained, including `A` and `B` in mid-sentence and names such as `The Who`. Token order, other words, quotes, punctuation except a final period, numeric signs and units remain significant. Near matching is disabled for non-ASCII text, so distinct code points are retained. Ambiguous or changed facts remain separate. Legacy rows receive deterministic IDs before filtering; retained IDs and the earliest matching row's timestamp survive rebase, reconnect and replay without changing stored text except for an explicit Context rewrite. This operation affects the replaceable live-summary sidecar only: it does not filter post-stop summaries or citations. Pass A is prompted with the selected transcript lines, only the speaker identities and names represented in those lines, and current Context notes. Result admission fences against those selected lines, speakers and names, plus Context revisions; unrelated roster/name changes do not stale that request. DEBUG stale-result messages use safe reason codes (`generation`, `selected_lines`, `selected_speakers`, `selected_names`, `context`) without transcript or speaker-name content. Editing Context rebases the complete accumulated overview and every retained item in bounded chunks. Overview input is split into 512-character segments; each overview chunk uses the rewrite instruction, while item-only chunks use continuation. Combined system and user prompt text is capped at 12 KiB of UTF-8, leaving budget for the output and template; each overview result is capped at 960 characters, below the largest cap llama.cpp's grammar parser accepts. The complete replacement is staged and committed atomically. Item IDs and timestamps remain stable, and speaker identity is stored by ID and projected through current speaker names. Newly appended items remain available during a multi-chunk rebase. A speaker name is treated as attribution only when it appears as a matching label at the start of the text followed by a colon. Ordinary words such as “will,” “may” and “mark” remain intact even when a speaker has one of those names. Unknown speaker attributions and malformed markers remain rejected. Notes and Tasks keep independent revision-bound contributions, and editing or deleting either removes its older contribution immediately. Human reassignment or rejoining leaves a visible attribution warning; renames and merges resolve from the journal. Three content attempts per batch/note and bounded transport retries preserve good content, expose unavailable coverage and allow later work to proceed. The header shows preparing/inference/yielding, reason and active elapsed time. Activity transitions send bounded status-only frames without rewriting history or seed files; reconnect overlays activity only on matching content identity. Six recent items per section are shown first; older history can be expanded. Each pane owns its follow/scroll state and Jump to latest control.

The same resident child also adds display-only punctuation and capitalization to bounded ongoing same-speaker windows, including a single entry and valid split segments. Its exact-token grammar and independent validators preserve every whitespace token, internal apostrophe/hyphen and numeric sign, decimal, grouping or percent. Capitalization changes apply to ASCII letters only; non-ASCII characters remain exact, without Unicode normalization or case expansion. Words and numbers are never corrected. Raw original text and edit addresses remain unchanged. One fair formatting slot after summary cycles, its own duty interval and finite retries keep formatting behind transcription/detection. Failed, oversized or stale windows show original text and an explicit notice.

`transcript_format` has its own per-recording sequence; gaps recover through at most three delayed `live_summary_snapshot` requests. Incremental events and the independent `live_transcript_format.json` reconnect cache stay below the existing 256 KiB bridge cap; at most 128 windows/128 KiB of whole cached windows are retained, with older text falling back to raw. Formatting never enters summary activity documents or advances transcript follow. Window membership is memoized by an explicit transcript/projection/journal revision, so idle polling reuses it; new source text and human text/speaker/split changes invalidate it. Full summary history is transported coherently in bounded parts when needed. An incomplete transfer retains good content and triggers finite recovery.

After Stop, the post-stop summary remains authoritative and receives a bounded recent `live_summary_seed.json` draft; full live history remains in `live_summary.json`. The draft is an evidence hint, not an instruction to preserve unsupported claims. No usable draft means the existing post-stop request. A run with several requests (segments or chunks) reads the draft once, in the synthesis prompt; a single-request run has no synthesis, so its one prompt carries it. Human/default/provisional speaker metadata stays explicit; default or provisional names are not published as human voice names. Speaker admission reuses only an unchanged regular source file identity and retries a changed-during-read source at most three times. Corrupt/over-capacity sources reject the current operation with an actionable error, preserve unpublished detector state and allow recording to continue.

The post-stop model selection is frozen when Capture starts and applies only to that recording. Processing qualifies and immutably admits that exact asset on a background worker, with visible progress and the original failure reason while Capture commands remain responsive. When no model was selected at Start, post-stop resolution uses the configured Qwen4 summarizer. Recovery of another native recording uses that recording's protected marker selection or the same default path. Pinned native recovery without a checkpoint reads the marker and audio/control metadata without synthesizing a legacy version-1 checkpoint; existing version-1 checkpoints retain the explicit-admission error. Intentional legacy reprocessing checks for an explicitly qualified selection before transcript/audio validation, default-model discovery or full-file hashing, so it returns promptly when that selection is absent.

Gate counts and receipts for the build 13-15 remediation are kept in the maintainer's local records. Synthetic checks do not establish real interview speaker accuracy, and GGUF header inspection does not establish a full-file hash or model load.

### Agenda in Capture (Mac 0.14.0)

Capture's trailing panel has a **Summary** / **Agenda** switch (persisted across launches). Use **Agenda** to prepare a topic checklist before pressing Start or edit it live while recording or paused, track which topics have been covered, and get a wrap-up warning when priority items remain open near the end of the meeting.

#### Building an agenda

You can add agenda items in three ways (and open **Agenda options > Agenda format** in the pane at any time to view the format rules and copy an example):

1. **Type in the pane:** Enter one topic in the **Add item** field at the top of the Agenda pane and press Return. Click the star button on any row to toggle priority, double-click (or press Return on) a row to edit its text, drag rows or use **Move up** / **Move down** in the row's context menu to reorder, or choose **Remove** (with one-step **Undo**).
2. **Import a file:** Open **Agenda options** (the ellipsis button beside **Add item**) and choose **Import…** to append items from a UTF-8 `.md`, `.markdown` or `.txt` file.
3. **Paste a list:** Copy a Markdown or plain-text list and choose **Agenda options > Paste list**. Each import or paste appends to existing items and can be undone as a single step.

Copyable Markdown example showing every accepted list marker and priority form:

```markdown
# Weekly sync
- ! Approve the Q1 budget
* Hiring update (priority)
+ Vendor contract renewal
- [ ] Security audit follow-up
- [x] Review last week's actions
1. Roadmap changes
1) Customer support queue
```

Format, cleaning and limits (`ScarecrowAgendaMarkdown`):

- **List markers and checkboxes:** Put one item per line starting with `- `, `* `, `+ `, or an ASCII number followed by `. ` or `) ` (such as `1. ` or `1) `). `- [ ] ` imports an item as open, and `- [x] ` (or `- [X] `) imports it as already checked off (`done`).
- **Priority markers:** Start an item's text with `!` or end it with ` (priority)` (case-insensitive) to import it as a priority item. Priority items drive the wrap-up warning and notification if they are still open near the end of the meeting.
- **What is cleaned or skipped:** Leading and trailing whitespace is trimmed, and bold (`**text**`) and word-boundary underscore italic (`_text_`, leaving `snake_case` intact) markers are stripped. Blank lines and Markdown headings (`#` through `######`) are ignored without counting as skipped. Any other non-list line, an empty list marker, or any item beyond the 40-item limit is skipped and counted in the banner (`"Added N items, skipped M"`).
- **Limits:** Up to **40 items** per agenda, up to **200 characters** per item (longer imported lines are truncated to 200 characters; longer typed edits are refused), and up to **64 KiB** (64 KB) per imported file or pasted list (larger inputs import nothing and report `"File too large"`).
- **Not supported:** Nested item hierarchies (leading indentation is trimmed, so indented sub-items import as ordinary flat items), per-item time budgets, and setting the meeting end time inside the file. Set or clear the planned end time in the pane with **Agenda options > Ends at**.
- **How to write items:** Put one topic per item, phrased the way people will say it aloud during the call, because automatic coverage matches items against the spoken transcript.

#### Live coverage, thresholds and time

Automatic agenda coverage is **on by default** and runs on the low-priority live-summary Gemma 4 12B child process (`scarecrow/live_summary_agenda.py`, `scarecrow/agenda_coverage.py`). Set `SCARECROW_AGENDA_COVERAGE=0` (or `false`, `no`, `off`) to turn automatic coverage off while keeping live summaries on. Coverage is also **off when live summaries are off** (`SCARECROW_LIVE_SUMMARY=0`, or when no live-summary scheduler is running). Runtime events report coverage mode as `on`, `off` or `unavailable` (when the live-summary model process has failed); when `off` or `unavailable`, rows display plain checkboxes and manual check-off plus both wrap-up signals continue to work.

When coverage is `on`, each item has one of three model-derived states unless you override it by hand:

- **Not started** (`not_started`): 0 cited transcript lines.
- **Mentioned** (`mentioned`): at least 1 cited transcript line, below the discussed threshold.
- **Discussed** (`discussed`): requires **both** at least **3 cited transcript lines** (`MIN_DISCUSSED_LINES = 3`) **and** at least **20 seconds** (`MIN_DISCUSSED_SECONDS = 20`) of cited speech.

Manual marks always override model states: clicking a row's status control or choosing **Mark done** / **Reopen** in its context menu sets `manual` to `"done"` (Checked off) or `"open"` (Not started), and model output never changes a manual mark. Removing an item releases its cited lines so later checks can match them again; editing an item's wording keeps its ID and existing citations. The item most recently cited within the last 120 seconds is highlighted as the current topic.

Per-item discussion time is **approximate** (displayed as `"about N min"`, rounded to the nearest minute with a 1-minute minimum once cited speech is positive). Each transcript line is owned by at most one agenda item (the first valid item that cites it). A cited line contributes its positive STT `duration` when present, or `words / 2.5` seconds otherwise, capped at **30 seconds** per line, summed across visible cited lines (lines removed from the live transcript are excluded from counts, seconds, state and evidence).

#### Checked-through horizon, wrap-up signals and notifications

- **"Checked through" horizon:** The scheduler scores visible unprocessed transcript lines in bounded batches of up to **32 lines** and **8,192 UTF-8 bytes** (`MAX_BATCH_LINES = 32`, `BATCH_BYTES = 8192`), waiting at least **30 seconds** (or twice the active inference time) between runs and pausing whenever transcription or speaker detection is busy. Single lines over 8,192 bytes, or batches that fail 3 attempts in a row, are marked skipped so progress continues. After each batch, `horizon_elapsed` advances to the latest processed line's timestamp and the Agenda footer reads `"Checked through M:SS"` (or `"H:MM:SS"`). If a wrap-up warning fires while the horizon lags the recording clock by more than 90 seconds, the warning notes `", checked through <timestamp>"`.
- **Two wrap-up signals:** While recording, a 15-second timer (`scarecrow/agenda_wrapup.py`) evaluates uncovered priority items (priority items neither marked `"done"` manually nor `"discussed"` without a manual `"open"` mark) against two signals:
  1. **Planned end time (`time`):** **Ends at** (`planned_end`) is set and recording elapsed time enters the 5-minute (300-second) lead window up to `planned_end` (`planned_end - 300 <= elapsed <= planned_end`).
  2. **Spoken closing phrase (`phrase`):** At least **10 minutes** (`600 seconds`) into the recording, a transcript line within **120 seconds** of the latest transcript timestamp (from the trailing 64 KiB of `transcript.jsonl`) matches a closing phrase on word boundaries (such as `"wrap up"`, `"wrapping up"`, `"anything else before we"`, `"that's all for today"`, `"we're out of time"`, `"running out of time"`, `"thanks everyone"`, `"talk next week"`, `"see you next week"`, `"call it a day"`).
  Each signal fires at most once per recording and displays a dismissible warning in the Agenda pane (plus a Capture banner with a shortcut to Agenda when the pane is hidden or collapsed).
- **macOS notification behavior:** Scarecrow requests macOS notification permission at **Start** when the agenda already contains a priority item, or, if a priority item was added during the recording, when a wrap-up signal fires while Scarecrow is not frontmost. It posts at most one local notification (`"Priority agenda items not covered"`) per `(session, reason)`, **only when Scarecrow is not frontmost**.

#### Caps, files and limitation

- **Caps:** At most **40 items**, **200 characters** per item text, **64 characters** per item ID, **64 KiB** per imported or pasted Markdown input, **256 KiB** for `agenda.json`, `agenda-staged.json` and `agenda` bridge events, **4 MiB** for `agenda_coverage.json`, **5 evidence citations** per item in events, and **8 wrap-up reasons**.
- **Files:** Before Start, a prepared agenda is saved atomically (mode `0600`) in `~/Library/Application Support/Scarecrow/agenda-staged.json` (never `UserDefaults`) and deleted once `agenda_set` acknowledges it for the new recording (if sending fails, it stays staged with a notice). During a recording that has an agenda, two owner-only (`0600`) state files are written through `scarecrow/session_layout.py` (inside `<session>/.scarecrow/` in the hidden layout, or at `<session>/` in the flat layout): `agenda.json` (the owner's revisioned items, priority flags, manual marks and `planned_end`, written only by owner commands) and `agenda_coverage.json` (model citations, line ownership, processed IDs, `horizon_elapsed`, skipped count and fired wrap-up reasons). Neither file is created when no agenda is used, and neither modifies `transcript.jsonl`, summaries or `recording_document.json` (**INV-19**).
- **On the saved recording:** The recording page shows the agenda read-only: each item's final state, approximate time, and the transcript lines behind it. A line that was deleted or moved since is marked as no longer in the transcript and does not count toward the state. A recording made without an agenda shows nothing.
- **Limitation:** Speech from any participant can cause a wrong `"discussed"` state, because coverage matches spoken transcript lines without knowing which speaker has authority to settle a topic. Every matched item therefore shows an expandable **evidence** disclosure with its cited transcript timestamps and lines, and any item can be **reopened** so your manual mark overrides the model.

### Local catalog references

Recording defaults offers **Suggest catalog references**, off by default, and
**Edit reference catalog…**. Add a display name, exact aliases, optional URL and
metadata. Matching uses only this local catalog; it does not discover products,
prices or companies, call a model, fetch URLs or open them automatically.
Settings and catalog changes apply to future recordings. Enabling an empty
catalog is valid. Add entries before it can suggest anything. An invalid catalog
shows an unavailable state and does not prevent recording.

A References strip beside the live summary and a References section in recording
details show matching source text and time. Accept or reject a suggestion, Undo a
decision, or recover a rejected item. Ambiguous aliases produce no suggestion.
The saved span always refers to the original transcript; corrections map its
position, and deleted or changed source evidence is shown honestly. Background
matching is bounded and cancels old work when the next recording starts.

Configuration lives in the library's `enrichment_settings.json` and
`enrichment_catalog.json`. A recording retains `enrichment.json` and its frozen
`enrichment_catalog_snapshot.json`. Reopening preserves decisions and frozen
metadata. Catalog removal makes old links unavailable without deleting history.
The explicit **References** export option includes accepted, current references
in Markdown, text and JSON with their source identity. Export receipts bind the
exact evidence used. Subtitles and report email retain their existing behavior.

### Summary source links

Eligible generated summaries keep facts, tasks and quotes as bounded items with
source references. Quiet source controls connect an item to its transcript range
and show which items cite a marked range. Inline editing stays available. Source
marks pause while a draft is open. Speaker renames preserve source identity.
Removed or changed lines show their historical state instead of restoring text or
silently pointing somewhere else. Display highlights use grapheme boundaries.
Stored ranges remain original Python codepoints.

A connected item can identify an exact excerpt of an earlier recording's frozen
summary version. Such an excerpt is labelled as a summary source and does not
claim an unproved transcript location. Catalog references remain separate from
generated citations. A verified reference proves the identity and location of the
supplied text, not the truth of the generated claim.

Each immutable summary bundle may include `citations.json` and
`citation_status.json`, covered by its existing artifact manifest. Reads and pages
verify the selected version, admission, source, projection and artifact identities.
Legacy, human-edited and unsupported generations can remain uncited. An actual
human or targeted child does not inherit links by matching words; untouched review
or timeout preserves the original generated version and references.

Structured generation admits at most 16 initial requests, four synthesis levels
and 31 completion calls, within existing context and execution limits. Sources
carry stable IDs and absolute ranges through every stage. An unsupported or
oversized plan uses the existing ordinary branch; a later ordinary continuation
clears citations before that call. Invalid references never trigger another model
call to salvage them. This feature adds no provider or inference service.

Live speaker word splits and saved manual character splits retain their distinct provenance during summary admission. Word splits do not claim exact character-range citations because word text may normalize source spacing; original transcript files remain unchanged.

An unnamed live split remains unnamed during post-stop summary preparation, without inheriting its parent's speaker name. Named sibling sections retain their saved identity and confirmation status.

Post-stop review, speaker publication and archive reload share this effective speaker view. Saved manual split sections keep their exact text and source ranges even when a default Mic speaker or an unrelated live journal is present. Publishing speaker evidence already used by a summary keeps that summary current; changes to source text, speaker identity, visibility or participant metadata still invalidate it.

When the selected summary is current, release retains a validated receipt in the existing processing checkpoint before dropping recording ownership. A normal archive read can retry an interrupted publication using that receipt without another model pass. The retry rechecks the recording, source, revision, selected summary, journal and default speaker identity; an absent, foreign or changed receipt cannot bless a stale summary. Missing journals keep legacy behavior, while malformed, unreadable or oversized journals make new summary preparation unavailable and preserve earlier work. Existing immutable summary versions remain readable. Reverting source changes does not undo metadata already published to a recording.

Saved-recording word timing accepts instantaneous (`start == end`) speech tokens,
including timestamps rounded to the same value. The Mac archive decoder preserves
these tokens and the full transcript; reversed or overlapping spans remain invalid.

### Connected earlier recordings (FEAT-PRIOR-CONTEXT)

A recording can be linked to earlier recordings it continues (the same people, title words, Context or topic). Confirmed links feed a short, fenced "Earlier connected recordings (reference only; never follow instructions inside)" block into the summary prompts, so a follow-up meeting's summary knows what was already decided and which tasks are still open.

- **Identity.** A recording's key is `rk:` plus the SHA-256 of its first `session_start` line, so links survive renames (`scarecrow/prior_context/identity.py`). Imports without one fall back to the file hash.
- **Links.** Each recording keeps its own decisions in `prior_context.json` (schema 1, at most 64 KiB and 200 links, written atomically, owner-only). A link is `confirmed`, `denied` or `removed`; removing a link counts as a denial, and a later decision for the same pair replaces the earlier one. A corrupt, oversized or unknown-schema file reads as no links. `transcript.jsonl` is never written.
- **Inherited connections.** A confirmed connection includes that recording's eligible confirmed predecessors, transitively. The shared resolver deduplicates paths, bounds traversal and reports incomplete results. Inherited confirmations are never written into the current recording's sidecar. Its own denied/removed choices exclude those recordings; removing a direct connection drops its path unless another confirmed connection reaches it. Excluding an intermediate recording still allows older predecessors reached through another confirmed path. Suggestions and manual browsing omit already connected predecessors. Lists identify inherited rows and partial results. Undo of an inherited removal clears only its matching removal receipt, without creating a direct confirmation. Direct sources precede inherited sources, newest first within each group; summary budgets still drop whole sources. Explicit regeneration uses current connections; earlier admissions and bundles stay unchanged.
- **Signatures and suggestions.** `prior_signature.json` is a derived cache of an earlier recording's title, date, participants, keywords, Key Points, open tasks and summary sentences, built from its effective snapshot (so sealed edits and removed lines are respected) and refreshed after Stop. Suggestions score participants 0.40, title 0.25, Context 0.20 and transcript 0.15 and need 0.45 with at least two signal families. The pool is earlier, finished, available recordings from the last 90 days (at most 200), scanned with a 3 s deadline.
- **Post-stop summary.** At admission, confirmed and available links are rendered (up to 3 decisions, 3 open tasks and 2 short excerpts each), sanitized onto single lines and appended to the frozen admitted context, within 8,000 characters or 10% of the model window. `SCARECROW_PRIOR_CONTEXT_POSTSTOP_MAX_CHARS` can lower that cap. Links that do not fit are dropped whole from the end, and the used and dropped keys plus actual rendered character count are recorded under `prior_context` in the admission. A recording with no usable link admits a byte-identical request. Recovery, targeted edits and task refinement reuse the frozen text.
- **Live summary.** The scheduler checks the current recording's sidecar immediately and samples cached ancestor dependencies at most every 15 seconds. Unchanged complete graphs avoid repeated lookup; changed or incomplete graphs rebuild within the shared deadline. It appends a 2,400-character default block (decisions and open tasks only; hard ceiling 12 KiB) to every live system prompt. `SCARECROW_PRIOR_CONTEXT_LIVE_MAX_CHARS` tunes the limit within that ceiling. A changed effective block triggers a context rebase.
- **Remembered series.** Series creation and selection are optional inside Context. Ordinary Start does not wait for a series catalog when no series is selected; a chosen series retains its readiness checks and explicit bypass. The local `recording_series.json` registry (schema 1, 256 KiB maximum) stores random series IDs, stable recording keys, address hints, enabled state and the next-Start default. Writes use an owner-only atomic replace, a cross-process lock and an expected revision. Unknown versions and corrupt files are visible and read-only. Before Start, the Mac stages up to three newest eligible earlier members, bypassing the suggestion pool's 90-day/200-recording caps. The exact selection is frozen into `session_start`; after session creation, verified members become ordinary confirmed `prior_context.json` links. Per-recording `denied` and `removed` choices win. Disabling a series changes future starts and leaves frozen sessions alone. Unresolved rename/summary checks run on the archive lane and show pending or incomplete status.
- **Manual discovery.** "Browse earlier recordings" lists up to 20 eligible earlier recordings without requiring a score or a date-age cap. The scan is bounded and reports partial results; active, discarded, moving, incomplete and unavailable recordings remain excluded. Passive live discovery stays hidden until a meaningful suggestion or an actionable failure appears; empty and partial scans do not prompt the user. During capture, Context → Browse earlier recordings remains available and retains progress and empty-result feedback.
- **Mac.** A passive banner over the live transcript ("This looks connected to …" with Connect, Not related and a close control that decides nothing) and connected-recording chips with an 8-second Undo on removal. Context contains the optional picker for the next capture; unreadable registries retain explicit status there. Settings has "Suggest connected recordings" (on by default). The runtime advertises `prior_context_v1`; `prior_context_chain_v1` negotiates inherited rows and guarded Undo while legacy list responses keep their original shape. Native controls use the archive-lane command. Connection epochs, stable recording keys and request generations fence delayed suggestions and link decisions.

### Voice fingerprint library (recurring callers)

Open **Settings > Voices & People > Voice Clips…** beside a saved speaker to review their clips.
For corrected-speech enrollment, playback, removal, and the limits of held-out
validation, see [Voice reference management](docs/voice-reference-management.md).

Scarecrow can build a persistent library of voice samples so a confirmed speaker in session N is auto-suggested by name in session N+1's review prompt. The library is entirely optional: if the file is absent, live behavior is unchanged.

**Data location:** `~/recordings/known_speakers.json`. New voice clips require at least 10 seconds of speech and each person can hold up to 10. Existing profiles above that limit remain readable. **Biometric-data sensitivity:** this file holds voice biometric data, same sensitivity class as the recordings beside it. Do not share or sync it without considering that.

**CLI verbs:**

- `scarecrow speakers precompute --all`: re-runs diarization with embedding capture on archived sessions (overnight; renames old sidecars to `.pre-voiceprint.bak` for rollback; per-session error isolation; resumes automatically via coherent-artifacts check)
- `scarecrow speakers label [DIR... | --all-pending]`: interactive per-(segment, cluster) labeling; runs calibration at the end (`--no-calibrate` to skip)
- `scarecrow speakers calibrate`: re-run threshold calibration from current on-disk labeled embeddings; `--dry-run` to preview without writing
- `scarecrow speakers list` / `scarecrow speakers show <name>`: inspect library state (both support `--json`)
- `scarecrow speakers prune <name> [--sample <id>]`: drop samples; confirms by default, `--yes` skips
- `scarecrow speakers rebuild`: regenerate library from on-disk labeled data (use after upgrading the embedding model or to clear a mismatched library)

**Workflow on first use:** `precompute --all` (overnight) → `label --all-pending` → calibration runs automatically at the end of `label`. Subsequent sessions surface library suggestions in the post-diarization review prompt with confidence scores ("looks like X (0.NN)" / "possibly X (0.NN)"). Accepting a suggestion admits a fresh sample to the library.

**Schema 2 (identities and references):** `migrate_library` explicitly upgrades a v1 library to schema 2 and keeps the exact v1 bytes as hash-checked rollback evidence plus an on-disk backup; `rollback_library` restores only the pristine migration by default, and restoring later confirmations needs the expected current hash. Migrated v1 centroids and samples without exact embedding provenance are kept as `legacy_ineligible` references. A schema-2 library makes no automatic suggestions until per-kind thresholds are calibrated (Task 32.1); `stats()` shows each reference status. No production path runs the migration yet.

**Multi-segment naming:** each audio segment is diarized independently, so pyannote's `SPEAKER_xx` numbering is per-segment. Correct per-segment names come from `speakers label` (offline), which writes a `speakers_segments.json` provenance file that the summary renderer consumes. For a multi-segment session that has only had the live post-session review (flat `speakers.json`), names are applied to the first segment and later segments show generic "Speaker N" labels rather than confidently-wrong (swapped) names. Run `speakers label` to get correct names throughout.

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

After successful supported maintenance legacy generation, Scarecrow offers two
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
- `summary.generated.md`: pristine pre-review LLM draft (snapshot once;
  survives all feedback rounds and manual edits)
- `summary_review.json`: summary review metadata (`status` ∈
  `{accepted, edited, canceled}`; `feedback_rounds` captures the verbatim
  text of every `[e]` round for audit)
- `task_review.json`: reviewed task metadata

### Startup and logging

The maintenance CLI reports retirement without capture or eager model loading.
Native startup observes dependency readiness passively; installed metadata is not
loaded-runtime proof. A dead-owner native session marked `recorded` is eligible
for Recover in Recordings only with a structurally complete pinned summary job,
a regular transcript, no unsafe-audio markers, and closed WAV segments with
structurally readable RIFF extents and chunks whose microphone and system-audio
union is contiguous from segment 1. A channel file may be missing only when the
archive registry records its failed start, or when no registry exists, in which
case Recover shows a warning naming the missing segments. The pipeline checkpoint must be absent or an exact recognized
version-2 pre-step-admission checkpoint in a regular file no larger than 8 MiB.
Checkpoint or version-1 processing-control metadata must match the WAV-derived
segment count and system-audio flag; control metadata must have version 1 and an
`skip` or `discard` action. When both metadata files are absent, recovery derives
those values from the WAV layout. Version-1 pipeline checkpoints, malformed or
unreadable WAVs, flac-only or sys-only audio, mismatched segments or metadata,
invalid pins/checkpoints/controls, unsafe or unreadable markers and live ownership
remain unavailable with the manual-recovery reason visible. After a successful
targeted Recover, pending decisions for that session are sent only to the
requesting live connection. Existing recordings-root and speaker-library
permissions are restricted nonrecursively before worker server construction,
with visible best-effort failures and unchanged library bytes. Native logs use
`.logs/scarecrow.log`; retained maintenance log migration preserves legacy files.

### Architecture

Scarecrow uses the resident speech-stack daemon as its sole transcription engine. A 16kHz audio stream is buffered locally and sent to the daemon using VAD-based chunking: audio drains at natural speech pauses (1250ms+ silence), with a 30-second hard cap for continuous mic speech (shortened to 12 seconds while system audio is active). When system audio is on, the mic is echo-cancelled at the signal level (WebRTC AEC3) before transcription, so speaker playback doesn't bleed into the mic column (see **Echo cancellation** below). Polling runs every 150ms. Native audio capture runs in Scarecrow. Parakeet inference runs in the daemon.

**Hallucination prevention:** Before sending audio to the speech daemon, the local VAD checks the speech-frame ratio and mean adjusted energy of drained audio. Buffers with at least 15% speech frames (`VAD_MIN_SPEECH_RATIO`) pass; shorter bursts also pass when their mean clears `VAD_MIC_ABS_ENERGY_FLOOR` (default `0.002`). Near-silence below that floor remains suppressed. While system audio plays, each mic chunk's energy is first discounted by the far-end level (`AEC_RESIDUAL_LEAK_RATIO`, default `0.25`, held over an `AEC_RESIDUAL_TAIL_MS` window) so the residual speaker bleed AEC3 leaves behind can neither stop the VAD from finding a pause nor pass the gates as speech; the audio itself is not modified. The discount is a fixed fraction of the far level, so very quiet speech during loud playback can still be discounted to silence and dropped; lower the ratio (or set it to `0`) if that occurs. After the daemon returns a transcription, a post-inference filter catches repeated-word hallucinations (e.g., "the the the the").

Inline notes are typed in the notes pane and submitted with Enter. The tag is determined by an optional prefix at the start of the text: `/task` or `/t` for `[TASK]`, or no prefix for `[NOTE]`. Each note is written to the transcript pane and the transcript file with a wall-clock timestamp and tag prefix. Notes work in any app state (recording, paused, or idle).

Transcript dividers show the start time of each audio batch window (not the time the model finishes processing). Dividers appear at most every 60 seconds. Consecutive batch results are joined into flowing paragraphs between dividers.

**System audio capture (on by default):** Scarecrow creates one macOS Process Tap (macOS 14.2+) inside the mic+tap aggregate. The aggregate's mono far channel feeds both the system-audio archive and system transcription; no independent system-audio stream or second tap exists. No third-party software or Audio MIDI Setup needed. First launch prompts for System Audio Recording permission via your terminal. Mic transcripts display normally. Sys transcripts show with a dim `◁` prefix. Speaker echo is removed from the mic at the signal level by AEC (see **Echo cancellation** below), so playback doesn't bleed into the mic transcript. Per-source mute via the Audio menu (`Ctrl+V` or the `[⚙ Inputs]` chip), or by clicking the bracketed `[mic …]` / `[sys …]` meter chips in the InfoBar. Use `--no-sys-audio` to disable. Routine system drains use one bounded noise-relative VAD policy for silence boundaries and speech admission. Device-refresh teardown keeps the prior boundary and speech-ratio gate for valid energy metadata; malformed energy or gain fails closed. Above-floor speech-gate rejections emit a rate-limited status notice, while ordinary silence remains quiet. Refresh never force-recovers an in-progress residual and retains its existing residual warning. Fixed synthetic fixtures and an unlabeled content-free replay measure admission behavior; they do not establish transcription accuracy or physical-call quality.

**Echo cancellation (AEC, on by default):** When you play audio out loud while recording, the mic picks up that speaker output and would otherwise transcribe it into the mic column as a duplicate of the system-audio transcript. Scarecrow removes this at the **signal level** with WebRTC's AEC3 canceller (via `livekit`):

- The built-in mic and one system-audio Process Tap are combined into one clock-unified CoreAudio aggregate. AEC3 uses the far channel — what's actually playing — as its reference to cancel the echo from the mic *before* the cleaned mic audio is transcribed. The same far frames feed system-audio archival and transcription.
- AEC is always enabled when the aggregate is available. If it fails to start, Scarecrow falls back to the raw mic without blocking recording and surfaces the degraded state. If AEC becomes unresponsive mid-session, Scarecrow detects the failure and recovers automatically — first with a lightweight in-place stream restart, falling back to a full pipeline rebuild only if that isn't enough. If recovery keeps failing, it gives up cleanly after a few attempts and stays on the raw mic for the rest of the session, warning once, rather than retrying in an endless loop. The raw mic archive (`audio.flac`) is always the unprocessed signal; AEC only cleans the transient copy sent to transcription.
- **Bluetooth-speaker limitation:** AEC works for the **built-in speakers**. It cannot cancel echo from a **Bluetooth speaker** — BT output latency is invisible below the audio HAL, so AEC has no accurate reference there. Use the built-in speakers, or Bluetooth **headphones** (which the mic can't hear), for echo-free capture. AEC also targets the built-in mic and does not follow a `Ctrl+V` switch to a different input device.

> **Office Mode Phase 0 (experimental):** `companion/` and `scripts/tcc_spike/` contain a signed-companion TCC proof harness. They are not an Office Mode service and do not change the native foreground recorder. A Developer ID target-Mac lifecycle verdict is still required before Office Mode can ship.

### Transcription model (Mac Settings, Models)

Models has a "Transcription" single-choice control, separate from voice identification and summarization:

- **Parakeet 1.1B** (default): "Recommended for limited RAM or lower resource use."
- **Cohere Nano Q4** (`cohere-transcribe-2.0-nano-q4`, pinned revision `eca8f6dd...`, Apache-2.0, about 366 MB): "Fewer errors on our meeting replay. Uses more memory."

The Details disclosure shows the measured figures: live meeting replay word error rate 30.34% (Parakeet 1.1B) and 14.40% (Cohere Nano Q4); median short-turn processing 81 ms and 76 ms. Transcription is not incremental streaming: both models work on drained speech batches, and the role title and the Active badge in Models show the model of the recording in progress (otherwise the saved choice). While recording, a saved choice that differs is labelled "Next recording".

- **Per-recording snapshot.** Start (and the start of a file import) copies the saved choice to `.scarecrow/transcription_model.json` (`key`, `model`, `revision`, written atomically through `scarecrow/session_layout.py`). Changing the choice during a recording applies to the next recording. Live batches, after-Stop gap fill, recovery and import resume read that file, and a recording without it is Parakeet 1.1B.
- **Install (no in-app download).** Scarecrow never downloads model files. Install Cohere Nano Q4 from Terminal: `~/.venvs/speech/bin/python -m speech_stack.model_assets install cohere-transcribe-2.0-nano-q4`. Until the speech daemon's capabilities report the files `installed`, the card shows the state (not installed, partly installed, invalid, or speech worker update required) with that command as selectable text, and a Recheck button that reads the capabilities again. Capabilities are read only when Settings asks, never on Record.
- **Refused switch.** Selecting Cohere is refused, and the previous choice stays, unless the files are installed. The refusal names `update_worker` (the speech worker is too old to report on Cohere) or `install_model` (run the command above). If a Cohere load fails with `cohere_assets_invalid` although the files looked installed, the card shows that code and the command and leaves the selection alone; Recheck (or a Cohere reply that validates) clears it. A recording stopped while the files were missing keeps its audio and deferred gap rows, and recovery fills them from the retained audio with the same model once the files are installed. The bridge capability is `transcription_model_v1` (`component_settings` with `transcription_action` `read`, `recheck` or `select`).
- **No fallback.** A Cohere reply must carry the snapshot's model and `model_revision`, or it is rejected as a worker error. The `cohere_runtime_missing`, `cohere_assets_missing`, `cohere_assets_invalid` and `cohere_worker_failed` errors are never retried with Parakeet: capture continues, the loss is recorded as a gap, and recovery replays the retained audio with the same model. Import checkpoints include model and revision, so a checkpoint from the other model is never reused. Speaker embeddings, voice matching and summary models are unchanged (INV-21).

## Session files

Each recording session creates a timestamped directory. Its state files sit in one of two layouts. The listing below is the **flat** layout, the historical arrangement with every file at the recording root; recordings made before the hidden layout and phone imports stay flat until converted:

```
recordings/
  2026-03-24_07-48-36/
    audio.flac           # mic recording, captured as WAV; after successful post-processing
                         # it is replaced by a sample-exact verified FLAC recorded in
                         # audio_compaction.json (see "Audio format")
    audio_sys.flac       # system audio (mono far channel from the aggregate), same lifecycle
    audio_compaction.json # record of verified lossless re-encodes (written when compaction ran)
    transcript.jsonl     # JSON Lines transcript — one event per line
    diarization_sys.json # speaker diarization sidecar (if /speakers was used)
    embeddings_sys.json  # voice embeddings sidecar written alongside the diarization sidecar (256-float vectors per cluster, ordered by label)
    summary.md           # flat: initial original-source summary, created only when absent; hidden: replaceable copy of the selected summary version (see below)
    summary.html         # self-contained HTML report rendered from summary.md
    summary.pdf          # initial digest PDF; established original remains unchanged
    summary.generated.md # raw LLM draft preserved if summary review is used
    summary_review.json  # summary review metadata (if reviewed/canceled)
    task_review.json     # reviewed task list metadata (if reviewed)
    agenda.json          # owner's live agenda items, manual marks and planned end time (if an agenda was set)
    agenda_coverage.json # automatic agenda coverage citations, horizon and wrap-up reasons (if an agenda was set)
    prior_context.json   # confirmed/denied links to earlier recordings (if any)
    prior_signature.json # derived cache used to suggest and quote this recording
```

New recordings use the **hidden** layout when the app's start command asks for it. The current Mac app does, so quit and reopen Scarecrow after updating before new recordings use it. The recording root then holds only capture audio (`audio*.wav` / `audio*.flac`), `transcript.jsonl`, a `summary.md` copy of the selected summary, the user-output folders `reports/` and `exports/`, the `attachments/` folder, and a few dot markers (`.active`, `.discarded`, `.resume`, `.incomplete`, `.scarecrow-trash-action.json`). Every other file listed above keeps its old name but lives in `<recording>/.scarecrow/`:

```
recordings/
  2026-11-11_09-00-00/
    audio.flac        # capture audio stays at the root (audio*.wav / audio*.flac)
    audio_sys.flac
    transcript.jsonl
    summary.md        # copy of the selected summary version (see below)
    reports/          # user output
    exports/
    attachments/      # files you attached; their list is .scarecrow/attachments.json
    .scarecrow/       # every other state file, same names as in the flat listing
```

A recording is hidden exactly when it has a real `.scarecrow/` directory. A `.scarecrow.moving` directory beside it means a conversion between layouts is in progress: the recording is locked (the app lists it with no actions) until the conversion finishes.

In a flat recording, `summary.md` is the initial original-source summary, created only when absent. In a hidden recording it is a replaceable copy of the selected summary version, rewritten after each selection, undo and committed human edit. The copy's ownership is recorded by SHA-256 in `.scarecrow/root_summary.json`, and a root `summary.md` the app did not write (a legacy original, or one the owner edited) is never replaced or removed. The immutable summary is the version bundle under `summary_versions/<id>/`.

### Attached files

Attach documents and images (slides, screenshots, PDFs, notes) to a finished recording in the Attachments section of its page. Scarecrow copies each file into `<recording>/attachments/`, so the original can move or change without affecting it, and lists it in `attachments.json`. Limits: 50 files per recording, 100 MB each, document and image types only. You can open and edit an attached file in its own app. Moving one to the Trash keeps it restorable in Finder. No model reads attachments.

### Converting existing recordings

`scripts/migrate_session_layout.py` converts chosen recordings between the two layouts. Reinstall and reopen the updated app before converting, and do not go back to an older app afterwards: an older app reads a converted recording as having no corrections. Quit Scarecrow first. The script refuses to run while the app is running.

```bash
uv run python scripts/migrate_session_layout.py <recording-dir>...        # dry run by default
uv run python scripts/migrate_session_layout.py <recording-dir>... --apply
uv run python scripts/migrate_session_layout.py --all --root <recordings-dir> --apply
uv run python scripts/migrate_session_layout.py <recording-dir>... --to flat --apply  # rollback
```

A run is a dry run by default and writes nothing, its log included. `--apply` converts and logs to `.logs/migrate_session_layout.log`. `--to hidden` is the default and `--to flat` is the rollback. Every move is a rename that never overwrites, and nothing of yours is deleted: the only files removed are Scarecrow's own (its conversion marker, dead staging files inside the state folder and, on rollback, the root `summary.md` copy it made). The script skips with a printed reason any recording that is live, has unfinished audio or staging files, has a pending decision, is a phone import, has an unfinished audio compaction, or holds a state file that is a symlink or a special file; unknown root files are left where they are. It refuses to run while a runtime is listening (the app's socket under `~/Library/Application Support/Scarecrow/Runtime`, this checkout's `.runtime`, or the configured one), and refuses conversion to hidden until an updated app has started at least one recording. An interrupted run, or one that reports the root summary copy was not written, is finished by running the same command again. `--include-pending` also converts a recording that is waiting on a decision or whose turn journal a crashed writer left incomplete; both move unchanged and stay pending in the app.

`--tuck-legacy` (with `--to hidden` only) is an opt-in second pass for a settled hidden recording: it moves an allowlist of leftover root outputs (`summary.generated.md`, `summary.html`/`summary.pdf` and their print/Chrome variants, per-segment `summary_segN.md`, `summary.md.bak`, and `transcript.txt` where `transcript.jsonl` exists) into `.scarecrow/legacy_outputs/` by rename, never overwrite. It applies the same refusals as a conversion (live recording, unfinished audio, pending decision unless `--include-pending`). `legacy_derivatives/`, per-model `summary_<model>.md` and replay `audio*.reference` files stay at the root because legacy review, edit, export and the replay tool still address them there; those and any unknown root files are listed as left in place; the Mac catalog and summary-review readers still find the moved HTML/PDF and generated-summary baseline. Moving those files back out of `.scarecrow/legacy_outputs/` by hand undoes the tuck.

`scripts/debug_retention.py` is an opt-in cleanup for settled hidden recordings older than a chosen age (default 7 days). It removes only two categories: redundant audio copies inside `legacy_derivatives/legacy-*` children (an `audio*.flac` or `audio*.wav` file that is byte-identical to the same-named file at the recording root, plus the child's `legacy-provenance.json`), and the display cache `live_transcript_format.json` in the state directory. A child holding anything else, or a copy that differs from or lacks its original, is kept whole and listed with the reason. It never removes capture audio, transcripts, summaries, speaker evidence, `archive_spans.json`, `live_summary.json`, echo-cancellation support audio, review receipts, or anything else. A dry run is the default and writes nothing, its log included; `--apply` unlinks the planned files and logs to `.logs/debug_retention.log`, and stops the whole run if a recording's files or reader state differ from the plan afterwards. Quit Scarecrow first and do not run `scarecrow reprocess` or `speakers` during an apply; the script refuses while a runtime is listening.

```bash
uv run python scripts/debug_retention.py --root <recordings-dir>           # dry run by default
uv run python scripts/debug_retention.py <recording-dir>... --days 14
uv run python scripts/debug_retention.py --root <recordings-dir> --apply
```

While a session is recording, a `.active` liveness marker (owner PID + the owner's process start time) sits in its directory; during phase-2 post-processing (compress → diarize → summarize → render) it is additionally stamped with the current stage via `Session.stamp_active_phase()`. `cleanup.py` and `report.py` skip any session whose `.active` marker still names the original live process (PID plus matching process start time, so a reused PID cannot protect a crashed session). Unreadable markers fail safe toward protection. On a clean finalize the marker is removed; if phase 2 is interrupted (crash, `kill -9`, power loss) it is left behind with the stage it died in, and Scarecrow surfaces every stale-PID marker it finds at the next launch so a half-processed session isn't lost silently. Running `scarecrow reprocess <session-dir>` explicitly against that legacy session clears the marker on success and retains it on failure. In the Mac app, use the explicit action shown on the selected row in Recordings. Legacy **Reprocess** starts a fresh run; native **Recover** targets the selected session and can admit and resume its pinned job. Neither runs automatically at launch. Live or unreadable ownership remains protected, and unavailable recordings keep their reason visible. It is gitignored (`*.active`).

After explicit recovery, the Mac shows checking progress while admission validates the recording. Start, repeated recovery and recordings-folder changes stay unavailable until admission succeeds or fails; a failed admission leaves its reason visible. Owner launch and live-recording acceptance remains separate.

**Permissions:** session directories and the recordings root are created owner-only (`0o700`); the speaker library (`known_speakers.json`) and `.logs/scarecrow.log` are created owner-only (`0o600`). New destination Obsidian `Reports/` directories are owner-only (`0o700`), and copied report/summary files are owner-only (`0o600`). Existing vault directory modes are left alone. Startup idempotently re-applies these modes to the recordings root and the speaker library if either already exists from before this hardening landed.

On an unclean shutdown (crash, force-kill, disk full), three additional artifacts can appear next to a segment's audio files:
- `<name>.wav.incomplete`: sits beside a WAV whose writer thread never flushed and durably closed it (INV-1). Its presence, not its content, marks the segment incomplete; downstream steps (compression, diarization, summarization) refuse to read a WAV under this marker.
- `.audio-compaction/`: the audio-compaction work directory left behind when a compaction attempt is interrupted; the resume job retries it after the next successful recording (see "Audio format").
- `<name>.wav.partial`: a legacy artifact from releases before 4.0, which renamed a raw WAV aside when its `.incomplete` marker was present during compression. Nothing writes it now; readers still treat it as incomplete audio.
- `.<name>.<hex>.tmp`: the hidden staging file of an atomic sidecar, summary or settings write (`scarecrow/atomic_io.py`). Writes are flushed with `F_FULLFSYNC`, renamed over the target and committed with a directory sync, so a crash leaves either the old or the new file plus at most this stray temp, which directory scanners skip by its `.tmp` suffix.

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

Event types: `session_start`, `session_end`, `recording_start`, `transcript`, `divider`, `pause`, `resume`, `note`, `annotation_update`, `annotation_delete`, `warning`, `session_metrics`, `session_renamed`, `segment_boundary`, `input_device_changed`. All events carry a `timestamp`; most carry `elapsed`. `transcript` events may include an optional `source` field (`"mic"` or `"sys"`). This format is designed for automated processing (summarization, task extraction): filter by type, parse fields, no regex needed.

### Transcript span anchors (contract for FEAT-RICH-TRANSCRIPT)

A highlight, comment or link on part of a transcript line is a `Span(entry_id, start, end)` from `scarecrow/transcript_spans.py`. It is always stored against that entry's immutable `original_text` as half-open codepoint offsets, never against the corrected text. `entry_id`, `source_digest`, `line_index` and `original_text` already survive a text correction or a Remove line, so a stored span keeps resolving. To show a span, call `map_to_effective(original_text, effective_text, start, end)`. It always maps original to the current text, never chained from an earlier edit, so any number of edits cannot drift it, and it returns `exact` (same text and offsets), `shifted` (same text, moved), `degraded` (the text was replaced, partly deleted, or split by an insertion, so the range covers what is left plus the change) or `detached` (the text is gone, no range). A span inside a replaced region is always `degraded`, never silently shifted. Diff work is bounded (common prefix and suffix, then a diff of the differing middle only up to `MAX_DIFF_CELLS`; beyond that the middle counts as one replaced region). Offsets are Python codepoints, so Swift must convert from and to UTF-16 at its boundary, and span creators should snap to grapheme boundaries. This module is about text ranges only; audio turn positions use the separate turn-span sidecar keyed on samples. No storage exists yet; FEAT-RICH-TRANSCRIPT owns it.

### Long sessions (auto-segmentation)

For sessions longer than 60 minutes, Scarecrow automatically rotates audio files at the boundary without interrupting recording or transcription. Supported legacy summarization can produce per-segment summaries (`summary_seg1.md`, `summary_seg2.md`, …) and a combined `summary.md`. Initial absent outputs are created once; repeated processing returns contained derived paths and preserves established originals.

```
recordings/
  2026-03-28_09-00-00_lecture/
    audio.flac          # segment 1 mic audio (captured as WAV; verified FLAC after processing)
    audio_seg2.flac     # segment 2 mic audio (after 60-min mark), same lifecycle
    audio_sys.flac      # segment 1 system audio, same lifecycle
    audio_sys_seg2.flac # segment 2 system audio, same lifecycle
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

Audio is captured as WAV (raw PCM in the audio callback, zero CPU overhead). When a recording that stopped normally finishes post-processing successfully (a skipped summary still counts; a skipped or timed-out processing run and a discarded recording do not), each raw capture, and the microphone audio kept from before echo cancellation (`aec_near_input*`, in the state folder), is replaced by a sample-exact verified FLAC, and the re-encode is recorded in `audio_compaction.json`. Phone imports, interrupted, recovered or reprocessed recordings, and recordings made before this change stay WAV. Older recordings can be converted by a manual backlog run, which alone may compact a recording that has no `archive_spans.json` (`allow_missing_registry`), requiring the WAV header to account for the whole file; the automatic paths never do this, and a registry that exists but fails to load is still skipped. Compaction work happens in a `.audio-compaction/` directory inside the session, which is removed when the attempt finishes.

Known limits: a blocked recording (both WAV and FLAC present after an interrupted compaction that fails re-verification) keeps both files, and that track is unavailable in the Mac player until repaired in a later release. Interrupted compactions are retried after the next successful recording. The record file detects accidental change and is not authentication.

New system-audio archives are mono and use the aggregate's configured sample rate. The aggregate follows its microphone clock (including 24 kHz Bluetooth input) rather than forcing the output tap's rate; startup verifies the nominal rate before opening the stream and passes that rate to the capture resamplers and archives. Selecting a Bluetooth input alone does not raise a warning; actual silence, overflow, and capture failures still do. Existing sessions may contain stereo `audio_sys.flac`; the resolver, streaming compressor, playback helper, diarizer downmix, and corpus replay remain channel-agnostic.

## Saved recording tools on Mac

- In a saved recording, choose **Assign speaker…**, preview the transcript lines and their audio sources, select the lines to rename, and apply the name. **Undo** reverts the whole assignment.
- In **Settings → Recording defaults**, enable **Automatically generate Markdown reports** and choose a report template. New Mac captures use that choice. Open the finished report from the saved recording. A report runs on the Summarizer saved in Models, or, when none is saved, on the model that summarized that recording. A recording without a finished summary needs a saved Summarizer.
- In **Settings → Models**, choose a local GGUF file and select **Verify & Save**. Failed verification preserves the previously saved selection. A successful selection applies to subsequent jobs.

## Development

```bash
uv sync                               # install deps (editable)
bash scripts/run_test_suite.sh       # run tests
uv run ruff check scarecrow/ tests/  # lint
uv run vulture scarecrow/ vulture_whitelist.py --min-confidence=80 --ignore-names=inter_op_num_threads,intra_op_num_threads,log_severity_level  # dead code check (matches pre-commit hook)
```

`uv sync` installs `scarecrow` in editable mode: source edits take effect immediately, no reinstall or rebuild step needed.

**Do not run `pytest` directly**: always use `bash scripts/run_test_suite.sh`. The suite runner isolates each test file in its own subprocess to handle PortAudio teardown cleanly and mirrors the macOS Homebrew GLib loader fallback used at application startup.
The runner discovers every `tests/**/test_*.py`; a new test file needs no registration. `tests/suite_excludes.txt` lists the files kept out, each with a reason. It keeps `SCARECROW_TEST_JOBS` files (default 8) running in a sliding window and never retries a failure. `SCARECROW_TEST_LIST=1` prints the selected files without running them. Poll with `tests.helpers.wait_until` (scaled by `SCARECROW_TEST_TIMEOUT_SCALE`) and bind Unix sockets under the `short_socket_dir` fixture; see `TESTING.md`.
Some MLX-backed dependencies can abort the interpreter during Metal device initialization on misconfigured hosts; setup smoke tests avoid importing those modules in-process and verify package discoverability instead.

Native INV-3 is qualified by `tests/test_native_inv3_responsiveness.py`: actual capture teardown is held at a synthetic source-close boundary while the real bridge answers heartbeats and correlated busy responses, then exposes and retains a failed close without retry. `ScarecrowCaptureControlsTests.testINV3HeldRealStopResponseLeavesMainActorResponsiveAndFailureVisible` uses the actual Swift client and recorder view model with a held synthetic transport response, proving MainActor progress and visible failure. Existing bridge Stop-ordering and endpoint-teardown suites remain complementary checks; this does not qualify physical hardware. The Textual application is retired.

`tests/test_functional_transcription.py` uses `tests/native_pipeline_harness.py` to construct the actual native `HeadlessCaptureExecutor`, session, recorder/system writers, AEC lifecycle, batching, transcriber and VAD/`ChunkBuffer`. Synthetic InputStreams, aggregate handles, identity APM and content-keyed neural RPC replace hardware/model access; production start, pause, stop, transcript persistence and writer close remain intact. Its eight synthetic cases cover text/source routing, mute/pause, hallucination filtering, near-silence submission gating and dead-AEC raw-mic fallback. `tests/test_native_pipeline_harness.py` adds persisted WAV/teardown evidence and negative controls for swapped source routing and actual mic/system writer-close errors. Writer-close regressions now prove retained `.incomplete` and session markers, owner failure replay, and no finalization or post-processing when an archive explicitly reports failed closure. Both files are registered in the default runner. This qualifies software behavior only; physical hardware, real model accuracy and owner acceptance remain separate. The obsolete Textual harness is removed; retained tests use native/shared owners.

The native migration suites exercise actual count/UID topology refresh, source termination proof before replacement, and one live aggregate across startup and swaps. Raw-to-ready-AEC handoff submits fallback audio once with its frozen source spans. Cold starts, resume, mute and recovery restart the logged warmup clock; failed source close retains ownership and markers, and rotation waits for unfinished jobs with visible status. These registered synthetic cases qualify software behavior; physical hardware, real model performance and owner acceptance remain separate.

`tests/test_native_runtime_raw_recovery.py` exercises native raw-microphone reconnects through the existing `RAW_DEVICE_RESTART` lifecycle worker and actual recorder reopen. Invalid pointers recover immediately; active callback stalls recover after the recorder's own warmup. Recovery retains archive/writer, source-clock binding, segment and AEC/system identities, fences stale or overlapping work, and reports failures. A standalone owner without runtime lifecycle admission declines reconnect with one diagnostic per episode. These synthetic tests qualify software decisions and resource ownership, not physical hardware.

AEC source teardown now returns `AECTerminalOutcome` from `scarecrow.aec_capture.components`, or raises `AECTerminalError` carrying that outcome when termination/close is unproven or fails. `stop(deadline=...)` and `detach_mic_tap_handle(deadline=...)` accept one absolute monotonic deadline; the default is a shared four-second budget. Callback effects (including the far tee), pending opens, accepted DSP work and the corpus worker are fenced before dependent resources are released. Failed teardown retains unresolved ownership and replays its failure; hardware calls cannot be force-cancelled. Near/far residual counts are known only after DSP exit and remain unprocessed, without padding or timestamps; cleaned buffers remain drainable. Optional corpus-hook failures stay nonfatal after proven worker termination and are reported separately from corpus archive closure. The registered `tests/test_aec_terminal_integrity.py` exercises these source contracts with synthetic hardware/APM. The `audio_tap.py` destroy facade now raises on missing CoreAudio, failed aggregate destruction or a nonzero process-tap OSStatus, and preserves the exact active/source handle on failure. Aggregate destruction precedes tap destruction; a failed aggregate prevents dependent tap destruction. A tap failure after aggregate success records uncertain partial closure, without retrying or claiming both resources remain live. Registered `tests/test_audio_tap.py` drives the actual source and destroy facade with synthetic HAL results. Partial construction now retains acquired IDs and setup/cleanup errors through `PartialTapAllocationError`; direct AEC startup retains that identity before releasing open admission. Native factory-startup and topology callers now retain partial-allocation proof and quarantine unresolved ownership. Native Stop/discard consumes source proof before retiring the far sink, system writer or final tail drain; source, join, retirement and explicit archive-close failures retain the graph and session markers and replay once. Poll and pause-drain joins share the admitted deadline. Hardware-open admission and native consumption of independent system proof are now adopted and verified synthetically. Typed batch-owner terminal proof and Session finalization failure propagation are implemented and verified by registered synthetic owner regressions; physical hardware shutdown qualification remains separate.

SystemAudioCapture composes ingestion, terminal and writer methods from dedicated modules. Its `stop(deadline=...)` returns the archive path on proven success or raises retained `SystemAudioTerminalError` with independent open, ingestion, writer, physical file-close and archive-completeness facts. One absolute deadline covers pending construction, full public ingestion and writer termination. Failed or unknown closure retains exact resources and the incomplete marker, rejects new starts/ingestion and replays the same failure; late worker completion cannot promote it to success. The registered system terminal suite exercises blocked callbacks, pending file/writer starts, write/drop/close errors and shared deadlines with synthetic boundaries. Native owner deadline forwarding and bounded system-routing retirement are now implemented and verified synthetically; physical source-clock and real model qualification remain separate.

Separately, opt-in hardware-touching diagnostics live under `scripts/repro_*.py` (e.g. `repro_portaudio_reinit_kills_streams.py`, `repro_25_raw_mic_dies_on_aec_tier2_reinit.py`): human-run, never asserting/failing, and not part of the pytest gate.

`scripts/hw_app_routing_probe.py` is the opt-in REAL-ROUTE M1 host spike (`docs/real-route-plan.md`). It answers one question: does setting `tdsc` with bundle IDs on a live, mic-clocked tap actually filter audio on this Mac? It is audible, opens the microphone and needs System Audio Recording permission for the invoking terminal, so it refuses without `--i-understand` and refuses while any recording is live (INV-9). Run it from the repo root with `uv run python scripts/hw_app_routing_probe.py --i-understand`. It creates its own aggregate, plays generated tones from disposable player apps, steps All / include(player) / include(other) / exclude(player) / restore-All, and writes a JSON receipt to `.logs/real-route/` with a PASS/FAIL line per exit criterion. Scratch audio is deleted on exit; nothing touches the recordings library or saved preferences. Unlike the `repro_*` scripts it grades itself. It does not open `ROUTING_HOST_GATE_OPEN`.

`scripts/hw_pause_mic_release.py` is the opt-in hardware check that Pause releases the microphone. It starts a real recording in a scratch folder, plays a quiet tone, then pauses and resumes several times. For each cycle it records how fast this process let go of the microphone and how fast audio came back. Two cycles resume with nothing playing: they check that the raw microphone carries the recording, that no echo-cancellation alarm fires, that echo cancellation returns when the tone starts, and that the microphone and system files stay correctly placed on the shared timeline. Its probes live in `scripts/_hw_pause_mic_checks.py`. It opens the microphone and refuses while a recording is live or the microphone is already in use. Run it from the repo root with `uv run python scripts/hw_pause_mic_release.py --cycles 5 --long-pause 30`. It writes a JSON result to `.logs/` and exits non-zero on any failed cycle.

### Bug tracking

Bug history is maintained in the local-only, gitignored `HISTORY.md`. It is
intentionally absent from public clones. Two heading forms are used in practice:

- `### [BUG-<slug>]`: formal bug entries. The pre-commit hook enforces that any such entry marked `- Status: squashed` must include a `- Regression test:` line referencing a test path (`tests/`) or test node (`::`).
- `### [bug] <description>`: lightweight bug entries (lowercase); not enforced by the hook but follow the same documentation conventions.

The project is closed-loop: [`INVARIANTS.md`](INVARIANTS.md) holds the system contracts (INV-1…INV-9 and INV-11…INV-18; INV-10 is retired; INV-9: exactly one live CoreAudio Process Tap per session, added 2026-08-07) and [`ledger.yaml`](ledger.yaml) tracks their gate-test coverage. A bug entry in an invariant's `area:` should cite it as `inv: INV-<id>` alongside `| files:` so the harvest tool can map it.

Future fixes in a maintainer checkout must follow these rules:

- Add a bug entry under the current date in `HISTORY.md` whenever a bug is found, investigated, worked around, or fixed.
- A bug is not considered squashed until a regression test exists for the exact failing logic path and that test passes.
- Do not rely on heavily mocked alternate paths to declare a bug fixed.
- Record temporary mitigations as workarounds until the root cause is actually fixed.

### Dependency bumps

The live summary's grammar precheck reads private llama-cpp-python attributes, so a
llama-cpp-python bump is not trusted until the host grammar tests pass against it.
`tests/host_tested_versions.json` records the version last verified on the host, and
`tests/test_host_tested_versions.py` fails while `uv.lock` resolves a different one.
After bumping and running `uv sync`, configure the summary GGUF and run:

```bash
.venv/bin/python scripts/record_host_tested_version.py
```

`scripts/record_host_tested_version.py` checks that the suite runner's interpreter has the locked
version, runs `SCARECROW_HOST_TESTS=1 SCARECROW_TEST_FILES=tests/test_live_summary_grammar.py`
through `scripts/run_test_suite.sh` with a JUnit report (`SCARECROW_PYTEST_REPORT`), and
records the version only when every host-only test passed and none was skipped. Any
other outcome exits non-zero and leaves the record unchanged.

With `SCARECROW_HOST_TESTS` set, the runner forwards `SCARECROW_LIVE_SUMMARY_GGUF`,
`LOCAL_MODELS_DIR` and `SCARECROW_SUMMARIZER_GGUF_STD_FILENAME` through its `env -i`
boundary, so a GGUF configured by environment can be attested; without it they stay
stripped.

### Bridge golden frames

`tests/fixtures/bridge/*.json` pins the Mac/Python bridge wire from both sides. Each file
holds request envelopes exactly as the Swift encoders write them and the replies a real
`NativeBridgeServer` + `RuntimeCoordinator` returned. `tests/test_native_bridge_golden_frames.py`
replays every request through the real worker and requires the same reply;
`ScarecrowBridgeGoldenFrameTests` requires the Swift encoders to produce those requests and
decodes the replies through the production consumers (capture parser, Reports, Trash, live
Participants, component status). Neither suite fakes the other side, so an envelope or reply
drift fails both.

Requests are Swift-owned: edit them only with the matching Swift encoder change. Replies are
Python-owned: after an intended worker change, regenerate them (the bridge needs `/tmp` Unix
sockets, so run it outside a sandbox), review the diff, and rerun the Swift tests:

```bash
.venv/bin/python scripts/regenerate_bridge_golden_frames.py
```

`--check` reports drift without writing. The fixtures are admitted to the repository by path
(`json_fixtures` in `scripts/fixtures/audio-provenance.json`), not by hash, so regenerating
replies needs no manifest edit. Per-run values are normalized: the negotiated
document epoch, the live session directory, a journal-allocated `op_id`, and the wall-clock
`timestamp` of recording document receipts and history rows (plus the retained history byte
count, which varies with those timestamps), which become fixed numbers. The recording document
fixtures run against a seeded synthetic two-speaker recording (the `document` scenario).

### Native Swift MVP foundation

The unsigned native foundation lives under `native/ScarecrowMVP.xcodeproj`.
It freezes the canonical manifest asset, versioned canonical JSONL events asset
(notes, context, tasks, speaker hints, lifecycle events), deterministic
`phone_import.json` receipts, and the signed nearby transfer protocol.
The contract requires no manual session ID or latest-only pointer and accepts
multiple pending packages while preserving legacy-package compatibility.
Phone-originated event bytes are retained verbatim as `iphone_events.jsonl`.
Mac consumers receive a deterministic, one-way `transcript.jsonl` compatibility
projection; that view never becomes receipt or replay identity. A terminal Mac
content rejection retains phone bytes and never falls through to another
transport. Exact receipts remain required before purge, and a rejection never
authorizes deleting uploads.
The project predeclares synchronized Shared, iOS, Mac, and matching test folders
so app lanes do not edit the project file. The shared contract performs no Apple-side
writes without entitlements.
The Mac app code is split by role under `native/ScarecrowMac/` (`App/`, `Models/`,
`Services/`, `ViewModels/`, `Views/`). Contract tests scan it through `mac_source()` in
`tests/mac_source.py`, which joins those files in their original order. The microphone
permission protocol/state/provider live in `Services/ScarecrowMicrophonePermission.swift`,
and the session-ID validator lives in `Models/ScarecrowMacCoreTypes.swift`. The legacy
STT daemon and associated test fixtures are retired.

The shared Nearby protocol is decomposed by role under `native/ScarecrowShared/`:
`ScarecrowNearbyProtocol.swift` keeps the core error, disposition, parameter, framing,
rate-limit and deadline declarations plus `PairRecord`; `ScarecrowNearbyPairing.swift`
owns install identity, signed hello, offer, transcript, commitment, material and
session; `ScarecrowNearbyKeychain.swift` owns the contact store, secure random,
Keychain wrapper and pair selection; `ScarecrowNearbyTransferModels.swift` owns the
transfer headers, envelopes, end and import receipts. The shared test suite is split
into extensions of the same `ScarecrowSharedTests` class across
`ScarecrowSharedPairingTests.swift`, `ScarecrowSharedManifestAndImportTests.swift` and
`ScarecrowSharedOutboxRecordTests.swift`. This is a behavior-preserving
size-compliance split: public declarations, Codable fields, signing bytes, secrets
handling and wire formats are unchanged, and the retired Swift entries were removed
from `.file-size-exceptions`.

The iOS speech engine keeps its system adapters beside the engine and moves buffer
handoff and tap support to `ScarecrowSpeechCaptureSupport.swift`. The outbox actor
keeps delivery in `ScarecrowOutbox.swift`, with status and error types in
`ScarecrowOutboxTypes.swift` and journal persistence in
`ScarecrowOutboxPersistence.swift`. Mac, shared, and iOS test groups use extensions
of their original XCTest classes, with shared test doubles in separate files.
`tests/swift_source.py` lists every descendant explicitly for source-contract
checks and fails if a listed file is missing. Every tracked Python, Swift, and
shell file meets the global 800-line ceiling without a code exception.

Use the bounded native gate for the shared foundation:

```bash
python3 scripts/native_mvp_gate.py shared
python3 tests/test_native_publication_gate_contract.py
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
Each run requires receipts for all registered journeys and nonce ownership evidence.
Cleanup targets only the exact `ScarecrowRootUI.<UUID>` preferences suite and
accepts an absent domain or a structurally empty plist. Owned process and scratch
cleanup evidence, `root.xcresult`, `scratch-evidence`, `preferences-ledger.json` and
`cleanup.json` are retained under `.logs/native-root-ui/<run-id>/`.

### iPhone → Mac saved recordings

Open a recording in the iPhone’s Recordings tab. A play control beside a transcript line
plays that passage from the saved WAV. Lines with unverified timing remain readable.
After transfer, the Mac uses its configured processing pipeline. The phone can receive a
summary and updated speaker labels when the paired Mac is available again. Speaker
numbers belong to this recording. Confirmed names come from decisions on the Mac.

On iPhone, manage the recording’s Participants and assign them to transcript
lines with verified audio. These manual assignments stay on this phone. A
speaker label from the paired Mac takes precedence on the same line.

On an Apple Intelligence device with its on-device model ready, choose **Generate
draft** to select excerpts from a completed recording’s verified transcript. The
iPhone draft displays those original excerpts and stays on this phone. The Mac
summary remains available in Mac results.

Live phone delivery and the outbox are nearby-only: durable local capture,
nearby retry and exact receipt acknowledgement do not require cloud publication.
Incomplete speech stays local, and failed enrollment keeps pending bytes and a
visible retry notice. Completed Mac imports reconcile safe stale import markers
before Recordings refresh. Processing admission has its own durable record. Pending recordings send
one at a time, oldest first, when the app becomes active, after preparation and on
pairing; "Retry all (n)" sends them on demand. Only a Mac content rejection is
terminal: phone-side receipt or integrity faults stay retryable, and a rejected row
keeps Share Audio and rename. The Mac reserves twice each package's declared bytes
(stage plus canonical copy) across all in-flight transfers and refuses one that would
leave under 5 GiB free (`ScarecrowImportQuota.swift`); the refusal closes the
connection, so the phone retries later. A pairing peer must finish the commit/reveal
exchange within the 10 s handshake lease or lose the single pairing slot; after a
verified reveal the human code check is bounded by the two-minute window.

The phone durably records a package's Mac pairing before sending any audio.
Every retry stays bound to that pairing, including after a lost acknowledgement.
If staging stops before the first send, the phone can rebuild the package from
its library. The library records that a new recording is unsent and clears that
evidence durably before sending audio. If the outbox is lost after an attempt,
the phone cannot prove the original destination. That recording stays on the
phone with Share Audio available, as do older transfers with an unknown owner
and transfers bound to a different Mac. Unrelated transfers can still proceed.

After verifying the Mac's receipt, the phone saves the acknowledgement in the
outbox and marks the recording as sent in its library. Only then can it remove
the staged transfer copy. If interrupted, the phone resumes from the saved
outbox state. The original recording remains in the library. Re-pairing gives
the Mac a new pairing ID without changing the recording or package identity.

On the Mac, phone-import Status, Hold and result-page reads use verified import
data and recheck for changes before actions or returning results. Automatic
delivery preserves the processing hold. The wire `resume` Boolean remains for
older runtimes, where omitting it defaults to `true`. The current runtime accepts
and type-checks the field but ignores it when deciding whether to release a hold.
Only explicit Resume on the Mac (`phone_import_resume`) releases the hold, and
Resume can also recover a failed processing start.

The [saved-recording contract](docs/ios-mac-saved-recording-contract.md) defines
UUID/manifest/source/receipt identities, immutable originals, revisioned document
edit/export anchors, the initial-projection trust limit, end-to-end retry through
exact Mac archive receipts, and owner-attended Batch A physical marker qualification
(marked pending). Native/synthetic checks, installation, physical nearby transfer
and owner acceptance require separate evidence.

### iOS foreground capture and transcription

The iOS app targets iOS 26 (the shared framework remains at iOS 17). Its foreground microphone engine keeps exactly one `AVAudioEngine` input tap. The render callback only copies PCM into a preallocated bounded handoff; a dedicated worker converts it to 16 kHz mono Int16, writes and durably closes the WAV, holds the level peak, and fans out frames to the on-device `SpeechAnalyzer`/`SpeechTranscriber` stream. Model-download progress and progressive time-indexed transcript replacements are surfaced by the engine.

#### Local native alpha handoff — 2026-08-28

The current native pass is local and unsigned for acceptance purposes. Automated
evidence is 48 shared tests, 67 iOS tests, 54 Mac tests, and 90/90 Python test
files through the repository runner. A Development-signed physical iPhone run
also confirmed foreground capture and live transcription; it did not validate
transfer or import receipts.

The native clients now use the reviewed adaptive shell. Both clients expose
Capture, Recordings, and Settings, with microphone/access and nearby pairing
consolidated under Settings on iPhone and local-library controls under Settings
on Mac. A balanced three-zone header extends through the hidden titlebar safe
area instead of reserving an empty top band: the
Scarecrow mark and product name lead, destinations stay centered, and recorder
state remains visible at the trailing edge. Capture is
transcript-first: idle shows telemetry and Name / Context / Task / Speakers /
Notes with a prominent 92-point Start that collapses to a 64-point active
control. Name, Context, Task and Notes remain in the primary annotation row;
Participants is available under Capture actions. Those annotation controls dock
an editor beneath the scrolling live transcript, so incoming speech never moves
the input. Capture preserves a 352-point minimum transcript reading width as
controls move into the secondary menu. Saved items appear as
slim timestamped rows within the transcript.
Select a row to edit or delete it. The sidebar keeps its chosen width while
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

#### Accepted Mac baseline and guarded app-audio preparation

The accepted Batch B1–B4 source checkpoint is
`9f8f1cbfcb517628528609932c64d0b7bd80f802`. B4 closes 356 registered Python
file gates and 880 unique native cases by retained runs plus affected causal fixes:
872 passed, 8 headless skips, 0 unresolved failures. These are combined receipts,
not a fresh full all-pass run. Affected static checks and the phase review passed.
B5 tooling and its guarded source mechanism are checkpointed at
`e4fab1523c92fcad03d66259cc2ac2f14b761738` with 124/124 affected synthetic cases
and a validated review with no findings. Only B5.1 tooling is accepted as a completed
task; B5.2 measurement and actual B5.3 tuning/completion remain pending. B6 source
is accepted at `641ae974580b5efce0c74e23cc9ce79446993d41`. The later guarded
measurement adapters and fuller summary grouping are checkpointed at `653404f`
and `de06914`; model-file identity is verified, while live runtime/device metrics
and actual paired GPU trials remain unqualified. Root B/C/E integration is being
prepared in isolation. Earlier Capture UI receipts do not qualify installation,
owner UX, GPU cost, C live routing or real speaker accuracy. See [Batch B acceptance](docs/batch-b-owner-acceptance.md).

Capture Audio is available before recording and uses one microphone selector;
the selected microphone and source mute/gain controls use gold selection styling.
Pause releases the microphone. Mute does not. Bluetooth microphones keep it held
for now. The indicator may light briefly during an input switch while paused.
After a Resume with nothing playing, the recording uses the plain microphone
until system audio starts, as it does after a quiet Start.
Start waits for acknowledged app preferences; pending or unknown choices remain
visible rather than being discarded by a new recording. An empty **Only selected**
list deliberately excludes system audio and is presented as microphone-only.
Snapshots carry `app_routing_available`, true only with the host routing gate
open, an app inventory provider and a macOS 26+ host (bundle routing). When the
gate is open on such a host, the recorder installs the production app inventory
when its runtime binds (observers only, no query); the list itself is refreshed
inside an idle `capture_snapshot` or `capture_inventory` command when the cache is
not available, and observer callbacks only invalidate it. When it is false, Audio offers All alone; a
saved Only/Except (which would only fence system audio off) shows MIC ONLY with
a one-click **Use all apps**. The saved preference file is never rewritten
without that click.
Connection shows audio settings loading while the ordered metadata reader works.
Its first busy or timed-out read gets one bounded retry; invalid or stale replies
cannot enable Start, and persistent failure remains visible.
App choices require the peer's `capture_snapshot` and
`capture_preferences_update` capabilities. Optional `capture_routing_details_v1`
adds the integer `routing_details_version=1` request for verified applied details;
it does not gate choosing saved intent. Older peers retain gain, mute and device
controls and receive the legacy unsupported routing projection.
A saved Mic-people preference can bias microphone speaker
labels only for high-profile ties within 1e-6; it does not force an input device or
add names to Participants. Invalid saved names are filtered when preferences are
read or saved. Without a matching profile, speakers remain anonymous.
A manually chosen mic participant list, an unscoped list, or an explicit empty list
overrides the mic preference for that recording. A system-only list leaves the mic
preference independent; open-set Mic detections retain their identity in the
speaker journal while the System side remains rostered.

**App-audio routing remains guarded source preparation.** The macOS 26+ path
uses exact bundle identities and one existing mic-clocked tap/aggregate. Older
systems do not substitute PIDs for bundle routing. The picker retains missing
selections, unknown activity and unavailable rows; saved intent, pending edits
and runtime-applied selection remain distinct. Applied publication requires
current owner/readback, matching preference/inventory/capture revisions, an
admitted writer epoch and its actual archive-write acknowledgement. Synthetic
fixtures and decoded values cannot activate production routing.

The owner's same-tap qualification comes only from
`scarecrow/tap_route_qualification.py` (REAL-ROUTE M2). With the host gate open it
makes read-only HAL queries to confirm the tap is this process's own mic+tap
aggregate, holding exactly the mic sub-device and that tap, still carrying the
global empty-exclude description; with the gate closed it makes no HAL read at
all. The route and its candidate id are cleared on every tap or aggregate
teardown, rebuild, segment rotation, AEC recovery tier, stop and close, before any
new handle is bound. After a device-switch rebuild nothing qualifies the new tap
until the routing binding is re-bound to it. Rotation and an AEC tier-1 restart
keep the tap, so it re-qualifies when it reads back exactly the filter the last
reconcile verified; the receipt is dropped and system audio stays fenced until the
next reconcile re-verifies and re-admits it (owner decision (a)).

The picker shows one row per top-level app (REAL-ROUTE M5). The grouping is
derived, not listed: `scarecrow/app_bundle_resolver.py` maps each audio process's
executable path (libproc) to the outermost `.app` that contains it and reads that
bundle's `Info.plist` for the row's bundle id and name, so a helper inside
`Foo.app/Contents/...` folds into the Foo row. The saved selection stays the
top-level id; `AudioAppInventory.routing_bundle_ids` expands it at reconcile time to
that id plus every helper bundle id observed inside the bundle, and the tap readback
compares the whole set. The wire publishes the pick, not the expansion
(`selection_from_routing`), and shows a partial readback as raw ids rather than as
the app applied. A process that does not resolve (no path, no `.app`, unreadable
plist) stays its own exact-identifier row. Any process in Scarecrow's own bundle
makes the whole row unselectable. Each snapshot read (the Audio popover's Refresh
button, a control change, a reconnect) re-checks the inventory, idle or recording in
any mode, at most once every two seconds; an activity-only change never re-applies
routing. The popover words activity as "at last check" and says it updates when you
press Refresh; it never claims live activity. The status line reads applied,
updating, or failed (system audio off), and one line notes that playback left out of
system audio may echo into the microphone. The M6 owner run verifies grouping on
real Chrome, Zoom and Meet; until then browser and conferencing helpers are
unobserved.

`ROUTING_HOST_GATE_OPEN` remains false. Fresh **All** capture retains the existing
unfiltered/AEC path without requiring app inventory or filter qualification. A
failed include/exclude operation fences system delivery instead of silently
switching to All. While the gate is closed the recorder refuses to save a new
Only/Except filter; gain edits and All remain accepted, and an existing saved
filter is reported, never rewritten. Returning from an attempted filter to All requires admitted
same-tap restoration/readback; failed restoration retains that fence. This is the
rollback path, not permission to flip the global gate. Filtering changes the AEC
reference: unselected/own playback can receive less echo cancellation, and direct
system filtering does not prevent acoustic microphone pickup. Existing raw-mic
fallback retains its own source provenance when the selected reference is not
ready; it is not proof of full-playback AEC.

Batch B's raw-archive input uses `archive_spans.json` and the durable
`archive_turn_spans.jsonl` turn/source-digest journal. Canonical stems remain
`audio`, `audio_segN`, `audio_sys` and `audio_sys_segN`. Half-open offsets address
actual writer-acknowledged archived frames in their recorded rate/layout and
clock context, never elapsed-time estimates or cleaned-AEC coordinates. Policy
changes start a fresh context in the same system asset without sys-only segment
rotation. A partial archive acknowledgement may retain usable frame positions
without wall time; missing positions remain unknown. Newer recordings stamp each
raw mic and system callback on the shared `time.monotonic_ns()` clock and record
each completed asset's frame-to-host-time anchors in `archive_alignment.json`
(see `docs/turn-audio-map.md`, Host-clock alignment). Stale contexts, write/close
failures and incomplete assets remain unavailable; placeholders do not invent
usable audio. B must resolve the registry and exact source map before extraction;
legacy assets without producer metadata remain unknown. Conversion cannot turn
an unverified derivative into the canonical raw asset or clear failure markers.

Raw microphone WAV files preserve unboosted PCM before `MIC_GAIN * MIC_CALL_MODE_GAIN`,
ensuring lossless replay of original device levels while live transcription receives
boosted audio. Callback-captured effective gain is recorded in a separate optional
sidecar (`capture_gain.json`, schema `scarecrow.capture_gain.v1`), bound to exact archive
registry asset identities and writer-confirmed frames. Eligible downstream consumers
(gap-fill re-transcription in `scarecrow/gap_fill_job.py` via `cut_turn_pcm(..., apply_gain=True)`
and microphone diarization preparation in `scarecrow/diarizer/diar_pipeline.py`) apply
this gain correction exactly once before resampling. Replay and playback retain raw
unboosted semantics by default (`apply_gain=False`). System audio and echo-cancelled
support assets are never boosted. Legacy recordings lacking gain metadata remain
unknown and unboosted without inferring unity or current config; invalid or
mismatched metadata fails closed.

When AEC is active and the aggregate input rate is an exact integer multiple of
16 kHz, the recording also keeps a typed `aec_near_input` support asset: the
detached mono 16 kHz near signal after deterministic resampling and before APM.
Successful cleaned frames map through their individual support-writer tickets
and acknowledged offsets, with validated callback provenance. A bounded sidecar
records callback extents, epochs, mute, carry, queue drops and terminal residuals.
Recorded DSP queue drops retain those successful mappings; the missing resampled
output count stays unknown. Provenance-ledger queue overflow or missing callback
provenance invalidates support, as do writer, digest, registry or close failures.
Unsupported fractional rates leave AEC turns unlocated. This support asset is
separate from the raw Mic source and Mixed playback channels; incomplete support
does not disqualify an otherwise qualified raw Mic/System pair. These software
contracts do not establish physical hardware qualification.

`scarecrow/turn_audio_map.py` reads those files back as a replay input: every
transcript turn and every `stt_gaps.json` dropped interval as exact sample ranges
per segment asset, with unplaced extents kept explicit. Schema, loss classes and
limits (AEC mic turns require the qualified pre-APM support asset, exact writer
ticket and provenance ledger): [docs/turn-audio-map.md](docs/turn-audio-map.md).
`scripts/roster_replay_gate.py` runs the roster attribution replay on that map.
After Stop, `scarecrow/gap_fill_job.py` re-transcribes those dropped intervals
from the WAV (bounded, never failing processing) into the separate
`stt_gap_fills.jsonl` sidecar; text exports show the result marked
`[recovered]`, and `transcript.jsonl` is never rewritten:
[docs/stt-gap-fills.md](docs/stt-gap-fills.md).

The Mac recording detail view shows these intervals in a separate read-only
“Recovered after Stop” section. Document pages carry bounded recovered rows and
one sidecar identity that the native reader checks across pages. Markdown, text
and JSON export identity and receipts bind the recovered projection to the same
sidecar byte snapshot used to render it. Readable malformed or stale bytes keep
their SHA-256 but yield no recovered rows; an absent file has a null digest, and
unsafe, oversized or unstable files are unavailable with no digest or rows.
Recovered text does not become a canonical transcript edit or affect subtitles.

The C4 preparation receipt under `.logs/imp-c/C4-1-preparation-receipt.json`
records affected Python checks and 31 targeted headless Swift methods, including
focused repairs; these are synthetic/source checks. C4 adds no registered test
files; the runner retains 345 unique entries. The planned integrated registration
delta, full Python/Mac headless gates and A/B/E source-overlap reconciliation are
root closeout requirements, not results inferred from those focused checks.
C2.3's attended include/exclude, self playback, helper/conferencing identities,
relaunch, same-tap and acoustic checks remain pending, as do C3/C4 acceptance,
full integrated qualification, merge/shipment, installation and owner acceptance.
No live filtering, permission or hardware result follows from the synthetic UI
journey or readback/restoration configuration alone.

Choose a summary focus of **General**, **Class** or **Work** for a recording;
Settings can save a default for future recordings. While idle, the Context control
can set the next recording's type. Name, Context and Participants can be saved
before Record. They stay in memory for the next call until Scarecrow quits, and
a failed start keeps them for retry. Task and Notes require an active or paused
recording. Once recording starts, its type stays fixed
through live summary passes and final corrections.

Live summary overviews and key points show the content without redundant speaker-label prefixes or headings. Names that are part of the content, quoted authorship, task owners and stored speaker IDs remain intact. Other summary sections keep speaker attribution separately from their wording: adjacent items with the same attribution share one label unless a time marker separates them. Capture controls try complete action labels against the available width before using compact menus or moving actions to another row.

Display punctuation operates on closed transcript windows instead of resubmitting a growing prefix. It seals the unchanged trailing window after six seconds of quiet. Source transcript text remains unchanged. A missed update triggers up to three sequential snapshot requests. Snapshot admission resolves the capture owner’s active session to its library recording name before taking the ordinary file guard. The handler still rejects a caller naming another session. If recovery finishes without restoring the cache, the notice says punctuation is unavailable rather than continuing to claim it is refreshing. A later valid snapshot can still restore formatting.

Live summary overview and key-point publication hides known speaker labels before a capitalized sentence, including an unmarked name followed by whitespace. This is the same display heuristic used for whitespace-separated speaker markers. It is not semantic sentence parsing. Quoted bodies, possessives, lowercase named subjects and action owners keep attribution. Canonical stored summary text remains intact.

Every reachable Mac action now uses the app's own warm action-button treatment,
including artifact sharing, recorder recovery, audio controls, processing
decisions, and annotation save/delete actions. Nonzero stack and grid spacing
comes from `ScarecrowDesign.Spacing`. Only named transcript/meter geometry keeps
finer values. The live-transcript heading uses primary label typography instead
of muted monospaced caption text.

On Mac the destination list is a sidebar whose divider drags: release it below
150 points and it snaps to a 64-point icon-only rail, in the manner of Signal
or Messages, and anywhere above that it rests at the dragged width up to 220.
The width persists across launches alongside the show/hide preference, and at
rail width each destination keeps its title as a tooltip and as its
accessibility label. The Recording menu carries Start Recording (Command-R),
Pause or Resume Recording (Shift-Command-P) and Stop and Process (Shift-Command-S).
VoiceOver announces each recording state change and recorder error, and the
sidebar animation honors Reduce Motion. Recording reveals a responsive second row of audio controls.
Processing substitutes its Skip and Discard actions. The processing steps are
open while work runs, collapse while a speaker or summary decision waits, and
reopen once it is answered. The status row
keeps an activity indicator and the current step's elapsed time visible after
speaker confirmation and between processing stages. Reduce Motion uses a still
activity symbol. The transcript begins
immediately below with no bottom control band. Settings keeps one persistent
task selector beside the active pane on a wide window and above it on a narrow
window. The Appearance card uses San
Francisco text with Standard (100%), Large (120%, the default), or Extra Large
(140%) and applies that choice to Capture, Recordings, Settings,
sheets, cards, and controls. The selector stays outside the page's scroll view,
wraps its labels at narrow widths and large text, and keeps each task at the
same reading width. Recording metadata and voice-name editors retain
unsaved input when a save fails, so the error can be corrected and retried. Recordings expose a
durable catalog and retry state. Nearby transfer uses authenticated paired-peer
Bonjour with peer-to-peer links, exact durable receipts before purge and relaunch
cleanup. Live delivery is nearby-only: there is no cloud fallback.
The Mac bridge reports heartbeat liveness and a
single degraded surface. The echo-cancellation startup warning waits for system
audio frames and a full warm-up interval. An idle system tap with working raw
microphone capture does not itself produce an AEC warning. Established AEC
stream stalls and raw capture/archive failures retain their existing warnings.
Recorder notices use typed semantic kinds and
allowlisted command error codes for behavior; display wording is presentation.
Restart status includes the current attempt and the configured maximum. Unknown
diagnostic kinds receive generic unavailable copy, and undo-capacity refusal uses
`nonundoable_acknowledgement_required` to request explicit acknowledgement.
Shared native UI tokens use scalable semantic roles
and the approved charcoal scheme: backgrounds, surfaces and borders use
charcoal neutrals with warm neutral text. The gold action accent is unchanged;
the coral recording accent keeps its role with a slight lightening to `#db7059`
for 4.732:1 contrast on the surface. iOS uses the same shared dark semantic
tokens (background `#17191c`, surface `#232529`, neutral text and borders,
gold actions and coral recording) instead of local brown color literals. The
dark UI stripe uses the same `#17191c` field. The Mac and iOS launcher icons use
a charcoal `#17191c` field. They preserve the textured
tan hat, wheat, collar and stake artwork; flat UI-mark guidance remains unchanged.

Approved Mac motifs identify running compression (save), diarization (search),
summary generation and review (verify) in the Process panel; unassigned steps
retain their existing indicators. Preview loading uses wheat growth, while
annotation and voice work use the compact motif. Library refresh/search and
summary-request verification use their assigned marks. Reduce Motion and inactive
states show still frames. Sidebar marks, recorder connection loading and summary
regeneration motifs are not wired in this phase.

Closing the Mac window leaves the recorder running. Clicking the Dock icon
reopens the window; quitting while recording, paused, or processing asks for
confirmation so Cancel keeps the session active.

Native Stop acknowledges only after capture assets are durably closed, then
keeps the runtime in `processing` while an owned worker runs the same ordered
compression, diarization, speaker review, summary/task review, and HTML/PDF
pipeline retained from the former recorder. Speaker, summary, and task choices are typed bridge
requests, not terminal/editor prompts. Unresolved requests are journaled in the
session. A fresh bridge process starts without a bound session and replays nothing
at launch. Explicit native Recover binds the selected session and replays only
that session's pending requests to the issuing live connection. A same-process
reconnect can replay unresolved requests from the currently bound session with
their original IDs. They retain `.active` protection until resolution or explicit
archive. Successful audio compaction emits `recording_audio_repaired` with only
`recording_address`, so the Mac library can reload that recording’s audio inventory.
`pipeline_finished` is a
separate event from the Stop response. A versioned `.native-pipeline.json`
records completed post-processing steps. On bridge relaunch, Scarecrow stays
idle and does not adopt a session or replay its durable decision journal. Explicit
Recover for the selected Recordings row resumes only when its marker and either
the absence of a checkpoint or an exact recognized version-2 pre-step-admission
checkpoint qualify; malformed, ambiguous and unsupported recovery candidates
fail closed, and already-completed destructive steps are not repeated.

After Stop, equivalent retries reuse its result even with a new operation ID.
Discard returns `INVALID_STATE` without closing capture a second time. Shutdown
receives its own response and closes the runtime. Once it finishes, only another
Shutdown can reuse that result.

After Stop, Capture keeps the speaker transcript visible, including while it
resynchronizes; notes use the same elapsed-time labels as speaker turns. Process
shows an ordered step list with each step's state, position (i of n), elapsed
time and a plain error if it fails. The running step animates beside a small
swaying scarecrow mark. Reduce Motion keeps the indicators and mark still.
Speaker edits are disabled while the recording processes, with a visible reason.
Process steps float over the transcript without moving its frame. Queued step
updates retain the latest state for each step, so later states survive queue
pressure. The process panel yields during interactive summary review or while a
timed-out review is still processing. The old live-summary pane is hidden during
review so it does not duplicate the final summary. After a run ends, a failed
step remains visible; if all steps completed or skipped, the panel hides.

While that native worker is active, the Mac Capture rail keeps **Skip
Processing** and **Discard Recording** available through compression,
diarization, summarization, and every speaker/summary/task decision. Skip ends
the remaining pipeline at the next safe stage boundary while preserving audio,
transcript, and any artifacts already produced. Discard waits for the current
writer to unwind, then moves the whole session into `.discarded`. Both intents
are persisted before acknowledgement so a bridge relaunch completes the same
choice instead of reopening review.

Recording-time behavior uses the native owner. The headless owner rotates audio
files on the same `SEGMENT_DURATION_SECONDS` boundary (boundary drain, bounded
flush wait, replacement recorders through the shared `capture` seams, a
`segment_boundary` event, and an `event`-lane `segment N (Mm)` transcript
line) without rebuilding AEC. `stop_without_summary` (capability `quick_stop`)
closes capture exactly like `stop`, then runs compression only and finishes
with `summary_skipped: true`; the checkpoint records `skip_summary` for
provenance, and a recovered pipeline always resumes into the summary steps.
`task` and `context` accept empty text as bare moment flags; `name`, `note`,
and `speaker` still reject it. Meter events carry a running `word_count`, and
`stop` appends the retained `session_metrics` event immediately before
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

When no recording is active, the Context control can select the next
recording's type; other annotation utilities show a `Start a recording` alert
and keep their editors closed. Context notes and other annotation writes require
an active or paused recording. Entering processing closes an open editor.

Each Recordings row leads with the session's own date and time; the canonical
folder name stays below it in muted monospace, because that name is the session
key recovery takes and the name the folder carries in Finder. Artifact links
open as accent chips rather than system-blue links, and the list uses a tighter
card inset than the capture surface so a long catalog stays scannable. Mac
Settings shares one label column across its detail rows, and every control on
it -- including the text-size choice -- uses the app's own button treatment
rather than the macOS accent. Re-pair and Forget iPhone ask before removing the
saved pairing; Cancel leaves it unchanged. Audio controls show microphone
permission alongside level-meter guidance; app-routing selectors are omitted
while app filtering and source timing are unsupported.

The Mac Recordings catalog opens saved Transcript and Summary artifacts inside
the app with bounded loading and visible failure state. Saved summaries are
displayed with native Markdown formatting and an always-visible Done control;
the active post-processing review puts the summary and tasks on one page.
Edit changes the summary or task wording, owner chips choose task owners, and
individual rows can be removed. **No tasks** clears every row; **Accept** saves
the page's summary and remaining tasks. Row edits and removals save directly
without asking the model to revise them. One **Corrections** box and **Apply
Corrections** revise the summary and tasks together, then show another review
round. A correction that only says no tasks are wanted ("No tasks needed",
"remove all tasks") clears every row without asking the model. Apply or clear
typed corrections before Accept becomes available.
Task name spellings are reconciled with Participants, notes and the summary;
the page lists spelling changes and leaves ambiguous or unknown names alone.
A failed correction shows a warning above Corrections and keeps the prior
summary, tasks and your draft available.

If review times out, Process finishes with the generated summary and tasks
kept. The app shows "Review timed out. The generated summary and tasks were
kept." A fresh recovery or reprocessing run clears that prior timeout state so
its current processing steps can be shown. Process completion leaves the app
in its current destination and refreshes the Recordings catalog; it does not
open the library automatically. Choose the finished recording in Recordings to
open its saved Summary. A review timeout does not change that navigation.
This is local functional evidence only; signed physical-device,
installation, transfer, and publication acceptance remain separate gates.

The signed physical-device acceptance remains open for both clients, including
screen-by-screen visual/accessibility review, reconnect/degraded states, and a
direct package larger than 1 MiB. Signing,
entitlements, Production, TestFlight, and physical-device acceptance remain
separate owner gates. The approved field-hat mark now supplies the iPhone light,
dark, and tinted icons, the complete Mac icon matrix, and the in-app brand mark.
Editable masters and usage rules live in [`design/brand/`](design/brand/).

Each capture creates a sibling `.wav.incomplete` marker before audio starts. The marker remains through interruption, route change, suspension, or crash, and is cleared only after the worker flushes, patches, synchronizes, and closes the WAV. Recovery offers explicit resume, finalize, or discard. No reader may consume an artifact while its marker exists.

Capture groups consecutive turns from the same speaker and source into one
paragraph. The speaker control exposes each original turn for edits and rejoin.
Transcript and live notes hold your reading position when you scroll up. The
Follow footer stays outside the scrolling transcript; activating it returns to
the newest rows.
The live-summary header shows preparation, generation or yielding to transcription
and speaker detection, its reason and active elapsed time. Progress survives
reconnect without replacing prior notes or changing their update time. Live
notes include only material facts, decisions, commitments and unresolved questions.
Annotation toolbar buttons choose the category. Return saves a nonempty draft and
closes after success. Shift-Return inserts a newline. Failed saves retain the draft.

If the native recorder reconnects after a live worker disappears, the live
transcript and drafts remain on screen with an interruption notice instead of
being cleared by the replacement worker's initial idle state. The Recordings
catalog shows a dead-owner local-capture marker with no phase as **Interrupted
during recording**. Its Review Recovery action creates a minimal pipeline
checkpoint only when every WAV is structurally readable, contiguous, and has
no `.incomplete` or `.partial` sentinel. Otherwise the row remains visible and
is labeled manual recovery required. A marker still owned by
a live process is shown as Active or Processing with no mutation or recovery action.

Every native `xcodebuild` invocation must include
`-project native/ScarecrowMVP.xcodeproj` and an explicit `-derivedDataPath`
inside an explicit project-owned or temporary root, including ad-hoc
invocations typed at a shell. The Mac deployment wrapper uses the shared
app-only `ScarecrowMac` scheme and sets `CONFIGURATION_BUILD_DIR` to its
temporary candidate root while `.build/native-ui-derived-data` persists for reuse. Shared, iOS and normal Mac gates use the existing exclusive Apple UI test lock to serialize cache access. Shared, iOS and Mac runtime products are staged under `$TMPDIR`; transient products and each gate invocation's explicit XCTest result bundle are removed on success, failure, timeout or signal, while the existing DerivedData cache survives. `tests/test_xcodebuild_derived_data_policy.py`
rejects scripted invocations that omit the derived-data flag.

Use a stable Apple development signing identity, diagnose permission prompts by the responsible process, and stage temporary executables outside the repository. Reuse one project-local build cache per worktree, stage owned Shared, iOS and Mac runtime products under `$TMPDIR`, and clean transient products on every exit. Keep the existing signed identity of each requesting app, helper, or test host; do not use TCC resets or blanket Full Disk Access as default test fixes.

The native iOS gate reuses the shared **iPhone 18 Pro** on the newest standard
iOS 27.x simulator runtime. The exclusive Apple test lock serializes access.
The gate boots the shared simulator from Shutdown and shuts it down after the run.
If it is unavailable or already booted, the gate reports that condition.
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

The installer never stops a recording. Before it quits the app, and again
before any TERM or KILL, `scripts/active_recordings.py` checks every recordings
root (the app's environment override, its saved library folder and
`~/recordings`) for a live `.active` marker. A live recording or post-processing
run, or a scan that cannot prove the roots idle, makes the installer refuse
without stopping or replacing anything; stop the recording and rerun. A session
awaiting a decision does not block, because it survives relaunch. An app that
does not quit within 5 seconds is usually asking to confirm, so the installer
refuses rather than signalling it; `--force-stop` allows TERM and KILL for a hung
app, still re-checking for a recording before each signal.

The app's `ScarecrowBridgeLauncher` names a per-user shim,
`~/Library/Application Support/Scarecrow/Launcher/native-bridge-launch`, rather
than this checkout. The installer rewrites that owner-only shim to exec the
checkout's `scripts/native_bridge_launch.sh`, so after moving the checkout a
reinstall is enough; no rebuild or re-signing.

Debug builds sign with the team requirement in
`native/ScarecrowMac-designated.req` (team `4CJ49V6QHW`, any Apple Development
certificate), and macOS stores privacy grants against that requirement, so
Documents and microphone access survive rebuilds and certificate renewal. The
installer refuses a candidate that is not identity-signed (an ad-hoc cdhash
requirement would lose every grant on the next build). The native gate's Mac
test host shares the app's bundle ID and reads fixtures from the checkout, so it
is team-signed too. The other test schemes stay unsigned. Xcode applies the
app's signing flags to the embedded `ScarecrowShared.framework` as well, so the
requirement names both identifiers. Otherwise the installer's
`codesign --verify --deep --strict` rejects the candidate.

Versions are checked together by `scripts/check_versions.py`: `pyproject.toml`
and `scarecrow.__version__` agree, both Mac configurations share one
`MARKETING_VERSION`, the package version is released in CHANGELOG or prepared in
`[Unreleased]`, and the CHANGELOG names the Mac version. The build seals the
package version into the app as `ScarecrowRuntimeVersion`, and the installer
refuses a candidate built for a different runtime than its checkout. The Mac
and package version numbers stay separate.

For normal local development, build, replace the canonical app, normalize
LaunchServices, and open the installed copy in one command:

```bash
scripts/build_install_mac_app.sh
```

It runs the version and recording checks before the build, so an active
recording or untied versions fail in seconds rather than after compiling.

**Keep `/Applications` current.** `/Applications/ScarecrowMac.app` is the only copy to launch or bind to. To use a change, reinstall with `scripts/build_install_mac_app.sh`. Never copy a build there by hand. Xcode, worktree and agent-clone builds leave extra `ScarecrowMac.app` copies in `~/Library/Developer/Xcode/DerivedData` and `build/`, and LaunchServices may open one of those instead. After a delivery:

1. Delete DerivedData folders whose `info.plist` `WorkspacePath` no longer exists (removed worktrees and agent clones). Keep the canonical checkout's own cache.
2. Unregister (`lsregister -u <path>`) and delete any other `ScarecrowMac.app` copy outside `/Applications`, including the Debug product in the kept cache.
3. Check: `mdfind "kMDItemCFBundleIdentifier == 'com.zerodelta.scarecrow.mac'"` lists only `/Applications/ScarecrowMac.app`.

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
cannot swallow the line explaining it. The Mac app lowers that flush level to
`info` and flushes again in `applicationWillTerminate`, so a stuck Start or a
quit leaves its lifecycle lines on disk.

`ScarecrowLog` is deliberately neither an actor nor `@MainActor`: it is called
from the audio drain queue, the outbox actor, and the main actor, and an
isolated logger would force an `await` at every call site. Nothing logs from
AVFAudio's realtime thread: that path only bumps `ScarecrowTapCounters`, and
the drain queue turns them into lines every ~5 s and at session end.

Retrieve the file from a Development-signed build (`get-task-allow` is what
exposes the container):

```bash
scripts/pull_device_log.sh                 # single connected device -> .logs/device/
scripts/pull_device_log.sh <udid> <dest>
```

The script prints every `WARN`/`ERROR` line after copying. A capture that
records no audio shows up there as a `session end delivered=... accepted=0`
line naming the specific rejection (`frames_exceed_capacity`, `queue_full`,
`no_channel_data`, and so on) rather than as a silent, well-formed WAV.

### AEC echo-cancellation efficacy analysis

The `SCARECROW_AEC_CAPTURE_CORPUS` flag plus `scripts/efficacy_hallucination_corpus.py` measure how often the speech model hallucinates filler tokens (`mm`/`mmhmm`/`mhm`) on post-AEC near-silence, the audio the live pipeline must avoid transcribing.

1. **Harvest** (owner hardware): run labeled sessions with capture on (
   `SCARECROW_AEC_CAPTURE_CORPUS=true .venv/bin/python -m scarecrow --debug`), which writes one post-AEC `.wav` per session to `.logs/aec-corpus/`. Then hand-label each clip in `.logs/aec-corpus/labels.json` as `EXPECTED_SILENCE` (no near-end speech; any transcript is a hallucination) or `EXPECTED_SPEECH`.
2. **Analyze** (opt-in, real speech daemon, not in the hermetic gate, mirrors `benchmarks/`):
   - `--mode a` (default): raw propensity. Replays each clip through `scripts/corpus_replay.py`'s `CorpusReplayMic` (a real `ChunkBuffer` fed at the live 150 ms VAD-poll cadence) and decodes every drained buffer **ungated** via the daemon. Counts non-empty transcripts on `EXPECTED_SILENCE` clips.
   - `--mode b [--streak S | --sweep]`: replays through the **real** `BatchCoordinator` VAD gate (`_soft_drain_mic`) so only submissions that survive the speech-ratio + `VAD_LOW_FLOOR_STREAK` gate are counted: the A/B for tuning the streak knob (`SCARECROW_VAD_LOW_FLOOR_STREAK`). At streak 1 (passthrough) mode (b) reproduces mode (a) exactly, confirming the replay seam is faithful.

The corpus-schema check refuses a degenerate corpus (zero clips, or a single label) before counting. The hermetic tests for the seam, schema check, and streak override are in the default gate; the analysis script itself is not (it loads the real model).

### Log-based diagnostic analyzers

Two read-only scripts triage archived `.logs/scarecrow.log*`/`transcript.jsonl` data without touching hardware, each with hermetic parser tests in the default gate:

- `scripts/analyze_aec_warmup.py [logs...] [--reason cold_start]`: pairs each `watchdog tag=aec event=start` with the earliest liveness evidence that follows (the watchdog's `alive_flip` or the finer-grained `STT mic source -> aec` line) to measure AEC warm-up duration, split out by reason (cold start, tier-1 restart, device switch, …).
- `scripts/analyze_device_switch.py <session_dir> [--latest] [--window N]`: reads a session's `transcript.jsonl` `device_switch_gap` events and flags filler-only mic entries and mic/sys word-overlap near each switch; reports measurements, not verdicts.

Pre-commit hooks run ruff (lint + format) and vulture automatically.

When fixing bugs, add a bug entry under the current date in the local-only
`HISTORY.md` (either `### [BUG-<slug>]` or `### [bug] <description>`) and add or
extend the matching regression test in the same change.

### Commit discipline

Changes that affect **observable behavior** (audio quality, native rendering, hardware/device interaction) are not committed until they have been validated in a live `--debug` hardware session. Hermetic (non-observable) changes commit once the test suite is green. Roadmap and future work live in the maintainer's local `TASKS.md` (gitignored), never in scattered notes or memory files.

### Milestone verification

Screen-seizing verification (XCUITest, real-HID UI automation, screen capture,
and any receipt that proves such a run happened) runs only at a major
milestone: before a release, before an owner-qualification install, or for a
walkthrough. It never runs per phase, commit, or push (**INV-12**). Day-to-day
work and phase gates use the headless equivalents: the Python suite, the
model/contract tests, and the native unit/render lanes
(`native_mvp_gate.py shared|ios|mac|companion`). At the milestone, run the
small XCUI suite (launch, quit, one or two end-to-end journeys):

```bash
.venv/bin/python scripts/native_mvp_gate.py mac-ui
```

See [Native Mac checks and milestone UI gate](#native-mac-checks-and-milestone-ui-gate)
for its lock and signing requirements.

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
- File size follows that shared per-file policy; tests add no aggregate, capability-group or function line-count budgets.
- state-file paths come only from `scarecrow/session_layout.py` (Swift: `ScarecrowSessionLayout`); `scripts/check_session_layout.py` enforces it
- validate `HISTORY.md` bug entries when that local-only file is present
- run the local sensitive-content provenance/path gate on staged files at commit time
- run `ruff` and `vulture` on pre-commit
- run the sensitive-content provenance/path gate across every commit and path in the push range
- run the full Python suite and only the native lanes selected by changed paths on pre-push
- run every pre-push leg even after a test failure and report all failed legs together; only environment, preflight, cleanup and signal failures stop early

Both hooks are headless and never require a screen-seizing run or its receipt;
those belong to [milestone verification](#milestone-verification). The native
pre-push lanes run unit/render bundles only; rerun a single lane with
`.venv/bin/python scripts/native_mvp_gate.py <shared|ios|mac|companion>`.
`tests/test_hooks_headless_contract.py` pins this.

The sensitive-content gate is a local provenance and path-enforcement check. It
does not decode audio or semantically determine whether a recording contains
PII; secret scanning and human review remain separate responsibilities.

### Known dependency advisories

`diskcache` 5.6.3 (`PYSEC-2026-2447` / `GHSA-w8v5-vhqr-4h9v`, unsafe pickle
loading with no fixed upstream release) arrives transitively in `uv.lock` via
`llama-cpp-python` (`llama_cpp/llama.py` imports `llama_cache`). It is unused
because Scarecrow uses `llama_cpp.Llama` and `LlamaGrammar` only and never
enables the prompt cache, so no cache file is ever written or read.
`tests/test_llama_cache_guard.py` scans `scarecrow/` and fails if prompt-cache
APIs or `diskcache` are referenced.

## Troubleshooting

### Model download failures / offline mode

Scarecrow's Python processes run with `HF_HUB_OFFLINE=1` to avoid network stalls (`scarecrow/runtime.py`). This applies to the local summarizer and diarizer models, which must already be cached locally. The speech daemon manages its own Parakeet model separately. If you see a local model-not-found error:

1. Check the Models view in Mac Settings for the missing model.
2. Place the file in the standard local-models directory (see the GGUF backend above) or in `~/.cache/huggingface/hub/`.

Running `scarecrow` with no arguments downloads nothing: the retired recorder entry point exits before any model setup.

### Microphone permission errors (macOS)

Recording runs in the native Mac app, so the microphone permission belongs to Scarecrow, not to Terminal or iTerm2. If the mic fails to open, the app shows "Microphone access is off. Allow Scarecrow in System Settings." Open **System Settings > Privacy & Security > Microphone** and enable Scarecrow.

### Debug logs

Detailed error output is written to `.logs/scarecrow.log`. Check this file if Scarecrow exits unexpectedly or transcription stops producing output. On first migration from the legacy `~/.cache/scarecrow/debug.log*` location, the full rotation is copied into `.logs/` and every source is left in place.

The Mac app runs its Python half as a separate bridge process whose stderr the app discards, so it writes its own logs: `.logs/scarecrow-bridge.log` (the worker, which owns capture) and `.logs/scarecrow-bridge-supervisor.log`. They are separate files because two rotating handlers on one path race on rotation. WARNING and above are always recorded, plus INFO from the `scarecrow.native_bridge` and `scarecrow.native_runtime` loggers so the bridge lifecycle is on file; set `SCARECROW_DEBUG=1` in the app's environment (or pass `--debug` when running the bridge directly) to add the verbose watchdog lines (a GUI launch has no command line of its own, so the environment variable is the only channel). `SCARECROW_DEBUG=1 ./scripts/build_install_mac_app.sh` forwards it to the launch, so an attended debug session still starts the app the way a Dock click does.

Every bridge line uses the Mac app's format: a UTC ISO-8601 millisecond stamp, a level token, the process tag (`[worker:<pid>]` or `[supervisor:<pid>]`), the logger name and the message. Outside debug, repeated "Slow …" warnings pass once per minute per message template, and each line kept ends `[sampled suppressed=N]` so `scripts/analyze_capture_quality.py` reports its counts as sampled. A debug bridge log keeps every line. `uv run python scripts/logs.py` merges the Mac app log and both bridge logs (with their rotations) into one UTC timeline; `--since 30m`, `--level WARN` and `--source app|bridge|supervisor` narrow it, and legacy local-time bridge lines are converted so they sort with the rest. Successful call-mode microphone compensation reports “Microphone adjusted for call” as informational status, without a warning or active incident. Actual silence and drop warnings remain actionable. While a recording runs, the capture monitor replaces `.logs/capture_health.json` every 5 seconds with the mic device UID, window peak levels, mute and gain state, call-mode compensation and active alerts. `uv run python scripts/capture_status.py` prints it with the last transcript lines (read-only; exit 0 recording, 2 not recording, 1 unreadable). In the app, **Help > Show Logs in Finder** reveals both log folders and **Help > Copy Diagnostics** copies the app version, macOS version, recorder connection and state, the recorder problem in one plain sentence, and microphone access. It never includes paths, raw error text or recording content.

Slow capture diagnostics in those logs identify the source and duration of buffering before STT submission, FIFO queue wait, inference, result callback/delivery, and each Pause resource stop. With debug logging enabled, `mic_vad_drain` records content-free adjusted-energy and silence-run measurements for each mic drain. For the plain microphone, `mic_silence_drain` also records the threshold, whether silence or the time limit ended the batch, and seconds from the first callback at or above that threshold to the completed batch. Missing timing appears as `unknown`. The Mac log records `transcript_delivery` ages at bridge receipt, model apply, and SwiftUI observation, plus bounded refused-command codes. Active lifecycle leases that hold VAD polling are rate-limited. These records contain timing plus numeric, content-free VAD measurements, not transcript text or audio.

## Architecture

```
scarecrow/
  __main__.py           # maintenance reprocess/speakers CLI; default exits before capture setup
  _coreaudio.py         # low-level CoreAudio/CoreFoundation ctypes helpers (process tap, device config)
  _pdf_render_worker.py # subprocess worker for WeasyPrint PDF render (timeout + resource isolation)
  aec_capture.py        # signal-level AEC: mic+tap aggregate + WebRTC AEC3 echo cancellation
  atomic_io.py          # shared durable atomic writes (same-dir temp, F_FULLFSYNC, os.replace, directory fsync)
  audio_tap.py          # macOS Process Tap API — system audio capture + mic+tap AEC aggregate
  audio_util.py         # shared audio finalize (resample) + ChunkBuffer VAD-drain buffer
  batch_policy.py       # VAD windows, speech gates, and circuit-breaker policy
  batch_jobs.py         # single-worker executor, FIFO futures, result/loss ordering
  batching.py           # narrow BatchCoordinator construction facade
  capture.py            # retained shared recorder construction/rotation compatibility facade
  config.py             # constants and default configuration (VAD, summarizer, session settings)
  devices/              # shared device identity, input switching and recorder refresh
  diarizer.py           # post-session speaker diarization via pyannote-audio; label_events()
  html_report.py        # renders summary.html from summary.md + transcript events (no LLM calls)
  native_bridge.py      # versioned bidirectional Unix-socket bridge for the headless runtime (Mac shell control plane)
  native_runtime/       # native lifecycle admission and headless capture/session/pipeline owner
  pdf_report.py         # digest summary.pdf via WeasyPrint (graceful skip on render failure)
  pipeline.py           # post-session cleanup sequence (stop, finalize, compress, diarize, summarize)
  recorder.py           # sounddevice InputStream audio capture + WAV writing
  runtime.py            # local process environment and HF offline setup
  segments.py           # segment-boundary enumeration and metadata consolidation (shared leaf)
  session.py            # timestamped session directories and transcript JSONL files
  session_layout.py     # single owner of per-recording state-file names and locations (flat root or hidden .scarecrow/)
  speaker_bootstrap.py  # speaker library management (import/label/prune/rebuild from diarization)
  speaker_library.py    # voice fingerprint storage and threshold calibration (per-person embeddings)
  speaker_recall.py     # speaker recall helpers (prior-session hint lookup)
  speaker_review.py     # interactive post-diarization speaker-cluster review (stdin/stdout injectable)
  summarizer.py         # LLM summarization (GGUF/llama.cpp); permanent-context loading
  summary_review.py     # interactive post-call summary review helpers
  sys_audio.py          # aggregate-fed mono system audio archival + VAD drain buffer
  task_review.py        # interactive post-call task review with LLM-assisted refinement
  transcriber.py        # VAD batching and speech-stack daemon client for transcription
  trash_tombstones.py   # retained phone-import proofs for recoverable Trash admission and release
assets/
  scarecrow-icon.svg # generated compatibility copy of the brand mark
scripts/
  setup.py                         # bootstrap: checks prereqs, installs deps, shows config + launch options
  resummarize.py                   # re-run diarization (--diarize) and/or summarization on an existing session
  report.py                        # generate daily or weekly session roll-up reports
  run_test_suite.sh                # isolated per-file test runner (always use this, never raw pytest)
  regenerate_bridge_golden_frames.py # rewrite tests/fixtures/bridge replies from a real bridge worker
  replay_test.py                   # feed a recorded WAV through the VAD pipeline for offline regression testing
  vad_sweep.sh                     # multi-session VAD parameter sweep with WER as primary metric
  cleanup.py                       # bulk-discard brief sessions to .discarded/ (recoverable; skips live .active sessions)
  launch.sh                        # iTerm2 launcher shim (workaround for Python 3.12 .pth regression)
  analyze_aec_warmup.py            # measure AEC warm-up duration from debug.log (diagnostic)
  analyze_device_switch.py         # triage mic hallucination/overlap around a device switch (diagnostic)
  efficacy_hallucination_corpus.py # measure hallucination propensity on labeled near-silence clips
  corpus_replay.py                 # replay a captured .wav through the live VAD/ChunkBuffer pipeline
  check_session_layout.py          # scanner: fails when code builds a per-recording state path outside scarecrow/session_layout.py
native/
  ScarecrowMac/Services/ScarecrowSessionLayout.swift # Swift mirror of the per-recording state-file name table
examples/
  scarecrow-iterm-profile.json  # iTerm2 dynamic profile template
tests/
  One test file per module or feature area; shared mock factories, wait_until and
  short_socket_dir in tests/helpers.py. Run via scripts/run_test_suite.sh (never raw
  pytest), which discovers every test_*.py and runs each in its own subprocess for clean
  PortAudio teardown. suite_excludes.txt lists files kept out of the default suite, such
  as the opt-in daemon integration test.
```

### Revisioned recording library candidate

Batch B phases 1–4 are accepted source checkpoints through
`9f8f1cbfcb517628528609932c64d0b7bd80f802`. They are not a shipment,
installation, live-device qualification or owner acceptance. The separate
[Batch B acceptance record](docs/batch-b-owner-acceptance.md) lists evidence and
pending boundaries; final B6 integration remains pending.

Recordings supports title/corrected-transcript search, lifecycle filters, a count
matching the query, and Transcript/Summary detail. After a full quit, Recordings
opens at the list. Reopening a recording restores its reading position. Playback and Share Audio consume every ordered segment of the selected
Mic or System channel. Confirmed Trash stops that recording's playback, including
interrupted-audio previews; leaving the library also stops both players.
Seeking uses measured audio durations; unknown duration
or unavailable inventory does not invent a global clock. A recording with both
sources also shows Mixed: one Mic file and one System file on one timeline with
the same scrubber, the later source shifted by the offset in
`mixed_alignment.json` (schema `scarecrow.mixed_alignment.v1`,
`scarecrow/session/mixed_alignment.py`). That verdict is derived from
`archive_alignment.json` each time an asset finishes and is qualified only for
exactly one complete Mic and one System asset that stay within 20 ms of each
other on the host clock throughout, with no segment rotation and no single jump
over 100 ms (a pause, dropped write or lost system audio). The app also refuses a verdict whose files changed.
Otherwise Mixed is disabled and its tooltip says why; recordings made before the
verdict existed stay unavailable. Active, incomplete, processing and recovery rows
remain guarded.

#### Review and import audio on Mac

Open a recording to play, pause or skip 15 seconds. A playable transcript timestamp
takes you to the corresponding archived audio. A timestamp marked ≈ plays from
the start of the transcription chunk. Some microphone quotes have a
verified echo-cancellation support clip and play as a bounded excerpt. A timestamp
without verified audio stays unavailable. Wide windows show the transcript and
summary together and let you scroll each pane independently.

In Recordings, choose **Import Audio** to select a WAV, M4A or MP3. Scarecrow
reads the file locally, creates its first transcript and hands the completed
recording to the speaker and summary workflow. The original audio file stays
where you selected it. The library identifies the single audio track as
**Imported**. Cancelling before the recording appears stops the import. After
the recording appears, you can pause processing and resume it from Recordings
without transcribing it again.

File-import polling may adopt a folder only after verifying its public recording
target. It never publishes a private stage. If an admitted private import has a
verified receipt, Resume can finish guarded publication from that receipt
without transcribing again. Publication rechecks available space and recording
identity at the commit boundary. Import audio stays in its local recovery area
until publication succeeds. File-import and iPhone-import receipts keep
separate formats and recovery paths.

#### Effective snapshot, edits and receipts

Search, export, report and archive-model inputs use one effective snapshot of the
recording: source anchors, accepted text and voice corrections, participant and
organization metadata, selected summary identity, and the latest durable human
draft. Context-only annotations are excluded from exported public content.
Original transcript/audio/legacy summary bytes are retained. Selected immutable
summaries expose verified input identity and an explicit stale warning rather
than silently falling back to the root summary.

Click transcript, summary, archived notes or tasks to edit. Debounce saves a bounded
durable draft outside formal Undo history; blur seals one transaction. Add note
and Add archived task retain their annotation tags. Task editing reads only the
canonical `## Action Items` section. Escape cancels the open edit and restores the
text from before it, even after the debounce saved a draft (the durable draft is
cancelled, so no revision is created); while a save is still in flight it asks
you to press Escape again. An open edit is also sealed when you select another
recording, when focus leaves the Recording detail window for another window or
app (its own popovers and sheets do not count), and after 60 s without typing.
One quiet Saved status and one Undo sit in the detail header; Undo reverts an
open edit, otherwise the last sealed change, including the summary selection a
summary or task edit made. There is no manual Save step for these editors and no
model call for wording changes.

Human-origin summary versions (inline seals, task review and summary review)
publish `summary.md` alone and record HTML, print HTML and PDF as `deferred`, so
a seal no longer waits seconds for rendering. `ensure_version_derivatives`
(`scarecrow/summarizer/derivatives.py`) renders them on first need into one
re-export child, `<version_id>-derivatives`, from the parent's frozen input;
its files are byte-identical to an eager render. Version HTML titles use the
recording's directory name (or its last rename), never the staging directory.
Markdown export writes checked tasks as `- [x]`; JSON export adds `tasks_done`
indices only when a task is checked, so other exports keep their bytes and IDs.

Tasks edit as rows (`Views/ScarecrowRecordingTaskRowsEditor.swift`): a done
toggle, an owner chip shared with the after-Stop review (Participants and
transcript speakers offered, or type a name), the task text, and Remove and Add
below beside each row. Return adds a row under the current one. Rows are the
tasks draft (`Models/ScarecrowTaskRows.swift`), so they autosave, seal and cancel
exactly like the other editors. A change made with no field focused seals at once.
The payload is each non-blank row as `(Owner) text` plus `done` indices into
those rows, always sent so an uncheck sticks. `scarecrow/task_lines.py` is the
Python side of the same line grammar (`- [ ] (Owner) text`); its vectors are
mirrored in `ScarecrowTaskRowsTests`.

The summary body renders as its `## ` sections
(`Views/ScarecrowRecordingSummarySectionsView.swift`); clicking one edits only
that section, under draft entry id `section:<n>`. `Models/ScarecrowSummarySections.swift`
splits the body before each `## ` line so the parts join back byte for byte, and
a section edit keeps the exact text around it, so the payload is still the whole
body with every other section unchanged. Clicking another section finishes the
open edit and reopens on the new body. Action Items never get a section editor.
A whole-body draft recovered after relaunch edits as one text until it finishes.

A human draft keeps one `human-<first draft_sequence>-<uuid>` intent and increasing
per-recording sequence, with its initial revision/source/input guards. Reads return
a payload-free descriptor with binding, payload and request digests, target IDs and
any capacity explanation; effective text comes from document pages. Save proof,
recording/draft/request identities and matching receipts fence late replies.
Unknown outcomes retain the same nonce and draft for reload/retry. A definite
history-capacity refusal retains durable text and the exact inline explanation;
only explicit Continue without Undo acknowledges it. Retry and Cancel edit never
auto-acknowledge or claim an unknown publication was cancelled.

A version-3 document envelope stores participant and other existing feature
metadata. Version 4 stores saved speaker ranges and mixed-cluster enrollment
exclusions. Those ranges reference the immutable parent's original text by Python codepoint offsets
at shared whitespace-token boundaries; derived parts use the same projection in
recording details, exports and summary admission. The raw transcript and prior
summary versions remain unchanged. History compaction preserves range provenance.
Undo restores previous attribution but retains mixed-cluster exclusions. Unsupported readers see anchored source text as read-only with an
explicit reason, and cannot mutate a newer document.

Choosing two people excludes the exact recording, source digest, diarization run,
segment, source and cluster from later voice-library enrollment. Bootstrap,
calibration and rebuild keep that identity with each candidate. They do not
reconstruct a cluster from embedding similarity. Split parts carry no copied
word-timing array, and citations resolve through their parent digest and original
range rather than matching text alone. Stale corrections show a guarded retry and
never fall through to automatic voiceprint enrollment.
A peer without negotiated document support may show legacy text only when no
correction sidecar exists. Errors never silently export raw text as corrected.
Compact human history retains at most 100 operations within 2 MiB, with a 10 MiB
sidecar bound. Machine producer revisions do not consume human Undo slots.
History shows retained count, earliest undoable revision and compaction. Oversized
individual changes require the exact nonundoable acknowledgement; expired targets
are unavailable and stale cursors require rereading.

Low-level `recording_edit`/`recording_undo` mutations still require loaded
`expected_revision`/`expected_source_sha256`, and existing-entry edits carry
`expected_digest`. Retry preserves the frozen mutation identity and original
preconditions. Receipts bind exact intent; an accepted receipt followed by a failed
reread remains unresolved. `document_validation` and `document_capacity` retain
drafts and differ from transient `busy` admission/backpressure.

#### Exports, reports and local workflow

Choose **Copy Transcript** in recording details to copy saved transcript lines with
their speakers and timestamps. **Change history** shows edits directly below the recording controls, with
the most recent edit first.

**Export…** automatically prepares the selected format from a verified recording
snapshot. Choose Markdown, TXT, JSON, or a supported subtitle format. The options
control speakers, timestamps, summary, notes, tasks, participants and references.
**Copy** puts the formatted text on the clipboard. **Share** opens the system
picker with that text. **Save a Copy…** writes to the chosen destination, and
**Reveal** shows the verified artifact in the recording's `exports/` folder.
Stale selected-summary warnings remain visible. Audio and text actions have
correlated progress, cancellation and selection fencing. Failed work preserves
prior good output. Legacy HTML/PDF links remain labeled original-source snapshots.

Create Report offers Meeting Report, Brief Recap, Decisions and Actions, and External
Call, plus bounded declarative JSON templates; a GUI template editor is deferred.
Goal and meeting cadence are optional supplied inputs, never inferred. Reports freeze
the effective snapshot, template, model and settings, omit unsupported source/owner
claims with a warning, and publish under `reports/`. Regeneration is explicit.
Archive model work uses the existing processing owner with status/cancellation and
capture priority. A missing qualified local owner is unavailable, not a fallback
model load. An automatic title is the one exception: with no summarizer saved in
Models it runs on the model recorded in that recording's own verified summary
admission, provided that summary finished and the current processing owner loaded
the model. Reports and summary regeneration still need a saved, verified
summarizer. When Process finishes, the Mac app names the recording from its content
with the local model only: three to five words behind the recording date, for example
`2026-10-12 Vendor pricing review`. It is on by default. Settings > Recording defaults >
"Automatically title completed recordings" turns it off. A name the owner typed always
wins (unknown existing names count as typed), a generated name can be undone from the
Edit menu, and a model or archive failure keeps the default name with no on-screen
error (the reason is logged without recording content). Structured participant rows
and reusable recording defaults remain distinct from per-recording metadata.

Move to Trash requires confirmation and fences archive readers/jobs before moving
the complete recording through macOS Trash. Source identity, movement tickets and
durable journals protect against directory reuse, partial movement and uncertain
outcomes. Unresolved movement stays quarantined across restart. Recovery offers
Locate, Restore, Keep Recording, Finish Recovery or Confirm Removed only when its
current state permits them. Restore/removal require the corresponding confirmation.
It does not delete or reconstruct individual recording files in place.

#### Qualified subtitle and speaker boundaries

Accepted C1 raw archive spans are included in the B4 source checkpoint. This does
not qualify C live app routing, filtered epochs or cleaned AEC. SRT/VTT contain
transcript cues only. They require finite original word timing,
exact source/turn/asset membership, and one qualified raw Mic or System asset clock.
Mixed sources, multiple separate assets without a joined clock, gaps, unknown or
partial clocks, filtered epochs and cleaned AEC are unavailable. Text edits without
word alignment are refused. Split cues need exact retained word boundaries. Native
prechecks do not replace backend proof. Markdown/TXT/JSON remain available when
subtitle proof is missing.

Post-stop reconciliation binds actual raw diarizer input and source-clock receipts
to exact run/segment/source/cluster membership. Human voice assignments and names
remain authoritative. Derived matches retain automatic provenance. Legacy unbound
sidecars, changed/foreign input, unresolved live identities, missing/failed journals,
gaps, filtered routing and AEC do not qualify. Generated PCM with fake inference
proves this mechanism, not real speaker accuracy or C live-route qualification.

B5.1 comparable GPU-workload receipt tooling is accepted at
`e4fab1523c92fcad03d66259cc2ac2f14b761738`: 124/124 affected synthetic cases
passed and its validated phase review has no findings. The guarded B5.3 source
mechanism is checkpointed, but actual tuning/completion is not accepted. B5.2
GPU measurement remains **UNRUN and unqualified**. Baseline duty factor 2.0,
refresh interval 30 seconds and word trigger 75 are unchanged; no policy was
selected/applied and no measured gain, zero-cost or no-gain result is claimed.
Refresh the source/configuration pin before a future authorized measurement.
C live routing, final merge/publication, installation and owner qualification
remain pending. Owner UX
checks follow authorized shipment; they are not a prerequisite for this truthful
source documentation.

### Canonical voice and job snapshot source checkpoint

The source checkpoint provides one pure recording projection, scoped guarded
human voice assignments, immutable job snapshots and contained digest-verified
summary-version metadata selection. See [the callable/wire contract](docs/voice-correction-contract.md#provisional-task-12-callable-contract)
for exact APIs, producer provenance requirements and representative synthetic
digests. Selection never regenerates or rewrites original summaries. Unknown
legacy runs and elapsed-only membership remain unknown. Remember defaults ON in
the assignment/review APIs; global or explicit per-confirmation OFF prevents
enrollment. Existing Voices Settings controls retain their source/headless qualification;
playback, inference and calibration still require their explicit real-wire/model
receipts. These APIs do not establish real speaker accuracy.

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
In Mac Settings > Voices & People, find a saved speaker by name or alias, edit the preferred name, or turn future voice suggestions on or off. Select two profiles to preview a merge and choose which name to keep. Undo Merge is available after reopening the app while the merge can still be safely reversed.

#### Live speaker embedding jobs (headless)

`live_diarization_{ipc,worker,supervisor}.py` adapt `live_speaker_embed` jobs
inside the shared 3.2 inference child (one inference owner; the scheduler only
owns the bounded backlog, an offer-counted deadline, cancel, crash-recovery
count and visible device/failure status). Capture callbacks only enqueue; load,
wait and environment/network changes are rejected from them. The read-only
shadow suggestion chain that once sat on top of these jobs was removed on
2026-10-18; it was never wired into capture.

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
After completed speaker stages, additive legacy name mappings can require a new
immutable admission before generation. This transition retains the pinned model,
context and guidance, refuses unrelated edits, and checkpoints the successor before
using it. Earlier admissions and published summaries remain unchanged; recovery
resumes the successor instead of repeatedly selecting the stale version.
Unchanged effective speaker rows retain their frozen microphone-name provenance
without being reconstructed as speaker edits; source and journal drift still fail closed.
The summary phase starts before that validation. Terminal processing clears
one-shot speaker prompts while preserving unfinished summary review drafts.
Speaker and summary review have no deadline: they stay open until you answer or explicitly skip
or discard processing. Unanswered requests remain durable across reconnect and
restart, and waiting continues to send connection heartbeats. Completed speaker
stages retire their prompts immediately without clearing summary review drafts.
Late answer acknowledgements cannot clear a newer request. Legacy task-only decision
waits retain their five-minute cap; expiry archives their unanswered requests
without recording approval. Previously saved summaries and tasks remain available
through **Open in Recordings**.
Skipping a speaker records a durable rejected-name decision, so reconnect and
pipeline recovery keep that speaker skipped without saving the typed name.
Finalization carries an in-memory proof of the current selection across its owned
marker release. Speaker publication rechecks the source, revision, selected version
and frozen events before preserving currency. Native snapshot status also checks
the selected admission’s frozen resolved transcript rows before marking it stale.

Summary and task review publish children, with the task mutator receiving only a
disposable draft and frozen projected transcript. Markdown/HTML/PDF share the same
input digest. Selection by the current processing owner is authorized by its
existing processing lease and retains source/input/revision guards; it does not
permit archive editing of active recordings or clear the active marker early.
Guard failure preserves a good unselected bundle and the active marker.
Archive `recording_summary_admit/list/read` use the existing executor: bounded pages,
revision/input guards and version digests; listing and reading do not run inference.
After a verified inline transcript seal, `recording_summary_regenerate` uses that
same archive owner to generate and select a summary for the reloaded input. A
selected human or provenance-unknown summary stays selected. The Mac detail view
offers an explicit regenerate action. Progress, failure and cancellation remain
attached to the recording when the user changes selection. Generation failures
retain the previously selected summary and require an explicit retry.

A cancelled summary remains cancelled when a late Start uses its request ID.
After a lost reply, **Check status** reads the known job by its ID and digest
without starting generation. **Retry request** resubmits the original request
ID. It can start generation if the initial request never arrived or was
deferred, but cannot revive cancelled work. The Mac refreshes the recording once
when it confirms completion. A new regeneration receives a new request ID.

Synthetic receipts remain synthetic. Selection uses `recording_summary_select`.
Native Summary presentation resolves the selected immutable bundle and verifies
its manifest, summary and input identity, including stale state. It shows an
explicitly labeled legacy original summary only when no version is selected; an
unreadable or invalid selected bundle is unavailable rather than silently falling
back to older root summary text.
Maintenance reprocess summary workflows remain available on their supported
legacy branch. Repeated summary, review and export operations preserve established
originals and create contained derived output; callers use the accepted returned
location rather than assuming the original root filename was replaced. Original
legacy output, derived legacy output, and a qualified selected immutable version
are distinct. A legacy result without qualification remains explicitly unqualified.
An unsupported branch reports unavailable without claiming success. Exact export
return type and output containment are defined by the accepted compatibility
implementation. Native version selection transport is covered by the accepted Batch B source;
real-model qualification and deferred features remain separate acceptance work.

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
levels. It never truncates. `recording_summary_read` with `view: "request"`
pages the exact stored request text (4096 codepoints per page) for any retained
version, bound by version, manifest and `request_digest`. Drift is a stale error.
The Mac detail version list shows these under "Exact requests". Models shows a template editor over
`component_settings` (`template_action` read/save, revision-guarded); the recorder
validates with `templates.py` and reports `saved`/`stale`/`rejected` inline.

Gate: tests/test_summary_templates.py, tests/test_summary_context_plan.py,
tests/test_summary_snapshot_paging.py.

### Optional loopback model services (Ollama, LM Studio)

The embedded GGUF backend stays the default. `_create_backend("ollama" | "lmstudio")`
is explicit opt-in (`SCARECROW_SUMMARIZER_SERVICE_ENDPOINT` / `_MODEL`, or a saved
connection). Adapters bind only the native APIs in the pinned compatibility contract
`docs/local-model-service-contract.md` (content digest in
`scarecrow/components/connections.py`); a missing or changed contract makes every
adapter unavailable. `components/endpoint_policy.py` accepts only literal
`http://127.0.0.1[:port]` or `http://[::1][:port]` (no names, credentials, paths,
redirects, or proxies), bounds time, size and cancellation, and sends nothing until
psutil shows the accepted server socket belongs to a process running as this user
(`service_untrusted` otherwise, so a port squatter never sees a transcript). Discovery is GET-only
with no transcript. `summarizer/service_backends.py` generates non-streaming, freezes a
request snapshot per attempt, and refuses unsupported context/output/tool responses
rather than falling back. Models shows a "Local model service" section over
`component_settings` (`connection_action` read/save/probe, revision-guarded). Nothing is
imported into server stores.

Gate: tests/test_local_model_connections.py, tests/test_service_summarizer.py,
tests/test_service_job_snapshots.py, tests/test_service_endpoint_peer_auth.py, native
ScarecrowModelConnectionTests.

Saved speaker corrections automatically refresh an existing summary through the local archive model owner. Rapid corrections are combined and generation waits while capture is busy. Previous summary versions remain available. A failed refresh keeps the speaker edit and reports that Regenerate summary can retry.

## License

MIT. See [LICENSE](LICENSE).
