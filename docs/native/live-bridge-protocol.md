# Native live bridge protocol (versions 1-2)

The bridge is a single child process speaking over inherited stdin/stdout
pipes.  stdin carries native-to-Python frames and controls; stdout carries
Python-to-native status and transcript events; stderr is redacted diagnostics
only.  There is no socket, lock file, watch directory, or other filesystem
rendezvous.  The bridge never writes a session directory.

## Wire framing and handshake

Each wire message is a 4-byte unsigned big-endian length followed by one UTF-8
JSON object.  Length is 1..1 MiB; zero, truncated, invalid UTF-8, duplicate
object keys, or an object larger than the limit is a protocol error.  Audio
payloads are base64 in the JSON object for the v1 reference transport; a later
optimized transport may replace only the payload encoding under a new
negotiated feature, never the envelope semantics.

The first message in either direction is `hello`/`hello_ack`:

```json
{"kind":"control","type":"hello","protocol":"scarecrow.live-bridge","protocol_version":1,"min_version":1,"max_version":1,"session_id":"2026-08-21_15-04-05","pcm":{"encoding":"s16le","sample_rate":16000,"channels":1,"frame_samples":320}}
```

The bridge acknowledges one client only.  It selects a version in the offered
range, echoes the session id and PCM description, and advertises bounded queue
capacity.  No version overlap, malformed handshake, changed session id, or
changed PCM description is accepted.  The native side maps these to
`unsupported_version` or `malformed_frame` and shows the error.  A second
client receives `busy` and cannot attach to the running session.

## Message types

Controls are native-to-bridge and have `kind: "control"`, `type`, `protocol_version`,
`session_id`, and `request_id`:

`start`, `pause`, `resume`, `flush`, `heartbeat`, `stop`, and `shutdown` are
the only v1 controls.  `stop` is idempotent and asks the bridge to finish
queued work; `shutdown` closes the process after the stop acknowledgement.
Controls are ordered by `request_id` within a session and are never sent from
the audio callback.

Audio uses `kind: "audio_frame"`, `epoch`, `sequence`, `timestamp_ns`,
`sample_rate`, `sample_count`, `near_b64`, and `far_b64`.  Near and far are
paired, equal-length mono PCM.  Both payload lengths MUST equal
`sample_count * 2`; a frame with one missing source is malformed.  The
timestamp and sequence rules are those in the session contract.  A frame
sequence gap is a discontinuity, not an invitation to guess or pad samples.

Statuses are bridge-to-native and have `kind: "status"`, `type`,
`protocol_version`, `session_id`, and `timestamp_ns`.  The typed v1 set is:

| status | required fields | meaning |
| --- | --- | --- |
| `ready` | `queue_capacity` | handshake and processor ready |
| `started` / `paused` / `resumed` | `request_id` | control applied |
| `heartbeat` | `queue_depth`, `dropped_frames` | liveness and counters |
| `queue_overflow` | `dropped_frames`, `first_sequence`, `last_sequence` | producer drop surfaced |
| `discontinuity` | `epoch`, `previous_sequence`, `next_sequence`, `reason` | alignment reset |
| `segment_boundary` | `segment`, `session_offset_ns`, `near_sample_offset`, `far_sample_offset` | durable offset for later diarization |
| `transcript` | `text`, `source`, `elapsed` | processed text; native writes it |
| `error` | `code`, `text`, `recoverable` | visible failure |
| `stopped` | `request_id`, `queue_depth`, `dropped_frames` | all accepted work accounted for |

Unknown status types are protocol errors unless the negotiated version's
feature list explicitly marks them optional.  Status text is safe for display;
it contains no credentials or raw provider response.

## Bounded delivery and recovery

The native callback performs a nonblocking `try_enqueue` into a fixed queue of
64 paired frames (1.28 seconds at the 20 ms maximum).  It never waits for the
bridge, allocates unbounded storage, or writes disk.  If full, the entire
near/far pair is dropped, `dropped_frames` increments atomically, and a worker
emits one `queue_overflow` status covering the contiguous range.  The native
session writer has its own bounded queue; a writer overflow marks the WAV
incomplete and emits `writer_failure`.

The bridge rejects a duplicate/regressing sequence or timestamp skew over the
v1 tolerance.  A forward gap, producer drop, bridge restart, or heartbeat
timeout emits `discontinuity`, clears pending near/far buffers, resets AEC3 and
VAD state, increments `discontinuities`, and starts a new epoch at sequence
zero.  The bridge never pairs frames across epochs.  Resetting is visible to
the native status model and transcript JSONL.

Bridge loss is `bridge_lost`: preserve raw audio, show degraded state, and
attempt at most one bounded restart.  A restart performs a fresh handshake and
epoch; it does not reopen or rename the session files.  A second failure is
terminal for live processing but not for recording.

## Error mapping and compatibility

Stable codes are `unsupported_version`, `malformed_frame`, `timestamp_skew`,
`sequence_regression`, `busy`, `queue_overflow`, `writer_failure`,
`discontinuity`, `heartbeat_timeout`, `bridge_lost`, `permission_denied`,
`shutdown_timeout`, and `internal`.  Every code is user-visible, and every
non-recoverable code stops acceptance of new frames while preserving artifacts.

V1 readers accept only protocol version 1 and require the exact required
fields.  Additional fields are ignored after type validation.  A future
breaking envelope, timestamp unit, PCM encoding, queue/drop meaning, or
ownership rule requires a new protocol version.  Compatibility adapters may
translate versions in memory, but may not add a socket/path rendezvous, share
file handles, or hide drops/discontinuities.

## Version 2 — a distinct status for speech-daemon backpressure

**Decision, 2026-08-21.**  Raised by agent-mac as a v1 gap with two proposed
resolutions — add a code, or accept the v1 framing as an MVP limitation.  Taking
the first, because the second institutionalises the defect this project has
spent the day removing.

**The condition.**  `speech_stack.client.Busy` is documented backpressure: skip
this tick, take the next one.  It is normal operation, not a fault, and
`transcriber.py` already treats it that way — it is non-retryable, logged, and
surfaced to the TUI through `on_busy` (PM-3).  V1's status table has no
representation for it, so `native_bridge.py` maps it to `error` with code
`internal` and `recoverable: true`.

**Why the v1 framing is not acceptable to keep.**  It satisfies the letter of
INV-6 — nothing is silently swallowed — while leaving the receiver unable to act
on what it is told.  A native client that displays `internal` errors shows the
user a fault during ordinary operation, which teaches them that this app's
errors are noise.  One that suppresses them hides real internal failures.  There
is no third behaviour available to the receiver, because the two conditions
arrive identically.  That is the same defect as an evicted chunk read as a
corrupt transfer, and an absent transcript read as an unreadable one: two
conditions needing opposite responses, collapsed because one value had nowhere
to put the difference.

Worse than the gap as reported: `native_bridge.py` reaches this mapping through
a bare `except Exception`, so a genuine transcription failure and routine
backpressure are not merely indistinguishable to the receiver — they are also
both marked `recoverable`.  A real fault is currently described as normal.

**V2 adds one status, bridge-to-native:**

| status | required fields | meaning |
| --- | --- | --- |
| `speech_busy` | `source`, `skipped_ticks` | the speech daemon applied backpressure; this tick was skipped; the next proceeds |

`skipped_ticks` is cumulative for the session, matching `dropped_frames` — a
rate is what makes backpressure actionable, where a single occurrence is noise.
It is **required** in v2 rather than optional: a receiver that may ignore it is
a receiver that can silently drop the condition, which is what INV-6 forbids.

**V2 also narrows `internal`.**  With backpressure carrying its own status, the
bridge distinguishes `client.Busy` from every other exception at the call site
rather than catching both.  `internal` then means what it says, and its
`recoverable` flag becomes information instead of a default.  `transcriber.py`
already makes this distinction; the bridge does not, and that is the wiring
half of this decision.

**V1 is retained for negotiation and is documented as limited.**  Under a
negotiated v1 the bridge does not emit `speech_busy` — v1 readers treat unknown
status types as protocol errors, so emitting it would break the peer it is meant
to inform.  V1 keeps the `internal` mapping, and that conflation is a known v1
limitation rather than an accident.  No v1 native client exists today, so this
costs nothing in practice and the bump is cheap now and progressively less so.

**Unknown codes, which is the gap that made this expensive.**  V1 says unknown
status *types* are protocol errors but says nothing about unknown *codes*, so a
receiver meeting one has no defined behaviour and an implementer would
reasonably choose either "ignore" or "fail".  From v2: a receiver that meets an
unrecognised code MUST surface it and treat it as recoverable, and MUST NOT
treat it as fatal or drop it.  An unfamiliar code means the sender knows
something this reader does not, which is a reason to show the user, never a
reason to go quiet.  This is what would have let a new code be added without a
version at all.

### Pre-handshake statuses are stamped `MIN_SUPPORTED_VERSION`

The rule is about the **recipient**, not the clock: a status sent *to a peer
that holds no negotiated version* is stamped at the floor.  "Before the
handshake" is the same set only on a stdio pair, where there is exactly one peer
and a second hello necessarily comes from the process that already agreed a
version — so its `busy` reply is stamped at the session's version, not the
floor.  Over a transport with more than one peer those come apart, and the
recipient's state is the criterion that stays correct.  agent-mac raised this
against the earlier wording.

Such a status has no negotiated version to carry, and the ones that matter are
exactly the statuses explaining why negotiation failed.  No stamp is readable by every possible peer: one too old
cannot read a newer frame, and one too new may refuse an older one.  The choice
is therefore which side to strand.

**Stamp `MIN_SUPPORTED_VERSION`.**  The asymmetry that decides it is that the two
peers are not equally reachable.  A peer that is too old is a build already
shipped and unchangeable; a peer that is too new is a future build of our own
software, which this document can bind.  Stamping the minimum puts the burden on
the side still under our control, and leaves the unreachable side able to read
the one message that tells it what is wrong.

Two obligations follow, and the choice is unsound without them:

1. **Every future protocol version must remain able to parse a status stamped at
   `MIN_SUPPORTED_VERSION`.**  This is a standing requirement on all later
   versions, not advice.  A version that hard-compares the stamp against its own
   is the defect this rule exists to prevent, and it fails at precisely the
   moment its diagnostics are needed.
2. **A pre-handshake status uses a fixed field set that no version may extend.**
   Stamping an old version buys nothing if the frame carries fields an old
   parser requires and does not recognise.  The stamp and the shape have to be
   stable together, or only the stamp is.

Note that `MIN_SUPPORTED_VERSION` may itself rise when a version is dropped.  A
peer below the new floor then cannot read the rejection — correctly, because it
is by definition no longer supported, and the alternative is keeping a parser
alive forever for the sole purpose of telling someone they are unsupported.

## Ownership and safety rules

The native process owns capture, raw WAV/JSONL files, `.active`, and user
controls.  The bridge owns only processing state and its pipe endpoints.  The
bridge cannot initialize CoreAudio or `sounddevice`, and importing the hardware-free processing boundary must not open a device or create a tap.
Native shutdown disables callbacks before sending `stop`; the bridge worker
drains/acks before pipe close; only then does the session writer append final
metrics.  UI and callback threads never join the bridge or perform blocking
pipe I/O.
