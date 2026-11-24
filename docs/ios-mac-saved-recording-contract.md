# iPhone → Mac saved-recording contract

Each recording starts from the iPhone app and keeps writing its WAV while the
phone is locked or another app is in front. Audio capture continues independently
of speech availability; saved audio can catch up on transcription later. Delivery
uses the existing nearby-only outbox when the selected paired Mac app is in the
foreground. The phone retains the WAV and timed events until it accepts the Mac's
exact archive receipt. Native/synthetic validation and physical device
qualification are separate boundaries.

## Source identity and delivery

- Production sessions use a canonical lowercase UUID. Swift
  `SessionManifestDocument.make` binds it to the canonical manifest digest,
  audio/events byte counts and SHA-256 hashes. Audio is mono 16 kHz Int16 WAV.
- Mac retains exact phone event bytes as `iphone_events.jsonl`, including unknown
  event kinds. Known events produce the one-way `transcript.jsonl` compatibility
  projection. Unknown kinds remain source evidence without an invented display.
- `phone_import.json` binds session/manifest/assets/event counts/status; the root
  `.native-import-index.json` maps that identity to one committed directory.
  Exact receipt replay returns the same recording. Receipt-bound audio/events
  changes are rejected. A missing index requires verified replay, not guessed repair.
- Live composition and the outbox are nearby-only, including startup/retry.
  They do not upload, fetch or fall back through any other transport. Retain
  bytes until exact receipts permit purge. Do not infer delivery from an
  attempted upload.
- Library assets and directories are flushed before durable enrollment/intent
  retirement. Missing outbox entries can be reconstructed from verified library
  assets. Lost receipts permit nearby replay without duplicate recordings. Only
  an exact durable receipt permits phone purge. Terminal content rejection keeps
  local bytes and never selects another transport.

## Saved playback and returned results

The saved detail resolves the local WAV and selected timed sidecar by their recorded
identities. Playback requires a proven mapping from that line to valid PCM frames.
An older line with only an elapsed timestamp stays readable. Receipt acknowledgement
can clear the outbox package while the recording library retains its own original.

A verified Mac import establishes the original pair, phone session and source manifest
before admission. Replay and startup reconcile that same import through the Mac archive
and processing owners. The import receipt remains independent of processing success.
Old imports without evidence of the original pair cannot confer result ownership.

The iPhone queries the paired Mac over the encrypted nearby channel. A later result
revision replaces derived fields on the corresponding saved item. Stale or duplicate
delivery preserves the current revision. A newer empty result withdraws earlier output.
The Mac supplies recording-local speakers and human-confirmed names. A split line
without one supported attribution has no whole-line speaker label. Automatic labels require a verified WAV range fully covered by one Mac speaker cluster. A gap or capture transition within that range makes the line ineligible.

## Usable documents and protected originals

`verify_import_provenance` checks actual receipt/index/source assets before
`RecordingDocumentStore.load_document` exposes an editable imported document.
`project_recording_document` supplies effective transcript/annotation/voice state.
`apply_edits`/`undo` and runtime `recording_read`, `recording_edit`, `recording_undo`
use revision/source anchors and idempotent mutation receipts. Individual edits
carry the entry's expected digest. Future edits/exports consume this effective
revisioned document or `snapshot_for_job`/`recording_snapshot` at an explicit
revision, preserving original audio, events, receipt and transcript bytes.

`transcript.jsonl` is excluded from transport/replay identity. Its digest anchors
document corrections: changing it after an anchored correction causes source
conflict/read-only state. Receipt checks do **not** authenticate a projection
changed before its first edit. The bridge makes no initial-projection authenticity
or Python canonical-manifest parity claim.

Before local Recordings refresh (startup/reconfigure included), completed-import
repair verifies receipt/index/assets and the reserved import owner/phase/token.
Cold recovery requires a demonstrably absent PID with valid create-time evidence.
Live/reused/unknown ownership, foreign/unreadable/changed markers and pending
processing/decision evidence stay protected. Replay can clear its own exact token.
Catalog reads remain pure. Marker repair does not admit processing.

## Synthetic contract tests

The immutable shared JSON fixture contains eight invented PCM samples and
fictional Unicode/timed events. Its illustrative `fictional-paper-crane` ID is
not a production session UUID. Shared/standalone tests use that pinned envelope.
Actual phone/Mac integration tests construct production Swift envelopes with
`00000000-0000-4000-8000-0000000000e2` and the **same exact raw source bytes**.
The Python probe receives the UUID and manifest digest produced by Swift. It
never manufactures canonical manifests or treats the illustrative receipt as
production importer output. Its standalone self-test precedes native execution.
Child launches pin source-root interpreter/imports and synthetic scratch, bound
output/time, terminate/reap children and verify production module file locations.

## Batch A physical iPhone acceptance

Status: pending. Use a synthetic track on a second device with spoken marker numbers at known times. Log the candidate commit, installed app version/build, iOS version, route, marker times and observed results. Use the same paired Mac throughout. Where the checklist calls for an interruption or force-quit, use a disposable test recording.

| Run | Action | Passing observation |
|---|---|---|
| Immediate lock | Start, lock as soon as Record activates, play numbered markers, unlock and stop. Repeat at meeting length. | One recording ID and WAV. Markers before, during and after lock are audible in sequence with no unexplained gaps. |
| App switching | Start, switch apps several times, lock and return. Repeat with on-device speech unavailable. | Audio advances, and capture and transcript status describe their own progress. Stop saves the WAV even when speech is behind. |
| Interruption | Accept a test call during a marker sequence, end it, return and resume if offered. Repeat while manually paused. | The gap and recovery state are visible. The post-resume marker is audible. Manual pause survives a stale notification. |
| Route change | Disconnect a headset during capture and reconnect during another marker. | Route changes are visible. The first marker on each working route is audible; a failed restart exposes Resume. |
| Timing and commands | Speak a supported command once, add a manual annotation, and stop immediately after unlock. Compare transcript ranges with decoded 16 kHz WAV frames across all transitions. | Preserve the original events and command effect once. Record each marker's actual timing error and any drift; exclude documented microphone gaps from the audio timeline. |
| Termination and retry | Terminate a separate active session, recover on relaunch, then interrupt catch-up and relaunch twice. | The original recording ID, durable audio prefix and manual events survive. Missing audio is shown. Progress resumes and output contains each final line and command once. |
| Exact Mac receipt | Disconnect after the Mac archives a package and before the phone receives acknowledgement; reconnect and retry. | One Mac archive. Receipt session and manifest digest match the sent package, and WAV and event digests match the phone assets. Record the exact receipt evidence. |

## Later owner-attended qualification

After separate installation/device authorization, use a short fictional clip with
both apps foreground and already paired. Install the required Apple Speech assets
before testing offline finalization. Unavailable/incomplete speech stays local
with incomplete/recovery feedback. A failed save retains a pending notice and
retryable bytes rather than claiming a complete transferable recording.

1. Save offline, restart iPhone, and verify the saved transcript/source survive.
   Exercise incomplete/local-only and proven-closed pending-save retry. Verify
   another capture is admitted only when microphone ownership is safe.
2. Restore nearby connectivity, transfer, and compare exact receipt/source
   identities. Lose a receipt, retry/relaunch and verify one Mac directory and
   unchanged phone source until exact receipt acknowledgement permits purge.
3. Open a cold Mac with no paired phone/replay required. A verified completed
   import becomes readable after safe marker repair. Protected live/foreign/
   unknown/pending-decision evidence remains untouched. Open its transcript in
   Recordings and verify readable text.

Before a later walkthrough/new-platform release, perform a whole-app CLEAR
assessment and obtain owner disposition for exceptions. Phase gates use native
unit/offscreen render checks and add no screen-seizing HID/XCUITest suite.
Physical nearby, Apple identity/provisioning, publication/TestFlight, install
and owner acceptance remain separately authorized.

## Batch B physical acceptance

Pending owner qualification on a paired iPhone and Mac. With a synthetic recording,
tap lines before and after a known interruption and compare the audible passage to
its text. Disconnect after upload, let the Mac finish, then reopen the same phone
recording. Confirm its summary and anonymous labels arrive. Confirm a name on the
Mac, reconnect again, and verify the update on the original recording.

## Rollback

Keep the original archive, phone library and compatible readers for pending intents.
Upload receipts remain independently usable when the peer lacks result support.
