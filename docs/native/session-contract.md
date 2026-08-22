# Native session contract (version 1)

This is the durable boundary between the native macOS recorder and the
existing Scarecrow readers.  It is deliberately independent of Swift types:
the on-disk representation is UTF-8 JSONL plus ordinary WAV files.  A native
implementation MUST preserve this contract before it is allowed to replace
the TUI.

## Ownership and layout

The native session owner creates one directory below the configured recordings
root, using `YYYY-MM-DD_HH-MM-SS` in the local timezone.  If that name exists,
append `-2`, `-3`, and so on.  The root and session directory are mode `0700`;
session files are mode `0600`.  The name is a display identifier, not a
security boundary.  Paths are created with `mkdir`/exclusive creation and are
never used as a second bridge rendezvous.

The native session writer is the sole owner and closer of every session file:

| path | owner | purpose |
| --- | --- | --- |
| `.active` | native session owner | atomic liveness/phase marker |
| `transcript.jsonl` | native JSONL writer | ordered events, including terminal metrics |
| `audio.wav` / `audio_sys.wav` | their respective native WAV writer | near/mic and far/system PCM |
| `*.incomplete` | owning writer | present when close or durability was not proven |

The Python bridge, post-session tools, cleanup tools, and UI are readers or
control clients.  They MUST NOT open a session file for writing or close a
handle owned by another thread.  There is exactly one JSONL writer and exactly one writer thread/actor per WAV handle.

## PCM and time

Audio is signed little-endian 16-bit PCM (`s16le`), mono per source, at the
negotiated rate (MVP default `16000` Hz).  A frame contains the same
`sample_count` for `near` and `far` and no more than 20 ms of audio (320 samples
at 16 kHz).  The native writer may preserve a hardware rate in a WAV only when
the contract's negotiated rate and sample counts are stamped in the session;
the bridge always receives one negotiated rate for both sources.

`timestamp_ns` is a monotonic host-clock timestamp for sample zero of the
frame.  `sequence` starts at zero for an epoch and increases by one for every
paired frame.  The expected next timestamp is
`previous_timestamp_ns + previous_sample_count * 1_000_000_000 / sample_rate`.
The receiver permits integer rounding plus 125,000 ns; a larger near/far or
cross-frame skew is an error.  Wall-clock `timestamp` fields in JSONL are ISO
8601 local timestamps for display only and never drive alignment.

An epoch changes after a pause/resume, bridge restart, or discontinuity.  The
first frame in an epoch declares `epoch` and `sequence: 0`.  Duplicate or
regressing sequence numbers, a mismatched pair, non-positive sample counts,
non-finite timestamps, or an unsupported format are rejected and surfaced.

## What reaches transcription

`stt_pcm` transcribes whatever it is handed.  It does not gate, and it
hallucinates on near-silence — a 0.5 s buffer of digital silence returns
`"Yeah."`.  **The gate is a client-side obligation, not a daemon guarantee**,
and this section exists because that is the one part of the pipeline a native
capture path can omit while every check in this document still passes.

Normatively: **a native producer that submits audio for transcription MUST
implement a voice-activity gate equivalent to `_soft_drain_mic`'s before
calling `stt_pcm`.**  Submitting ungated buffers is a contract violation even
though nothing here can currently detect it.

The Python gate this must be equivalent to, measured against the shipped
defaults (`VAD_SILENCE_THRESHOLD` 0.003, `VAD_MIN_SPEECH_RATIO` 0.15, low
floor 0.00045, `VAD_LOW_FLOOR_STREAK` 4) rather than read off the source:

| input | speech ratio | low ratio | outcome |
| --- | --- | --- | --- |
| pure digital silence | 0.00 | 0.00 | dropped outright |
| dither 1e-5 | 0.00 | 0.00 | dropped outright |
| room tone 0.0006 | 0.00 | 1.00 | accumulates; submits after a streak of 4 |
| speech 0.05 | 1.00 | 1.00 | submits |

Two properties are easy to reimplement wrongly, so they are stated rather than
left to be inferred from the table:

**The low-floor streak accumulates, it does not discard.**  A qualifying drain
that has not yet completed a streak is buffered and submitted later, because
the drain already removed those samples from the recorder.  Dropping them
instead truncates the quiet leading edge of real speech — delaying is correct,
discarding is a defect.

**The absolute-energy floor does not compose with the streak, and must not be
assumed to backstop it.**  `VAD_MIC_ABS_ENERGY_FLOOR` (0.002) suppresses a
buffer whose mean chunk energy falls below it, but the streak path submits and
returns before control reaches that check.  Measured: 0.0006 room tone submits
128,000 samples at rms 0.000601 on the fourth drain — audio the floor would
have rejected outright.  A reimplementation that runs the floor first will be
quieter than the Python pipeline, not equivalent to it.  Pinned by
`tests/test_batching.py::test_the_low_floor_streak_submits_audio_the_abs_floor_gate_would_suppress`.

**No automated contract check.** Every other clause here is executable in
`tests/test_native_contracts.py`; this one is not, because it constrains a
Swift capture path that does not exist yet (`native/ScarecrowMac/` is
unwritten).  Saying so is the point — an unchecked clause in a document whose
other clauses are all checked would otherwise read as covered.  The check
becomes writable with the first native submit path, and should land with it.

## JSONL events

Every event has `type`, `schema_version: 1`, `timestamp`, and `elapsed` (whole
seconds from recording start), except the two lifecycle events where elapsed
is optional for compatibility with the existing reader.  Unknown event types
are retained by readers but MUST NOT be interpreted as transcript/audio data.

The first event is exactly one `session_start`:

```json
{"type":"session_start","schema_version":1,"session_id":"2026-08-21_15-04-05","timestamp":"2026-08-21T15:04:05-04:00","session_dir":"/recordings/2026-08-21_15-04-05","pcm":{"encoding":"s16le","sample_rate":16000,"channels":1},"owner":"native.session.writer"}
```

`session_start` is written and flushed before capture is enabled.  A native
session MUST finish with exactly one terminal `session_metrics` event.  It is
written only after all audio handles have durably closed and the bridge has
been stopped; it is the last JSONL event.  It includes `terminal: true`,
`audio_closed: true`, `elapsed`, `word_count`, `near_samples`, `far_samples`,
`dropped_frames`, `discontinuities`, and `clean_close`.  A legacy
`session_end` may precede it, but never follows it.

The native writer also emits these typed events as applicable:

- `segment_boundary`: `segment`, `reason`, `session_offset_ns`,
  `near_sample_offset`, `far_sample_offset`; offsets are absolute within the
  session epoch and permit later diarization without guessing from filenames.
- `warning`: user-visible non-fatal condition, with stable `code` and `text`.
- `error`: terminal or recoverable failure, with stable `code`, `text`, and
  `recoverable`; raw secrets and third-party responses are forbidden.
- `note`: existing `NOTE`, `TASK`, or `CONTEXT` annotation shape.

The terminal vocabulary is **two** types, not one.  `session_metrics` above is
the only terminal record a *native writer* produces, but a remote producer's
session may instead end in `session_abandoned` — written by the launch sweep
for a session nothing closed, never by a writer.  Its shape and the rules
governing it are R5.1; a reader implementing terminal handling from this
section alone would build one that rejects most real iOS sessions.

## `.active` phases and cleanup

`.active` is atomically replaced with JSON containing `pid`, `session_id`, and
one of `recording`, `draining`, `closing`, `compress`, `diarize`, `summarize`,
`review`, or `complete`.  A live PID protects the directory from cleanup
(INV-5).  The marker is retained through post-processing and removed only
after the terminal metrics are flushed and the chosen post-processing
disposition is durable.  A stale marker is recovery evidence, not permission
to delete a directory with an `.incomplete` file.

## Start, stop, and failure ordering

Start is transactional: create the directory and marker, open all writers,
write/flush `session_start`, then enable capture.  If any step fails, close only resources opened by this attempt, mark failed WAVs incomplete, surface a
stable error, and preserve already-good sessions.

Stop is the following single-owner sequence; no UI actor or audio callback may
wait on it:

1. Set `stop_requested` and stop accepting new frames.
2. Disable the tap/aggregate callback and producer timers.
3. Drain the bounded writer queue.  Any undelivered frame is counted and makes
   the affected file incomplete; it is never silently discarded.
4. Flush and durably close each WAV on its owner.  Readers are not started
   until this step succeeds.
5. Send bridge `stop`, wait only on the bridge worker for its bounded ack, then
   close the pipe.  Bridge loss is visible but does not erase raw audio.
6. Atomically stamp `.active: closing`, append terminal `session_metrics`,
   flush and `fsync` `transcript.jsonl`.
7. Stamp the selected post-processing phase (or `complete` for intentional
   quick quit).  Only then may readers run; remove `.active` after disposition.

The event loop and audio callback never perform disk I/O, socket I/O, an
unbounded enqueue, `join`, or `Future.result`.  Bounded timeouts produce an
explicit `shutdown_timeout` error and preserve the raw files for recovery.

## Invariant ownership/check map

The contract checks below are executable in `tests/test_native_contracts.py`;
the existing invariant gate tests remain authoritative for the Python/TUI
implementation.

| invariant | native owner obligation | automated contract check |
| --- | --- | --- |
| INV-1 | reader starts after owner-only flush/close; incomplete marker on failure | `test_shutdown_order_and_durable_close` |
| INV-2 | one owner/closer per WAV handle | `test_single_writer_ownership` |
| INV-3 | shutdown runs on worker; callback/UI stay non-blocking | `test_shutdown_order_and_durable_close` |
| INV-4 | transactional start closes only resources it opened | `test_start_failure_is_transactional` |
| INV-5 | live `.active` PID protects the session directory | `test_active_phase_and_cleanup_protection` |
| INV-6 | drops, write failures, dead bridge, and timeouts become typed visible errors | `test_drop_and_failure_visibility` |
| INV-9 | one aggregate and one Process Tap per session; far is derived from the paired capture | `test_single_tap_and_no_second_rendezvous` |

## Remote producers (version 1)

A **remote producer** is any device other than the Mac that captures audio and
produces a session directory conforming to this contract.  Version 1 recognises
exactly one: the iOS capture client.  This section is normative and additive;
it changes no existing Mac-origin rule.

### R1 — A remote producer never joins the live bridge

The iPhone does not attach to `docs/native/live-bridge-protocol.md` as a
producer, in v1 or in any compatibility mode.  Three independent structural
reasons, each sufficient on its own.  They are listed in order of strength,
and the first is the one to rely on:

1. **Pairing — decisive, no escape hatch.** An `audio_frame` requires
   `near_b64` and `far_b64` of equal length, both `sample_count * 2` bytes; a
   frame with one source missing is *defined* as malformed.  iOS has no
   CoreAudio Process Tap and no system-audio capture, so there is no far
   channel to send.  An iOS producer is therefore not merely unsupported in
   v1, it is **unrepresentable** — a hardware fact meeting a definition, with
   no parameter anyone can widen to make it fit.
2. **Clock.** The receiver permits `125,000 ns` of skew on a *monotonic host*
   clock.  A remote device's monotonic clock is unrelated to the Mac's and no
   network time discipline reaches inside that tolerance.  A remote frame
   carrying its own `timestamp_ns` is a `timestamp_skew` error by construction.
   Note this argument is weaker than (1) on its own, because a tolerance is a
   number and someone can always propose a larger one; it constrains the design
   but does not close it.
3. **Rendezvous.** The bridge is inherited stdin/stdout pipes and nothing else;
   compatibility adapters "may not add a socket/path rendezvous."  A network
   wire into the bridge violates that rule and the INV-9 check that enforces it
   (`test_single_tap_and_no_second_rendezvous`).

Pairing an incoming remote near frame against locally-tapped far frames is
**specifically rejected**: it fabricates, inside a 125 µs tolerance the contract
treats as authoritative, an alignment that does not exist.

A remote producer therefore records a complete session **locally, on its own
device**, and the session is moved only after it is closed (R5).

### R2 — Origin and source set are declared, never inferred

`session_start` carries two additional fields:

```json
{"type":"session_start","schema_version":1,"session_id":"2026-08-21_15-04-05",
 "timestamp":"2026-08-21T15:04:05-04:00","session_dir":"…","owner":"native.session.writer",
 "pcm":{"encoding":"s16le","sample_rate":16000,"channels":1},
 "producer":{"kind":"ios","device_id":"<stable opaque id>","platform":"iOS 26.5","app_version":"1.0.0 (12)"},
 "sources":["near"]}
```

`producer.kind` is `mac` or `ios`.  `device_id` is a stable opaque identifier
scoped to this app and this device; it is **not** a hardware serial, IDFV, phone
number, or account identifier.

It *does* leave the device: the session directory transfers, and `session_start`
carries the id to the receiver by design — that is what it is for.  (An earlier
revision of this rule said it "never leaves the session directory", which read
as a prohibition on something the contract requires.)  The real rule is
narrower and about a different channel: `device_id` must never appear in an
**unauthenticated broadcast**.  A Bonjour TXT record is readable by everyone on
the network, so a stable app-scoped id published there is passively trackable
across every network the device joins — coffee shop, office, airport — which is
precisely the correlation an opaque per-app id exists to prevent.  Discovery
therefore carries nothing device-stable, and the pairing identity is a separate
value from `device_id`; see `docs/native/pairing-and-discovery.md` §P3.

`device_id` is **optional in `session_start`, and its absence means the id did
not persist** — R4.1's never-stamp-an-unpersisted-id rule applies here for the
same reason it applies to the marker, with one difference that makes it sharper
on iOS: `UserDefaults.set` returns nothing, and the read-back is answered from
the in-memory cache, so a naive write-then-read cannot distinguish a persisted
id from a volatile one.  A producer that cannot confirm the id landed omits the
field.  It does not emit `null`, an empty string, or a fresh UUID.  A reader
treats an absent `device_id` as "this producer could not identify itself", and
in particular **never groups two sessions because both lack it** — absence is
not a device.  The marker case degrades to a legacy shape that is evaluated
locally and is correct; this one has no such fallback, and the available wrong
answer — two id-less sessions read as the same producer — is silent.

`sources` is the **declared source set**, a subset of `["near","far"]` in that
order.  It states which WAV files this session is expected to contain: `near` →
`audio.wav`, `far` → `audio_sys.wav`.  An iOS session declares `["near"]` and
has no `audio_sys.wav`.

The rule this exists to enforce: **a missing `audio_sys.wav` means "absent by
design" only when the session declared it absent.**  Undeclared absence is
absence-by-failure and must be surfaced, not normalised away.  Inferring
"no far file, so this producer must not have had one" is precisely the silent
swallow INV-6 forbids — the two cases are indistinguishable after the fact, so
they must be distinguished *before* the fact, by the writer.

A reader encountering a declared source with no corresponding WAV, or a WAV
with no corresponding declared source, raises a stable `source_set_mismatch`
error.  Neither side is repaired.

**Legacy sessions.** A `session_start` written before this amendment has
neither field.  A reader MUST apply exactly one default —
`producer: {"kind":"mac"}` and `sources: ["near","far"]` — and MUST surface a
`warning` with code `legacy_producer_default` when it does.  The default is
permitted; applying it silently is not.  New writers on both platforms emit
both fields.

**A defaulted source set is a presumption, and never raises
`source_set_mismatch`.**  The mismatch error applies only where `sources` was
**explicitly present** in `session_start`.  This is not a softening; it is the
declared-never-inferred rule applied to the reader instead of the writer.  A
legacy session declared nothing, so `["near","far"]` is the reader's own guess,
and erroring when disk disagrees would be the reader inferring that the session
*had* far audio and then treating its own inference as evidence of a fault.
Measured on this machine (agent-mac, 175 local sessions with a transcript): all
175 are legacy, and 17 have no far audio in any form, so the strict reading
turns ~10% of a correct corpus into hard errors.

A legacy session's real source set is therefore **observed**, not defaulted:
the reader records what is on disk, marks the record `sources_defaulted` so a
consumer can tell a presumption from a declaration without ingestion having
pre-decided, and still emits `legacy_producer_default`.  Note this clause is
not dead code for want of a transfer path — a legacy directory is the *only*
kind the default exists for, since every new writer declares both fields.

#### `owner` names the component; `producer.kind` names the origin

The iOS writer emits `"owner": "ios.session.writer"`, the Mac writer
`"native.session.writer"`.  Both are correct: `owner` has always named the
component that owns the file handles, and those are genuinely different
components.

To stop that becoming a second, drifting encoding of origin: **`owner` is
diagnostic, and readers MUST key every origin decision off `producer.kind`
alone.**  A reader that branches on the `owner` string is relying on a field
whose contract is "which code wrote this", not "which kind of device", and the
two are free to diverge — one Mac component could be replaced by another
without the origin changing at all.

#### Terminal metrics carry one sample count per declared source

`session_metrics` reports a sample count for **exactly** the sources
`session_start` declared, and for no others.  A near-only session emits
`near_samples` and **omits `far_samples` entirely**.  It does not report
`far_samples: 0`.

This supersedes the base contract's flat required-field list, which names
`far_samples` unconditionally.  A strict reader validating required fields MUST
derive the expected sample-count keys from `sources` rather than from that list,
or it will reject a conforming near-only session.

Two drafts of this section said the opposite — that the field should stay
required with a value of `0`, on the grounds that a stable field set is worth
more than removing an ambiguity `sources` had already removed.  That reasoning
depended on omission being a *special case for iOS*, which would indeed fork the
event shape by producer and make every reader handle two schemas.  It is not a
special case.  The rule is uniform and mechanical: **one sample-count key per
declared source, derived from the same declared set, on every producer.**  A
future producer with a third source needs no contract change, and a writer
cannot let its metrics drift from its own handshake because both read the same
data.

That is the stronger property, and it is worth more than a fixed field list:
the ambiguity is eliminated at the writer instead of being survivable by any
reader that remembers a rule.  `far_samples: 0` would have meant "no far source
existed" on a near-only producer and "a declared far source captured nothing" —
an INV-6 capture failure — on a far-capable one, and no reader could tell those
apart from the number.  Absent versus present-and-zero says it structurally.

### R3 — Timestamps are producer-local

`timestamp_ns` is monotonic **within one producer's session and nowhere else**.
Comparing a `timestamp_ns` from one producer against one from another is a
contract error, not a tolerance question; the 125 µs skew rule has no meaning
across producers and MUST NOT be applied to them.

Correlating a Mac session with an iOS session is therefore done at the
session-offset level, using the ISO 8601 wall-clock `timestamp` on
`session_start` plus each session's own `elapsed`, and any such correlation
MUST carry a stated error bound.  V1 states that bound as **unbounded**: no
clock discipline is specified, so cross-session alignment in v1 is a display
aid and never an input to diarization, speaker attribution, or any decision
INV-7 governs.

This is stated in the negative on purpose.  Silence on the point reads as
"they are comparable", which is the failure mode.

### R4 — `.active` is device-scoped; a foreign owner is *not evaluable*

The marker gains an owner device:

```json
{"pid": 4231, "session_id": "…", "phase": "recording",
 "owner_device": {"kind": "ios", "id": "<same opaque id as producer.device_id>"}}
```

`active_marker_liveness()` (`scarecrow/session.py`) is the canonical INV-5
implementation; `session_is_live()` now answers the narrower question on top of
it.  When this rule was written it answered with a bare `os.kill(pid, 0)`, and
that is the baseline the argument below reasons from.  The local half has since
been strengthened (see the note after R4.1) — but not in a way that rescues a
foreign PID, because every strengthening still consults *this* kernel's process
table.  That call has **no notion of which machine the PID came from**.  A PID is an identity only within
one running kernel; carried across a device boundary it is just an integer that
collides.  Evaluating a foreign PID locally fails in *both* directions, and
both are real:

- **Reads dead (`ProcessLookupError`) → session unprotected.**  INV-5's guard
  disappears and cleanup moves or discards a directory whose real owner is a
  phone that is still recording into it.  This is the data-loss direction.
- **Reads alive (some unrelated local process holds that number) → session
  stuck forever.**  PIDs are dense and recycled, so the collision is ordinary,
  not exotic.  Cleanup then refuses in perpetuity to touch a session owned by a
  device that has been switched off for a week, and the operator diagnoses it
  as a bug in cleanup rather than as a marker that was never evaluable.

The second failure mode is the one to pin in a test: it is silent, permanent,
and presents as the wrong component being broken.

Therefore: **liveness is evaluable only when `owner_device.id` matches the
evaluating host's own id.**  A marker naming a foreign device is neither live
nor stale but *not evaluable*, and a not-evaluable marker:

- protects the directory from cleanup unconditionally (INV-5 fails safe), and
- is surfaced as requiring an explicit decision, never resolved by guessing.

A marker with no `owner_device` is legacy and is evaluated as local, matching
today's behaviour exactly.

Mac-written markers additionally carry `owner_create_time`, the start time of
the process that wrote them.  It is Mac-local and needs nothing from a producer:
the field only ever *confirms* local ownership (a match short-circuits to live),
and a marker without it — every marker an iPhone writes — behaves exactly as it
did before the field existed.  It is listed here so a reader of this contract
does not mistake an unfamiliar key for a producer obligation.

#### R4.1 — Resolving the evaluating host's own id

The Mac stores its id in `<recordings root>/.device_id`: a random UUID4, mode
`0600`, created on first use by the session writer and never by a read path.
It is deliberately not a hardware serial, `IOPlatformUUID`, or account
identifier — its only job is to answer "did this machine write that marker?",
and an identifier that also identifies the human is a biometric-adjacent
liability for no extra capability.  Two rules follow, and both exist because
an id that cannot be reproduced on a later read is worse than no id at all:

- **Never stamp an id that was not persisted.**  If the file cannot be written
  (read-only mount, full disk, wrong owner), the writer omits `owner_device`
  entirely rather than inventing one.  An in-memory UUID matches nothing on the
  next read, so the session is *not evaluable* forever: protected in
  perpetuity, never offered for recovery, and invisible to every reporting and
  cleanup path.  Omission degrades to the legacy shape, which is evaluated
  locally — correct, because the session really is local.
- **The lookup root is the device's, not the session's parent.**  Defaulting to
  `session_dir.parent` is right for every scan that walks the recordings root
  and wrong for any tool handed an arbitrary path (`scarecrow reprocess
  <dir>`).  A session this Mac recorded and the user then moved has a parent
  with no `.device_id`, and the default would read the machine's own marker as
  a foreign one.  Such call sites pass the configured root explicitly.

#### R4.2 — The iOS launch sweep

iOS runs exactly one instance of an app, so there is no second instance a
marker in the app's own container could belong to.  A marker found there was
written by a process that no longer exists — which holds under jetsam kill and
relaunch, force-quit from the app switcher, crash, and iPadOS multiple windows
and scenes (same process, so no second writer).

The rule is **not** "any marker in our container is stale".  A suspended app
that resumes is the *same* process, and a marker it wrote is its own and
genuinely live.  The rule is: **any marker found in the app's own container
before this run has written one.**  The sweep therefore runs once at launch,
before the writer is permitted to create a session, and that ordering is
structural — the sweep is a static function over the recordings root with no
dependency on the writer — rather than a comment asking callers to behave.

**The sweep's entire mutation is removing the `.active` marker.**  It appends
no terminal event, clears no `.incomplete`, re-headers no WAV, and renames
nothing.  It reports what it found (`session_id`, the marker's last `phase`,
whether incomplete files are present, whether terminal metrics are present) and
stops.  This follows from R5: an interrupted session is evidence, and a
terminal `session_metrics` claiming `audio_closed: true` would be a claim the
sweep cannot honestly make — the handles closed when the process died, but
nothing proved durability.  The session transfers as incomplete and the
receiver decides.

One case is worth naming because it is indistinguishable from truncation
without looking: a process that died **between** appending terminal metrics and
removing the marker.  That session is complete in fact.  The sweep reports
terminal metrics present and no incomplete files, still only removes the
marker, and the session then satisfies all four of R5's transfer preconditions
as genuinely complete.  Removing the marker is precisely what lets that be
true; leaving it would strand a finished recording forever.

Two consequences:

- **The sweep's report is surfaced in the UI, not logged.**  An iOS app
  recording in the background is killable by the system at any moment with no
  notice and no chance to run a stop sequence, so "the process died
  mid-session" is ordinary rather than exceptional, and the sweep is the
  *primary* close path for a meaningful share of real sessions rather than a
  recovery corner.  A close path that reports only to a log file is INV-6.
- **This rule does not transfer to the Mac.**  macOS can run more than one
  instance, so a marker found at launch there may name a live sibling and the
  PID check remains the only correct test.  It also stops applying to any
  future iOS app extension that records, since an extension is a separate
  process; if one is ever added, this section must be revisited rather than
  assumed to cover it.

### R5 — Only a closed session transfers

A session is transferable only when all of the following hold on the producing
device:

1. every declared source's WAV is flushed, `fsync`ed, and closed by its owning
   writer (INV-1, INV-2);
2. exactly one terminal record is appended and `transcript.jsonl` is
   `fsync`ed — either a `session_metrics` event, or a `session_abandoned`
   event written by the launch sweep (R5.1);
3. no `.active` marker remains;
4. the byte count of each WAV is stable across two reads separated by a
   completed `fsync`.

A session that never closed cleanly still transfers, **with its `*.incomplete`
markers intact**, and is ingested as incomplete.  It is never repaired,
back-filled, re-headered, or promoted to complete.  Losing the fact that a file
was truncated is worse than the truncation.

Transfer is a copy, never a move: the producing device retains its copy until
the receiver has verified the transfer, because a move makes an interrupted
transfer a data-loss event.

#### R5.1 — `session_abandoned`, the terminal record for a session nothing closed

A process killed mid-recording never appends `session_metrics`, and R4.2's
launch sweep does not fabricate one.  Without a second terminal type, clause 2
makes such a session permanently non-transferable — and on a phone, where the
system may kill a background recorder with no notice, that is the *ordinary*
shutdown path rather than a corner.

The record is a distinct type, not a `session_metrics` with softened fields.  A
`session_metrics` carrying `clean_close: false` still asserts that a close
happened; nothing closed here.  The unknown-type rule cuts the protective way
for a terminal record: a reader that does not know `session_abandoned` sees a
session with no terminal record, refuses to ingest it, and is *right* to — the
conservative answer is also the true one.  (Contrast a discontinuity, which is
reported as a `warning` precisely because an unknown type would be retained,
uninterpreted, and the gap would silently vanish.)

```json
{"type":"session_abandoned","schema_version":1,"session_id":"…",
 "timestamp":"2026-08-21T09:14:22-04:00","terminal":true,
 "last_phase":"recording","observed_bytes":{"audio.wav":10321920},
 "incomplete_files":["audio.wav"],"swept_by":"ios.launch.sweep"}
```

Rules, each closing a specific failure:

- **Append and `fsync` the record *before* removing the marker.**  The reverse
  order leaves a window where a crash produces a session that is both
  unprotected and terminal-record-less — the worst state available, and the one
  neither the sweep nor the receiver can distinguish from a truncated transfer.
- **Append only if no terminal record is already present.**  This is the
  idempotence guard, and it is the same check the died-between-metrics-and-marker
  case needs: a crash after the append but before the marker removal leaves a
  session that already ends terminally, so the next sweep only removes the
  marker.  Clause 2's "exactly one" survives a sweep that runs twice.
  The predicate is **a terminal record exists anywhere in the transcript**, not
  "the transcript's last line is terminal".  The two diverge on a torn append
  after a clean close: the last line stops being terminal while a terminal
  record is still plainly present, and the line-based reading would append a
  second one and report a completed session as abandoned.  Not reachable while
  nothing appends after `session_metrics`, but clause 2's "exactly one" should
  not also rest on that.  An **unrecognised** terminal type counts as present,
  for the same reason the unknown-type rule cuts the protective way: the sweep
  may not adjudicate a type it does not know, and the one move that makes an
  already odd transcript worse is adding a second terminal record to it.  This
  is deliberately more permissive than R5's transferability test, which
  requires a *known* terminal type — "do not make it worse" and "I am sure this
  is complete" are different questions and must not share a predicate.
- **Observed bytes, never derived sample counts.**  `observed_bytes` comes from
  file length.  A sample count would be arithmetic over a header that was never
  patched, which is exactly the claim the sweep is not entitled to make.  The
  receiver derives what it needs from bytes it can re-measure.
- **Both maps are keyed by filename, not by source name.**  `observed_bytes` is
  `{"audio.wav": …}` and `incomplete_files` lists `audio.wav`, not
  `audio.wav.incomplete`.  Keying by source would re-declare a source set the
  sweep never observed — it measured *files*.  The receiver maps filenames back
  to sources using `session_start`, which is where the declaration lives.
- **No `audio_closed`, no `clean_close`, no `elapsed`.**  The sweep does not
  know when the session ended, only when it was found.
- **Equally ingestible is not equally closed** (agent-mac).  A terminal
  `session_abandoned` may come from the phone's own launch sweep or from a
  later sweep that gave up on a session an earlier one had already left; both
  are R5-transferable, and neither is a clean close.  A reader MUST keep the
  terminal record's *kind* available rather than collapsing every transferable
  session into one state — "may be ingested" and "closed properly" are
  different facts about a session, and anything that summarises an arriving
  session for a human needs the second, not the first.
- **`last_phase: null` never means "no phase was recorded".**  It means the
  sweep could not recover one, and the reason travels beside it in the optional
  `last_phase_unavailable` — `marker_read_failed` or `marker_unparsable`
  (agent-ios, `b28a450`).  The key is **present only when there is a reason**;
  absent means the phase is there, never that the reason is missing, and it must
  not later become a required key with a `"none"` value, which would reopen
  exactly the ambiguity it closes.  A reader that treats `null` as "there was
  nothing to know" is wrong in the direction that hides a failing device.  This
  is the first of the day's collapsed-nil defects that *leaves* the device: the
  record outlives the phone it came from, so an untrue account of why the sweep
  knew nothing becomes the receiver's only evidence.
- **`timestamp` is discovery time, not end-of-recording.**  This is the one
  field whose meaning differs from every other terminal record, and a reader
  that treats it as the session's end is wrong by however long the device was
  off.  Stated here because the difference is invisible in the shape.

Three states a swept directory can be left in that never become transferable.
R5 otherwise reads as though the sweep makes every session eligible, and it
does not:

- **A marker with no `transcript.jsonl` at all** — a start that failed before it
  got that far.  The sweep removes the marker, because the owner is equally
  dead and leaving it protects a directory nobody will return to, but it does
  **not** create a transcript: a transcript whose only event is terminal is a
  shape no reader should have to accept, and it would dress a failed start as a
  session.  Such a directory is never transferable and never becomes so.
- **The append or `fsync` failed.**  The sweep leaves the marker standing and
  reports the failure.  The session stays protected-and-unrecorded rather than
  becoming unprotected-and-unrecorded, which is the worse of the two.  The
  consequence reaches the receiver's design: **a session can be permanently
  ineligible without being damaged.**  Any transfer that reads "has a marker"
  as "still recording" will wait forever on a session whose owner died months
  ago.  This is the one sweep outcome the user must act on, so it is surfaced,
  never logged.
- **The transcript exists but could not be read.**  Whether it already ends
  terminally is unknown, and appending to a transcript nothing could read is
  the one move that destroys evidence rather than merely failing to add to it.
  The sweep holds the session exactly as it does for a failed write.  The two
  are worth separating despite the identical outcome: a failed write is a
  session the sweep understood and could not record, and an unreadable
  transcript is one it never looked at.  A receiver that ever offers to *retry*
  must not retry the second.

  This state has to be reachable in the implementation, not just named here.
  agent-ios found it collapsing into "no terminal record" (`1c81bb8`): a
  whole-file UTF-8 decode fails on invalid bytes *anywhere* in the file, so one
  torn append inside a multi-byte character made an entire transcript read as
  empty — and that value flowed straight into "append a terminal record",
  giving a cleanly-closed session a second one.  Read bytes and parse per line;
  a decode failure is a distinct state, never an empty result.

### R6 — A session directory never lives in a sync container

No session directory, on any device, is created inside an iCloud ubiquity
container, and no synchronisation service is used as a live session's storage
or as the transfer mechanism for an open session.  Note what this does **not** prohibit, since the
distinction is now carrying weight: R6 is about a session *directory* and an
*open* session.  A sealed, chunked archive of a **closed** session, carried by a
sync service and reassembled into a staging area outside the recordings root, is
outside this rule rather than an exception to it — see
`docs/native/icloud-transfer.md`.  The full reasoning and the
rules for the one sanctioned sync path are in `docs/icloud/sync-boundary.md`;
the one-line version is that a synchronisation daemon relocates, evicts and
dematerialises files under a writer that believes it owns them, which is INV-5
with the operating system as the offending tool.

### R7 — Ingestion is read-only

The receiving Mac treats a transferred session directory as **immutable
evidence**.  It may read it, copy it, and derive from it.  It does not rewrite
`transcript.jsonl`, re-stamp `session_start`, remove `.incomplete` markers,
synthesise a missing declared source, or renumber sequences.  A transferred
session keeps its original `session_id`; a collision with an existing local
session directory is resolved by the receiver's own `-2`, `-3` suffix rule on
the *directory name* only, leaving the recorded `session_id` untouched.

Speaker identity across a device boundary follows INV-7 unchanged: an
ephemeral per-clustering `SPEAKER_xx` ordinal from an iOS session is scoped to
that session's clustering unit and is never treated as the same identity as an
ordinal from a Mac session.  Voice embeddings never cross the boundary in
either direction (see `docs/icloud/sync-boundary.md`).

**R7.1 — a placeholder for something unreadable is never written back.**  R7
makes the session *directory* immutable, so this cannot arise there.  It can
arise on the record path, which R7 does not cover: the Mac reads
phone-written CloudKit records and writes acknowledgments (T9).  Where a
reader substitutes a default for a field it could not parse — `""`, `0`, an
empty collection — nothing downstream may re-encode that substitute into the
stored record.  Doing so replaces "unknown" with a value that reads as a
legitimate zero, and the record then looks correct to every later reader.

agent-ios hit exactly this in `releaseOrphans`, where an unparseable record
was re-encoded from a synthesised placeholder.  The rule is stated here
rather than left to that fix because the Mac's ack path has the same
read-then-write shape and no such defect yet.  A reader that cannot parse a
record must fail, skip, or preserve the original bytes — never round-trip its
own stand-in.

**Interaction with T9.1, which would otherwise contradict this.**
`docs/native/icloud-transfer.md` T9.1 requires `savePolicy = .allKeys` on any
write under a derived name — a blanket overwrite of every field, which is the
operation this clause forbids when any field came from a substitution.  Both
bind the Mac ack path and both are normative, so the boundary is stated here
rather than left to whoever hits it first: **`.allKeys` is permitted only for a
record built entirely from values the writer holds directly.**  A record whose
fields came from a read that substituted anything must not be written back
under `.allKeys` at all — re-derive it from source, or do not write.  The two
rules do not overlap once the record's provenance decides which applies.

### R8 — Diagnostics vocabulary for a remote producer

**Gaps are `warning` events, not a new event type.**  The v1 event list is
closed and readers are told to retain but not interpret unknown types, so an
invented `discontinuity` event would be silently ignored — the wrong outcome
for a gap in a recording, and exactly the silent swallow INV-6 forbids.  A
producer reports a gap as `warning` with `code: "audio_discontinuity"` and
fields `epoch`, `previous_epoch`, `reason`, and `estimated_lost_samples`
(explicitly `null` when the loss is not measurable, such as a user-requested
pause — `null` is "unmeasurable", `0` would be "measured none").

Stable `reason` values: `interruption_began`, `interruption_ended`,
`media_services_reset`, `route_change`, `pause`, `resume`, `hardware_gap`.

**Failures are `error` events with stable, file-scoped codes.**  Codes name the
operation that failed and never carry file contents, transcript text, or
provider responses.  The v1 remote-producer set:

`wav_create_failed`, `wav_open_failed`, `wav_write_failed`,
`wav_write_after_close`, `wav_fsync_failed`, `wav_close_failed`,
`wav_marker_not_cleared`, `wav_marker_create_failed`, `wav_abandoned`,
`wav_too_large`, `jsonl_create_failed`, `jsonl_write_failed`, `jsonl_not_open`,
`jsonl_fsync_failed`, `session_dir_create_failed`, `undelivered_frames`,
`stop_without_start`.

`wav_marker_create_failed` is the incomplete marker itself failing to be
written.  It is first in the start sequence and therefore the first thing that
can fail, and it is named rather than left to the writer's catch-all because
`start_failed` is not in this set — a failure whose code is not on this list is
one a receiver cannot classify.

`wav_abandoned` and `wav_too_large` are close-time refusals that exist so a
close has no answer it can give by default.  `wav_abandoned` is a close asked
of a writer that was rolled back rather than finished — its header was never
patched and its marker is still standing, so reporting success would hand a
caller a verdict belonging to a different file.  `wav_too_large` is a recording whose
byte count exceeds what a RIFF header's `UInt32` size fields can describe
(about 37 hours of 16 kHz mono); the audio is on disk and stays there, but the
header cannot honestly describe it, so the session reads as incomplete rather
than as a file whose declared length is a lie.

**A capture drop and an undelivered frame are different failures and MUST NOT
be collapsed.**  A frame dropped at capture time is lossy but clean: the file
honestly contains what survived.  A frame still queued when the writer closed
means the file does **not** contain what the session's own metrics claim, which
is a different and worse statement about the artifact.

Therefore a remote producer's terminal `session_metrics` reports
`undelivered_frames` separately from `dropped_frames`, and any non-zero
`undelivered_frames` forces `clean_close: false` and an `error` event with code
`undelivered_frames`.  A receiving reader that sees only a `dropped_frames`
total cannot tell the two apart, so the separation has to exist at the writer.

### Invariant map for a remote producer

| invariant | on the producing device | on the receiving Mac |
| --- | --- | --- |
| INV-1 | on-device writer flushes, `fsync`s and closes before the session is eligible to transfer | reader starts only after the transfer is verified complete; a placeholder or partial file is "not yet readable", never "empty" |
| INV-2 | one writer/actor owns and closes each WAV handle; the transfer path never holds an open handle | ingestion opens nothing for writing |
| INV-3 | capture callback and UI never block on transfer, `fsync`, or network | ingestion runs off the event loop |
| INV-4 | transactional start on device; a failed start cleans only its own resources | a failed ingest leaves the source copy untouched |
| INV-5 | `.active` names `owner_device`; the device protects its own live session | a foreign `owner_device` is not evaluable and protects unconditionally |
| INV-6 | drops, interruptions, route changes, and unclean closes are counted and land in terminal metrics | transfer failures, source-set mismatches and legacy defaults are surfaced, never normalised |
| INV-7 | per-session clustering ordinals stay per-session | an iOS ordinal is never fused with a Mac ordinal |
| INV-9 | **not in scope** — iOS has no Process Tap and no aggregate; there is nothing to be single about | unchanged: the Mac still has exactly one tap per Mac session |

### Deferred to protocol version 2 (specified, not implemented)

Live streaming from a remote producer into a running Mac session is **v2** and
is not built.  When it is, it requires all of:

- a **declared source set in the bridge handshake**, so a near-only producer is
  validated once at `hello` rather than inferred per frame — this generalises
  R2 to the wire and is the intended mechanism, so no second one is invented;
- a **re-clocking rule**: remote frames are re-stamped on arrival with the
  receiver's monotonic clock, and the original producer timestamp is retained
  as a separate non-authoritative field.  The 125 µs tolerance then applies to
  the receiver's own stamps, which is the only clock it can honestly police;
- a **jitter buffer** with a stated bound, and a rule for what a buffer
  underrun is: a `discontinuity`, never padded samples;
- **separate accounting for network loss and producer drop.**  Collapsing both
  into `dropped_frames` destroys the only signal that distinguishes a
  saturated Wi-Fi link from a saturated capture queue, and they have opposite
  remedies;
- the R5 transfer path anyway, as the fallback for a producer that loses the
  receiver mid-recording.

V2 does not relax R1's rendezvous rule by default: a network transport is a new
negotiated transport with its own version, never an adapter bolted onto v1.

## Compatibility

Version 1 is additive to the existing transcript reader: existing event names
and fields remain valid, and readers ignore recognized future fields.  A
writer MUST NOT silently downgrade a required field or reinterpret a v1 field.
Readers accept only `schema_version` 1 and explicitly negotiated bridge
versions; unsupported versions fail with `unsupported_version`.  Any future
breaking change requires a new schema/protocol version and a migration or an
explicitly selected compatibility adapter.  No compatibility mode may create
a second writer, a second tap, or a second filesystem rendezvous.
