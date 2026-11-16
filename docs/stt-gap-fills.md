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
- Stop must not wait on the speech daemon and must not fail because of it.
- The after-Stop job can only use calls the runtime already makes. It reuses the
  batch transcription path (`Transcriber`, which calls the speech-stack daemon
  client) and adds no runtime command, event or processing step, so the wire
  surface is unchanged.

## Where it runs

`scarecrow/gap_fill_job.py::run_after_stop_hook` is called once from the
native post-session worker (`capture_executor/postprocessing.py`), after the
pipeline succeeds and before the publish step. By then the archive journal is
drained and the recording folder has its final name. It never raises: any error
is logged and the pipeline continues. Skip or discard requests stop it between
daemon calls. One requested (or escalated) during the gap fill is then applied
instead of publishing. One already pending before it keeps its earlier handling.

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
`unlocated_seconds`.

## Bounds

| Bound | Default |
| --- | --- |
| Intervals per run | 32 (the rest are `not_attempted: interval_cap`) |
| Audio per interval | 120 s (extra is counted in `truncated_seconds`) |
| One daemon call | at most 30 s of audio, the daemon's own 30 s deadline (60 s for the first, warm-up call), no retry |
| Whole job | 240 s wall clock, checked before every call |

The deadline is checked before each call, and a call cannot be cancelled once
sent, so the worst case is the job deadline plus one call deadline (about
300 s).

A daemon that is unavailable ends the run at once. The remaining intervals are
`not_attempted`. A failed interval keeps its error bucket (for example
`timeout_drops`), never its message. An interval without a valid source, start
or duration gets no row. One whose fields fail later is `failed: malformed`.
Neither stops the other intervals or makes the sidecar unreadable.

## Sidecar `stt_gap_fills.jsonl`

One JSON object per line, one line per `stt_gaps.json` interval, written whole
and atomically after every interval. Schema `scarecrow.stt_gap_fills.v1`:

```
schema, interval_id, gaps_sha256, source, start_s, duration_s, bucket, bounds,
status, reason, text, ranges, audio_seconds, truncated_seconds,
unlocated_seconds, provenance
```

- `interval_id` hashes source, bucket, bounds, window and archive ranges.
- `gaps_sha256` binds the row to the exact `stt_gaps.json` it answered.
- `ranges` are the WAV extents used: `audio_asset_id`, `segment_id`,
  `start_frame`, `end_frame`, `sample_rate`.
- `provenance`: `kind: "after_stop_stt"`, `engine`, `model`, `attempted_at`.
- `status`: `filled` (text), `empty` (no speech found), `skipped` (permanent
  reason), `failed` and `not_attempted` (retried on the next run).

A rerun skips `filled`, `empty` and `skipped` rows without a daemon call and
leaves the file byte-identical when nothing is left to do.

## Readers

`scarecrow/gap_fills.py::read_gap_fills(session_dir)` returns the `filled` rows.
It returns an empty list, and so reproduces today's behaviour, when the sidecar
is absent, a symlink, over 4 MiB, has any malformed line or unknown schema, or
when `stt_gaps.json` no longer hashes to the rows' `gaps_sha256`.

Export (`recording_export`, Markdown, text and JSON) merges the fills into the
transcript at their window start, marked `[recovered]` (JSON: `"recovered":
true`). Fills have no speaker. Subtitles, the summary, the recording document
and its projection digest are unchanged: the document view is also the native
wire payload, so overlaying it there would change digests and the wire surface.
