"""Qualified overlap checks for persisted turn-to-audio maps."""

from __future__ import annotations

from pathlib import Path

from .session.archive_spans import ArchiveSpanError
from .session.archive_turn_spans import iter_archive_turn_spans
from .source_sample_clock import ClockEnvelope, canonical_digest


class EvidenceOverlapError(ValueError):
    """The persisted map cannot prove that a turn is overlap-free."""


def archive_overlap_digest(
    session: Path, recording_id: str, audio_map, entry, qualified: dict
) -> str:
    """Prove all turns are mapped and the selected one has no time overlap."""
    if not audio_map.available or not audio_map.journal_complete:
        raise EvidenceOverlapError("complete speaker overlap map is unavailable")
    if any(turn.get("status") != "exact" for turn in audio_map.turns):
        raise EvidenceOverlapError("speaker overlap map contains an unmapped turn")
    turn_id = f"line-{entry.line_index}"
    selected = audio_map.turn(turn_id)
    if selected is None:
        raise EvidenceOverlapError("selected source turn is missing")
    try:
        rows = list(iter_archive_turn_spans(session, recording_id))
    except (ArchiveSpanError, OSError, ValueError, TypeError, KeyError) as exc:
        raise EvidenceOverlapError("speaker overlap map is not authoritative") from exc
    row_by_id = {row.get("turn_id"): row for row in rows}
    expected_ids = {turn.get("turn_id") for turn in audio_map.turns}
    if set(row_by_id) != expected_ids or turn_id not in row_by_id:
        raise EvidenceOverlapError("speaker overlap map does not cover every turn")

    intervals: dict[str, list[tuple[int, int]]] = {}
    for current_id, row in row_by_id.items():
        raw_spans = row.get("span_map", {}).get("spans")
        if not isinstance(raw_spans, list) or not raw_spans:
            raise EvidenceOverlapError("speaker overlap map contains an empty turn")
        current_intervals = []
        for raw in raw_spans:
            try:
                span = ClockEnvelope.from_dict(
                    raw, resource_incarnation="managed-voice-evidence"
                )
            except (ValueError, TypeError, KeyError) as exc:
                raise EvidenceOverlapError("speaker overlap clock is invalid") from exc
            start, end = span.monotonic_start_ns, span.monotonic_end_ns
            if (
                span.availability != "available"
                or span.evidence_kind != "archive_write_ack"
                or start is None
                or end is None
            ):
                raise EvidenceOverlapError("speaker overlap clock is incomplete")
            current_intervals.append((start, end))
        intervals[current_id] = current_intervals

    selected_intervals = intervals[turn_id]
    for current_id, current_intervals in intervals.items():
        if current_id == turn_id:
            continue
        if any(
            left_start < right_end and right_start < left_end
            for left_start, left_end in selected_intervals
            for right_start, right_end in current_intervals
        ):
            raise EvidenceOverlapError(
                "selected source turn overlaps another speaker turn"
            )
    return canonical_digest(
        {
            "turn_audio_map": audio_map.to_dict(),
            "journal_rows": rows,
            "journal_digest": qualified.get("journal_digest"),
            "registry_digest": qualified.get("registry_digest"),
        }
    )
