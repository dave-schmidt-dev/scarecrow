"""Immutable ordered source spans and rational drain mappings (no clock inference)."""

from __future__ import annotations

from dataclasses import dataclass, replace
from fractions import Fraction

import numpy as np

from scarecrow.source_sample_clock import (
    ClockContext,
    ClockEnvelope,
    canonical_digest,
    integer,
)


@dataclass(frozen=True)
class SourceSpan:
    """Source frame-axis extents paired with one input chunk, in order."""

    envelopes: tuple[ClockEnvelope, ...]

    def __post_init__(self) -> None:
        values = tuple(self.envelopes)
        if not values or any(
            not isinstance(v, ClockEnvelope) or v.sample_count is None for v in values
        ):
            raise ValueError("source spans require explicit positive frame extents")
        object.__setattr__(self, "envelopes", values)
        FrozenSpanMap(values)

    @property
    def frame_count(self) -> int:
        return sum(v.sample_count for v in self.envelopes)


@dataclass(frozen=True)
class FrozenSpanMap:
    """Detached ordered map; synthetic offset labels cannot authorize transitions."""

    spans: tuple[ClockEnvelope, ...]

    def __post_init__(self) -> None:
        values = tuple(self.spans)
        if not values or any(not isinstance(v, ClockEnvelope) for v in values):
            raise ValueError("empty or invalid span map")
        object.__setattr__(self, "spans", values)
        previous = None
        last_available = None
        unresolved = False
        for span in values:
            if previous is not None:
                if span.context.recording_id != previous.context.recording_id:
                    raise ValueError("mixed recording spans")
                same = span.context == previous.context
                wire_keys = (
                    "source",
                    "segment_id",
                    "clock_epoch_id",
                    "capture_generation",
                )
                if not same and all(
                    getattr(span.context, k) == getattr(previous.context, k)
                    for k in wire_keys
                ):
                    raise ValueError("context/resource/format mismatch")
                unresolved |= not same
                if same:
                    for start, end in (
                        ("archive_sample_start", "sample_count"),
                        ("monotonic_start_ns", "monotonic_end_ns"),
                    ):
                        endpoint = getattr(previous, end)
                        if start == "archive_sample_start":
                            origin = previous.archive_sample_start
                            endpoint = (
                                None
                                if endpoint is None or origin is None
                                else origin + endpoint
                            )
                        if (
                            endpoint is not None
                            and getattr(span, start) is not None
                            and getattr(span, start) != endpoint
                        ):
                            raise ValueError("implicit gap or unordered spans")
            if span.availability == "available":
                if unresolved or (
                    last_available is not None and last_available != span.context
                ):
                    raise ValueError(
                        "verified clock offset authority unavailable in passive P1"
                    )
                last_available = span.context
            previous = span

    @property
    def digest(self) -> str:
        return canonical_digest([span.to_dict() for span in self.spans])

    def to_dict(self) -> dict:
        """Produce the exact C1 map keys with fresh nested lists/dicts."""
        spans = [span.to_dict() for span in self.spans]
        return {"frozen": True, "spans": spans, "digest": canonical_digest(spans)}


@dataclass(frozen=True)
class RationalTransform:
    """Declared input/output extent arithmetic; it establishes no source origin."""

    source_frames: int
    output_frames: int
    source_rate: int
    output_rate: int

    def __post_init__(self) -> None:
        for key in ("source_frames", "output_frames"):
            integer(getattr(self, key), key)
        for key in ("source_rate", "output_rate"):
            integer(getattr(self, key), key, 1)

    @property
    def ratio(self) -> Fraction:
        return Fraction(self.output_rate, self.source_rate)

    @property
    def expected_output_frames(self) -> int:
        return self.source_frames * self.output_rate // self.source_rate

    def source_boundary(self, output_boundary: int) -> Fraction:
        """Return a rational relative boundary, never an absolute source position."""
        integer(output_boundary, "output_boundary")
        if output_boundary > self.output_frames:
            raise ValueError("output boundary outside declared extent")
        return Fraction(output_boundary * self.source_rate, self.output_rate)


@dataclass(frozen=True)
class SourceDrain:
    """One detached PCM/energy/map snapshot ready for a future queue consumer."""

    audio: np.ndarray
    energies: tuple[float, ...]
    span_map: FrozenSpanMap
    transform: RationalTransform

    def __post_init__(self) -> None:
        if not isinstance(self.span_map, FrozenSpanMap) or not isinstance(
            self.transform, RationalTransform
        ):
            raise ValueError("invalid drain mapping")
        if (
            sum(e.sample_count or 0 for e in self.span_map.spans)
            != self.transform.source_frames
            or len(self.audio) != self.transform.output_frames
        ):
            raise ValueError("drain extent mismatch")
        audio = np.array(self.audio, copy=True)
        # Immutable bytes backing prevents consumers from re-enabling ndarray writes.
        audio = np.frombuffer(audio.tobytes(), dtype=audio.dtype).reshape(audio.shape)
        object.__setattr__(self, "audio", audio)
        object.__setattr__(self, "energies", tuple(self.energies))


def unknown_span(frame_count: int, sample_rate: int, channels: int) -> SourceSpan:
    """Represent legacy PCM honestly; placeholders carry no usable positions."""
    integer(channels, "channels", 1)
    context = ClockContext(
        "unknown",
        0,
        "unknown",
        "unknown",
        "unknown",
        "unknown",
        sample_rate,
        tuple(f"channel-{i}" for i in range(channels)),
        "0" * 64,
        None,
        None,
        "unknown",
    )
    return SourceSpan(
        (
            ClockEnvelope(
                context,
                frame_count,
                unknown_reason="legacy chunk has no source spans",
                evidence_kind="legacy_unknown",
            ),
        )
    )


def _is_unknown_envelope(envelope: ClockEnvelope) -> bool:
    return envelope.evidence_kind == "legacy_unknown" or (
        envelope.archive_sample_start is None
        and envelope.monotonic_start_ns is None
        and envelope.monotonic_end_ns is None
        and envelope.availability == "unavailable"
    )


def coalesce_unknown_envelopes(
    envelopes: tuple[ClockEnvelope, ...],
) -> tuple[ClockEnvelope, ...]:
    """Coalesce consecutive unknown-span envelopes that share the same context."""
    if len(envelopes) <= 1:
        return envelopes
    merged: list[ClockEnvelope] = []
    for env in envelopes:
        if (
            merged
            and _is_unknown_envelope(merged[-1])
            and _is_unknown_envelope(env)
            and merged[-1].context == env.context
            and merged[-1].evidence_kind == env.evidence_kind
            and merged[-1].availability == env.availability
            and merged[-1].unknown_reason == env.unknown_reason
        ):
            prev = merged[-1]
            prev_samples = prev.sample_count or 0
            curr_samples = env.sample_count or 0
            merged[-1] = replace(prev, sample_count=prev_samples + curr_samples)
        else:
            merged.append(env)
    return tuple(merged)


def withhold_cross_epoch_authority(
    envelopes: tuple[ClockEnvelope, ...],
) -> tuple[ClockEnvelope, ...]:
    """Demote ``available`` spans to ``partial`` when a map spans clock epochs.

    ``FrozenSpanMap`` grants verified offset authority within one context only.
    A buffer that crosses a routing epoch keeps every position and bound, but
    loses the cross-epoch ``available`` claim instead of failing the map.
    """
    if not envelopes or not any(env.availability == "available" for env in envelopes):
        return envelopes
    first = envelopes[0].context
    if all(env.context is first or env.context == first for env in envelopes):
        return envelopes
    return tuple(
        replace(
            env,
            availability="partial",
            unknown_reason="span map crosses a clock epoch",
        )
        if env.availability == "available"
        else env
        for env in envelopes
    )


def normalize_legacy(envelopes: tuple[ClockEnvelope, ...]) -> tuple[ClockEnvelope, ...]:
    """Bind unknown PCM to a supplied batch identity while keeping positions null.

    Cross-epoch ``available`` claims are withheld (see
    ``withhold_cross_epoch_authority``) so every buffered map stays valid.
    """
    known_context = next(
        (e.context for e in envelopes if e.evidence_kind != "legacy_unknown"), None
    )
    if known_context is not None:
        envelopes = tuple(
            replace(e, context=known_context)
            if e.evidence_kind == "legacy_unknown"
            else e
            for e in envelopes
        )
    return withhold_cross_epoch_authority(coalesce_unknown_envelopes(envelopes))


def source_drain(
    audio: np.ndarray,
    energies: list[float],
    spans: list[SourceSpan],
    source_rate: int,
    output_rate: int,
) -> SourceDrain:
    """Freeze the exact spans removed under the buffer lock before handoff."""
    envelopes = tuple(e for span in spans for e in span.envelopes)
    envelopes = normalize_legacy(envelopes)
    span_map = FrozenSpanMap(envelopes)
    return SourceDrain(
        audio,
        tuple(energies),
        span_map,
        RationalTransform(
            sum(span.frame_count for span in spans),
            len(audio),
            source_rate,
            output_rate,
        ),
    )


def compact_acknowledged_spans(span_map):
    """Losslessly join only contiguous acknowledged same-context intervals.

    Unknown gaps, context epochs, timing boundaries and evidence differences
    remain explicit. This bounds long raw turns without pruning their maps.
    """
    merged = []
    for env in span_map.spans:
        previous = merged[-1] if merged else None
        if (
            previous is not None
            and env.evidence_kind == previous.evidence_kind == "archive_write_ack"
            and env.context == previous.context
            and env.availability == previous.availability
            and env.unknown_reason == previous.unknown_reason
            and previous.archive_sample_start is not None
            and env.archive_sample_start is not None
            and previous.sample_count is not None
            and env.sample_count is not None
            and previous.archive_sample_start + previous.sample_count
            == env.archive_sample_start
            and previous.monotonic_end_ns == env.monotonic_start_ns
            and (previous.monotonic_start_ns is None)
            == (env.monotonic_start_ns is None)
            and (previous.monotonic_end_ns is None) == (env.monotonic_end_ns is None)
        ):
            merged[-1] = replace(
                previous,
                sample_count=previous.sample_count + env.sample_count,
                monotonic_end_ns=env.monotonic_end_ns,
            )
        else:
            merged.append(env)
    return FrozenSpanMap(tuple(merged))
