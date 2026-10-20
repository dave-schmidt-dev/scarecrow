# REAL-ROUTE M6: owner hardware run

The attended run that decides whether per-app system-audio filtering is real enough
to open the gate (plan: `docs/real-route-plan.md`, M6). About 90 minutes, plus 65 for
step 14 if the short-segment launch below does not take. The recordings go into your
library. Nothing here opens the gate on `main`; M7 is a separate owner-authored commit.

## 0. Before you start

1. `main` holds push 6 (M5 helper picker) and the REAL-ROUTE lane after M5 (gap c and
   the rotation re-admission fix) and decision (a), keep qualification across rotation
   and AEC tier 1.
2. Host on macOS 26 or later. Scarecrow is not recording, and nothing is mid-processing.
3. Have ready: Zoom (`us.zoom.xos`) with a test call you can join from a second device,
   Google Chrome with a Google Meet test call, Apple Music with a track, AirPods or
   another input you can connect mid-run, and speakers (no headphones) for step 12.

## 1. Candidate build (local, never pushed)

Run from the main checkout, `~/Documents/Projects/scarecrow`:

```bash
git worktree add -b real-route-m6-candidate .claude/worktrees/real-route-m6 main
```

```bash
cd .claude/worktrees/real-route-m6 && mkdir -p vendor && ln -sfn ~/Documents/Projects/speech-stack vendor/speech-stack && uv sync
```

Flip the gate, which is the candidate's only difference from `main`:

```bash
sed -i '' 's/^    ROUTING_HOST_GATE_OPEN: bool = False$/    ROUTING_HOST_GATE_OPEN: bool = True/' scarecrow/config.py && git diff --stat
```

The diff must show one line in `scarecrow/config.py`. Commit it locally with
`git commit -am "M6 candidate: open the routing host gate (local only)"`. Do not push.
The gate-closed asserts in the test suite fail on this branch by design, so never
run its pre-push suite.

Build, install and open (this replaces `/Applications/ScarecrowMac.app` and points the
bridge shim at this worktree):

```bash
scripts/build_install_mac_app.sh
```

Check that the installed copy runs, by bundle ID: `open -b com.zerodelta.scarecrow.mac`.
Grant System Audio Recording to Scarecrow when asked. The Audio popover should offer
Only and Except. If it offers All only, the gate did not take, so stop there.

## 2. Evidence to keep

No `owner-run.json` writer exists. Keep a hand-written
`.logs/real-route/owner-run.json` in the candidate worktree with one object per step:
`step`, `local_time`, `recording_dir` (folder name only), `mode` and apps picked,
`result` (pass, fail, or fenced-visibly), `ui_status` (the exact picker status line),
and `notes`. Also keep:

- `.logs/scarecrow-bridge.log*` from the candidate worktree;
- each recording's `transcript.jsonl` (`routing_*` events) and, after step 13,
  `archive_spans.json`;
- the step and time of every audio check. Listen to `audio_sys.wav` (and
  `audio_sys_seg2.wav` after a rotation) at those times. `analyze_capture_quality.py`
  has no tone or RMS check despite the plan, so audio checks are by ear.

Press **Refresh** in the Audio popover before reading activity or the app list. The
Mac re-reads only on Refresh, a control change or a reconnect.

## 3. Steps

Steps 1 to 13 are the plan's table, all required. Steps 14 to 16 cover what the plan
left open.

| # | Do | Pass when |
|---|---|---|
| 1 | Record in All, no filter, 2 min | Same as today; system audio present |
| 2 | Zoom call plus Music; Only = Zoom | `audio_sys` has the call, no Music; picker says "App selection applied" |
| 3 | Same call: Except = Music | Call present, Music absent |
| 4 | Play any Scarecrow in-app audio in each mode | Never captured |
| 5 | Meet in Chrome; Only = Google Chrome | Call captured. Record the Chrome row's "includes N helpers" count |
| 6 | Quit and relaunch Zoom mid-recording (Only = Zoom) | Filter holds after the PID changes, or fences visibly; never All |
| 7 | Launch an app after recording starts, then press Refresh | It appears in the picker |
| 8 | Only to All mid-recording | System audio resumes after the same-tap restore readback; no new tap (INV-9) |
| 9 | Connect AirPods with a filter active | Rebuild re-applies the filter, or fences visibly |
| 10 | Revoke System Audio Recording mid-filter, relaunch | MIC ONLY with a reason; never silent All |
| 11 | Relaunch Scarecrow with Only saved, start recording | Filter applied before any system audio is admitted |
| 12 | Speakers: call plus Music; Except = Music | No more echo in the mic transcript than the All baseline |
| 13 | Stop; let Batch B finish | `archive_spans.json` shows the routing-revision change; no unknown spans beyond it |
| 14 | Short segments (below); Only = Zoom across the first rotation | Filter re-applied in `audio_sys_seg2.wav`; never All, never Music. The re-check starts on the rotation's own 150 ms poll, so expect a gap well under a second: note how much of seg2's start is silent, and press Refresh after it (picker should say "App selection applied") |
| 15 | Short segments: Only, then All, then cross a rotation | `audio_sys_seg2.wav` has system audio (the re-admission fix) |
| 16 | Only = Google Chrome, then start Meet audio in a new tab | Time from first sound to captured audio; note any helper that shows as its own row |

**Short segments for 14 and 15.** Quit Scarecrow, then relaunch it with a 5-minute
segment:

```bash
open -b com.zerodelta.scarecrow.mac --env SCARECROW_SEGMENT_DURATION_SECONDS=300
```

It works if the transcript shows `segment 2 (5m)` about 5 minutes in. If it does not,
the variable did not reach the bridge: run 14 and 15 as 61-minute recordings instead.
Quit and relaunch normally afterwards.

**Helper grouping to note (steps 5 and 16).** For Chrome, Zoom and Safari, write down
each picker row and its helper count. Chrome's audio helpers live inside
`Google Chrome.app`, so they should fold into one row. Safari's audio may come from a
WebKit system service outside `Safari.app`. If it shows as its own row, Only = Safari
will not capture it. That is a finding, not a failure of this run.

## 4. Pass rule

All of steps 1 to 13 must pass, plus 14 and 15. A "fences visibly" result counts only
if the picker or a notice named it. Any silent All or unexplained missing system audio
is a fail. Step 16 is data for the M7 decision.

## 5. Afterwards

1. Reinstall from the main checkout so the app and bridge shim point at `main` again,
   with the gate closed: `scripts/build_install_mac_app.sh` (run in
   `~/Documents/Projects/scarecrow`).
2. Copy `owner-run.json` and the bridge logs to the main checkout's `.logs/real-route/`.
3. Remove the candidate worktree: `git worktree remove .claude/worktrees/real-route-m6`
   and `git branch -D real-route-m6-candidate`.
4. If it all passed, M7 is your one-line gate flip on `main`, with the receipt path
   cited in INV-6 and INV-9.
