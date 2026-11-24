# Gap fills: re-transcribing dropped live audio after Stop

Live transcription sometimes refuses or loses a window of audio (daemon busy,
timeout, breaker). `stt_gaps.json` (schema v2) records where each dropped
window sat in the archived WAV. After the recording is processed, a bounded job
transcribes those windows again from the WAV and stores the text in a new
sidecar. The transcript is never rewritten.

## Constraints that shape the design

- `transcript.jsonl` bytes are bound by digest (summary admissions, archive
  turn spans, the recording document). The job never opens it for writing, so
  none of those bindings can change.
- Stop reserves time to close the recording. If a speech worker misses its
  flush deadline, Stop succeeds only after its exact archived range is saved
  for automatic repair. If the range cannot be proven and saved, Stop remains
  quarantined instead of claiming success.
- The after-Stop job can only use calls the runtime already makes. It reuses the
  batch transcription path (`Transcriber`, which calls the speech-stack daemon
  client) and adds no runtime command, event or processing step, so the wire
  surface is unchanged.

## Where it runs

`scarecrow/gap_fill_job.py::run_after_stop_hook` runs before summary admission
and again from startup recovery for an eligible interrupted session. A live
capture owner is not recovered by a second process. Repair runs in 30-second
slices. Each slice has a stable key and its attempt count and result are saved
in the parent interval row before the next daemon call. A restart skips
completed slices and resumes at the first unfinished one. If a new capture
becomes active, repair yields between slices and reports that deferral to the
scheduler.

Each slice receives at most three daemon attempts across relaunches. An attempt
is recorded before the call, so a process exit during transcription consumes
one attempt. Exhausted retries for audio still present in the archive keep
summary generation blocked. Source that was never archived gets a fixed,
content-free incomplete-audio notice after every located range is terminal.
Missing interval/range capacity is recorded as unresolved and keeps summaries
blocked. Skip or discard requests stop repair between daemon calls.

## What is transcribed

The job reads `build_turn_audio_map(session).gaps`, which already places each
interval on the archive (`audio`, `audio_seg2`, ... with frames at that file's
own rate), so a window that straddles a segment rotation is a list of ranges in
two assets. The ranges are cut with `cut_turn_pcm(..., apply_gain=True)` (exact
frames with callback-captured gain correction applied before 16 kHz mono resampling)
and, when no frames are missing, joined into one stream so a word at the rotation
seam is not split. Eligible raw mic audio is boosted to match live STT signal levels.
AEC support and system audio are never boosted. Legacy recordings without
`capture_gain.json` remain unboosted raw PCM without inferring unity. Per interval:

| Condition | Result |
| --- | --- |
| `bounds == "audio"`, located, nothing rejected | transcribed |
| `bounds == "job"` and the located audio equals the recorded loss | transcribed (the whole job was lost) |
| `bounds == "job"` and the loss is only part of the job | `skipped: partial_job_loss` (re-transcribing the job would duplicate text) |
| `bounds == "none"` or ranges missing or rejected | `skipped: no_audio_position` / `range_rejected` |

Frames the archive never received (`unlocated`) are not guessed. If a window has
any, each located range is transcribed separately and the row records
`unlocated_seconds` plus a fixed incomplete-audio notice. Summary input may
include that notice after all located ranges are terminal.

## Bounds

| Bound | Default |
| --- | --- |
| Intervals per run | 32 (the rest are `not_attempted: interval_cap`) |
| New audio per interval per run | 180 s (remaining slices stay pending) |
| One daemon call | at most 30 s of audio, the daemon's own 30 s deadline (60 s for the first, warm-up call) |
| Failed attempts per 30-second slice | 3 total across relaunches |
| Whole job | 240 s wall clock, checked before every call |

The deadline is checked before each call, and a call cannot be cancelled once
sent, so the worst case is the job deadline plus one call deadline (about
300 s).

A daemon that is unavailable ends the run at once. The remaining intervals are
`not_attempted`. A failed slice keeps a safe error reason, never its message.
Its attempt count survives relaunch; after three failures the parent row remains
`failed` with `provenance.retry_exhausted: true`, preserving the cause for the
visible summary-block message. An interval without a valid source, start or
duration gets no row. One whose fields fail later is `failed: malformed`. A
manifest interval/range overflow blocks recovery because omitted coordinates
cannot be inferred.

An interval longer than 180 seconds continues from its first unfinished slice
on the next recovery pass. During that pass its parent row remains
`not_attempted: interval_cap`; `truncated_seconds` records archived audio not
yet transcribed. Only a row with zero remaining seconds is terminal.

## Sidecar `stt_gap_fills.jsonl`

One JSON object per line, one line per `stt_gaps.json` interval. The file is
written whole and atomically after every slice-state change. Schema
`scarecrow.stt_gap_fills.v1`:

```
schema, interval_id, gaps_sha256, source, start_s, duration_s, bucket, bounds,
status, reason, text, ranges, audio_seconds, truncated_seconds,
unlocated_seconds, provenance
```

- `interval_id` hashes source, bucket, bounds, window and archive ranges.

New rows may add an `incomplete_audio` object with a fixed reason and static
notice when the manifest proves that source audio is unavailable. The
`provenance.slices` list stores stable slice keys, sample bounds, attempts,
status, text and fixed failure reason under the parent interval. Older v1 rows
without this list remain readable. A legacy failed row's saved retry count is
applied to its first resumed slice.
If a single slice or combined parent text exceeds the 8000-character limit,
the row remains failed with `text_capacity`. Completed slice text stays in the
sidecar and summary generation stays blocked until the content can be handled.
- `gaps_sha256` binds the row to the exact `stt_gaps.json` it answered.
- `ranges` are the WAV extents used: `audio_asset_id`, `segment_id`,
  `start_frame`, `end_frame`, `sample_rate`.
- `provenance`: `kind: "after_stop_stt"`, `engine`, `model`, `attempted_at`,
  the durable `retry_attempts` count after a failure, and
  `retry_exhausted: true` after a slice reaches its third failed attempt.
- `status`: `filled` (text), `empty` (no speech found), `skipped` (permanent
  reason), `failed` and `not_attempted` (resumed on the next run, subject to
  the three-attempt limit).

A rerun skips `filled`, `empty` and `skipped` rows without a daemon call. For a
pending parent row, it skips each `filled` or `empty` slice and retries only
unfinished slices. It leaves the file byte-identical when no work remains.

## Readers

`scarecrow/gap_fills.py::read_gap_fills(session_dir)` returns the `filled` rows.
It returns an empty list, and so reproduces today's behaviour, when the sidecar
is absent, a symlink, over 4 MiB, has any malformed line or unknown schema, or
when `stt_gaps.json` no longer hashes to the rows' `gaps_sha256`.

Export (`recording_export`, Markdown, text and JSON), summary input, and the
Recordings document reader project fills at their window start. The Mac
transcript view interleaves recovered rows with original transcript turns in
time order and marks them as recovered. They have no speaker. The document
reader carries a separate sidecar identity and recovered-interval list; it does
not modify canonical entries, the transcript journal, or its projection digest.
