"""Span/PCM alignment through existing VAD drains with synthetic metadata."""

from fractions import Fraction

import numpy as np
import pytest

from benchmarks._pipeline_qualification.manifest import validate_span_map
from scarecrow.audio_util import ChunkBuffer
from scarecrow.source_sample_clock import ClockContext, ClockEnvelope, canonical_digest
from scarecrow.source_span_buffer import FrozenSpanMap, RationalTransform, SourceSpan


def span(start, count=100, rate=1000, channels=("mono",)):
    ctx = ClockContext(
        "recording",
        1,
        "mic",
        "segment",
        "asset",
        "epoch",
        rate,
        channels,
        "b" * 64,
        "route",
        "aec",
        "resource",
    )
    # Explicit supplied synthetic timestamps; production code does not calculate them.
    return SourceSpan(
        (
            ClockEnvelope(
                ctx,
                count,
                start,
                start * 1000000000 // rate,
                (start + count) * 1000000000 // rate,
                "available",
            ),
        )
    )


def append(buffer, energies):
    for i, energy in enumerate(energies):
        buffer.append_with_spans(
            np.full(100, i + 1, dtype=np.float32), energy, span(i * 100)
        )


def test_frame_axis_stereo_not_flattened_sample_count_and_mutation_isolation():
    buffer = ChunkBuffer(1000, 1000, input_format="float32")
    audio = np.arange(200, dtype=np.float32).reshape(100, 2)
    metadata = [span(0, channels=("left", "right")).envelopes[0]]
    wrapped = SourceSpan(metadata)
    buffer.append_with_spans(audio, 0.5, wrapped)
    audio[:] = -1
    metadata.clear()
    drained = buffer.drain_buffer_with_spans()
    assert drained.audio.shape == (100, 2)
    assert drained.audio[0, 1] == 1
    assert drained.transform.source_frames == 100
    assert drained.transform.output_frames == 100
    assert drained.span_map.spans[0].context.channel_layout == ("left", "right")
    wire = drained.span_map.to_dict()
    assert wire["digest"] == canonical_digest(wire["spans"])
    wire["spans"][0]["channel_layout"].clear()
    validate_span_map(drained.span_map.to_dict())
    assert not drained.audio.flags.writeable
    assert buffer.drain_buffer_with_spans() is None


@pytest.mark.parametrize("rate,count,output", [(44100, 441, 160), (48000, 480, 160)])
def test_rational_resample_transform_preserves_source_extent(rate, count, output):
    buffer = ChunkBuffer(rate, 16000, input_format="float32")
    buffer.append_with_spans(np.ones(count, np.float32), 0.5, span(0, count, rate))
    drained = buffer.drain_buffer_with_spans()
    assert len(drained.audio) == output
    assert drained.transform.source_frames == count
    assert drained.transform.expected_output_frames == output
    assert drained.transform.ratio == Fraction(16000, rate)
    assert drained.transform.source_boundary(output) == count
    assert drained.span_map.spans[0].sample_count == count
    validate_span_map(drained.span_map.to_dict())
    with pytest.raises(ValueError):
        drained.transform.source_boundary(output + 1)


def test_transform_does_not_invent_origin_or_accept_bool():
    transform = RationalTransform(441, 160, 44100, 16000)
    assert transform.source_boundary(1) == Fraction(441, 160)
    assert not hasattr(transform, "archive_sample_start")
    with pytest.raises(ValueError):
        RationalTransform(True, 160, 44100, 16000)


def test_partial_silence_drain_retained_tail_and_hard_drain():
    buffer = ChunkBuffer(1000, 1000, input_format="float32")
    append(buffer, [0.5, 0.5, 0, 0, 0.5])
    drained = buffer.drain_to_silence_with_spans(0.1, 200, 10, 0)
    assert drained.energies == (0.5, 0.5, 0, 0)
    assert [s.archive_sample_start for s in drained.span_map.spans] == [
        0,
        100,
        200,
        300,
    ]
    np.testing.assert_array_equal(drained.audio, np.repeat([1, 2, 3, 4], 100))
    assert buffer.buffer_seconds == 0.1
    tail = buffer.drain_to_silence_with_spans(0.1, 200, 0.1, 0)
    assert tail.span_map.spans[0].archive_sample_start == 400
    assert tail.energies == (0.5,)
    np.testing.assert_array_equal(tail.audio, np.full(100, 5))
    assert buffer.buffer_seconds == 0
    validate_span_map(drained.span_map.to_dict())
    validate_span_map(tail.span_map.to_dict())


def test_leading_trim_and_clear_preserve_metadata_alignment():
    buffer = ChunkBuffer(1000, 1000, input_format="float32")
    append(buffer, [0, 0, 0.5, 0.5])
    assert buffer.drain_to_silence_with_spans(0.1, 200, 10, 0) is None
    drained = buffer.drain_buffer_with_spans()
    assert [s.archive_sample_start for s in drained.span_map.spans] == [200, 300]
    np.testing.assert_array_equal(drained.audio, np.repeat([3, 4], 100))
    buffer.append_with_spans(np.ones(100, np.float32), 0.5, span(900))
    buffer.clear()
    buffer.append_with_spans(np.ones(100, np.float32), 0.5, span(0))
    assert buffer.drain_buffer_with_spans().span_map.spans[0].archive_sample_start == 0
    assert buffer.drain_to_silence_with_spans(0.1, 100, 1) is None


def test_metadata_and_legacy_pcm_vad_are_equal():
    old = ChunkBuffer(1000, 1000, input_format="float32")
    new = ChunkBuffer(1000, 1000, input_format="float32")
    append(new, [0.5, 0.5, 0, 0, 0.5])
    for i, energy in enumerate([0.5, 0.5, 0, 0, 0.5]):
        old.append(np.full(100, i + 1, np.float32), energy)
    old_pcm, old_energies = old.drain_to_silence(0.1, 200, 10, 0)
    new_result = new.drain_to_silence_with_spans(0.1, 200, 10, 0)
    np.testing.assert_array_equal(old_pcm, new_result.audio)
    assert old_energies == list(new_result.energies)
    np.testing.assert_array_equal(
        old.drain_buffer(), new.drain_buffer_with_spans().audio
    )


def test_legacy_metadata_unavailable_and_known_neighbor_does_not_fill_positions():
    buffer = ChunkBuffer(1000, 1000, input_format="float32")
    buffer.append(np.ones(100, np.float32), 0.5)
    buffer.append_with_spans(np.ones(100, np.float32), 0.5, span(100))
    drained = buffer.drain_buffer_with_spans()
    unknown, known = drained.span_map.spans
    assert unknown.availability == "unavailable"
    assert unknown.archive_sample_start is unknown.monotonic_start_ns is None
    assert known.archive_sample_start == 100
    validate_span_map(drained.span_map.to_dict())
    legacy = ChunkBuffer(1000, 1000, input_format="float32")
    legacy.append(np.ones(100, np.float32), 0.5)
    validate_span_map(legacy.drain_buffer_with_spans().span_map.to_dict())


def test_bad_append_is_atomic_and_caller_map_detached():
    buffer = ChunkBuffer(1000, 1000, input_format="float32")
    buffer.append_with_spans(np.ones(100, np.float32), 0.5, span(0))
    for bad in (
        span(200),
        span(100, count=99),
        span(100, rate=2000),
        span(100, channels=("left", "right")),
    ):
        with pytest.raises(ValueError):
            buffer.append_with_spans(np.ones(100, np.float32), 0.5, bad)
    drained = buffer.drain_buffer_with_spans()
    assert len(drained.audio) == 100 and len(drained.energies) == 1
    original = [span(0).envelopes[0]]
    frozen = FrozenSpanMap(original)
    digest = frozen.digest
    original.clear()
    wire = frozen.to_dict()
    wire["spans"].clear()
    assert frozen.digest == digest
    validate_span_map(frozen.to_dict())


def test_legacy_gap_between_known_extents_is_not_allocated_an_offset():
    buffer = ChunkBuffer(1000, 1000, input_format="float32")
    buffer.append_with_spans(np.ones(100, np.float32), 0.5, span(0))
    buffer.append(np.ones(100, np.float32), 0)
    buffer.append_with_spans(np.ones(100, np.float32), 0.5, span(200))
    result = buffer.drain_buffer_with_spans()
    assert [e.archive_sample_start for e in result.span_map.spans] == [0, None, 200]
    assert result.span_map.spans[1].monotonic_start_ns is None
    validate_span_map(result.span_map.to_dict())
    with pytest.raises(ValueError):
        result.audio.setflags(write=True)


def test_resource_format_changes_with_same_identity_reject_even_partial():
    from dataclasses import replace

    first = span(0).envelopes[0]
    for changes in (
        {"resource_incarnation": "new"},
        {"config_digest": "c" * 64},
        {"channel_layout": ("different",)},
        {"audio_asset_id": "other"},
    ):
        new = replace(
            first,
            context=replace(first.context, **changes),
            availability="partial",
            archive_sample_start=None,
            monotonic_start_ns=None,
            monotonic_end_ns=None,
        )
        with pytest.raises(ValueError, match="mismatch"):
            FrozenSpanMap((first, new))


def test_unknown_chunks_drain_to_one_envelope_and_differing_contexts_not_merged():
    buffer = ChunkBuffer(48000, 48000, input_format="float32")
    chunk = np.zeros(1024, dtype=np.float32)
    for _ in range(240):
        buffer.append(chunk, 0.5)
    drained = buffer.drain_buffer_with_spans()
    assert drained is not None
    assert len(drained.span_map.spans) == 1
    assert drained.span_map.spans[0].sample_count == 240 * 1024
    validate_span_map(drained.span_map.to_dict())

    # Differing contexts are not merged
    from scarecrow.source_span_buffer import coalesce_unknown_envelopes

    ctx1 = ClockContext(
        "unknown",
        0,
        "unknown",
        "unknown",
        "unknown",
        "unknown",
        16000,
        ("channel-0",),
        "0" * 64,
        None,
        None,
        "unknown",
    )
    ctx2 = ClockContext(
        "unknown",
        0,
        "unknown",
        "unknown",
        "unknown",
        "unknown",
        48000,
        ("channel-0",),
        "0" * 64,
        None,
        None,
        "unknown",
    )
    env1 = ClockEnvelope(
        ctx1,
        1024,
        unknown_reason="legacy chunk has no source spans",
        evidence_kind="legacy_unknown",
    )
    env2 = ClockEnvelope(
        ctx2,
        1024,
        unknown_reason="legacy chunk has no source spans",
        evidence_kind="legacy_unknown",
    )
    coalesced = coalesce_unknown_envelopes((env1, env2))
    assert len(coalesced) == 2
    assert coalesced[0] == env1
    assert coalesced[1] == env2


@pytest.mark.parametrize(
    "bounds",
    [
        ((0, None), (None, 200_000_000)),
        ((None, 100_000_000), (100_000_000, None)),
        ((None, None), (None, None)),
        ((0, 100_000_000), (100_000_000, 200_000_000)),
    ],
)
def test_ack_compaction_preserves_mixed_none_timing(bounds):
    from dataclasses import replace

    from scarecrow.source_span_buffer import compact_acknowledged_spans

    first = span(0).envelopes[0]
    second = span(100).envelopes[0]
    first = replace(
        first,
        monotonic_start_ns=bounds[0][0],
        monotonic_end_ns=bounds[0][1],
        availability="partial",
        evidence_kind="archive_write_ack",
    )
    second = replace(
        second,
        monotonic_start_ns=bounds[1][0],
        monotonic_end_ns=bounds[1][1],
        availability="partial",
        evidence_kind="archive_write_ack",
    )
    result = compact_acknowledged_spans(FrozenSpanMap((first, second)))
    should_merge = bounds in (
        ((None, None), (None, None)),
        ((0, 100_000_000), (100_000_000, 200_000_000)),
    )
    assert len(result.spans) == (1 if should_merge else 2)
    if should_merge:
        merged = result.spans[0]
        assert merged.sample_count == 200
        assert merged.monotonic_start_ns == first.monotonic_start_ns
        assert merged.monotonic_end_ns == second.monotonic_end_ns
    else:
        assert result.spans == (first, second)
