"""Read-only recovered-interval projection for exports and document pages."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from . import gap_fills


@dataclass(frozen=True, slots=True)
class RecoveredInterval:
    """A recovered text interval kept separate from canonical transcript rows."""

    interval_id: str
    start_s: float
    duration_s: float
    text: str

    def to_dict(self) -> dict[str, object]:
        """Return the bounded additive bridge representation."""
        return {
            "interval_id": self.interval_id,
            "start_s": self.start_s,
            "duration_s": self.duration_s,
            "text": self.text,
        }

    def to_export_row(self) -> dict[str, object]:
        """Return only fields consumed by the existing text export overlay."""
        return {"start_s": self.start_s, "text": self.text}


@dataclass(frozen=True, slots=True)
class RecordingRecoveredIntervals:
    """One sidecar identity and the rows projected from those exact bytes."""

    sidecar_state: str
    sidecar_sha256: str | None
    intervals: tuple[RecoveredInterval, ...]

    @property
    def identity(self) -> dict[str, object]:
        """Return the identity repeated on every page of a document read."""
        return {"state": self.sidecar_state, "sha256": self.sidecar_sha256}

    def export_rows(self) -> list[dict[str, object]]:
        """Return recovered text for Markdown, text, and JSON projection."""
        return [interval.to_export_row() for interval in self.intervals]

    def page_rows(self) -> list[dict[str, object]]:
        """Return independent page units for the native document overlay."""
        return [interval.to_dict() for interval in self.intervals]


def read_recording_recovered_intervals(
    session_dir: Path | str | None,
) -> RecordingRecoveredIntervals:
    """Read recovered windows and bind their identity to the same sidecar read."""
    if session_dir is None:
        return RecordingRecoveredIntervals(gap_fills.ABSENT, None, ())
    snapshot = gap_fills.read_gap_fill_snapshot(session_dir)
    intervals = tuple(
        RecoveredInterval(
            interval_id=row["interval_id"],
            start_s=row["start_s"],
            duration_s=row["duration_s"],
            text=row["text"],
        )
        for row in snapshot.fills
    )
    return RecordingRecoveredIntervals(snapshot.state, snapshot.sha256, intervals)
