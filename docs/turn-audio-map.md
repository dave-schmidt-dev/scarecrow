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
`scripts/roster_replay_gate.py`) and re-transcription of dropped intervals.
Rich transcript attribution is a planned consumer. Library Mixed playback reads
`mixed_alignment.json` directly rather than this turn map.

## Where the data comes from

The map joins the archive records and, when eligible, the typed AEC near-input
support asset and its bounded provenance sidecar:

| Source | Holds |
| --- | --- |
| `archive_spans.json` | raw assets (`audio`, `audio_segN`, `audio_sys`, `audio_sys_segN`) and the separately typed `aec_near_input` support asset: rate, layout, acknowledged frames, clock contexts and terminal status |
| `aec_near_input.provenance.jsonl` (or `_segN`) | Callback extent and overflow evidence, input-to-16 kHz resampled extents, epoch/mute/carry/drop events, successful APM frame tickets and writer acknowledgements; its SHA-256 is bound into the support registry row |
| `archive_turn_spans.jsonl` | one row per transcript line: `turn_id` (`line-<raw line index>`), the SHA-256 of that line's bytes, and the span map frozen when the turn was drained |
| `transcript.jsonl` | the turns themselves (source, `elapsed`) and `segment_boundary` markers; only read, so every digest binding its bytes stays valid |
| `stt_gaps.json` (schema v2) | live-STT dropped windows with their archive ranges |
| `capture_gain.json` | optional callback-captured gain sidecar for raw microphone archive assets, with coalesced gain spans bound to confirmed written frames |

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

## Capture gain sidecar (`capture_gain.json`)

Raw microphone archive files preserve audio before `MIC_GAIN * MIC_CALL_MODE_GAIN`.
Live STT receives boosted audio, while the raw archive retains original signal levels.
`capture_gain.json` (schema `scarecrow.capture_gain.v1`) records callback-captured
effective gain spans bound to confirmed written frames for each completed mic asset.

- **Eligible migrated consumers**:
  - `scarecrow/gap_fill_job.py`: invokes `cut_turn_pcm(..., apply_gain=True)` to
    match live STT levels before 16 kHz resampling.
  - `scarecrow/diarizer/diar_pipeline.py`: prepares temporary boosted mono WAVs
    in `_prepare_mono_audio` for mic assets with authorized gain spans.
- **Default playback and replay**:
  - `cut_turn_pcm` defaults to `apply_gain=False`, keeping raw archive playback
    and verification semantics unchanged.
  - Replay gates, player pipelines, and exports remain raw PCM.
- **Fail-closed & compatibility**:
  - System audio and AEC support assets are never boosted.
  - Recordings missing `capture_gain.json` stay unknown (unboosted); unity or
    current config is never inferred.
  - Malformed, non-finite, or registry-mismatched metadata refuses boosting.
  - Sidecar entries bind the full terminal registry asset digest, including capture
    contexts and extent; a new epoch with the same frame count cannot reuse them.
  - No client upgrade order is required: old readers ignore the optional sidecar,
    and new readers accept old recordings without it. The strict v1 span schemas
    and speech-stack client protocol are unchanged.
  - Roll back the application code to restore previous raw-read behavior; retain
    the optional sidecar and original audio as recovery evidence. No data migration
    or metadata backfill is performed.
  - Headless coverage: `test_capture_gain.py` and `test_capture_gain_integration.py`
    exercise callback-to-writer-to-gap-fill gain changes and temporary diarization.
    Fresh call-mode hardware recording and owner listening remain milestone checks.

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

1. **AEC microphone turns use a typed support asset.** At an exact integer
   aggregate-input-rate / 16 kHz ratio, the recorder archives the detached
   mono 16 kHz near signal after deterministic resampling and before APM. Each
   successful cleaned/STT frame maps only through its own support-writer ticket
   and acknowledged offset. This is replay input, not cleaned output and not a
   claim about positions in the raw Mic archive. Fractional/unsupported rates
   preserve transcription but leave AEC turns unlocated. System-audio turns
   continue to use the raw system archive.
2. The AEC sidecar records callback extents before DSP queue admission.
   Provenance-ledger queue overflow or missing callback provenance latches the
   support asset unavailable. A recorded `dsp_queue_drop` alone retains successful
   frames mapped through their individual acknowledged writer tickets; its
   missing resampled-output count remains unknown. PortAudio overflow likewise
   records an unknown missing input length. The exact integer rate ratio does
   not estimate output for dropped input. Epochs, muted-zero frames, resampler
   tails and 160-sample carry are recorded without padding. A terminal ledger,
   writer, digest or registry failure prevents qualification. These source and
   synthetic contracts do not establish physical hardware qualification.
3. Recordings made before host-clock stamping carry no monotonic bounds, so
   their located spans are `partial` availability in the registry sense; the
   map still places their frames. Newer recordings stamp every raw callback
   (see "Host-clock alignment" below), so their writer acknowledgements are
   `available` and can pass the stricter post-stop reconciliation gate
   (`qualified_archive_turns`). Exceptions stay `partial`: a callback that
   re-anchors the clock, and any span map that crosses a routing clock epoch
   (offset authority is single-epoch). An audible chunk after a gap (pause,
   dropped or failed write) keeps no bounds, as it keeps no archive position.
4. Frames the writer had not acknowledged when a turn was drained appear as
   `unlocated` (`evidence_kind: archive_reservation`), making a turn
   `partial` rather than `exact`.
5. A dropped interval's frames can already be absent from the file
   (`archive_write_gap`) in which case there is nothing to cut.

## Host-clock alignment

`archive_alignment.json` (schema `scarecrow.archive_alignment.v1`, written
atomically when each raw asset completes, `scarecrow/session/archive_alignment.py`)
places every completed mic and system asset on one host clock,
`time.monotonic_ns()`, so the two files of a recording can be lined up. Per
asset it holds the first frame's `monotonic_start_ns`, a short list of
`[archive_frame, monotonic_ns]` anchors (a new one only where frames and time
stop running together: a dropped or failed write, a source pause or loss, a
clock re-anchor), `mapped_end_frame`, and how the time was taken:

| `method` | Source | Stamp |
| --- | --- | --- |
| `callback_entry_minus_duration` | mic | `monotonic_ns` at PortAudio callback entry, minus frames / rate |
| `python_receipt_minus_duration` | system | `monotonic_ns` where the aggregate callback hands frames to Python (inside that callback), minus frames / rate |

PortAudio's `inputBufferAdcTime` is not used: its mapping to
`time.monotonic_ns()` is unproven on this host. Stamps are chained on the
sample clock and re-anchored only when, over about one second, the earliest
stamp disagrees by more than `reanchor_tolerance_ns` (10 ms), or at once when
a stamp is over 100 ms late (frames missing at the source).
`max_residual_ns` records the largest stamp-to-chain disagreement seen outside
those source gaps, the measured jitter bound (it includes drift up to the
tolerance). A stall over 100 ms that loses no frames re-anchors late; up to
about one second of audio can then be off by the stall until the window
corrects it. `frame_to_monotonic_ns(entry, frame)` maps a frame.

The library's Mixed playback reads `mixed_alignment.json`, a verdict rederived
from this file each time an asset finishes (`scarecrow/session/mixed_alignment.py`):
one constant Mic/System offset, qualified only for one unsegmented asset per
source, no anchor jump over 100 ms, and Mic and System within 20 ms of each
other at every anchor (both may drift from the host clock together).

A recording without the file (all older ones) reads exactly as before; a
malformed or mismatched file is refused (`ArchiveSpanError`), never guessed
around. Live-device accuracy is not yet qualified on hardware.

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
