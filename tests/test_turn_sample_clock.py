"""Pure synthetic receipt tests; no capture producer qualification."""

from dataclasses import replace

import pytest

from benchmarks._pipeline_qualification import SCHEMA_HASH as ACCEPTED_SCHEMA_HASH
from benchmarks._pipeline_qualification.manifest import (
    validate_clock,
    validate_span_map,
)
from scarecrow.source_sample_clock import (
    SCHEMA_HASH,
    ArchiveReservation,
    ArchiveWriteAck,
    CallbackExtent,
    ClockContext,
    ClockEnvelope,
    SourceClockLedger,
)
from scarecrow.source_span_buffer import FrozenSpanMap


def context(**changes):
    values = dict(
        recording_id="recording",
        capture_generation=3,
        source="mic",
        segment_id="segment",
        audio_asset_id="asset",
        clock_epoch_id="epoch",
        sample_rate=48000,
        channel_layout=["left", "right"],
        config_digest="a" * 64,
        routing_revision="route-2",
        aec_revision="aec-4",
        resource_incarnation="device-7",
    )
    values.update(changes)
    return ClockContext(**values)


def callback(ctx, receipt_id="callback", count=480, **changes):
    values = dict(
        context=ctx,
        receipt_id=receipt_id,
        frame_count=count,
        hardware_sample_start=900000,
        monotonic_start_ns=100000000,
        monotonic_end_ns=110000000,
    )
    values.update(changes)
    return CallbackExtent(**values)


def test_schema_hash_and_immutable_identity():
    channels = ["left", "right"]
    ctx = context(channel_layout=channels)
    channels[0] = "mutated"
    assert ctx.channel_layout == ("left", "right")
    assert SCHEMA_HASH == ACCEPTED_SCHEMA_HASH
    wire = ctx.wire_identity()
    assert "resource_incarnation" not in wire
    wire["channel_layout"].clear()
    assert len(ctx.channel_layout) == 2
    with pytest.raises(AttributeError):
        ctx.segment_id = "changed"


@pytest.mark.parametrize(
    "changes",
    [
        {"capture_generation": True},
        {"capture_generation": -1},
        {"sample_rate": False},
        {"sample_rate": 0},
        {"sample_rate": float("inf")},
        {"channel_layout": ["left", "left"]},
        {"channel_layout": []},
        {"recording_id": ""},
        {"resource_incarnation": "\x00"},
        {"config_digest": "not-a-digest"},
        {"routing_revision": 4},
    ],
)
def test_invalid_context(changes):
    with pytest.raises(ValueError):
        context(**changes)


@pytest.mark.parametrize(
    "changes",
    [
        {"sample_count": True},
        {"sample_count": 0},
        {"archive_sample_start": -1},
        {"monotonic_start_ns": float("nan")},
        {"monotonic_end_ns": 100000000},
        {"monotonic_end_ns": 120000000},
        {"availability": "available"},
    ],
)
def test_invalid_envelope(changes):
    values = dict(
        context=context(),
        sample_count=480,
        monotonic_start_ns=100000000,
        monotonic_end_ns=110000000,
    )
    values.update(changes)
    with pytest.raises(ValueError):
        ClockEnvelope(**values)


def test_reservation_is_not_ack_hardware_is_not_archive():
    ctx = context()
    ledger = SourceClockLedger(ctx)
    received = ledger.receive(callback(ctx))
    reserved = ledger.reserve(ArchiveReservation(ctx, "reserve", "callback", 1234, 480))
    assert received.archive_sample_start is reserved.archive_sample_start is None
    assert received.sample_count == 480
    acked = ledger.acknowledge(ArchiveWriteAck(ctx, "reserve", 1234, 480))
    assert acked.archive_sample_start == 1234
    assert acked.archive_sample_start != 900000
    assert acked.availability == "available"
    assert not acked.runtime_qualified
    for value in (received, reserved, acked):
        validate_clock(value.to_dict())
    with pytest.raises(ValueError, match="stale"):
        ledger.acknowledge(ArchiveWriteAck(ctx, "reserve", 1234, 480))
    with pytest.raises(ValueError, match="stale"):
        ledger.receive(callback(ctx))


@pytest.mark.parametrize(
    "changes",
    [
        {"capture_generation": 4},
        {"segment_id": "next"},
        {"clock_epoch_id": "new"},
        {"resource_incarnation": "restarted"},
        {"sample_rate": 44100},
        {"audio_asset_id": "other"},
    ],
)
def test_stale_context_receipts_rejected(changes):
    ctx = context()
    ledger = SourceClockLedger(ctx)
    ledger.receive(callback(ctx))
    ledger.reserve(ArchiveReservation(ctx, "reserve", "callback", 10, 480))
    with pytest.raises(ValueError, match="mismatch"):
        ledger.acknowledge(ArchiveWriteAck(context(**changes), "reserve", 10, 480))
    assert (
        ledger.acknowledge(ArchiveWriteAck(ctx, "reserve", 10, 480)).availability
        == "available"
    )


@pytest.mark.parametrize("written,successful", [(0, False), (240, True), (481, True)])
def test_failed_or_partial_writes_do_not_publish_provisional_offset(
    written, successful
):
    ctx = context()
    ledger = SourceClockLedger(ctx)
    ledger.receive(callback(ctx))
    ledger.reserve(ArchiveReservation(ctx, "reserve", "callback", 20, 480))
    failed = ledger.acknowledge(
        ArchiveWriteAck(ctx, "reserve", 20, written, successful)
    )
    assert failed.archive_sample_start is None
    assert failed.monotonic_start_ns is None
    assert failed.availability == "unavailable"
    validate_clock(failed.to_dict())


def test_ack_range_mismatch_does_not_consume_correct_receipt():
    ctx = context()
    ledger = SourceClockLedger(ctx)
    ledger.receive(callback(ctx))
    ledger.reserve(ArchiveReservation(ctx, "reserve", "callback", 20, 480))
    with pytest.raises(ValueError):
        ledger.acknowledge(ArchiveWriteAck(ctx, "reserve", 21, 480))
    assert (
        ledger.acknowledge(
            ArchiveWriteAck(ctx, "reserve", 20, 480)
        ).archive_sample_start
        == 20
    )


def test_unknown_extent_drop_and_no_invented_time_or_aec_mapping():
    ctx = context(routing_revision=None, aec_revision=None)
    ledger = SourceClockLedger(ctx)
    received = ledger.receive(
        callback(ctx, count=None, monotonic_start_ns=None, monotonic_end_ns=None)
    )
    dropped = ledger.drop("callback", "overflow extent unknown")
    for value in (received, dropped):
        assert value.sample_count is None
        assert value.archive_sample_start is None
        assert value.monotonic_start_ns is None
        validate_clock(value.to_dict())
    with pytest.raises(ValueError):
        ledger.reserve(ArchiveReservation(ctx, "reserve", "callback", 0, 480))
    known = ClockEnvelope(ctx, 480, 0, 100000000, 110000000, "available")
    raw = known.unavailable_mapping()
    assert raw.availability == "unavailable" and raw.archive_sample_start is None
    validate_clock(raw.to_dict())
    # No elapsed/arrival/ADC arguments exist that could synthesize native bounds.
    with pytest.raises(TypeError):
        CallbackExtent(ctx, "bad", 480, adc_seconds=1.0)


def test_partial_ack_without_native_bounds_and_detached_serialization():
    ctx = context()
    ledger = SourceClockLedger(ctx)
    ledger.receive(callback(ctx, monotonic_start_ns=None, monotonic_end_ns=None))
    ledger.reserve(ArchiveReservation(ctx, "reserve", "callback", 99, 480))
    span = ledger.acknowledge(ArchiveWriteAck(ctx, "reserve", 99, 480))
    assert span.availability == "partial" and span.monotonic_end_ns is None
    value = span.to_dict()
    value["channel_layout"][0] = "changed"
    assert span.to_dict()["channel_layout"][0] == "left"
    validate_clock(span.to_dict())


def test_ordered_known_gap_and_transition_authority_rejection():
    ctx = context()
    first = ClockEnvelope(ctx, 480, 0, 100000000, 110000000, "available")
    gap = ClockEnvelope(
        ctx,
        480,
        480,
        110000000,
        120000000,
        "unavailable",
        "owner supplied missing interval",
        "supplied_gap",
    )
    last = ClockEnvelope(ctx, 480, 960, 120000000, 130000000, "available")
    ordered = FrozenSpanMap([first, gap, last])
    validate_span_map(ordered.to_dict())
    with pytest.raises(ValueError, match="gap"):
        FrozenSpanMap((first, last))
    restarted = replace(
        last,
        context=context(clock_epoch_id="new"),
        evidence_kind="verified_clock_offset",
    )
    with pytest.raises(ValueError, match="authority"):
        FrozenSpanMap((first, restarted))
    partial = replace(
        restarted,
        availability="partial",
        archive_sample_start=None,
        monotonic_start_ns=None,
        monotonic_end_ns=None,
    )
    validate_span_map(FrozenSpanMap((first, partial)).to_dict())
    with pytest.raises(ValueError, match="authority"):
        FrozenSpanMap((first, partial, restarted))


def test_wire_roundtrip_strict_version_and_null_provenance():
    original = ClockEnvelope(context(), 480, 0, 100000000, 110000000, "available")
    wire = original.to_dict()
    restored = ClockEnvelope.from_dict(wire, resource_incarnation="device-7")
    assert restored == original
    validate_clock(restored.to_dict())
    for version in (True, 0, 2):
        with pytest.raises(ValueError, match="schema"):
            ClockEnvelope.from_dict(
                dict(wire, schema_version=version), resource_incarnation="device-7"
            )
    with pytest.raises(ValueError):
        ClockEnvelope.from_dict(
            dict(wire, arrival_seconds=1), resource_incarnation="device-7"
        )
    unknown = ClockEnvelope(context(), None).to_dict()
    unknown.pop("unknown_reason")
    with pytest.raises(ValueError, match="provenance"):
        ClockEnvelope.from_dict(unknown, resource_incarnation="device-7")
    with pytest.raises(ValueError):
        ClockEnvelope(
            context(), 480, 0, 100000000, 110000000, "available", evidence_kind=[]
        )


def test_ledger_context_cannot_rebind_and_duplicate_receipt_names_reject():
    ctx = context()
    ledger = SourceClockLedger(ctx)
    with pytest.raises(AttributeError):
        ledger.context = context(capture_generation=4)
    ledger.receive(callback(ctx))
    with pytest.raises(ValueError, match="duplicate"):
        ledger.reserve(ArchiveReservation(ctx, "callback", "callback", 0, 480))
    ledger.reserve(ArchiveReservation(ctx, "reserve", "callback", 0, 480))
    with pytest.raises(ValueError):
        ledger.receive(callback(ctx, receipt_id="reserve"))
    dropped = ledger.drop("callback", "overflow")
    assert dropped.archive_sample_start is None
    with pytest.raises(ValueError):
        ledger.acknowledge(ArchiveWriteAck(ctx, "reserve", 0, 480))
