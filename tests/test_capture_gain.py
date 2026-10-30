"""Unit tests for capture gain accumulation, sidecar schema, and gain application."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from scarecrow.capture_gain import (
    CAPTURE_GAIN_NAME,
    MAX_GAIN_SPANS,
    CaptureGainAccumulator,
    WriterQueueItem,
    apply_capture_gain_to_range,
    apply_gain_to_samples,
    load_capture_gain,
    publish_capture_gain,
)
from scarecrow.session.archive_spans import ArchiveSpanError
from scarecrow.source_sample_clock import canonical_digest


def test_writer_queue_item_unpacking_and_gain():
    raw = np.array([1, 2, 3], dtype=np.int16)
    # When ticket is None: unpacks as 2 elements for backwards compatibility
    item2 = WriterQueueItem("audio", raw, None, gain=2.5)
    assert len(item2) == 2
    tag, data = item2
    assert tag == "audio"
    assert np.array_equal(data, raw)
    assert item2.gain == 2.5

    # When ticket is present: unpacks as 3 elements
    ticket = object()
    item3 = WriterQueueItem("audio", raw, ticket, gain=3.0)
    assert len(item3) == 3
    t, d, k = item3
    assert t == "audio"
    assert d is raw
    assert k is ticket
    assert item3.gain == 3.0

    # Non-finite or invalid gain remains unknown
    item_nan = WriterQueueItem("audio", raw, None, gain=float("nan"))
    assert item_nan.gain is None
    item_neg = WriterQueueItem("audio", raw, None, gain=-2.0)
    assert item_neg.gain is None


def test_capture_gain_accumulator_coalescing():
    acc = CaptureGainAccumulator()
    # Consecutive writes with same gain coalesce
    acc.record_frames(0, 100, 2.0)
    acc.record_frames(100, 150, 2.0)
    assert len(acc.spans) == 1
    assert acc.spans[0] == {"start_frame": 0, "end_frame": 250, "gain": 2.0}

    # Transition to new gain appends a new span
    acc.record_frames(250, 50, 1.0)
    assert len(acc.spans) == 2
    assert acc.spans[1] == {"start_frame": 250, "end_frame": 300, "gain": 1.0}

    # Ignore zero or negative frames
    acc.record_frames(300, 0, 1.0)
    assert len(acc.spans) == 2

    asset = {
        "audio_asset_id": "audio",
        "source": "mic",
        "segment_id": "1",
        "sample_rate": 48000,
        "written_frames": 300,
    }
    snapshot = acc.snapshot(asset)
    assert snapshot["audio_asset_id"] == "audio"
    assert snapshot["source"] == "mic"
    assert snapshot["segment_id"] == "1"
    assert snapshot["sample_rate"] == 48000
    assert snapshot["written_frames"] == 300
    assert len(snapshot["spans"]) == 2


def test_capture_gain_accumulator_capacity_and_invalidation():
    acc = CaptureGainAccumulator()
    # Non-finite gain invalidates accumulator
    acc.record_frames(0, 100, float("nan"))
    asset = {
        "audio_asset_id": "audio",
        "source": "mic",
        "segment_id": "1",
        "sample_rate": 48000,
        "written_frames": 100,
    }
    with pytest.raises(ArchiveSpanError, match="invalid non-finite gain"):
        acc.snapshot(asset)

    # Overflow capacity marks overflow
    acc_overflow = CaptureGainAccumulator()
    for i in range(MAX_GAIN_SPANS + 10):
        # alternate gain so spans don't coalesce
        acc_overflow.record_frames(i * 10, 10, 2.0 if i % 2 == 0 else 1.0)
    assert acc_overflow.overflow
    with pytest.raises(ArchiveSpanError, match="capacity exceeded"):
        acc_overflow.snapshot(asset)

    # Asset source non-mic rejected
    acc_valid = CaptureGainAccumulator()
    acc_valid.record_frames(0, 100, 1.0)
    with pytest.raises(ArchiveSpanError, match="only valid for mic"):
        acc_valid.snapshot({**asset, "source": "sys"})

    # Spans exceeding written_frames rejected
    with pytest.raises(ArchiveSpanError, match="exceed written frames"):
        acc_valid.snapshot({**asset, "written_frames": 50})


def test_publish_and_load_capture_gain_roundtrip(tmp_path: Path):
    rec_id = "test-rec-1"
    asset = {
        "audio_asset_id": "audio",
        "source": "mic",
        "segment_id": "1",
        "sample_rate": 48000,
        "written_frames": 1000,
    }
    registry = {
        "schema_version": 1,
        "recording_id": rec_id,
        "assets": [asset],
    }

    entry = {
        "audio_asset_id": "audio",
        "source": "mic",
        "segment_id": "1",
        "sample_rate": 48000,
        "written_frames": 1000,
        "asset_digest": canonical_digest(asset),
        "spans": [
            {"start_frame": 0, "end_frame": 500, "gain": 2.0},
            {"start_frame": 500, "end_frame": 1000, "gain": 1.0},
        ],
    }
    publish_capture_gain(tmp_path, rec_id, [entry])

    loaded = load_capture_gain(tmp_path, registry)
    assert loaded is not None
    assert "audio" in loaded
    assert loaded["audio"]["written_frames"] == 1000
    assert len(loaded["audio"]["spans"]) == 2


def test_load_capture_gain_missing_returns_none(tmp_path: Path):
    registry = {"schema_version": 1, "recording_id": "rec-1", "assets": []}
    assert load_capture_gain(tmp_path, registry) is None


def test_load_capture_gain_validation_failures(tmp_path: Path):
    rec_id = "test-rec-2"
    asset = {
        "audio_asset_id": "audio",
        "source": "mic",
        "segment_id": "1",
        "sample_rate": 48000,
        "written_frames": 1000,
    }
    registry = {
        "schema_version": 1,
        "recording_id": rec_id,
        "assets": [asset],
    }

    # Symlink sidecar must be rejected
    sidecar_target = tmp_path / "actual.json"
    sidecar_target.write_text("{}")
    symlink_path = tmp_path / CAPTURE_GAIN_NAME
    symlink_path.symlink_to(sidecar_target)
    with pytest.raises(ArchiveSpanError, match="symlink"):
        load_capture_gain(tmp_path, registry)
    symlink_path.unlink()

    # Mismatched recording_id
    publish_capture_gain(tmp_path, "wrong-rec-id", [])
    with pytest.raises(ArchiveSpanError, match="mismatch"):
        load_capture_gain(tmp_path, registry)

    # Asset written_frames mismatch
    mismatched_entry = {
        "audio_asset_id": "audio",
        "source": "mic",
        "segment_id": "1",
        "sample_rate": 48000,
        "written_frames": 999,  # does not match 1000
        "asset_digest": canonical_digest(asset),
        "spans": [],
    }
    publish_capture_gain(tmp_path, rec_id, [mismatched_entry])
    with pytest.raises(ArchiveSpanError, match="written frames mismatch"):
        load_capture_gain(tmp_path, registry)

    # Overlapping spans rejected
    overlapping_entry = {
        "audio_asset_id": "audio",
        "source": "mic",
        "segment_id": "1",
        "sample_rate": 48000,
        "written_frames": 1000,
        "asset_digest": canonical_digest(asset),
        "spans": [
            {"start_frame": 0, "end_frame": 500, "gain": 2.0},
            {"start_frame": 400, "end_frame": 800, "gain": 1.0},  # overlaps
        ],
    }
    publish_capture_gain(tmp_path, rec_id, [overlapping_entry])
    with pytest.raises(ArchiveSpanError, match="overlapping"):
        load_capture_gain(tmp_path, registry)


def test_apply_gain_to_samples_normalized_float_clipping_once():
    # Signal that will clip when multiplied by 2.0
    samples = np.array([-0.8, -0.2, 0.0, 0.4, 0.9], dtype=np.float32)
    spans = [{"start_frame": 0, "end_frame": 5, "gain": 2.0}]
    boosted = apply_gain_to_samples(samples, 0, 5, spans)
    expected = np.array([-1.0, -0.4, 0.0, 0.8, 32767 / 32768], dtype=np.float32)
    assert np.allclose(boosted, expected, atol=1e-6)
    assert boosted.dtype == np.float32


def test_apply_gain_to_samples_int16_clipping_once():
    # Int16 values clipping to -32768 and 32767
    samples = np.array([-20000, 0, 20000], dtype=np.int16)
    spans = [{"start_frame": 0, "end_frame": 3, "gain": 2.0}]
    boosted = apply_gain_to_samples(samples, 0, 3, spans)
    assert boosted[0] == -32768
    assert boosted[1] == 0
    assert boosted[2] == 32767
    assert boosted.dtype == np.int16


def test_apply_gain_to_samples_transitions():
    samples = np.array([0.1, 0.1, 0.1, 0.1], dtype=np.float32)
    spans = [
        {"start_frame": 0, "end_frame": 2, "gain": 2.0},
        {"start_frame": 2, "end_frame": 4, "gain": 1.0},
    ]
    boosted = apply_gain_to_samples(samples, 0, 4, spans)
    expected = np.array([0.2, 0.2, 0.1, 0.1], dtype=np.float32)
    assert np.allclose(boosted, expected, atol=1e-6)


def test_apply_capture_gain_to_range_filters_aec_and_sys():
    samples = np.array([0.1, 0.2, 0.3], dtype=np.float32)
    gain_entries = {
        "audio": {
            "spans": [{"start_frame": 0, "end_frame": 100, "gain": 2.0}],
        }
    }

    # Sys range is never boosted
    sys_item = {
        "source": "sys",
        "audio_asset_id": "audio_sys",
        "start_frame": 0,
        "end_frame": 3,
    }
    assert np.array_equal(
        apply_capture_gain_to_range(
            samples, sys_item, capture_gain_entries=gain_entries
        ),
        samples,
    )

    # AEC support range is never boosted
    aec_item = {
        "source": "mic",
        "audio_asset_id": "aec_near_input",
        "start_frame": 0,
        "end_frame": 3,
    }
    assert np.array_equal(
        apply_capture_gain_to_range(
            samples, aec_item, capture_gain_entries=gain_entries
        ),
        samples,
    )

    # Raw mic range is boosted
    mic_item = {
        "source": "mic",
        "audio_asset_id": "audio",
        "start_frame": 0,
        "end_frame": 3,
    }
    boosted = apply_capture_gain_to_range(
        samples, mic_item, capture_gain_entries=gain_entries
    )
    assert np.allclose(boosted, samples * 2.0, atol=1e-6)


@pytest.mark.parametrize(
    "field,value",
    [
        ("sample_rate", "48000"),
        ("written_frames", 10.0),
        ("segment_id", 1),
        ("gain", True),
        ("gain", float("nan")),
        ("gain", float("inf")),
        ("gain", -1),
    ],
)
def test_metadata_values_are_strict(tmp_path, field, value):
    import json

    asset = {
        "audio_asset_id": "audio",
        "source": "mic",
        "segment_id": "1",
        "sample_rate": 48000,
        "written_frames": 10,
        "contexts": ["epoch-1"],
    }
    acc = CaptureGainAccumulator()
    acc.record_frames(0, 10, 2.0)
    entry = acc.snapshot(asset)
    if field == "gain":
        entry["spans"][0][field] = value
    else:
        entry[field] = value
    (tmp_path / CAPTURE_GAIN_NAME).write_text(
        json.dumps(
            {
                "schema": "scarecrow.capture_gain.v1",
                "recording_id": "rec",
                "assets": [entry],
            }
        )
    )
    with pytest.raises(ArchiveSpanError):
        load_capture_gain(tmp_path, {"recording_id": "rec", "assets": [asset]})


def test_same_extent_new_epoch_rejects_stale_gain(tmp_path):
    asset = {
        "audio_asset_id": "audio",
        "source": "mic",
        "segment_id": "1",
        "sample_rate": 48000,
        "written_frames": 10,
        "contexts": ["epoch-1"],
    }
    acc = CaptureGainAccumulator()
    acc.record_frames(0, 10, 2.0)
    publish_capture_gain(tmp_path, "rec", [acc.snapshot(asset)])
    replacement = {**asset, "contexts": ["epoch-2"]}
    with pytest.raises(ArchiveSpanError, match="binding mismatch"):
        load_capture_gain(tmp_path, {"recording_id": "rec", "assets": [replacement]})


def test_unknown_queue_gain_never_becomes_unity():
    acc = CaptureGainAccumulator()
    item = WriterQueueItem("audio", np.zeros(10, dtype=np.int16))
    assert item.gain is None
    acc.record_frames(0, 10, item.gain)
    with pytest.raises(ArchiveSpanError):
        acc.snapshot({})


def test_zero_gain_and_uncovered_frames_are_distinct():
    data = np.array([100, 100, 100], dtype=np.int16)
    spans = [{"start_frame": 1, "end_frame": 2, "gain": 0.0}]
    assert apply_gain_to_samples(data, 0, 3, spans).tolist() == [100, 0, 100]
    assert data.tolist() == [100, 100, 100]
