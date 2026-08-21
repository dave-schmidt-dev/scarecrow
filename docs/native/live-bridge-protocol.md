# Native live bridge protocol (version 1)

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

## Ownership and safety rules

The native process owns capture, raw WAV/JSONL files, `.active`, and user
controls.  The bridge owns only processing state and its pipe endpoints.  The
bridge cannot initialize CoreAudio or `sounddevice`, and importing the hardware-free processing boundary must not open a device or create a tap.
Native shutdown disables callbacks before sending `stop`; the bridge worker
drains/acks before pipe close; only then does the session writer append final
metrics.  UI and callback threads never join the bridge or perform blocking
pipe I/O.
