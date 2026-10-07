# Scarecrow Native CloudKit Transport and Session Contract

This freezes the unsigned Mac/iOS contract for CloudKit transport in the
Development environment. It documents code, record schemas, canonical asset
formats, zone synchronization, and fake-backed tests; it performs no Apple-side
mutation without entitlements.

## Current Local-Alpha Handoff — 2026-08-25

The current candidate is `b4684fa` plus the 2026-08-25 audio-worker repair. Its
unsigned Mac and iOS gates passed, and a Development-signed iPhone build was
installed for owner exercise. That is not transport acceptance: Start Recording
crashed before a WAV was captured, so no physical iPhone → Development CloudKit
→ Mac import → transcription round trip has succeeded. Do not use the local
gates, installation, or this document as a substitute for that vertical-slice
evidence.

The iOS audio-worker/main-actor boundary is now repaired and covered off-main in
the iOS gate, but no capture has been proven on the device. Before another
alpha, prove a bounded physical capture from a replacement build, then apply the
reviewed native navigation and status design in
`reports/2026-08-25-native-alpha-ux-mockups.html`. Production CloudKit and
TestFlight remain out of scope.

## Cloud Consumer Scope and Retention Gap (2026-10-07)

On macOS, the legacy CloudKit coordinator and its background zone-change polling consumer have been retired. The surviving Mac transfer path is local peer transfer: the authenticated Bonjour/TCP transport (`_scarecrow-pair._tcp` / `_scarecrow-xfer._tcp` over Network.framework with the pinned TLS profile) plus the local bridge client. The iOS phone fallback upload pipeline and the CloudKit record schemas (`SessionManifest`, `SessionChunk`, `SessionEvents`, `SessionAck`) remain defined, unchanged, and preserved in shared/iOS code; CloudKit account, container, schema, and entitlements are untouched.

Because the production Mac CloudKit consumer is retired, uploaded packages are retained in CloudKit with no wired consumer to drain or acknowledge them (the no-consumer retention gap). The phone upload contract remains fallback-only; retirement of Mac CloudKit polling does not qualify fallback, does not authorize deleting uploads from the device or cloud, and does not stand in for the exact `phone_import.json` receipt required before any purge. No replacement cloud receiver is implied or promised by this contract.

## Custom Record Zone

All Scarecrow sync records live in a dedicated custom record zone in the user's
private CloudKit database:

- Zone Name: `ScarecrowZone`
- Zone ID: `CKRecordZone.ID(zoneName: "ScarecrowZone", ownerName: CKCurrentUserDefaultName)`

The custom zone enables CloudKit record zone change tracking (`CKFetchRecordZoneChangesOperation` / `database.recordZoneChanges`), server change token pagination, and multi-device sync without requiring query indexing (`CKQuery`), manual session ID coordination, or singleton latest-session pointers.

## Record Types and Names

Record names are deterministic within the custom zone:

- `SessionManifest`: `manifest-<sessionID>`
- `SessionChunk`: `chunk-<sessionID>-<first 16 characters of manifest_digest>-0`
- `SessionEvents`: `events-<sessionID>-<first 16 characters of manifest_digest>`
- `SessionAck`: `ack-<sessionID>`

### Record Schemas

`SessionManifest` fields:

| Field | CloudKit type | Description |
| --- | --- | --- |
| `session_id` | String | Unique session identifier |
| `manifest_digest` | String | SHA-256 digest of canonical manifest identity |
| `manifest` | Asset | Canonical UTF-8 JSON manifest document asset |
| `chunk_count` | Int64 (1) | Audio chunk count |
| `total_bytes` | Int64 | Audio byte count |
| `v` | Int64 (1 or 2) | Document schema version (1 = audio only, 2 = audio + events) |
| `events_asset` | Asset (optional) | Canonical JSONL events asset (v2) |
| `events_bytes` | Int64 (optional) | Events asset byte count (v2) |
| `events_sha256` | String (optional) | SHA-256 digest of events asset (v2) |

`SessionChunk` fields:

| Field | CloudKit type | Description |
| --- | --- | --- |
| `session_id` | String | Unique session identifier |
| `n` | Int64 (0) | Chunk index |
| `sha256` | String | SHA-256 digest of WAV bytes |
| `manifest_digest` | String | Manifest digest linking this chunk to its manifest |
| `bytes` | Asset | 16 kHz mono PCM16 WAV audio asset |

`SessionEvents` fields:

| Field | CloudKit type | Description |
| --- | --- | --- |
| `session_id` | String | Unique session identifier |
| `sha256` | String | SHA-256 digest of canonical JSONL events asset |
| `manifest_digest` | String | Manifest digest linking these events to their manifest |
| `events` | Asset | Canonical JSONL events asset |
| `total_bytes` | Int64 | Events asset byte count |

`SessionAck` fields:

| Field | CloudKit type | Description |
| --- | --- | --- |
| `session_id` | String | Unique session identifier |
| `receipt_digest` | String | SHA-256 digest of canonical `phone_import.json` receipt |
| `receipt` | Asset | `phone_import.json` receipt asset |
| `acknowledged_at` | Date | Timestamp of import acknowledgement |
| `status` | String ("imported") | Processing status |

## Canonical Assets

### 1. Canonical Manifest Asset (`SessionManifestDocument`)

The `manifest` asset is canonical UTF-8 JSON with sorted keys, ISO 8601 dates, and no escaped slashes.

- Manifest digest (`manifest_digest`): SHA-256 of the canonical identity fields (excluding the derived `chunk_record_name` and `events_record_name`).
- Derived record names are generated using the first 16 characters of `manifest_digest` and inserted into the final canonical manifest document.
- Decoding validates both the digest and deterministic record names.

### 2. Versioned Canonical JSONL Events Asset (`ScarecrowEventsAsset`)

Session events are serialized as canonical JSON Lines (JSONL), one sorted-key JSON object per line terminated by `\n`.

Supported event kinds:
- `note`: Phone notes typed during recording (`text`, `timestamp`, `id`)
- `context`: Active context hints (`text`, `metadata.key`, `timestamp`, `id`)
- `task`: Action items and tasks (`text`, `metadata.completed`, `timestamp`, `id`)
- `speaker_hint`: Speaker labels and names (`speaker_label`, `speaker_name`, `timestamp`, `id`)
- `lifecycle`: Recording lifecycle milestones (`lifecycle_event`, `metadata`, `timestamp`, `id`)

### 3. Deterministic Import Receipt (`phone_import.json` / `PhoneImportReceipt`)

When a package is imported on macOS, a deterministic receipt is created containing:
- `v`: Receipt schema version (1)
- `session_id`: Unique session identifier
- `manifest_digest`: SHA-256 digest of imported manifest
- `audio_sha256`: SHA-256 digest of imported audio
- `events_sha256`: SHA-256 digest of imported events asset (if present)
- `audio_byte_count`: Audio byte count
- `events_byte_count`: Events asset byte count (if present)
- `imported_at`: ISO 8601 import timestamp
- `event_counts`: Map of event counts by kind (`note`, `context`, `task`, `speaker_hint`, `lifecycle`)
- `status`: Import status string (`"imported"`)

## Retired Mac Synchronization and Shared Primitives

Historically the Mac consumer drained uploaded packages by polling the custom zone:
paginated `CKFetchRecordZoneChangesOperation` / `database.recordZoneChanges` batches
keyed by `CKServerChangeToken` / `ScarecrowServerChangeToken`, expired-token resets
(`CKError.changeTokenExpired`), durable cursors in `ScarecrowCursorStore`, and
`SessionAck` writes after import. That Mac-side consumption is retired: no Mac
process polls the zone, advances a cursor, or writes an acknowledgement. The shared
primitives remain in shared/iOS code for the phone upload side; their presence does
not mean the phone actively polls a cursor today.

Shared error mapping remains accurate: `CKError.partialFailure` maps to
`ScarecrowCloudError.partialFailure` with itemized error descriptions. Packages
remain self-contained: the phone still delivers without manual session ID or pointer
coordination, and Mac discovery now happens through the authenticated local peer
transfer session rather than zone polling. The surviving Mac receive path commits
canonical packages through the local canonical committer and returns the exact
`phone_import.json` receipt (see the retention boundary above).

## INV-10 Invariant Guarantees

- **Durable Close**: Audio WAV and events assets must be durably closed and flushed before hashing, byte counting, or staging.
- **Deterministic Record Order**: `SessionChunk` and `SessionEvents` records are saved to CloudKit *before* `SessionManifest`; `SessionAck` remains defined for the phone upload side, and no Mac production acknowledgement is written (retention boundary above).
- **Surfaced Bounded Waits**: All shared operations report fine-grained progress across every phase (`.validating`, `.stagingEvents`, `.stagingManifest`, `.savingChunk`, `.savingEvents`, `.savingManifest`, `.fetchingChanges`, `.importingPackage`, `.acknowledging`, `.complete`) and place finite timeouts around potentially blocking operations.
- **Legacy Package Compatibility**: The local canonical importer cleanly decodes and imports legacy v1 manifests (audio-only without events assets).
- **Local Canonical Receipt Path**: The surviving Mac nearby receiver stages and validates the phone's byte-identical package, then commits it through `ScarecrowMacCanonicalCommitter.commitStaged`, which writes the canonical `phone_import.json` receipt and quarantines invalid or colliding packages.
