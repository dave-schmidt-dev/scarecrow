# Scarecrow 4.0.0 walkthrough (owner checklist)

One session at the Mac on the installed release candidate. Supersedes running
`docs/attend-checklist.md` separately: every ATTEND item is folded in below
(marked `ATTEND n`). This is the historical build-49 checklist: for a later candidate, derive a new list from that candidate's CHANGELOG entries. Mark each line pass, or note what you saw; an agent files
failures as blockers or `## Next release` lines.

- **Version:** Scarecrow 4.0.0 (Mac app 0.6.0, build 49).
  Major because 3.0.0's documented `mlx` summarizer backend and
  `SCARECROW_SUMMARIZER_MLX_MODEL_ID` setting were removed (an old `mlx`
  setting now uses the GGUF model).
- **Candidate:** commit `a8fd506f`, installed 2026-10-27 19:38. Sidebar must show `0.6.0 (49)`.
- **Setup:** a podcast or YouTube video as system audio; speakers on (not
  headphones) unless a line says otherwise.
- **Agent-only before you start:** headless gates and the one screen-seizing
  `native_mvp_gate.py mac-ui` run on the candidate (covers GUI-CAPTURE-POINTER,
  GUI-ROUTING-ROW, Help focus; its fixture now scrolls the path field fully into view).

## 1. Launch

1. Quit and relaunch twice; Start becomes enabled within a few seconds each time.
2. ATTEND 7: launch leaves old recordings untouched; nothing is processed until you choose Recover.
3. If interrupted recordings exist, the Capture banner names them and can be dismissed; it returns only for a new one.

## 2. Capture (record about 3 minutes, speaking yourself)

1. **Mic works:** speak; the Mic meter moves and your lines appear as mic lines. (Blocker fix, Task 4.)
2. **Mic during a call:** pause briefly between sentences. Start a FaceTime (or Teams) call first, then Start; speak; the Capture warning says another app's call is lowering the mic, the Mic meter moves and your lines appear. End the call mid-recording; the warning clears and your lines keep appearing at normal level.
3. **Call starts mid-recording:** Start, speak for 30 s, then start a FaceTime call; mic lines continue (if they stop, note it: the capture device layout changes mid-stream).
4. ATTEND 3: the Mic menu shows the active device; switch input mid-recording and the label updates.
5. ATTEND 5: switch input mid-recording; capture continues, no duplicate devices in Audio MIDI Setup afterwards.
6. Change the macOS default input, then Start; the recording uses the new default with no "selected microphone missing" warning.
7. ATTEND 8: open Audio, click **Use all apps** once, record with system audio; the system track has sound; app filtering shows as unavailable.
8. Mute the mic for 15 s; a silence warning appears; unmute and the meter returns.
9. ATTEND 2: meters stay responsive and do not flood the view.
10. Recording menu: Cmd-R starts, Shift-Cmd-P pauses and resumes, Shift-Cmd-S (Stop and Process) works only while paused; items enable and disable with the buttons. While paused, a system-audio indicator may stay lit because the system tap stays open.
11. ATTEND 11: at wide and narrow widths, recording and paused, controls use the width before compacting; Pause/Resume does not move.
12. ATTEND 4: close the window while recording (keeps recording), reopen from the Dock, Cmd-Q asks and Cancel keeps recording.
13. **Live status (Task 6):** while recording, an agent runs `uv run python scripts/capture_status.py` and reports device, levels and state (already verified in the 15:17 owner run; repeat only if convenient).
14. Known, deferred to next release: if nothing plays on the system when you Start, an "AEC degraded" warning (and possibly a system capture warning) can appear after about 10 s. Note it only if mic lines stop. (4.1.0: the system capture warning no longer appears while the echo-cancelled microphone is healthy.)

## 3. Live transcript and speakers

1. Rows stay in time order; same-speaker pieces join into one row with one time format (Task 2, B21-SPLIT).
2. Rename, merge and split a speaker from its chip; Undo works.
3. ATTEND 12 / FEAT-PARTICIPANTS-MODE: list 2-3 names in Participants, record, pick a name for a line, Undo.
4. Remove a live line by hover and by context menu; Undo restores it.
5. ATTEND 10: no "Mhm."/"Eight." lines while you are silent; a timed follow-up appears in tasks.

## 4. Live summary

1. ATTEND 11 / CLASS-SUMMARY-NAMES: Overview and Key points have no "Name:" prefixes; quotes and task owners keep names.
2. Rename a speaker mid-call; summary names follow after the next refresh.
   While recording, change Context → Meeting type to Class; the next refresh and the after-Stop summary use it.
3. With only one named speaker, points are not each prefixed or attributed to that name.
4. Key points do not repeat the transcript line by line: a short update adds at most one point, and a continuing thought adds none.
5. ATTEND 12 / FEAT-PRIOR-CONTEXT: link an earlier recording; suggestions appear, only confirmed links feed the summary, a denial persists, removing a link works.

## 5. Stop and Process

1. Process shows steps (i of n, elapsed, motifs); repeat with Reduce Motion on (ATTEND 12 / FEAT-LOADING-ANIMATION).
2. To stop: Pause, then press Process (or Shift-Cmd-S). Pause mid-sentence and Process; the recording opens fully and the last line is present.
3. Press Skip then Discard during processing; the final state is Discarded with nothing half-processed.
4. When Process asks you to name a speaker, the panel shows their talk time, source (Mic or System) and up to three of their lines.
5. ATTEND 9: after summary review, Accept returns to Capture with Start ready; the recording and Summary appear in Recordings.
6. ATTEND 10: summary does not stall (at most 3 batch retries).

## 6. Recordings library and playback

1. ATTEND 12 / FEAT-LIBRARY-MIXED-PLAYBACK: play a new recording with **Mixed**; scrub; Mic and System stay in sync; an older recording shows Mixed unavailable with a reason.
2. Move to Trash on a finished recording (confirm dialog); macOS Trash holds it; Put Back restores it.
3. Recover (Task 5): an interrupted row shows start time, duration, last transcript lines and plays its original audio; an audio-less row explains why and can go to Trash.
4. Badge colors use the 8-color palette (ATTEND 10).

## 7. Recording detail and editing

1. ATTEND 12 / FEAT-INPLACE-EDIT: edit a transcript line inline; it seals and the summary regenerates; quit, relaunch, the edit persists; export shows it; Undo works.
2. ATTEND 12 / FEAT-REMOVE-LINE: Remove line by keyboard and hover; Undo; export omits it.
3. ATTEND 12 / FEAT-RICH-TRANSCRIPT: summary facts, tasks and quotes link to transcript lines and back.
4. Edit summary, notes and a task inline; switch recordings; return; edits intact; one Action Items section in export.
5. Rename a recording to an existing name; the existing folder is untouched.

## 8. Settings

1. ATTEND 12 / FEAT-ENRICH: add a local catalog reference in Recording defaults; accept, review and Undo it; it appears in exports.
2. Voices: rename a voice, play its reference, reassign/remove with confirmation.
3. Text size Standard / Large / Extra Large: Capture, Recordings and editors scale without clipping.

## 9. Accessibility

1. VoiceOver announces start, pause, resume, stop, processing finished and discard; meters read Silent/Normal/Loud/Clipping/Muted.
2. With VoiceOver, Tab to a transcript line and reach Remove line and Edit without hovering.
3. Reduce Motion: collapse and drag the sidebar; no animation.

## 10. Recovery and data safety

1. ATTEND 1: in a `--debug` session provoke an AEC death; tier-1/tier-2 recovery without raw-mic loss.
2. ATTEND 6: keep the capture's `.logs` mic source-clock receipt.
3. Start a throwaway recording and run the installer; it refuses and the recording continues.
4. Record 10 s, Discard, Start again at once; the second recording starts cleanly.

## 11. iPhone (only if you want iOS in this release)

The iPhone app is 0.1.0 and has not been released. It now sends to the Mac only over the nearby connection (no iCloud fallback). Physical acceptance T01-T25 (`ios-mac-integration-2026-09-13-packet-refs/TEST_AND_ACCEPTANCE_PLAN.md`) is a separate owner session; skip this section if iOS is not part of 4.0.0.

## 12. Owner decisions folded in (from `## Waiting on David`)

1. REAL-ROUTE M6/M7: run `docs/real-route-m6-runbook.md` on the candidate; the M7 gate flip lands only if it passes. Skipping it ships 4.0.0 with app filtering off, as today.
2. GPU efficiency: one quiet-window `gpu_monitor.sh --triggered` collection (`docs/batch-b-gpu-qualification.md`, needs sudo); skipping keeps defaults 2/30/75.
3. Test plist residue: say "delete the plists" and an agent removes the empty `scarecrow-mac-pair-*` and `ScarecrowRecoveryNotice*` files in `~/Library/Preferences`.
