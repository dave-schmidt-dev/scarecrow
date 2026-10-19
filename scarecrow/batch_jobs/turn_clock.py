"""Per-job source span maps frozen before a batch job is queued (clock envelope v1).

A job's map is either the exact ordered spans a recorder drained (positions
supplied by the capture clock) or one explicit-unknown span sized by the audio
actually submitted. Nothing here derives a sample position from elapsed,
arrival or delivery time; discontinuities (gap, rotation, resample) stay
explicit as spans whose positions are null with a reason and evidence kind.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any

from scarecrow.source_sample_clock import ClockContext, ClockEnvelope, canonical_digest
from scarecrow.source_span_buffer import FrozenSpanMap

ELAPSED_ONLY_REASON = "submission carried no source span map"
ELAPSED_ONLY_EVIDENCE = "elapsed_only_unknown"
TRANSITION_REASON = "segment/epoch transition without verified clock offset"
TRANSITION_EVIDENCE = "unverified_transition"
DETECTION_PCM_SECONDS = 30  # PCM retained per job for live speaker detection


@dataclass(frozen=True, slots=True)
class BatchTurn:
    """One transcription result paired with the span map frozen at submission.

    ``pcm`` is the job's submitted audio tail (live speaker detection only),
    carried by worker, final-flush and terminal turns alike; it never takes
    part in equality.
    """

    source: str
    text: str
    elapsed: int
    span_map: FrozenSpanMap | None
    pcm: Any = field(default=None, compare=False, repr=False)
    sample_rate: int = field(default=0, compare=False, repr=False)
    words: Any = field(default=None, compare=False, repr=False)


def detection_pcm(audio: Any, sample_rate: int) -> Any:
    """The last :data:`DETECTION_PCM_SECONDS` of ``audio`` (a view, no copy)."""
    if audio is None:
        return None
    return audio[-DETECTION_PCM_SECONDS * max(1, sample_rate) :]


def gap_envelope(
    context: ClockContext, sample_count: int, reason: str, evidence_kind: str
) -> ClockEnvelope:
    """Explicit missing interval (drop, VAD gap): extent known, position null."""
    return ClockEnvelope(
        context,
        sample_count,
        unknown_reason=reason,
        evidence_kind=evidence_kind,
    )


def seal_transitions(envelopes: tuple[ClockEnvelope, ...]) -> tuple[ClockEnvelope, ...]:
    """Downgrade positions after an unverified segment/epoch/generation change.

    The first available context keeps exact positions. A later available span
    from a different context has no verified clock offset, so its positions are
    discarded rather than stitched across the discontinuity.
    """
    out: list[ClockEnvelope] = []
    last_available: ClockContext | None = None
    for span in envelopes:
        if span.availability == "available":
            if last_available is not None and last_available != span.context:
                span = replace(
                    span.unavailable_mapping(TRANSITION_REASON),
                    evidence_kind=TRANSITION_EVIDENCE,
                )
            else:
                last_available = span.context
        out.append(span)
    return tuple(out)


def elapsed_only_map(
    frame_count: int, sample_rate: int, channels: int = 1
) -> FrozenSpanMap:
    """Honest map for a submission that supplied only audio and elapsed time."""
    from scarecrow.source_span_buffer import unknown_span

    span = unknown_span(frame_count, sample_rate, channels).envelopes[0]
    return FrozenSpanMap(
        (
            replace(
                span,
                unknown_reason=ELAPSED_ONLY_REASON,
                evidence_kind=ELAPSED_ONLY_EVIDENCE,
            ),
        )
    )


def merge_span_maps(*maps: FrozenSpanMap) -> FrozenSpanMap:
    """Concatenate ordered drain maps (e.g. a rotation boundary) honestly.

    Each input is already valid on its own; across the join, a changed
    segment/epoch/generation loses positions unless a verified offset exists.
    """
    return FrozenSpanMap(seal_transitions(tuple(e for m in maps for e in m.spans)))


def freeze_job_spans(
    span_map: Any, frame_count: int, sample_rate: int
) -> FrozenSpanMap:
    """Return the immutable map to attach to a job before it is queued."""
    if span_map is None:
        return elapsed_only_map(frame_count, sample_rate)
    if isinstance(span_map, FrozenSpanMap):
        return span_map
    if isinstance(span_map, (list, tuple)) and span_map:
        return merge_span_maps(*span_map)
    raise TypeError("span_map must be a FrozenSpanMap, a sequence of them, or None")


UNKNOWN_RECORDING = "unknown"


def span_map_for_recording(
    span_map: FrozenSpanMap | None, recording_id: str
) -> dict | None:
    """Wire form of ``span_map`` with placeholder identity bound to ``recording_id``.

    Legacy/elapsed-only spans carry the placeholder recording id ``unknown``
    and null positions; naming the recording they belong to adds no position.
    Spans from a real clock keep their own id, so a mismatch is still rejected
    by the live document rather than silently relabelled.
    """
    if span_map is None:
        return None
    spans = [
        {**s, "recording_id": recording_id}
        if s["recording_id"] == UNKNOWN_RECORDING
        else s
        for s in (e.to_dict() for e in span_map.spans)
    ]
    return {"frozen": True, "spans": spans, "digest": canonical_digest(spans)}
