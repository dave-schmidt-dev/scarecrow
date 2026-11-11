# Scarecrow 4.0.0 release notes (draft)

Replaces `## [Unreleased]` in CHANGELOG.md when 4.0.0 is tagged; the heading date is set on the tag day. `scripts/check_versions.py` requires a dated heading, so this stays a separate draft until then.

## [4.0.0] - YYYY-MM-DD

**Breaking**: The unsupported mlx-vlm summarizer backend and its `SCARECROW_SUMMARIZER_MLX_MODEL_ID` setting were removed; a leftover `SCARECROW_SUMMARIZER_BACKEND=mlx` now uses `gguf`. Migration: remove the setting; point the summarizer at a GGUF model. Also note that native Mac app 0.6.0 ships with this release.

### Added
- Capture includes a collapsible live summary panel that appends key points, decisions, and action items every 30 seconds or 75 words with recording timestamps.
- Recordings and Settings support choosing General, Class, or Work summary focus presets.
- Generated summaries can retain bidirectional source links back to exact transcript lines for facts, tasks, and quotes.
- Recordings can link to earlier sessions they continue, carrying forward previous decisions and open tasks into summary generation via `prior_context.json`.
- The Recordings library supports synchronized Mixed playback of microphone and system audio tracks aligned by a shared host clock.
- Audio stretches dropped during live transcription are re-transcribed after stopping, saved to `stt_gap_fills.jsonl`, and marked as recovered in exports and details.
- Live speaker detection is enabled by default, assigning distinct colors from an eight-color palette and allowing inline renaming, merging, and mid-line turn splitting.
- Participants mode lets you pre-populate up to 12 expected speakers with microphone or system roles to automatically attribute matching voices.
- The speaker naming panel displays speaking duration, audio source, and recent sample transcript lines to help identify speakers without manual audio playback.
- A Voices Settings card in the Mac app provides speaker renaming, badge color customization, reference audio playback, and voice library management.
- Optional loopback connections to local Ollama and LM Studio services allow summarizing with locally hosted model servers.
- Recording details can browse, preview, and select between immutable summary versions and inspect the exact prompts used to generate them.
- A Recording menu adds keyboard shortcuts for Start Recording (Command-R), Pause or Resume (Shift-Command-P), and Stop and Process (Shift-Command-S).
- Full VoiceOver announcements cover recording state changes and audio meter levels, complemented by high-contrast control borders and Reduce Motion support.
- Help menu options allow viewing logs in Finder or copying diagnostics, while `scripts/capture_status.py` and `scripts/logs.py` inspect live capture state and merged logs.
- Hover and keyboard controls allow removing stray transcript lines with Undo support, while exports support snapshot-bound Markdown, text, JSON, and recoverable macOS Trash handling.

### Changed
- In Recording detail, summary text is formatted and edited section by section, Escape cancels open drafts, and HTML and PDF reports are generated on demand instead of delaying saves.
- Tasks in Recording detail are now individual rows with completion checkboxes, participant owner pickers, and inline row management.
- Recording detail uses a single header Saved status and Undo control that cancels open edits or restores previous summaries and tasks.
- Automatic recording titles now place the date first (`YYYY-MM-DD Title`) and log naming failures quietly instead of displaying corner alert banners.
- Long live recordings remain responsive by streaming incremental speaker deltas to the Mac app and using linear journal updates.
- Scrolling up during live capture holds reading position while buffering new incoming rows and displaying a waiting-count indicator on Jump to latest.
- Live summary, notes, and transcript rows now display elapsed time in a consistent MM:SS or H:MM:SS format.
- Summarization of long recordings sends draft notes once to the final merge step and bounds context size to prevent memory exhaustion and input overflow.
- Summaries, review tasks, speaker assignments, and sidecars now use atomic directory-synced writes via `scarecrow/atomic_io.py` to protect against file corruption during crashes or sudden power loss.
- Installed Mac applications run the bridge via a per-user launcher shim so checkouts can be moved without rebuilding the app.
- Summary and task reviews are unified on a single review screen with shared corrections, and the app stays on the current screen while refreshing the library when processing finishes.

### Removed
- The unsupported mlx-vlm summarizer backend, its version pin, and the `SCARECROW_SUMMARIZER_MLX_MODEL_ID` setting were removed in favor of GGUF models.
- Retired legacy CloudKit synchronization and iCloud entitlements from both Mac and iOS apps in favor of authenticated nearby transfer.
- The unused FLAC audio compression step was removed from post-processing; a recording that finishes post-processing successfully now has each raw WAV capture replaced by a sample-exact verified FLAC, with the re-encode recorded in `audio_compaction.json`.
- Removed retired terminal recorder artifacts, legacy shutdown scripts, and unreferenced diagnostic tools.
- Removed the unreleased live speaker suggestion prototype along with legacy `corrections.json` file support.

### Fixed
- Scarecrow detects call-mode audio suppression from apps like FaceTime, Zoom, or Teams and boosts the built-in microphone to normal levels during calls.
- Echo cancellation now routes audio through the currently selected microphone instead of always defaulting to the built-in microphone.
- Microphone audio from the first seconds of a recording is now preserved when echo cancellation initializes mid-stream.
- The Mac recorder now warns when a microphone delivers only digital silence for 12 seconds, when audio buffers are dropped, or when a selected device disconnects.
- Naming a speaker during live capture no longer absorbs other voices into that name or overrides confirmed voice-library identities.
- Short speech fragments under 1.5 seconds are grouped into provisional speaker labels rather than remaining permanently unidentified.
- Live speaker detection now processes the final lines spoken immediately before stopping a recording.
- Live summaries omit redundant speaker prefixes when only one speaker is present or when statements already state a subject.
- Live summaries scale key points to conversation length rather than copying lines verbatim, and bound rewrite sizes to prevent model crashes.
- Transcripts with 7,000 to 10,000 lines now summarize successfully without exceeding model context or buffer limits.
- Summary generation and task revision run in isolated processes with 120-second timeouts, retrying up to three times if a model hangs or crashes.
- Editing a summary in Recording detail preserves finished task checkboxes and cleans up draft sections without duplicating action items or footers.
- HTML and PDF reports use the recording title instead of internal temporary directory names, and exported tasks retain completed status.
- Recordings interrupted by crashes or power loss can be safely recovered and processed without being blocked by pipeline checkpoint errors.
- Unclosed WAV headers on interrupted recordings are repaired from salvage metadata before processing, keeping original audio bytes intact.
- Interrupted sessions without recorded audio offer direct removal to the macOS Trash, and Trash moves remain reliable in libraries with large histories.
- Phone recordings waiting for delivery retry automatically in sequence without letting a single decoding error block the entire queue.
- Incoming phone transfers reserve disk space and refuse imports if available storage falls below 5 GB, preserving recordings on the phone.
- Phone imports, logs, and bridge communications use restricted file modes and private socket directories with verified process ownership.
- Third-party telemetry is disabled at startup, and diarization uses decoded audio directly to avoid failures from system FFmpeg upgrades.
- The Capture ring, status badge, and Start button stay synchronized across microphone permission changes, device switches, and audio checks.
