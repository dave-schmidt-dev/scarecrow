# Voice correction compatibility checkpoint

Task 1.0 supplies the reader compatibility baseline. The isolated Task 1.1
candidate writes schema **2** for synthetic accepted mutations; reader access
alone never migrates bytes. Real recording migration, activation, readiness
receipts and process changes remain outside this candidate.

## Read contract

Python validates immutable source records, address containment, regular files,
byte limits, import provenance and the sidecar envelope independently. Malformed
JSON, non-finite JSON constants, invalid shared field types and unsafe files do
not select compatibility fallback. An unsupported positive integer document
version selects fallback only after bounded envelope validation. Correction
objects remain opaque: the reader never guesses or applies unknown semantics.
The on-disk sidecar is never rewritten. Entries contain immutable source text,
and an available original summary remains separately available; missing summary
is `summary_available=false`, independent of correction availability.

The existing bounded bridge carries `is_read_only=true` and the reserved
`conflict_reason` prefix `correction-state-unavailable:` with `history incomplete`.
This prefix survives page aggregation without changing the bridge wire version.
Python exposes `correction_state_available=false` and `history_complete=false`;
native exposes equivalent computed properties. Raw entries remain viewable.
Edit, undo, pending save retry and canonical corrected export are disabled.
Corrected search skips these documents and reports `incomplete=true`, even when
raw text contains a query. Source hash conflicts and import protection remain
visible alongside the compatibility marker.

History defaults to wire version 1 when omitted. An unknown positive integer
`history_version` or history-entry `version` is explicitly incomplete/read-only.
Python returns raw source entries without applying overlay corrections in this
case; native refuses to interpret unknown history rows. Invalid version types
are errors, not compatibility. Empty unavailable history must never be displayed
as “No saved changes.”

## Baseline acceptance and rollback

The frozen pre-checkpoint parser in `tests/test_recording_document_rollback.py`
is pinned to base `1bdc0cf31d3a60cb1b7c68b25d6b54b7e017e247` and SHA-256 checks its
literal bytes. It rejects synthetic schema 2 while the current candidate validates
recognized schema 2 checkpoint/delta corruption as an error. Unsupported future
schemas 3 and 4 return raw read-only entries and original summary without changing
sidecars. Schema 1 remains compatible.
The test is registered in the canonical runner in the same change.

Main must review the exact candidate bytes and capture an accepted
`reader-compatibility-baseline` receipt containing the base, final patch identity,
Python/native/phase gate evidence and retained result location **before Task 1.1
schema writes**. Worker checks do not mint this receipt. Later rollback must target
that accepted baseline or a schema-capable successor, never the pre-checkpoint
reader. Native build/render/runtime and full phase acceptance remain Main's work.

## Bounded human history candidate

Schema 2 persists `history_checkpoint`, `base_revision`, one validated effective
`corrections` state, and contiguous human operation deltas through `revision`.
Each delta contains only changed fields with before/after values and explicit
presence bits. Before-state mismatches and checkpoint/effective-state mismatch
are corruption, never compatibility fallback. Compaction runs under the existing
session lock and publishes one atomic replacement; a failed replacement preserves
the complete predecessor. Legacy snapshots are validated and compacted in memory;
only an accepted mutation writes schema 2.

Retain up to 100 newest operations inside 2 MiB of encoded history. The byte cap
wins and marks `horizon_shortened`; any removed history marks
`older_history_compacted`. The whole sidecar, including checkpoint/effective state
and bounded receipts, must fit 10 MiB. Machine producer state is independently
limited to 1 MiB with its own revision; updates leave the human revision, retained
operations and receipts unchanged. This is a producer mutation foundation, not a
second generic recording projection API; Task 1.2 owns the latter.

Bridge `history_version=2` carries bounded `history_metadata` version 2:
`base_revision`, `earliest_undoable_revision`, `retained_count`, `retained_bytes`,
`horizon_shortened`, and `older_history_compacted`. History rows contain displayable
audit fields only. Native clients check consistent metadata across pages and the
final contiguous operation count. Older readers remain incomplete/read-only.
Undo/restore creates a new human operation. A target below the base returns
unavailable/resync; stale pagination returns stale and requires a new read.

Voice-decision history uses compact `voice_delta`s. Version 1 lists each changed
decision under its key. Version 2 adds `groups`: at least eight per-entry changes
that differ only in their entry id fold into one `{before, after, ids}` record
(templates carry no `entry_id`; it is restored from each id, and ids are sorted and
unique). Readers accept both versions and replay them to identical state, digests
and undo targets; a delta with no large group is still written as version 1, and a
build that predates version 2 shows the document read-only from its previous
generation. A publication naming every line of an 8,192-entry recording stores about
0.3 MB of history instead of exceeding the 2 MiB per-operation budget.

An individual delta larger than the history budget is rejected before publication
with the exact nonundoable explanation. The explicit boolean
`acknowledge_nonundoable=true` accepts that explanation for the same guarded
mutation and checkpoints its current correction, clearing retained undo history.
The native detail offers a separate Save without undo history action after the
rejection and retains the draft on cancellation. Total state overflow still
rejects acknowledgement without publication. Native semantic and normal/narrow
render fixtures remain Main-owned gates, not worker acceptance claims.

## Provisional Task 1.2 callable contract

This isolated successor consumes the exact reconstructed 1.1 candidate. It does
not establish predecessor acceptance, composite integration or a phase receipt.
Main serializes runner/document merges and owns native semantic/render/full gates.
No Stage A speaker-library API, inference, model download or enrollment is assumed.

The sole pure API is `recording_document_projection.project_recording_document(doc)`.
It returns detached effective fields and SHA-256 digests. JSON hashing uses sorted
keys and compact separators; source digests hash immutable original JSONL bytes.
`project_events`, `scoped_names` and `confident_membership` are selectors within
that same module, not independent consumer projections. Legacy diarization point
and nearest-gap labels remain display evidence only, with unknown run/membership.
Per-entry immutable producer fields `run_id`, `segment_id`, `source`,
`cluster_label`, `membership_proven=true` attest explicit whole-entry membership.
Task 1.2 never derives that assertion from elapsed time or a batch clock envelope.
Missing producer provenance is an actual unavailable scope, not a guessed run.

Store APIs (recording IDs are existing contained catalog addresses):

```python
store.recording_voice_read(recording_id) -> dict
store.recording_voice_assign(
    recording_id, *, run_id: str, segment_id: str, source: str,
    cluster_label: str, name: str, expected_revision: int,
    expected_source_sha256: str, mutation_id: str, remember: bool = True,
    entry_id: str | None = None, confirm_whole_entry: bool = False,
    library_person_id: str | None = None,
) -> MutationReceipt
store.snapshot_for_job(recording_id, expected_revision) -> RecordingJobSnapshot
store.select_summary_version(recording_id, version_id, expected_revision,
                             mutation_id) -> MutationReceipt
```

`RecordingJobSnapshot.canonical_json` is immutable bytes; `to_dict()` and indexing
return detached values. Convenience properties expose `input_digest`,
`projection_digest` and `selected_summary_version_id`. The complete snapshot has
source/checkpoint, effective transcript, annotations, mapping, visibility and
voice-evidence digests; schema/base/current revision; effective fields; retained
history metadata; selected version/input/stale state. `input_digest` hashes content
digests, excluding checkpoint, revision and selected metadata. Selecting a version
therefore does not immediately stale its own input. `projection_digest` binds the
recording, current human revision, input digest and selected metadata. Machine
updates preserve human history/receipts and do not change human input identity.

Assignments and selection use reserved validated metadata correction keys
`__recording_voices_v1__` and `__selected_summary_v1__` in the actual schema-2
checkpoint/delta stream. They participate in the same bounded undo horizon;
there is no unbounded snapshot-history copy or second sidecar. These reserved
records are never exposed as transcript entries. Receipt `request_digest` binds
new operation intent; identical retries return the original receipt before stale
guard/bundle revalidation. Reusing one ID for another intent or legacy operation
fails. Expired receipts return actual history/resync semantics. Unsupported or
corrupt overlays stay intact and cannot be projected, selected or edited.

Wire commands are `recording_voice_read`, `recording_voice_assign`,
`recording_snapshot`, `recording_summary_select`; bridge capabilities add
`recording_voices_v1` and `recording_snapshot_v1`. Voice reads return
`schema="recording_voices_v1"`, `recording_id`, `revision`, `source_sha256`,
`effective_mapping`, `entry_overrides`, `mapping_digest`, `projection_digest`
and the existing actual `history_metadata`. Assignment payloads use the keyword
fields above plus `recording_id`; selection uses `recording_id`, `version_id`,
`expected_revision`, `mutation_id`. The existing document pagination API includes
`mapping_digest`, `projection_digest`, `input_digest`,
`selected_summary_version_id`, `selected_summary_input_digest`,
`selected_summary_stale`; Swift decodes and preserves these across pages.
`recording_snapshot` returns only the snapshot's bounded identity
(`recording_id`, `revision`, `source_digest`, `projection_digest`,
`input_digest`, `mapping_digest` and the selected-summary fields), never the
transcript body, so its size does not grow with recording length. Other
unpaged canonical wire responses exceeding 120000 encoded payload bytes fail
capacity validation; Python job snapshots are not subject to that wire limit.

Bundle producer contract: write the immutable bundle before selecting it, at
`<recording>/summary_versions/<version_id>/manifest.json`. Manifest schema 1 has
`recording_id`, `version_id`, `input_digest` and `artifacts` (contained relative
regular-file path to SHA-256). IDs cannot contain path separators; symlinked
roots/bundles/artifacts, escaped files, foreign recording/input, digest drift and
stale expected revision fail without publication. At most 64 artifacts are
accepted. The selection stores manifest/artifact identities and input digest; no
original transcript, text export or summary is rewritten. Models13.1/13.2 produce
bundles and consume these callable APIs. No generation implementation exists here.

Remember OFF and per-confirmation OFF gate already-known decisions too; guessed
references never enroll. Review, calibration/rebuild selectors use canonical
scopes; matching accepts `corrected_origins=` and excludes exact or ambiguous
recording-origin references without deleting vectors or assigning a new owner.
Legacy references lacking channel/run remain unknown. Protected active documents
cannot be assigned through the archive mutation API: review retains that protection
and reports canonical publication unavailable. A producer with no immutable
run/segment/member identity cannot use the scoped mutation; later producer work
must supply the real provenance. No provisional Stage A methods are borrowed.

### Representative synthetic values

These values were generated by the actual APIs with `seed()` in
`tests/test_recording_voice_assignments.py`, human name `Owner`, Remember OFF and
opaque ID `opaque-future-id`; then an immutable synthetic bundle was selected.
They are fixture values, not acceptance or runtime-readiness receipts.

Snapshot metadata:

```json
{
  "annotations_digest": "d801aa1fb7ddcc330a5e3173372ea6af4a3d08ec58074478e85aa5603e926658",
  "base_revision": 0,
  "checkpoint_digest": "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a",
  "effective_transcript_digest": "af801a2ee4a5d1f8349ef4494ad94c8a5df857d245c7e4df501630a2a901ff25",
  "input_digest": "8b59b8173ff331c811bf38d3ff6af2440c7c631d2ac0104cde54422a9a026d4f",
  "mapping_digest": "5da2e6d3f4504401952fa1b85936329e257675f43e47709552448bd4d3908b3d",
  "projection_digest": "03bcb55aa8975a3376fa11318cac7cfb741290cc2795dbdd71ae1a33f8bdf3a9",
  "recording_id": "recording",
  "revision": 2,
  "schema_version": 1,
  "selected_summary_input_digest": "8b59b8173ff331c811bf38d3ff6af2440c7c631d2ac0104cde54422a9a026d4f",
  "selected_summary_stale": false,
  "selected_summary_version_id": "synthetic-v1",
  "source_digest": "d797c2f7f0553ac246b26095fcd8fe579024f90807c489b62323faef348132f2",
  "visibility_digest": "b64f539fe320d673cf4b80e8d71f08f1ef45463d227cf2abb4091707e1f12396",
  "voice_evidence_digest": "cb917007b5eb9c94858612f0244607558cf6627f1cb29fca8aae61f0fc5584c6"
}
```

Contained synthetic producer manifest:

```json
{
  "artifacts": {
    "summary.md": "04ea7b2f63af5c6457d14027f28e4120caadfd2281daa5bddffbcef621bfde29"
  },
  "input_digest": "8b59b8173ff331c811bf38d3ff6af2440c7c631d2ac0104cde54422a9a026d4f",
  "recording_id": "recording",
  "schema_version": 1,
  "version_id": "synthetic-v1"
}
```

### Actual isolated check results

- Requested unfiltered Python gate: exit 1, ten files passed and one failed.
  The sole failed case is the existing
  `test_socket_archive_during_capture_stop_and_heartbeat`: the macOS workspace
  sandbox rejects AF_UNIX `bind()` with `PermissionError: [Errno 1] Operation not
  permitted`. Its other sixteen cases pass. This is failed gate evidence, not
  acceptance. No skip or weakening was added to the test or runner.
- The same eleven-file runner selection with only that named case deselected:
  exit 0, eleven files passed. Eight additional consumer regression files
  (review/admission/decisions, calibration, diarizer provenance, summarizer
  segments/prompt) also exit 0 after the final admission change.
- Requested scoped Ruff: exit 0. Requested eight-file Swift frontend parse:
  exit 0. Six frozen predecessor hashes and all assigned source/test ceilings:
  passed. Five new Python test files are runner-registered exactly once.
- `git diff --check`: exit 0. No commits, pushes, installs, private processing,
  model/inference work or acceptance receipts were performed or created.
  Main must rerun the unfiltered socket-capable gate, native semantic/render
  validation and full phase gates before accepting this provisional candidate.
