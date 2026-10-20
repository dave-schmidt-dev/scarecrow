# Turn audio map

Reads a stopped recording's transcript turns, and the live-STT dropped
intervals, as exact audio sample ranges across segment rotations.

```python
from scarecrow.turn_audio_map import build_turn_audio_map

audio_map = build_turn_audio_map(session_dir)   # read only, never raises
if audio_map.available:
    turn = audio_map.turn("line-12")
    pcm = audio_map.read_turn("line-12")        # one int16 array per range
```

Consumers: the roster replay gate (`scarecrow/roster_replay.py`,
`scripts/roster_replay_gate.py`), re-transcription of dropped intervals,
mixed playback of the library, and the rich transcript.

## Where the data comes from

No new file is written. The map joins what a recording already persists:

| Source | Holds |
| --- | --- |
| `archive_spans.json` | every audio asset (`audio`, `audio_segN`, `audio_sys`, `audio_sys_segN`): rate, layout, written frames, clock contexts |
| `archive_turn_spans.jsonl` | one row per transcript line: `turn_id` (`line-<raw line index>`), the SHA-256 of that line's bytes, and the span map frozen when the turn was drained |
| `transcript.jsonl` | the turns themselves (source, `elapsed`) and `segment_boundary` markers; only read, so every digest binding its bytes stays valid |
| `stt_gaps.json` (schema v2) | live-STT dropped windows with their archive ranges |

A recording missing the registry or journal (older, imported, interrupted
before the journal started) yields `available: false` with a `reason`; no
position is offered and nothing else about that recording changes.

## Coordinates

A range is `{source, segment_id, audio_asset_id, start_frame, end_frame,
sample_rate}`: half-open frames `[start_frame, end_frame)` of the asset's own
file, at that file's own sample rate. Positions restart at 0 in every segment
asset (a rotation starts a new file), so the asset id is part of the address.
Offsets are never derived from `elapsed`, which is integer seconds and is
longer than the audio whenever capture dropped frames or paused.

`read_range` / `read_turn` return the exact frames and refuse a range outside
the registered extent. `end` of a range is at most the asset's `written_frames`.

## Schema `scarecrow.turn_audio_map.v1` (`to_dict()`)

```
schema, recording_id, available, reason, clock_seconds, journal_complete,
segments:            [{source, segment_id, audio_asset_id, sample_rate,
                       channels, frames, duration_s}],
segment_boundaries:  [{segment, elapsed}],
turns:               [{turn_id, entry_id, source, elapsed, status,
                       ranges, unlocated, reason}],
gaps:                [{source, bucket, start_s, duration_s, bounds, located,
                       ranges, unlocated, ranges_rejected, ranges_truncated}]
```

- `turn_id` is the journal key (`line-<n>`); `entry_id` is the document and
  speaker-journal id of the same line (`line_<n>`).
- `status`: `exact` (every frame of the turn is located), `partial` (some
  frames are located, the rest are in `unlocated`), `unlocated` (none).
- `unlocated` entries are `{frames, sample_rate, reason, evidence_kind, loss}`.
  `loss` is `archive_write_gap` when the frames never reached the file
  (callback gap, failed write, discontinuity: the file is shorter than the
  clock by exactly this), or `unmapped` when the archive may hold the audio but
  no writer acknowledgement placed it.
- `journal_complete` is false for an interrupted recording whose journal
  marker was never cleared. Rows are still validated one by one, a torn final
  row is ignored, and a turn without a row is `unlocated` with
  `reason: missing_durable_turn_map`. Strict readers (post-stop speaker
  reconciliation) keep refusing such a journal as a whole.
- A gap's `bounds` says what its `ranges` mean: `audio` (the refused window's
  exact frames), `job` (a daemon-reported loss somewhere inside one job; the
  ranges cover the whole job and the lost part is a subset), or `none` (no
  span map reached the drop; `start_s`/`duration_s` is an elapsed-clock
  estimate and implies no archive position). A v1 sidecar reads as `none`.
  `ranges_truncated` counts ranges past the per-interval cap (64).
- Counts and coordinates only: no text, names or paths.

## Known limits

1. **Microphone turns under echo cancellation are unlocated.** The cleaned mic
   buffer carries no span map, and its alignment to the raw mic file is
   unproven, so the map does not guess one. Mic turns are located when AEC is
   not in the path (raw-only capture). System-audio turns are located.
2. Production acknowledgements carry no native monotonic bounds, so located
   spans are `partial` availability in the registry sense. The map still
   places their frames; the stricter post-stop reconciliation gate
   (`qualified_archive_turns`, requires `available`) is unchanged.
3. Frames the writer had not acknowledged when a turn was drained appear as
   `unlocated` (`evidence_kind: archive_reservation`), making a turn
   `partial` rather than `exact`.
4. A dropped interval's frames can already be absent from the file
   (`archive_write_gap`) in which case there is nothing to cut.

## Roster replay gate

`uv run python scripts/roster_replay_gate.py <recording-dir>` cuts each located
turn, resamples to 16 kHz, replays the live speaker detector in a scratch copy
(the recording is never written; only the journal's `roster` and
`participant_metadata` setup ops are seeded, so a participants-mode recording
replays in closed-set mode) and scores cluster purity against the speakers a
human vouched for.

- **Ground truth** is the journal folded whole, keeping lines of human
  provenance only: assigned or moved by a `following` assign, in a speaker a
  person named or merged into, or (roster mode) the fold's `human_entries`.
  A line that merely carries an automatic detection or a source default is not
  truth.
- **Verdict** (counts only): `PASS` / `FAIL` (purity at least 0.9), `INCONCLUSIVE`
  (one voice holds 95% of the truth, so no multi-speaker claim is possible),
  `BLOCKED` (map unavailable, roster setup rejected, nothing scorable, or the
  detector did not drain).
- Without `--use-owner-library` the gate does not read the enrolled voices, so
  roster members bind in first-unbound order: it scores clustering, not
  matching against enrolled voices.
- It needs the speech-stack embedder; the logic is tested with synthetic voices.
- A recording whose archive cannot be located (older than the span registry,
  such as the 2026-10-12 retest) is `BLOCKED` with `archive_spans_unavailable`,
  but the report still gives its `ground_truth` counts (`human_labeled_lines`,
  `per_voice_lines`, `mic_lines_with_human_truth`) from the transcript and
  journal alone, so the truth rule can be compared with earlier figures without
  any audio.
