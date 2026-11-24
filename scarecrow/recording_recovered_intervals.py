"""Read-only recovered-interval projection for exports and document pages."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from . import gap_fills
from .session_layout import STT_GAPS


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
    manifest_present: bool = False
    manifest_sha256: str | None = None
    recovery_pending: bool = False
    capacity_blocked: bool = False
    incomplete_audio_notice: str | None = None
    incomplete_audio_reasons: tuple[str, ...] = ()

    @property
    def identity(self) -> dict[str, object]:
        """Return the identity repeated on every page of a document read."""
        return {"state": self.sidecar_state, "sha256": self.sidecar_sha256}

    @property
    def recovery_identity(self) -> dict[str, object] | None:
        """Return both source and fill identities for summary admission."""
        if not self.manifest_present and self.sidecar_state == gap_fills.ABSENT:
            return None
        return {
            "manifest_sha256": self.manifest_sha256,
            "state": self.sidecar_state,
            "sha256": self.sidecar_sha256,
        }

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
    manifest_path = STT_GAPS.at(Path(session_dir))
    manifest_present_before = manifest_path.exists() or manifest_path.is_symlink()
    manifest_before = gap_fills.gaps_digest(session_dir)
    snapshot = gap_fills.read_gap_fill_snapshot(session_dir)
    recovery = gap_fills.recovery_status(session_dir)
    manifest_after = gap_fills.gaps_digest(session_dir)
    manifest_present_after = manifest_path.exists() or manifest_path.is_symlink()
    confirm = gap_fills.read_gap_fill_snapshot(session_dir)
    stable = (
        manifest_before == recovery["manifest_sha256"] == manifest_after
        and manifest_present_before
        == recovery["manifest_present"]
        == manifest_present_after
        and snapshot.state == confirm.state
        and snapshot.sha256 == confirm.sha256
    )
    intervals = tuple(
        RecoveredInterval(
            interval_id=row["interval_id"],
            start_s=row["start_s"],
            duration_s=row["duration_s"],
            text=row["text"],
        )
        for row in snapshot.fills
    )
    if not stable:
        intervals = ()
        recovery_pending = True
        sidecar_state = gap_fills.UNAVAILABLE
        sidecar_sha256 = None
    else:
        recovery_pending = recovery["pending"]
        sidecar_state = snapshot.state
        sidecar_sha256 = snapshot.sha256
    return RecordingRecoveredIntervals(
        sidecar_state,
        sidecar_sha256,
        intervals,
        manifest_present=manifest_present_after,
        manifest_sha256=manifest_after,
        recovery_pending=recovery_pending,
        capacity_blocked=recovery["capacity_blocked"],
        incomplete_audio_notice=snapshot.incomplete_audio_notice,
        incomplete_audio_reasons=snapshot.incomplete_audio_reasons,
    )


def assert_recovery_ready(
    session_dir: Path | str | None,
) -> RecordingRecoveredIntervals:
    """Return the recovered overlay only when every gap has a terminal state.

    Raises:
        RuntimeError: A manifest, archive map, or interval retry is unresolved.
    """
    snapshot = read_recording_recovered_intervals(session_dir)
    if snapshot.recovery_pending:
        raise RuntimeError("speech_recovery_pending")
    return snapshot
