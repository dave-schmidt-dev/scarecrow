"""Archive ranges of span maps and their placement in the dropped-interval log."""

from __future__ import annotations

import json

import pytest

from scarecrow.batch_jobs.dropped_intervals import (
    MAX_RANGES,
    SIDECAR_NAME,
    DroppedIntervalLog,
)
from scarecrow.source_audio_ranges import (
    LOSS_UNMAPPED,
    LOSS_WRITE_GAP,
    is_located,
    join_ranges,
    split_envelopes,
)
from scarecrow.source_sample_clock import ClockContext, ClockEnvelope
from scarecrow.source_span_buffer import FrozenSpanMap
from scarecrow.turn_audio_map import _load_gaps

RATE = 16000


def ctx(**kw) -> ClockContext:
    values = dict(
        recording_id="rec",
        capture_generation=0,
        source="sys",
        segment_id="1",
        audio_asset_id="audio_sys",
        clock_epoch_id="epoch",
        sample_rate=RATE,
        channel_layout=("mono",),
        config_digest="a" * 64,
        routing_revision="r1",
        aec_revision="a1",
        resource_incarnation="dev",
    )
    values.update(kw)
    return ClockContext(**values)


def ack(start: int, count: int, **kw) -> ClockEnvelope:
    ns = start * 1_000_000_000 // RATE
    return ClockEnvelope(
        ctx(**kw),
        count,
        start,
        1_000_000_000 + ns,
        1_000_000_000 + ns + count * 1_000_000_000 // RATE,
        "partial",
        evidence_kind="archive_write_ack",
    )


def lost(count: int, kind: str) -> ClockEnvelope:
    return ClockEnvelope(
        ctx(),
        count,
        None,
        None,
        None,
        "unavailable",
        unknown_reason=kind.replace("_", " "),
        evidence_kind=kind,
    )


def test_adjacent_acknowledged_frames_join_and_gaps_split() -> None:
    ranges, unlocated = split_envelopes(
        [ack(0, 100), ack(100, 50), ack(200, 10), ack(210, 10, clock_epoch_id="e2")]
    )
    assert [(r["start_frame"], r["end_frame"]) for r in ranges] == [
        (0, 150),
        (200, 210),
        (210, 220),  # same offsets but a new clock epoch is never joined
    ]
    assert unlocated == []


def test_write_gaps_are_distinguished_from_unmapped_audio() -> None:
    ranges, unlocated = split_envelopes(
        [
            ack(0, 100),
            lost(30, "callback_gap"),
            lost(20, "archive_write_failure"),
            lost(40, "legacy_unknown"),
            lost(5, "legacy_unknown"),
        ]
    )
    assert [(r["start_frame"], r["end_frame"]) for r in ranges] == [(0, 100)]
    assert [(u["loss"], u["frames"]) for u in unlocated] == [
        (LOSS_WRITE_GAP, 30),
        (LOSS_WRITE_GAP, 20),
        (LOSS_UNMAPPED, 45),  # identical consecutive extents add up
    ]
    assert not is_located(lost(1, "callback_gap"))


def test_join_ranges_only_merges_a_contiguous_seam_of_one_asset() -> None:
    a = [{"audio_asset_id": "x", "start_frame": 0, "end_frame": 10}]
    b = [
        {"audio_asset_id": "x", "start_frame": 10, "end_frame": 20},
        {"audio_asset_id": "y", "start_frame": 20, "end_frame": 30},
    ]
    assert [(r["audio_asset_id"], r["end_frame"]) for r in join_ranges(a, b)] == [
        ("x", 20),
        ("y", 30),
    ]
    assert a[0]["end_frame"] == 10  # inputs are not mutated


def test_drop_log_places_audio_job_and_unmapped_bounds() -> None:
    log = DroppedIntervalLog()
    located = FrozenSpanMap((ack(1000, 2 * RATE),))
    log.record("sys", 5, 2 * RATE, RATE, "inflight_skips", located)
    log.record("sys", 40, RATE, RATE, "timeout_drops", located, bounds="job")
    log.record("sys", 80, RATE, RATE, "stale_drops")  # no span map reached it
    gap_only = FrozenSpanMap((lost(RATE, "callback_gap"),))
    log.record("sys", 90, RATE, RATE, "stale_drops", gap_only)
    intervals, _ = log.snapshot()
    assert [i["bounds"] for i in intervals] == ["audio", "job", "none", "audio"]
    assert intervals[0]["ranges"][0]["start_frame"] == 1000
    assert intervals[0]["ranges"][0]["end_frame"] == 1000 + 2 * RATE
    assert intervals[2]["ranges"] == [] and intervals[2]["unlocated"] == []
    assert intervals[3]["ranges"] == []
    assert intervals[3]["unlocated"][0]["loss"] == LOSS_WRITE_GAP


def test_drop_log_coalesces_contiguous_ranges_and_caps_the_rest() -> None:
    log = DroppedIntervalLog()
    log.record("sys", 0, RATE, RATE, "b", FrozenSpanMap((ack(0, RATE),)))
    log.record("sys", 1, RATE, RATE, "b", FrozenSpanMap((ack(RATE, RATE),)))
    (merged,), _ = log.snapshot()
    assert merged["duration_s"] == 2.0
    assert [(r["start_frame"], r["end_frame"]) for r in merged["ranges"]] == [
        (0, 2 * RATE)
    ]
    capped = DroppedIntervalLog()
    for index in range(MAX_RANGES + 5):  # one-second hole between every window
        start = index * 2 * RATE
        capped.record("sys", index, RATE, RATE, "b", FrozenSpanMap((ack(start, RATE),)))
    (item,), _ = capped.snapshot()
    assert len(item["ranges"]) == MAX_RANGES and item["ranges_truncated"] == 5


def _registry(frames: int = 10 * RATE) -> dict:
    return {
        "assets": [
            {
                "audio_asset_id": "audio_sys",
                "source": "sys",
                "segment_id": "1",
                "sample_rate": RATE,
                "written_frames": frames,
                "channel_layout": ["mono"],
                "contexts": [],
            }
        ]
    }


def _write_sidecar(tmp_path, schema: str, intervals: list[dict]) -> None:
    (tmp_path / SIDECAR_NAME).write_text(
        json.dumps({"schema": schema, "intervals": intervals})
    )


def test_v1_sidecar_is_read_as_explicitly_unlocated(tmp_path) -> None:
    _write_sidecar(
        tmp_path,
        "scarecrow.stt_gaps.v1",
        [{"source": "sys", "start_s": 3.0, "duration_s": 2.0, "bucket": "x"}],
    )
    (gap,) = _load_gaps(tmp_path, _registry())
    assert gap["bounds"] == "none" and not gap["located"] and gap["ranges"] == []
    assert (gap["start_s"], gap["duration_s"]) == (3.0, 2.0)


@pytest.mark.parametrize(
    "item",
    [
        {
            "audio_asset_id": "audio_sys",
            "source": "sys",
            "start_frame": 0,
            "end_frame": 11 * RATE,
            "sample_rate": RATE,
        },  # beyond the extent
        {
            "audio_asset_id": "audio_mic",
            "source": "sys",
            "start_frame": 0,
            "end_frame": 5,
            "sample_rate": RATE,
        },  # unknown asset
        {
            "audio_asset_id": "audio_sys",
            "source": "mic",
            "start_frame": 0,
            "end_frame": 5,
            "sample_rate": RATE,
        },  # wrong source
        {
            "audio_asset_id": "audio_sys",
            "source": "sys",
            "start_frame": 0,
            "end_frame": 5,
            "sample_rate": 8000,
        },  # wrong rate
        {"junk": 1},
    ],
)
def test_untrusted_sidecar_ranges_are_rejected_not_cut(tmp_path, item) -> None:
    _write_sidecar(
        tmp_path,
        "scarecrow.stt_gaps.v2",
        [
            {
                "source": "sys",
                "start_s": 1.0,
                "duration_s": 1.0,
                "bucket": "x",
                "bounds": "audio",
                "ranges": [item],
            }
        ],
    )
    (gap,) = _load_gaps(tmp_path, _registry())
    assert gap["ranges"] == [] and gap["ranges_rejected"] == 1
    assert not gap["located"] and gap["bounds"] == "none"
