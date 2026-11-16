# ATTEND: owner-attended installed-build checklist

One owner session at the Mac on a source-current installed build (build 40 or
later), with a podcast or YouTube video as the system-audio source (owner choice
2026-10-19). Code for every item is integrated and headless-tested. Each check
either passes or is filed as a defect with its evidence.

1. AEC recovery: provoke a post-healthy AEC death in a `--debug` session; tier-1/tier-2 recovery without raw-mic loss.
2. Meters: UI stays responsive while recording; meters do not flood the view.
3. Input label: menu shows the active device without opening; updates after a switch.
4. Window lifecycle: close window while recording keeps recording; Dock reopens; Cmd+Q confirms and Cancel keeps recording. If reopen fails, replace `sender.windows.first` with a `main` scene lookup.
5. Input switch mid-recording (plan 21.1): AEC restarts on a failed or stale switch, never two live aggregates. Note the old mic stop at the segment boundary.
6. Mic source-clock receipt (plan 5.1): the real mic producer exists (`recorder.py` `bind_source_clock`). Keep the capture's `.logs` receipt.
7. Launch and Recover (from 0.5.2 launch-ready): launch leaves old markers and decision journals untouched. Recover processes only the selected eligible Recordings row and keeps version-1, malformed, unsafe and live-owned recordings protected; initial keyboard focus and divider resize by keyboard, pointer and VoiceOver.
8. Audio popover (CLEAR-MAC-3): click **Use all apps** once (a saved Only/Except is never rewritten automatically), then record with system audio (closes OWNER-CAPTURE-20261016). Confirm one microphone choice, mute and gain show their applied state, and system audio records with app filtering shown as unavailable. Headless: `ScarecrowAudioControlsPresentationTests`, `ScarecrowCaptureRoutingDeadEndTests`.
9. Accept returns to Capture (CLEAR-MAC-5): after a real recording's summary review, Accept leaves Capture selected with Start ready, and the recording and its Summary appear in Recordings. Headless: `ScarecrowLandOnRecordingTests.testAcceptKeepsCaptureSelectedWithStartReadyAndRefreshesTheCatalog`.
10. Retests of code-complete owner rows: B22 summary stall (batch retried at most 3 times), badge colors (8-color palette), child reload (per-kind counters), capture delay (no "Slow capture buffering" warnings), B21 timed follow-up appears in tasks, B21 mic hallucination (no "Mhm."/"Eight." lines while the owner is silent; widen the 0.15 s single-token gate in `transcriber.py` if it recurs).
11. Class fixes on build 41: Capture controls use available width before compacting (recording, paused, narrow). Overview and key points omit redundant speaker labels while names, quotes and owners stay.
12. Published features (pushes 8-11): loading motifs with Reduce Motion; inline edit save/reopen/export/Undo and Remove line; prior-context suggestions, confirmed-only context, denial persistence and link removal; Rich transcript fact/task/quote links both ways, speaker rename, line removal and connected source labels; local catalog references settings, review/Undo and exports; participants mode assignment; Mixed playback Mic/System alignment, gaps, drift and unavailable reasons.
