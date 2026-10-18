"""Where dropped STT audio sat on the session clock (audit R8).

The loss ledger counts how much audio live transcription dropped; this log
records *where*, so a transcript hole is locatable and can be re-transcribed
from the archived audio later. Entries are content-free: source, start,
duration and loss bucket only. At Stop the owner writes them to the
``stt_gaps.json`` sidecar.
"""

from __future__ import annotations

import threading
from pathlib import Path

SIDECAR_NAME = "stt_gaps.json"
SIDECAR_SCHEMA = "scarecrow.stt_gaps.v1"
MAX_INTERVALS = 512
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
    ) -> None:
        """Record one dropped window; ignored when it carried no located audio."""
        if elapsed is None or samples <= 0 or sample_rate <= 0:
            return
        start, duration = float(elapsed), samples / sample_rate
        source = source or "unknown"
        with self._lock:
            last = self._intervals[-1] if self._intervals else None
            if (
                last is not None
                and (last["source"], last["bucket"]) == (source, bucket)
                and abs(last["start_s"] + last["duration_s"] - start)
                <= _COALESCE_SECONDS
            ):
                last["duration_s"] = round(start + duration - last["start_s"], 3)
            elif len(self._intervals) < MAX_INTERVALS:
                self._intervals.append(
                    {
                        "source": source,
                        "start_s": start,
                        "duration_s": round(duration, 3),
                        "bucket": bucket,
                    }
                )
            else:
                self._truncated += 1

    def snapshot(self) -> tuple[tuple[dict, ...], int]:
        """Return copies of the intervals and the count that did not fit."""
        with self._lock:
            return tuple(dict(i) for i in self._intervals), self._truncated


def write_sidecar(session_dir: Path, intervals, truncated: int) -> float:
    """Write ``stt_gaps.json`` atomically; return the dropped seconds it lists."""
    from scarecrow.session.archive_spans import atomic_json

    seconds = round(sum(item["duration_s"] for item in intervals), 3)
    atomic_json(
        Path(session_dir) / SIDECAR_NAME,
        {
            "schema": SIDECAR_SCHEMA,
            "dropped_seconds": seconds,
            "intervals": list(intervals),
            "truncated": truncated,
        },
    )
    return seconds
