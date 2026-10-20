# Preliminary pipeline qualification (Task31.1 / provisional Task31.2)

This is a synthetic-authoring contract and deterministic scorer, not a model,
voice-admission, runtime, playback, capture, routing, suppression, or activation
receipt. The Task31.1 validator/scorer imports only the Python standard library.
Task31.2 mock replay additionally imports the candidate production batch coordinator
and existing NumPy, with synthetic dependencies. Both consume explicit JSON
files; it does not discover sessions, inspect recordings, decode audio, load
models, contact a network, install dependencies, or change the daemon.

## CLI and fake examples

From the candidate checkout, use the existing shared interpreter:

```sh
SCARECROW_TEST_PYTHON=/Users/dave/Documents/Projects/scarecrow/.venv/bin/python \
SCARECROW_TEST_FILES=tests/test_pipeline_qualification_metrics.py,tests/test_pipeline_qualification_replay.py \
bash scripts/run_test_suite.sh
```

To construct a fully fake corpus using the checked-in test fixture and run both
commands (the temporary JSON is an explicit input, not a receipt):

```sh
export SCARECROW_TEST_PYTHON=/Users/dave/Documents/Projects/scarecrow/.venv/bin/python
export PYTHONPATH="$PWD"
qualification_scratch=$(mktemp -d "${TMPDIR:?}/pipeline-qualification.XXXXXX")
trap 'rm -rf "$qualification_scratch"' EXIT
"$SCARECROW_TEST_PYTHON" - "$qualification_scratch/fake.json" <<'PY'
import json
import runpy
import sys
from pathlib import Path
fixture = runpy.run_path("tests/test_pipeline_qualification_metrics.py")
Path(sys.argv[1]).write_text(json.dumps(fixture["corpus"]()), encoding="utf-8")
PY
"$SCARECROW_TEST_PYTHON" benchmarks/pipeline_qualification.py validate "$qualification_scratch/fake.json"
"$SCARECROW_TEST_PYTHON" benchmarks/pipeline_qualification.py score "$qualification_scratch/fake.json"
```

`validate` returns `VALID_SCHEMA` and `score` returns `QUALIFIED_SYNTHETIC` only
with structurally valid, digest-bound JSON, at least three independent held-out
recording groups and positive lexical and gold-speaker denominators in each
recording group. Both commands return `UNQUALIFIED` and exit 2 for malformed,
invalid or insufficient evidence. The pure `validate_corpus` API can validate
small synthetic schemas without asserting statistical sufficiency.
Success exits 0. Every result includes the schema receipt; no output file is
created. CLI syntax errors, duplicate JSON keys, nonfinite numbers, missing files,
and directory/stdin/discovery inputs fail closed. `--help` exits 0.

## Compatibility and asset recipes

`manifest.py` exports `SCHEMAS`, `SCHEMA_VERSION`, `SCHEMA_HASH`,
`schema_receipt()`, the required-field tuples, and all validators. Descriptor and
primitive implementation lives in the package `__init__.py`; arithmetic lives
in `metrics.py`. All remain under the 800-line ceiling. JSON objects retain extra legacy
fields. Recursive finite-value validation covers all objects, lists and extras
before schema acceptance or scoring, including exponent overflow such as `1e999`. Unknown values are never replaced by invented provenance.

The compatibility tuple is model ID, checkpoint revision, dimension,
normalization (`l2` or `none`), extraction kind (`exact_excerpt` or
`legacy_centroid`), preprocessing revision, scoring revision, and calibration
receipt ID. Threshold compatibility requires every tuple component to be
resolved and exactly equal. Unlike extraction kinds never share thresholds.
`validate_compatibility(..., eligible=False)` retains explicit null/`unknown`
components for schema authoring. Eligibility and corpus scoring reject them.
Fake revisions and fake calibration IDs establish arithmetic tests only.

Recipes were inspected as configuration text at isolated baseline
`1bdc0cf31d3a60cb1b7c68b25d6b54b7e017e247`, without importing configuration or
loading assets:

| Route | Model ID | Checkpoint revision | Asset/license/runtime state |
| --- | --- | --- | --- |
| Configured ASR, `scarecrow/config.py:192` | `mlx-community/parakeet-tdt-1.1b` | null (unknown) | UNQUALIFIED |
| Configured diarizer, `scarecrow/config.py:375` | `pyannote/speaker-diarization-3.1` | null (unknown) | UNQUALIFIED |
| v2TDT candidate | null (not pinned) | null (unknown) | Complete licensed local assets required before later measurement |
| Optional Community1, existing benchmark alias | `pyannote/speaker-diarization-community-1` | null (unknown) | Complete licensed local assets required before later measurement |

`BASELINE_RECIPES` preserves these unknown revisions. Configured IDs are not
resolved checkpoints. Complete hashes/revisions/licenses/access and separately
authorized runtime evidence belong to later gates; this task downloads nothing
and changes no defaults. An unidentified cross-repository daemon remains unknown.

## Clock and frozen source-span contract v1

The 17 clock fields in the receipt below are required, including explicit null
positions when unavailable. Each null position or routing/AEC revision requires
nonempty `unknown_reason` and `evidence_kind`. Positions are nonnegative integers,
sample count is positive when known, rate is positive, and channel layout is an
ordered unique list of channel names (for example `["mic"]`). Available clocks
require known sample and monotonic positions. Known durations must agree within
one nanosecond of sample rounding. Capture generation is a nonnegative integer;
clock epoch and segment identity remain explicit.

A span map has `frozen: true`, an ordered `spans` list, and its canonical digest.
Same-source/segment/epoch adjacent spans must be contiguous in known sample and
monotonic coordinates. Gaps and VAD discontinuities require explicit unavailable
span entries. A changed source/segment/epoch resumes available only with
`evidence_kind: "verified_clock_offset"` and an `offset_receipt_id`; otherwise it
stays unavailable. Unresolved transitions survive unavailable spans with null
positions; an intervening null gap cannot establish the new clock. An unchanged
clock may resume after an honest explicit null gap. Null positions are never inferred from elapsed integers,
bridge arrival, or another source's clock. System-only gaps must retain the
microphone's honest clock. Batch spans do not prove per-word or whole-entry
speaker membership.

Task31.1 owns validation fixtures only. Voices5.1 owns capture/window-drain/batch
stamping and durable source-clock production; Capture22.1 consumes routing/AEC
boundary evidence. This schema receipt is not a production-clock receipt.

## Projection and excerpt contracts v1

Projection snapshots bind recording ID, schema/base/current revision, source
prefix/checkpoint, mapping and mapping digest, effective fields, visibility,
selected summary version ID, and projection digest. `mapping_digest` hashes the
supplied mapping. `projection_digest` hashes the entire snapshot except itself,
including extra preserved fields. This validates the wire, not a second correction
projection API. Task1.2 owns the sole pure `recording_document_projection.py` API;
the store owns locking and publication. Its callable contract is
`snapshot_for_job(recording_id, expected_revision)` and guarded idempotent
`select_summary_version(recording_id, version_id, expected_revision, mutation_id)`.
Selected bundles must preserve originals and expose recording/input digest and
stale/current distinction; this scorer does not validate or generate bundles.

`human_history` requires `retained_operations`, `base_revision`,
`earliest_undoable_revision`, `retained_count`, `retained_bytes`, and
`compaction_state` (`none`, `compacted`, or `byte_budget`). Actual count must equal
list length and not exceed 100; actual canonical operation-list bytes must equal
`retained_bytes` and not exceed 2 MiB. Revision bounds are checked. Byte budget
wins visibly. `machine_stream` separately requires `checkpoint`, `deltas`, and
`byte_budget`; checkpoint/delta canonical bytes must fit the declared budget,
which is positive and at most 2 MiB. It cannot share human undo capacity.
Operations/checkpoints are opaque supplied data: producers must enforce actual
mutation semantics, preserve unsupported overlays and read-only raw text/summary,
and use a compatibility reader checkpoint as the sole rollback baseline after a
schema bump. Structural validation does not certify those producer behaviors.

Excerpts must identify contained exact source samples with matching recording,
asset, rate, and channels, a source digest, immutable artifact ID, whole canonical
PCM digest, complete exact-excerpt compatibility, confirmed singleton
`membership` (`speaker_id`, `evidence_kind: "exact_excerpt"`, `confirmed: true`),
pages and an excerpt digest. Batch/overlap/ambiguous membership is ineligible.
Pages require `artifact_id`, `pcm_digest`, zero-based `cursor`, contiguous byte
`offset`, and `byte_count`. Each raw page is at most 64 KiB and its supplied JSON
metadata is below the 256 KiB frame cap. Total bytes equal sample count times
channel count times four. The agreed v1 producer/consumer field `pcm_format` is
mandatory and exactly `f32le_interleaved`: immutable float32 little-endian
interleaved PCM, with one or two channels. Omitted, unknown or incorrect formats
are rejected without legacy defaults. Offsets and positive page byte counts must
align to complete interleaved frames (`4 * channels` bytes); partial pages or
truncated final frames fail even when total bytes otherwise match.
`excerpt_digest` binds the complete metadata except itself. These validators do not decode source audio or verify
actual PCM bytes/page payloads; downstream producers must prove those bytes and
bound the complete transport frame, not merely this metadata.

Voices3.1 owns exact-sample decoding/paged PCM transport. Voices3.2 owns isolated
worker embedding, reference persistence and buffer production; Voices6.1 consumes
that worker seam. Native must verify the whole PCM digest and schedule frame 0
from that canonical buffer, never seek independently in FLAC. User naming may
persist while enrollment stays pending/unqualified; such vectors cannot create
automatic names. Remembering defaults ON with explicit OFF respected. These are
producer obligations, not execution claims from schema acceptance.

## Corpus identity and scoring

Corpus inputs carry an actual and expected compatibility tuple, explicit artifact
ID-to-hash bindings, the receipt version/hash, a nonnegative integer seed, and
entries. Entries require all clock/span/projection/excerpt evidence, explicitly
supplied lexical tokens and speaker intervals, name dictionaries and gold
provenance (`annotation_id`, `annotator`, `evidence_kind`). `gold_digest` binds
reference words, gold segments, gold names and provenance together. Missing gold
or provenance is invalid. Empty explicit gold is silence, not missing annotation.
Speaker intervals are finite positive half-open seconds relative to excerpt frame
0, within the excerpt. No automatic word normalization occurs.

Partitions are `train`, `calibration`, and `held_out`; only held-out entries are
scored. Reuse of a recording identity, source identity/content digest, excerpt
identity/metadata digest or canonical PCM digest across partitions is rejected.
A reused source ID or source digest claiming different recording IDs is rejected
anywhere in the corpus before group sufficiency or bootstrap. Multiple real
excerpts of one recording remain a single recording group for intervals. Artifact
hash mismatches, expected revision/route drift, mapping/projection drift, changed
excerpt metadata and schema drift all return UNQUALIFIED. Digests bind supplied
claims only: jointly changing expected and actual evidence cannot be detected
without an independent captain-frozen receipt. No external file is hashed here.

WER uses exact Levenshtein alignment with deterministic diagonal, deletion,
insertion tie order and returns S/D/I/N and the full alignment. Reference
`[a,b,c]`, hypothesis `[a,x,c,d]` yields S1 D0 I1 N3, WER 2/3;
`[a,c]` yields D1 N3, WER 1/3. Silence `[]` with `[x]` has WER null,
I1 and a separate silence insertion count. Zero recording-level lexical
denominators cannot qualify confidence bounds.

Diarization unions duplicate tracks, retains simultaneous distinct speakers, and
uses zero collar. DER uses one global one-to-one speaker assignment maximizing
total overlap across every excerpt, fixed across the whole recording
(`global_one_to_one_v1`). Excerpt-relative seconds are placed using explicit
`archive_sample_start / sample_rate` only under a common source ID/digest and
source/segment/epoch/generation/rate clock with consistent archive and monotonic
coordinates (within two nanoseconds of start rounding). Missing or ambiguous common clock
evidence is UNQUALIFIED; arrival/elapsed values never supply offsets. The fixed
recording mapping scores each excerpt; counts aggregate by recording for bootstrap.
Consecutive gold A then B excerpts against continuous X yield confusion 1 over
gold speaker-time 2, DER 0.5, rather than independent excerpt renaming. Gold A
`[0,2]`, B `[1,3]` has **four speaker-seconds**; matching X/Y yields DER zero,
including when anonymous labels are swapped. A single X `[0,3]` yields missed 1,
false alarm 0, confusion 1, denominator 4, and **DER 0.5**. X can map to A or B,
but cannot change identity outside their overlap. Overlap adjacency, including
connected chains, never establishes speaker equivalence. For A `[0,4]`,
B `[3,6]`, C `[5,7]` versus X `[0,7]`, X maps to A: missed 2, false alarm 0,
confusion 3, denominator 9, DER 5/9. Temporal signatures break anonymous-cluster
assignment ties for diarization only. All equally optimal speaker correspondence
is treated as ambiguous for names, independent of anonymous labels or supplied
names. Corpus DER intervals use these same default error counts.

JER uses a separate optimal Jaccard assignment, counting unmatched gold speakers
as error 1 and averaging over gold speakers. Count error is the absolute difference
in unique speaker counts. Name confusion is incorrectly named speaker-time divided
by explicitly named gold speaker-time after the DER mapping; unknown/missing
names and ambiguous correspondence have separate unknown time and are not
silently guessed. Names never select the diarization mapping. Simultaneous
A/Alice and B/Bob against X/Alice and Y/Bob have unknown name-time 2,
confusion-time 0, including after X is renamed Z. Unambiguous matches retain
ordinary correct/incorrect name scoring. Supplied vector cosine
checks finite nonzero dimensions and declared L2 normalization, with no thresholds.

Confidence bounds resample whole recording groups, not words or excerpts, using
`random.Random(seed)`, 1,000 bootstrap replicates and empirical 2.5/97.5 percentiles.
Ratios sum numerators/denominators per resample. Groups are sorted before seeded
sampling. Fewer than three groups or a zero group denominator is UNQUALIFIED;
three is a preliminary arithmetic guard, not a powered statistical study.

## Runner integration hunk

The new test runs exactly once. The runner discovers it as `tests/test_*.py`
(this section first recorded a hand-registered `TEST_FILES` entry; the manifest
was retired 2026-10-19), and already uses the candidate ROOT as PYTHONPATH when
an external interpreter is supplied.

## Exact schema receipt

Task31.1 retains preliminary schema version 1. The corrected DER rule changes
the receipt hash alongside source-identity, null-gap transition, ambiguous-name
and recursive finite-value rules. C1 also binds the agreed mandatory excerpt
field `pcm_format` and canonical float32 geometry/page-alignment rules. Preliminary
schema acceptance does not qualify any model or production system.
This receipt establishes synthetic schema/arithmetic semantics only.

Hash input is UTF-8 canonical JSON of `{"schema_version": 1, "schemas": SCHEMAS}`:
sorted object keys, compact separators, unescaped Unicode, no nonfinite numbers.
Ordered required-field arrays and rule descriptors are included in the hash.
Mapping, span, gold and projection/excerpt hashes use the same encoding.

```json
{
  "schema_version": 1,
  "schema_hash": "62afa42c937398cfe97cfa929bbc7cc2c57819f5a5ba4d97ce2789c7b61bf85e",
  "required_fields": {
    "compatibility": [
      "model_id",
      "checkpoint_revision",
      "dimension",
      "normalization",
      "extraction_kind",
      "preprocessing_revision",
      "scoring_revision",
      "calibration_receipt_id"
    ],
    "clock": [
      "schema_version",
      "recording_id",
      "capture_generation",
      "clock_epoch_id",
      "source",
      "segment_id",
      "audio_asset_id",
      "sample_rate",
      "channel_layout",
      "archive_sample_start",
      "sample_count",
      "monotonic_start_ns",
      "monotonic_end_ns",
      "routing_revision",
      "aec_revision",
      "availability",
      "config_digest"
    ],
    "span_map": [
      "frozen",
      "spans",
      "digest"
    ],
    "projection": [
      "schema_version",
      "recording_id",
      "base_revision",
      "current_revision",
      "source_prefix",
      "source_checkpoint",
      "mapping",
      "mapping_digest",
      "effective_fields",
      "visibility",
      "selected_summary_version_id",
      "human_history",
      "machine_stream",
      "projection_digest"
    ],
    "excerpt": [
      "schema_version",
      "recording_id",
      "audio_asset_id",
      "source_digest",
      "archive_sample_start",
      "sample_count",
      "sample_rate",
      "channel_layout",
      "artifact_id",
      "pcm_digest",
      "pcm_format",
      "compatibility",
      "membership",
      "pages",
      "excerpt_digest"
    ],
    "entry": [
      "recording_id",
      "partition",
      "source_id",
      "source_digest",
      "excerpt_id",
      "excerpt_digest",
      "clock",
      "span_map",
      "projection",
      "excerpt",
      "reference_words",
      "hypothesis_words",
      "gold_segments",
      "hypothesis_segments",
      "gold_names",
      "hypothesis_names",
      "provenance",
      "gold_digest"
    ],
    "corpus": [
      "schema_version",
      "schema_hash",
      "compatibility",
      "expected_compatibility",
      "artifact_hashes",
      "entries",
      "seed"
    ]
  }
}
```


## Provisional Task31.2 replay boundary

This implementation is isolated and provisional against the exact integrated
Task31.1 seeds. Main phase acceptance remains pending. It establishes no accepted
dependency, neural qualification, native latency, private processing, enrollment,
live capture, daemon comparison, or local-execution authority. Clock v1, schema
version/hash, canonical `f32le_interleaved` four-byte geometry and all Task31.1
fixtures are unchanged.

`mock-replay` runs the actual candidate `BatchCoordinator`, production drain
policies, job admission, per-source futures, generation fences, breaker probe
settlement, result callbacks and final shutdown drain. Only the recorders,
transcriber, FIFO executor and clock are synthetic. It never constructs the
production transcriber, opens a capture/session, contacts a network, changes the
parent environment, installs dependencies or writes production source files.
Fake recorders carry exactly representable synthetic sample labels in little-endian
float32 arrays, with accepted synthetic energy metadata. This exercises drain
orchestration rather than acoustic VAD, PCM decoding or a clock producer. Neural
retry behavior is a bounded fake RPC test, not proof of the daemon retry protocol.

Request format (synthetic metadata only):

```json
{
  "synthetic": true,
  "corpus": {"identity": "fake-pilot"},
  "snapshot": {"revision": "fake-r1"},
  "sample_rate": 16000,
  "window_samples": 16,
  "queue_capacity": 4,
  "delay_seconds": 0,
  "deadline_seconds": 300,
  "streams": [
    {"id": "fake-mic", "source": "mic", "sample_count": 35},
    {"id": "fake-sys", "source": "sys", "sample_count": 19}
  ]
}
```

One or two unique MIC/SYS streams are supported. Samples are bounded to 100,000,
window size to 65,536 and queue capacity to 2–32 jobs. IDs are `stream-id:index`;
every original belongs exactly once to delivered, explicitly lost or remaining
work. Results have digest-bound batch IDs, original IDs/counts, explicit padding
and a final-tail marker. Padding is metadata only; it never enters original
samples or RTF denominators. `original_audio_seconds` covers the requested stream;
`delivered_original_audio_seconds` is the explicitly labeled denominator for
`synthetic_rtf`. Fake RTF is arithmetic, never native/render latency qualification.

Without `events`, full windows poll in SYS/MIC order and the entire nonmultiple
tail goes through production shutdown flush (MIC/SYS order). Optional `events`
are bounded to 10,000 objects, each containing `action`, optional `feed` mapping
of stream IDs to at most one window, and optional `advance_seconds`. Actions are
`poll`, `pause`, `rotation`, `flush`, `submit`, `tick`, `fence`, `breaker`,
`unavailable`, and `cancel`. Pause drains queue behind an in-flight source;
rotation calls boundary drain and resets windows. `submit` destructively drains
and exercises production busy rejection. `fence` toggles production generation
fencing, `breaker` injects three failures, and `unavailable` parks a one-second
fake backoff. Future waits advance the owned fake clock only, bounded by both
the production wait limit and the request deadline. No sleeps or worker threads
are introduced. Recorder backlog is bounded to two windows per source. Explicit
event schedules which leave work unconsumed remain incomplete.

All mock results are `status: UNQUALIFIED`, independently of execution:

| Execution | CLI exit | Evidence |
| --- | --- | --- |
| COMPLETE | 0 | Entire planned work accounted; explicit losses remain visible |
| FAILED | 1 | Cancel, bounded-buffer violation or fake worker failure; partial results retained |
| INCOMPLETE | 2 | Deadline, production drain timeout or unfinished source work; never a quality FAIL |
| NOT_STARTED | 2 | Local route refused before any loading |

`lost_sample_ids`, production `loss_counters`, `backlog_samples` and
`remaining_work_sample_ids` distinguish discarded/undelivered originals from
remaining buffered/unfed work. Cancel/timeout always fence results and close the
owned fake executor in `finally`; the mock owns no OS child. `--output` publishes
partial or complete synthetic evidence atomically to an explicit JSON path.
Progress JSON flushes to stderr after every bounded event and at cleanup; all
synthetic waits are immediate, so no worker wait can hide progress for 15 seconds.
The code does not implement a neural child cleanup claim while its protocol is
missing.

Resource observations separate parent RSS from each explicitly owned child PID,
with bytes, monotonic seconds and `sampling_interval_seconds` (default one second,
plus initial/final observations). RSS unavailability is null. Children are an
empty list for mock mode, never attributed to the parent. Device memory (bytes)
and utilization (percent) are explicitly unavailable; fake counters are not
substituted for device evidence. No device runtime is loaded to gather counters.

## Resume and shards

The full input/schedule, corpus metadata and snapshot metadata each have a
canonical SHA-256 binding. Evidence has its own canonical digest. Resume rejects
changed snapshots, corpora, scheduling, duplicate batch/sample IDs, source drift,
padding drift and missing saved results. Synthetic resume recomputes the entire
production-seam prefix and reconciles saved results exactly once in the output;
it never trusts saved evidence to skip inference. This deliberately does not
invent a neural worker resume API. Digests bind supplied claims, not independent
runtime identity or real assets.

Stream shards are explicit `(index,count)` selections of the frozen input.
Counts cannot exceed stream count; custom event schedules cannot be sharded.
Each shard binds the full input and its selected stream plan. Merge rejects stale,
duplicate, malformed or mismatched shards and validates complete original-sample
accounting. Missing shards retain the supplied partial results and list missing
indices with INCOMPLETE; cancelled/failed shards retain FAILED execution. Shards
measure independent source replays, not simultaneous MIC/SYS contention. A full
unsharded replay is needed to exercise cross-source ordering.

These commands are future synthetic throughput-pilot/shard examples using an
explicit `fake-pilot.json` like the request above and the existing shared venv;
they do not authorize local neural or private execution:

```sh
qualification_python=/Users/dave/Documents/Projects/scarecrow/.venv/bin/python
"$qualification_python" benchmarks/pipeline_qualification.py mock-replay fake-pilot.json --output pilot.json
"$qualification_python" benchmarks/pipeline_qualification.py mock-replay fake-pilot.json --resume pilot.json --output resumed.json
"$qualification_python" benchmarks/pipeline_qualification.py mock-replay fake-pilot.json --shard-index 0 --shard-count 2 --output shard-0.json
"$qualification_python" benchmarks/pipeline_qualification.py mock-replay fake-pilot.json --shard-index 1 --shard-count 2 --output shard-1.json
"$qualification_python" benchmarks/pipeline_qualification.py merge-shards fake-pilot.json --shard-count 2 --shards shard-0.json shard-1.json --output merged.json
```

The predecessor runner contained 211 registrations, including the Task31.1 test
once. Task31.2 adds `tests/test_pipeline_qualification_replay.py` exactly once,
for 212. All tests import candidate benchmark/production sources through the
runner's candidate `PYTHONPATH`; no direct pytest invocation is needed.

## Owner-gated local qualification remains unavailable

`local` always returns UNQUALIFIED/NOT_STARTED before opening even the requested
JSON file, importing production batching/neural/device modules, changing parent
environment or constructing anything. Its precise missing receipts are:

1. Owner local/private-execution authority.
2. Voices3.2/6.1 shared isolated offline worker protocol.
3. Pinned checkpoint/cache hashes, licenses and dependency/runtime identity.
4. Voices5.1 durable clock v1/source-span producer receipt.
5. Voices3.1 canonical PCM digest/buffer producer receipt.
6. Native render/frame-0 identity and latency receipt.
7. Deferred owner-authorized cross-repo models-runtime-identity receipt for daemon comparisons.

Future owner-authorized local execution must consume that shared worker/protocol,
validate pinned offline cache/dependencies/runtime identity before construction,
and own bounded IPC/queues/deadlines/cancellation/child teardown. Capture callbacks
must never load, infer or wait; the parent environment must stay unchanged. The
current loader that reenables networking is deliberately never called. Local
pinned-adapter receipts could identify only that route; they cannot qualify an
unidentified daemon or native render timing. No guessed adapter API or alternate
model is provided here. Even owner approval alone cannot make the absent shared
protocol available.

## Provisional Task31.3: Stage A identity/echo harness

The exact stopped, tested Task31.2 seeds were reconstructed and hash verified
before this slice. Task31.1/31.2 dependency acceptance and Main phase acceptance
remain pending. Task31.3 is reversible isolated benchmark code only. Its receipt
has `harness_stage_a_status: COMPLETE` or `REJECTED`, separately from
`runtime_qualification_status: UNQUALIFIED` and `status: UNQUALIFIED`.
`stage_a_receipt` binds the input digest and frozen schema, declares harness-only
scope, and records predecessor/phase acceptance as pending.
A successful harness command exits 0; rejection and every Stage B result exit 2.
Neither fake calibration IDs nor fake replay/identity/echo receipts qualify a
producer, enrollment, calibration, runtime, playback or restore operation.

The explicit JSON commands are `identity`, `echo` and `stage-b`. They accept the
same explicit-file JSON rules as the earlier commands; `--output` atomically
writes a synthetic report only. Their public pure APIs are `score_identity`,
`score_echo` and `validate_stage_b`. No discovery, network, inference construction,
reference-store mutation, source-text mutation, capture or daemon change occurs.
Test fixture constructors `identity_spec()` and `echo_spec()` in
`tests/test_pipeline_qualification_identity_echo.py` are fully fake examples.

Identity input supplies `synthetic: true`, `compatibility`,
`expected_compatibility`, `references`, `queries` and `policies`. Every vector
row supplies `original_id`, `source_id`, `run_id`, `turn_id`, `revision`,
`evidence_id`, `clock`, `span_map`, `excerpt`, `vector`, `compatibility` and
`partition`. The clock/span/excerpt fields use the unchanged Task31.1 validators;
excerpt and vector tuples must match. References require `speaker_id` and
`reference_state` (`fake_calibrated` or `pending_confirmed`), and are calibration
only. Pending confirmed references remain visible in
`excluded_pending_evidence_ids` and never supply suggestions. This harness has
no path to mark an actual reference calibrated: accepted Task32.1 evidence is
still required for production suggestions. Queries carry explicit `gold_person`
(null means unknown), used for counts only. Gold never selects identity mapping,
retention, thresholds or policy. Reference/query reuse and recording/PCM/source
content reuse across calibration and held-out partitions are rejected.

Policies require the exact eight-field compatibility tuple plus explicit
`threshold` and `margin`. Every tuple component must be fully resolved and equal;
legacy centroid thresholds such as .70/.55 cannot transfer to exact excerpts.
Per-person scores are maximum supplied-vector cosine over retained references.
Tied top scores produce unknown even with margin zero. Pending references cannot
break ties. Decisions preserve all original IDs and report score, margin,
retained evidence IDs, `source_visible: true` and `enrolled: false`.

Retention comparisons produce digest-bound calibration-only snapshots for
1/3/5/10/diverse in temporary in-memory fake-vector stores. Numeric retention
uses evidence-ID order. Diverse uses deterministic farthest-first cosine
selection, capped at five, without gold. All supplied policies are reported;
none is selected from gold scores. Held-out reporting uses the first explicitly
supplied frozen policy at limit five. Five remains the current production limit;
this experiment changes no production policy. Numerators and denominators are
reported separately, including explicit zero denominators:

| Count | Numerator | Denominator |
| --- | --- | --- |
| wrong_person | Known queries assigned a different person | Known queries |
| unknown_person_named | Unknown queries assigned any person | Unknown queries |
| unknown_rejection | Unknown queries with no suggestion | Unknown queries |
| known_recall | Known queries assigned the correct person | Known queries |
| rejected_known | Known queries with no suggestion | Known queries |

Echo input supplies synthetic identity, exact compatibility and bounded `pairs`.
Each pair has `pair_id`, one `factor`, `baseline` and `variant` events. Events add
`factors` and explicit `gold_duplicate` to the fake vector/event fields. The
nine causal fixtures vary exactly one factor: deliberate repetition, person,
overlap, gain, delay, excluded-app MIC residual, ordered channels, routing revision
or far-reference availability. Other payload changes are rejected; channel/route
changes must also update their digest-bound clock/excerpt metadata. Gold duplicate
annotations affect counts only. The synthetic shadow rule requires matching
explicit person/route/channel provenance, far reference available on both sides,
no deliberate repeat/overlap/excluded MIC and cosine at least .99. This constant
belongs solely to the fake harness, not a production calibrated echo threshold.
Delayed/gain-shifted fake duplicates remain separately represented. Missing or
unknown far reference retains a visible candidate under single-tap INV9.

`duplicate_recall` divides correctly flagged gold duplicates by gold duplicates;
`repetition_false_duplicate` divides flagged deliberate repeats by deliberate
repeats. `accepted_deletions` is always zero over all decisions: these are shadow
scores. Every restore fixture copies the exact original evidence ID and all other
IDs; it never applies a restore to a store. Actual canonical restore events remain
a Task32.3 gate requiring accepted Voices5.1/6.1 evidence.

## Stage B: fail-closed adapter receipt boundary

Stage B runs under Task32.1 after actual producer artifacts become available. In
this candidate, actual receipt APIs and an authoritative acceptance verifier are
absent. `validate_stage_b` consequently has **no accepted outcome** and always
returns UNQUALIFIED/NOT_STARTED with `processed_inputs: 0`, without undoing names.
Missing artifacts are listed by exact required gate before any event validation:

| Boundary | Required accepted evidence |
| --- | --- |
| excerpt | Voices3.2 exact excerpt; Voices5.1 source clock |
| generation | Both producer receipts plus Task32.0 actual smoke |
| matching | Generation receipts plus Task32.1 candidate-bound calibration/held-out |

For adversarial structural testing only, benchmark envelopes supply
`receipt_digest`, `accepted`, `synthetic` and `binding`; these field names are
**not a proposed actual producer API**. The frozen expected binding includes
candidate/runtime/calibration digests, compatibility, the complete event,
playback/embedding buffer digests and independently supplied receipt hashes.
The validator rejects absent, fake, unqualified, malformed, self-digest-drifting,
wrong-hash or mismatched envelopes. Exact event comparison covers bounded ordered
spans, source samples, ordered channel layout, sample rate, audio identity,
preprocessing/scoring/model revisions, config, route, epochs and explicit gaps.
Both playback and embedding digests must equal the canonical excerpt PCM digest.
Historical centroids cannot substitute for exact excerpt provenance. Even matching
claimed `accepted: true` metadata is refused because it cannot prove actual
producer/runtime acceptance. There is no fake-to-real promotion or producer load.

The runner adds identity/echo exactly once: 212 registrations become 213. Required
focused acceptance uses candidate ROOT and the existing shared venv:

```sh
SCARECROW_TEST_PYTHON=/Users/dave/Documents/Projects/scarecrow/.venv/bin/python \
SCARECROW_TEST_FILES=tests/test_pipeline_qualification_identity_echo.py,tests/test_pipeline_qualification_metrics.py,tests/test_pipeline_qualification_replay.py \
bash scripts/run_test_suite.sh
```

Scoped Ruff, canonical production Vulture, the eight immutable predecessor-file
hash guards, the frozen schema hash and the 800-line source/test ceiling complete
the local checks. These checks prove harness behavior only; all runtime and
predecessor/phase gates remain unresolved.


## Task32.0-prep: independent hermetic Python framer instrumentation

Canonical Task32.0 native actual-wire/actual-adapter smoke is UNFINISHED and
owner-gated. This prep cannot mint its accepted receipt. Main owns integration,
review and phase acceptance; Task31.1–31.3 candidate acceptance remains pending.

`wire_smoke.synthetic_fixture` generates only bounded deterministic finite
`f32le_interleaved` PCM: at most 30 seconds, 48 kHz, one or two interleaved
channels, four bytes per sample. No input files or real audio are accepted.
Pages contain at most 64 KiB raw bytes aligned to `4 * channels`; the actual
candidate `encode_frame`/`decode_frame` roundtrip each page independently, with
encoded newline-inclusive bytes strictly below 256 KiB. A 4,096-page
metadata budget rejects tiny-page plans before PCM allocation. Strict base64 decoding,
ordered offsets/cursors, page IDs, artifact IDs, geometry and page/whole SHA-256
bindings are checked. Reconstructed bytes must equal the deterministic fixture
exactly. Empty PCM has no excerpt, source clock or invented membership.

The loader computes the five source hashes at load time, re-checks them while
compiling to reject a file that changes mid-load, and loads exactly candidate ROOT
`framing.py`, bound `runtime_protocol.py`, and lightweight `scarecrow.__init__`
using `spec_from_file_location`. It never imports the native bridge package
initializer. Temporary module registrations are restored; sys.path and the
environment are unchanged. A checked-in semantic surface (`wire_surface.json`)
pins framing constants, golden fixture encode/decode round-trips, runtime command
and enum names/values, and the other wire names the smoke uses. Comment-only edits
pass; wire behavior changes fail until the surface is deliberately regenerated
with `python -m benchmarks._pipeline_qualification.wire_surface --write`. The
loader filename/module/hash receipt proves serializer function identity only,
never current native protocol qualification.
No model/worker, capture/session/library, network/socket, player, daemon, producer
API or accepted bridge command is constructed. Base64 is synthetic fixture
envelope metadata only. Fake source digests do not prove actual FLAC content;
fake compatibility, clock and membership do not qualify enrollment or a producer.

The receipt separates `harness_stage_a_status` COMPLETE/REJECTED/INCOMPLETE/FAILED
from permanently UNQUALIFIED `status` and `runtime_qualification_status`. It binds
spec, snapshot, schema, code, source and page digests. Cancellation/deadline and
exceptions retain processed pages/frames and remaining ordered page IDs without
a finished claim. Progress flushes to stderr on start, every bounded page and
cleanup (no waits or owned children). The deadline is bounded to 30 seconds.
Returned objects and CLI stdout are the only receipt destinations; nothing is
persisted. Licensed pinned assets, dependencies, accepted candidate, owner window,
no-active-capture and host lease gates remain missing, as do actual adapter,
producer, wire and native scheduled-frame receipts.

Standalone **future synthetic prep only** command from candidate ROOT with the
existing shared venv (no install/sync/download implied):

```sh
/Users/dave/Documents/Projects/scarecrow/.venv/bin/python -B -m benchmarks._pipeline_qualification.wire_smoke --sample-count 1440000 --sample-rate 48000 --channels 2
```

Combined preparation registers wire-smoke and schedule exactly once, preserving
all 226 ordered Main predecessor entries for 228 total. Permanent tests assert
registration and uniqueness; the external guard proves the full ordered delta:

```sh
SCARECROW_TEST_PYTHON=/Users/dave/Documents/Projects/scarecrow/.venv/bin/python \
SCARECROW_TEST_FILES=tests/test_pipeline_qualification_wire_smoke.py,tests/test_pipeline_qualification_schedule.py \
bash scripts/run_test_suite.sh
```


## Independent Task32.1 PREP: synthetic workload and shard scheduling

Canonical Task32.1 actual-host qualification remains unfinished, gated and
**UNQUALIFIED**. Main owns integration and acceptance. This independent PREP
slice provides `plan_workload(spec)` and `reconcile_results(spec, results,
resume=...)` in `qualification_schedule.py`; both are pure Python synthetic
metadata functions. They load no models, construct no processes/devices, decode
no content, discover no files, write no receipts and change no environment.
There is no standalone CLI or proposed producer/adapter API. All outputs retain
`status` and `runtime_qualification_status: UNQUALIFIED`; separate
`harness_stage_a_status` describes synthetic COMPLETE/INCOMPLETE/FAILED accounting.
Invalid evidence raises the existing `EvidenceError` (a rejected PREP input).

The eleven explicit nonprivate `PIPELINE_NEXT_SEEDS_JSON` seeds were decoded
with `JSONDecoder.raw_decode` and SHA-256 verified before reconstruction. Six
immutable sources, including the returned schedule implementation and Main
runtime protocol, remain byte-frozen. The schema receipt is unchanged. Combined
preparation preserves all 226 ordered Main runner entries and adds both tests
once, for 228. Main owns accumulated verification and acceptance.

### Explicit synthetic input

`tests/test_pipeline_qualification_schedule.py:spec()` is the complete fake input
example, requiring no assets. The spec requires exactly these fields:

- `synthetic: true` and the unchanged `schema_receipt()`.
- `snapshot`: nonempty `snapshot_id`, `revision`, and a 64-character lowercase
  SHA-256 `digest` supplied as labels. `snapshot_hash` binds that entire object.
- `corpus`: 1–64 held-out rows. Each supplies `synthetic: true`, `partition:
  held_out`, recording/source/stratum IDs, a source digest, and finite positive
  `duration_seconds` at most 86,400. `corpus_hash` binds the complete ordered list.
- `targets`: 1–16 immutable label objects with `target_id`, `model_id`,
  `model_revision`, `model_digest`, `device_id`, `device_revision`, `device_digest`.
  `recipe_hash` binds the complete ordered targets. These labels do not identify
  loaded models or inspected devices; PREP selects no production model or route.
- `pilot`: null or a supplied synthetic estimate object. It has `synthetic: true`,
  `source: provided_synthetic_estimate`, 1–64 `materials` rows in partition
  `calibration`, and up to one estimate per target. Estimates require positive
  finite `load_seconds`, `startup_seconds`, `inference_rtf`, `time_unit: seconds`
  and `rtf_unit: seconds_per_audio_second`. `pilot_hash` binds even a null pilot.
  Calibration and held-out recording IDs, source IDs and source digests must be
  disjoint; duplicate identities within either partition are rejected.
- `warm_orders`: null for deterministic cyclic orders, or five complete frozen
  permutations. Every target appears once in every pass, with position-count
  imbalance at most one. Selected orders and their hash remain in the plan.
- Finite positive `window_seconds`, `deadline_seconds` (each at most 1e9) and
  integer `max_shards` (1–8,192). Booleans are not numeric estimates or bounds.

Hashes use existing canonical UTF-8 JSON/digest primitives. Unknown fields and
real execution claims are rejected; input objects and preserved metadata are
never modified. Metadata digests bind supplied labels only, not actual bytes or
independent owner acceptance. No quality threshold or model is tuned.

### Complete work and duration budgeting

Each target has **five complete warm passes** and **three distinct process-cold
start slots**, each covering every corpus recording. Cold slot IDs are digest-bound
scheduling labels, never PIDs or evidence of process starts. No process executes.
Every unit binds the full spec, snapshot, corpus, recipe, pilot and selected order,
plus target/pass/slot/recording/stratum/duration. Up to 8,192 required units remain
in the plan whether schedulable or not.

Estimated inference seconds equal supplied recording duration times supplied RTF
for every unit. Load plus startup seconds are charged once per target/pass or
cold slot, on that session's first recording (eight charges per target). Thus the
complete per-target cost is `8 * (sum(audio_seconds) * inference_rtf + load_seconds
+ startup_seconds)`. All costs are explicitly synthetic estimates in seconds;
reported timings are separate supplied synthetic numbers, not measured latency.

Packing groups whole units into digest-bound shards within the fixed window,
deadline and shard-count budgets. It never crops, truncates or changes recording
bytes, pass counts or cold slots. Oversized units, exhausted budgets and absent
pilots retain exact unscheduled IDs with reasons. A missing pilot yields null
estimates and specific remaining calibration-estimate work, never zero-duration
schedulability or a quality FAIL. Plans report full requested counts/audio seconds,
known estimated seconds, nullable total estimate, scheduled estimates and remaining
work. Scheduling success alone establishes no actual time-window receipt.

### Synthetic reconciliation and resume

`reports(plan)` in the test file demonstrates synthetic reports without execution.
Each shard report supplies `synthetic: true`, `provenance: synthetic_report`,
`binding_digest`, `shard_id`, synthetic harness state, `units`, `reported_seconds`
and `time_unit: seconds`. Every unit report similarly supplies the explicit
synthetic flag/provenance, the **complete exact planned unit**, positive supplied
reported seconds and seconds units. Shard reported seconds must equal its unit
sum; empty partial reports can explicitly report zero work. These reports do not
prove quality, cold process identity, run receipts or model readiness.

Reconciliation reconstructs the plan and validates every saved report. Resume
accepts its previous digest-bound reconciliation object and only new disjoint
shard reports; a partial shard must be replaced by a complete cumulative report in
a fresh reconciliation, not duplicated alongside its old report. Changed identity,
orders, budgets, estimates, stale bindings, duplicate shards/units, altered cold
labels, incomplete metadata and incomplete shards claiming COMPLETE are rejected.
Self-hashing a fabricated resume count cannot bypass recomputed accounting.
Missing shards remain INCOMPLETE with completed and remaining unit/shard IDs;
coverage reports warm/cold counts for every target and stratum separately.

Cancellation or a reached synthetic deadline preserves supplied completed IDs
and returns INCOMPLETE with remaining work; explicit failed shards yield FAILED.
The caller supplies `elapsed_seconds` for deadline accounting, never a measured
latency claim. Callbacks receive copied progress events after each bounded unit
and at final accounting; there are no sleeps or hidden child waits. No owned child
exists on any completion, cancellation, exception or deadline path.

### Actual prerequisites remain owner-gated

Outputs list missing actual owner execution authority, licensed ready assets,
owner-frozen actual recipes, Task32.0 smoke, Voices3.2 isolated worker,
Voices5.1 durable source clocks, runtime identity, actual window/deadline,
resource lease, model/process-cold/run receipts and quality measurements.
Actual execution also requires canonical PCM/buffer producer receipts, pinned
assets/dependencies, accepted smoke and resource observations from the real
owner-approved runtime path. Synthetic labels and scheduling evidence satisfy
none of these prerequisites, produce no accepted Task32.0/32.1 receipt, and leave
canonical Task32.1 unfinished.

Focused verification uses only the existing shared venv and candidate runner:

```sh
SCARECROW_TEST_PYTHON=/Users/dave/Documents/Projects/scarecrow/.venv/bin/python \
SCARECROW_TEST_FILES=tests/test_pipeline_qualification_schedule.py \
bash scripts/run_test_suite.sh
```

Supplied synthetic shard timings that exceed a window or deadline also prevent
COMPLETE. Their exceeded shard IDs and deadline flag remain visible alongside
all reported completion IDs; accounting never erases supplied completed work to
pretend a missed budget was met.


## Task32.0/32.1 preparation source binding and evidence boundary

The historical base `1bdc0cf31d3a60cb1b7c68b25d6b54b7e017e247` is provenance only.
The loader computes SHA-256 values for the five supplied Main snapshot sources at
load time; they are evidence of the bytes actually loaded, not owner pins. A
second read while compiling rejects any file that changes during loading.

The checked-in `benchmarks/_pipeline_qualification/wire_surface.json` is the
semantic wire pin: framing constants, encode/decode round-trips for every
`tests/fixtures/bridge/*.json` exchange, runtime command names and enum
names/values, exported runtime names, and the other public constants from those
five files. Comment-only and other non-wire source edits no longer need an owner
re-pin. A wire behavior change fails with `wire surface drift` until the surface
is deliberately regenerated and reviewed:

```sh
python -m benchmarks._pipeline_qualification.wire_surface --write
```

Earlier focused runs recorded preparation regressions, including stale
runner214/predecessor213 assumptions; these were not missing-file or dependency
provisioning failures.

Serializer identity and synthetic scheduling never establish native scheduled
frames, canonical PCM/worker/clock producers, licensed pinned assets or runtime
and dependency identities, owner corpus/resource/live receipts, or accepted
Task32.0/32.1/32.2/32.3 qualification. All actual tasks remain UNFINISHED and
UNQUALIFIED. No operational activation or accepted runtime receipt is available.
Main owns binding, dispatch, review, integration, acceptance and delivery,
including the accumulated six-file Pipeline suite and accumulated gates.
