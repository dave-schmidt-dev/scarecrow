"""Where dropped STT audio sat on the session clock (audit R8).

The loss ledger counts how much audio live transcription dropped; this log
records *where*, so a transcript hole is locatable and can be re-transcribed
from the archived audio later. Entries are content-free: source, start,
duration, loss bucket and archive ranges. At Stop the owner writes them to the
``stt_gaps.json`` sidecar.

Schema v2 adds ``ranges`` (archive asset stem plus half-open frames, the same
coordinates ``turn_audio_map`` uses), ``unlocated`` (extents with no
acknowledged archive position, each with its reason) and ``bounds``:

- ``audio``: the refused audio itself; ``ranges`` are its exact frames.
- ``job``: a daemon-reported loss somewhere inside one job; ``ranges`` cover
  the whole job, the lost part being a subset the daemon did not locate.
- ``none``: no span map reached the drop; only ``start_s``/``duration_s`` (the
  elapsed-clock estimate) exist, and no archive position is implied by them.
- ``ranges_truncated`` and ``unlocated_truncated``: counts of extents omitted
  by per-interval or whole-log caps; recovery must hold summaries when nonzero.

``start_s`` stays the session-clock window start. It is never an audio offset:
capture write gaps and pauses make the elapsed clock longer than the archive.
"""

from __future__ import annotations

import copy
import threading
from pathlib import Path

from scarecrow.session_layout import STT_GAPS
from scarecrow.source_audio_ranges import join_ranges, split_envelopes

SIDECAR_NAME = STT_GAPS.name
SIDECAR_SCHEMA = "scarecrow.stt_gaps.v2"
SIDECAR_SCHEMAS = ("scarecrow.stt_gaps.v1", SIDECAR_SCHEMA)
MAX_INTERVALS = 512
MAX_RANGES = 64  # per interval; more are counted in ``ranges_truncated``
MAX_TOTAL_RANGES = 1536  # whole log; keeps the sidecar under atomic_json's cap
MAX_UNLOCATED = 16
# Window starts are whole seconds, so contiguous drops meet within a second.
_COALESCE_SECONDS = 1.0


class DroppedIntervalLog:
    """Bounded, thread-safe list of dropped windows; adjacent ones coalesce."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._intervals: list[dict] = []
        self._truncated = 0

    def record(
        self,
        source: str | None,
        elapsed: float | None,
        samples: int,
        sample_rate: int,
        bucket: str,
        span_map=None,
        bounds: str = "audio",
    ) -> None:
        """Record one dropped window; ignored when it carried no located audio.

        ``span_map`` (a ``FrozenSpanMap``) locates the dropped audio in the
        archive; without one the interval keeps ``bounds == "none"``.
        """
        if elapsed is None or samples <= 0 or sample_rate <= 0:
            return
        start, duration = float(elapsed), samples / sample_rate
        source = source or "unknown"
        ranges, unlocated = [], []
        if span_map is not None:
            try:
                ranges, unlocated = split_envelopes(span_map.spans)
            except Exception:
                ranges, unlocated = [], []
        if not ranges and not unlocated:
            bounds = "none"
        with self._lock:
            last = self._intervals[-1] if self._intervals else None
            if (
                last is not None
                and (last["source"], last["bucket"], last["bounds"])
                == (source, bucket, bounds)
                and abs(last["start_s"] + last["duration_s"] - start)
                <= _COALESCE_SECONDS
            ):
                last["duration_s"] = round(start + duration - last["start_s"], 3)
                self._add_locations(last, ranges, unlocated)
            elif len(self._intervals) < MAX_INTERVALS:
                item = {
                    "source": source,
                    "start_s": start,
                    "duration_s": round(duration, 3),
                    "bucket": bucket,
                    "bounds": bounds,
                    "ranges": [],
                    "ranges_truncated": 0,
                    "unlocated": [],
                    "unlocated_truncated": 0,
                }
                self._add_locations(item, ranges, unlocated)
                self._intervals.append(item)
            else:
                self._truncated += 1

    def _add_locations(
        self, item: dict, ranges: list[dict], unlocated: list[dict]
    ) -> None:
        """Append located/unlocated extents to ``item`` within the bounds.

        Caller holds the lock. Per-interval and whole-log caps keep the
        sidecar under the atomic writer's size limit. Every omitted extent is
        counted so recovery can fail closed rather than silently lose it.
        """
        held = sum(len(i["ranges"]) for i in self._intervals if i is not item)
        joined = join_ranges(item["ranges"], ranges)
        keep = max(0, min(MAX_RANGES, MAX_TOTAL_RANGES - held))
        item["ranges_truncated"] += max(0, len(joined) - keep)
        item["ranges"] = joined[:keep]
        unlocated_extents = item["unlocated"] + unlocated
        item["unlocated_truncated"] += max(0, len(unlocated_extents) - MAX_UNLOCATED)
        item["unlocated"] = unlocated_extents[:MAX_UNLOCATED]

    def snapshot(self) -> tuple[tuple[dict, ...], int]:
        """Return copies of the intervals and the count that did not fit."""
        with self._lock:
            return tuple(copy.deepcopy(i) for i in self._intervals), self._truncated


def write_sidecar(session_dir: Path, intervals, truncated: int) -> float:
    """Write ``stt_gaps.json`` atomically; return the dropped seconds it lists."""
    from scarecrow.session.archive_spans import atomic_json

    seconds = round(sum(item["duration_s"] for item in intervals), 3)
    atomic_json(
        STT_GAPS.at(Path(session_dir)),
        {
            "schema": SIDECAR_SCHEMA,
            "dropped_seconds": seconds,
            "intervals": list(intervals),
            "truncated": truncated,
        },
    )
    return seconds
