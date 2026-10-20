"""Archive sample ranges of a span map: located frames versus unlocated extents.

Shared by the stop-time dropped-interval sidecar (``stt_gaps.json``) and the
post-stop turn reader (``turn_audio_map``) so both name audio in the same
coordinates: a canonical archive asset stem and half-open ``[start, end)``
frames in that asset's own sample rate. Nothing here reads a file or derives a
position from elapsed time; an extent without a writer-acknowledged archive
start stays an explicit unlocated entry with its reason.
"""

from __future__ import annotations

from collections.abc import Iterable

from scarecrow.source_sample_clock import ClockEnvelope

LOCATED_EVIDENCE = "archive_write_ack"
# Evidence kinds whose audio never reached the archive file (the frames are
# absent from the WAV, not merely unmapped). Every other unlocated extent is
# audio the archive may hold but that no writer acknowledgement placed.
WRITE_GAP_EVIDENCE = frozenset(
    {"callback_gap", "archive_write_failure", "archive_discontinuity"}
)
LOSS_WRITE_GAP = "archive_write_gap"
LOSS_UNMAPPED = "unmapped"


def is_located(envelope: ClockEnvelope) -> bool:
    """Whether the envelope names acknowledged archive frames.

    Mirrors ``validate_archive_interval``: a writer acknowledgement with a
    non-null start. ``partial`` (no native monotonic bounds) still locates
    frames; ``unavailable`` never does.
    """
    return (
        envelope.evidence_kind == LOCATED_EVIDENCE
        and envelope.availability != "unavailable"
        and envelope.archive_sample_start is not None
        and envelope.sample_count is not None
    )


def loss_class(envelope: ClockEnvelope) -> str:
    """Loss class: frames absent from the WAV, or merely unmapped."""
    return (
        LOSS_WRITE_GAP
        if envelope.evidence_kind in WRITE_GAP_EVIDENCE
        else LOSS_UNMAPPED
    )


def split_envelopes(
    envelopes: Iterable[ClockEnvelope],
) -> tuple[list[dict], list[dict]]:
    """Return ``(ranges, unlocated)`` for ordered envelopes, adjacent ranges joined.

    A range is ``{source, segment_id, audio_asset_id, start_frame, end_frame,
    sample_rate}``; only contiguous acknowledged frames of the same asset and
    clock epoch are joined. An unlocated entry is ``{frames, sample_rate,
    reason, evidence_kind, loss}``; consecutive identical entries add up.
    """
    ranges: list[dict] = []
    unlocated: list[dict] = []
    last_epoch = None
    for env in envelopes:
        ctx = env.context
        if is_located(env):
            start = env.archive_sample_start
            end = start + env.sample_count
            previous = ranges[-1] if ranges else None
            if (
                previous is not None
                and last_epoch == ctx.clock_epoch_id
                and previous["audio_asset_id"] == ctx.audio_asset_id
                and previous["end_frame"] == start
            ):
                previous["end_frame"] = end
            else:
                ranges.append(
                    {
                        "source": ctx.source,
                        "segment_id": ctx.segment_id,
                        "audio_asset_id": ctx.audio_asset_id,
                        "start_frame": start,
                        "end_frame": end,
                        "sample_rate": ctx.sample_rate,
                    }
                )
            last_epoch = ctx.clock_epoch_id
            continue
        entry = {
            "frames": env.sample_count or 0,
            "sample_rate": ctx.sample_rate,
            "reason": env.unknown_reason,
            "evidence_kind": env.evidence_kind,
            "loss": loss_class(env),
        }
        previous = unlocated[-1] if unlocated else None
        if previous is not None and {
            k: v for k, v in previous.items() if k != "frames"
        } == {k: v for k, v in entry.items() if k != "frames"}:
            previous["frames"] += entry["frames"]
        else:
            unlocated.append(entry)
    return ranges, unlocated


def join_ranges(first: list[dict], more: list[dict]) -> list[dict]:
    """Concatenate range lists, joining a contiguous seam of the same asset."""
    joined = [dict(r) for r in first]
    for item in more:
        previous = joined[-1] if joined else None
        if (
            previous is not None
            and previous["audio_asset_id"] == item["audio_asset_id"]
            and previous["end_frame"] == item["start_frame"]
        ):
            previous["end_frame"] = item["end_frame"]
        else:
            joined.append(dict(item))
    return joined
