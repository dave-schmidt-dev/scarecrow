# iPhone → Mac saved-recording contract

This foreground slice saves an iPhone recording locally and delivers it to the
selected paired foreground Mac. It has no dependency on Batch B GPU/library work
or Batch C routing. Native/synthetic validation and physical owner qualification
are separate boundaries.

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
  changes are rejected; a missing index requires verified replay, not guessed repair.
- Live composition and the outbox initializer default to `.nearbyOnly`, including
  startup/retry. They do not upload, fetch or fall back through CloudKit. Explicit
  `.legacyCloudFallback` preserves the older transport behavior for callers that
  select it. Retained cloud relay code is inactive in this slice; the retired Mac
  CloudKit consumer means legacy uploads have no active production consumer.
  Retain them until exact receipts permit purge; do not infer delivery from upload.
- Library assets and directories are flushed before durable enrollment/intent
  retirement. Missing outbox entries can be reconstructed from verified library
  assets. Lost receipts permit nearby replay without duplicate recordings; only
  an exact durable receipt permits phone purge. Terminal content rejection keeps
  local bytes and never selects another transport.

## Usable documents and protected originals

`verify_import_provenance` checks actual receipt/index/source assets before
`RecordingDocumentStore.load_document` exposes an editable imported document.
`project_recording_document` supplies effective transcript/annotation/voice state;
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
Cold recovery requires a demonstrably absent PID with valid create-time evidence;
live/reused/unknown ownership, foreign/unreadable/changed markers and pending
processing/decision evidence stay protected. Replay can clear its own exact token.
Catalog reads remain pure; marker repair does not admit processing.

## Synthetic contract tests

The immutable shared JSON fixture contains eight invented PCM samples and
fictional Unicode/timed events. Its illustrative `fictional-paper-crane` ID is
not a production session UUID. Shared/standalone tests use that pinned envelope;
actual phone/Mac integration tests construct production Swift envelopes with
`00000000-0000-4000-8000-0000000000e2` and the **same exact raw source bytes**.
The Python probe receives the UUID and manifest digest produced by Swift; it
never manufactures canonical manifests or treats the illustrative receipt as
production importer output. Its standalone self-test precedes native execution.
Child launches pin source-root interpreter/imports and synthetic scratch, bound
output/time, terminate/reap children and verify production module file locations.

## Later owner-attended qualification

After separate installation/device authorization, use a short fictional clip with
both apps foreground and already paired. Install the required Apple Speech assets
before testing offline finalization. Unavailable/incomplete speech stays local
with incomplete/recovery feedback; a failed save retains a pending notice and
retryable bytes rather than claiming a complete transferable recording.

1. Save offline, restart iPhone, and verify the saved transcript/source survive.
   Exercise incomplete/local-only and proven-closed pending-save retry; verify
   another capture is admitted only when microphone ownership is safe.
2. Restore nearby connectivity, transfer, and compare exact receipt/source
   identities. Lose a receipt, retry/relaunch and verify one Mac directory and
   unchanged phone source until exact receipt acknowledgement permits purge.
3. Open a cold Mac with no paired phone/replay required. A verified completed
   import becomes readable after safe marker repair; protected live/foreign/
   unknown/pending-decision evidence remains untouched. Open its transcript in
   Recordings and verify readable text.

Before a later walkthrough/new-platform release, perform a whole-app CLEAR
assessment and obtain owner disposition for exceptions. Phase gates use native
unit/offscreen render checks and add no screen-seizing HID/XCUITest suite.
Physical nearby, Apple identity/provisioning, Development/Production CloudKit,
publication/TestFlight, install and owner acceptance remain separately authorized.

## Follow-on and rollback

Mac diarization, naming and summary are later explicitly selected, receipt-bound
derived work through the existing lifecycle and qualified runtime pipeline.
Imported recordings must not be sent naively through local-capture Recover.
Automatic GPU processing, model choice, on-device speaker ID, result return,
background/ActivityKit, v3 resumable packages and cloud consumer enrollment remain
deferred. Rollback retains every pending intent/source byte and its compatible
reader; never downgrade away recovery support while pending intents remain.
