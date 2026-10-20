"""Mixed-playback verdict: derivation from the alignment sidecar and publication."""

from __future__ import annotations

import json
import time

import numpy as np
import pytest
import soundfile as sf

from scarecrow.session import Session
from scarecrow.session import mixed_alignment as module
from scarecrow.session.mixed_alignment import (
    MIXED_NAME,
    MIXED_SCHEMA,
    MIXED_TOLERANCE_NS,
    REASONS,
    derive_mixed_alignment,
)
from scarecrow.source_clock_stamp import (
    MIC_STAMP_METHOD,
    SYS_STAMP_METHOD,
    ArchiveAlignment,
)
from scarecrow.source_sample_clock import ClockContext, ClockEnvelope

RATE = 48000
T0 = 7_000_000_000
OFFSET = 3_000_000
FRAMES = 1440
MS = 1_000_000


def asset(stem, *, frames=FRAMES, status="complete"):
    return {
        "audio_asset_id": stem,
        "source": "sys" if "_sys" in stem else "mic",
        "segment_id": stem.rsplit("_seg", 1)[1] if "_seg" in stem else "1",
        "sample_rate": RATE,
        "written_frames": frames,
        "terminal_status": status,
    }


def entry(stem, start, anchors=None, **changes):
    value = {
        "audio_asset_id": stem,
        "sample_rate": RATE,
        "monotonic_start_ns": start,
        "anchors": anchors if anchors is not None else [[0, start]],
        "mapped_end_frame": FRAMES,
        "anchors_truncated": False,
        "unknown_reason": None,
    }
    value.update(changes)
    return value


def derive(assets=None, entries=None):
    if assets is None:
        assets = [asset("audio"), asset("audio_sys")]
    if entries is None:
        entries = {
            "audio": entry("audio", T0),
            "audio_sys": entry("audio_sys", T0 + OFFSET),
        }
    return derive_mixed_alignment("recording", assets, entries)


def test_contiguous_pair_qualifies_with_the_start_offset():
    verdict = derive()
    assert verdict["schema"] == MIXED_SCHEMA and verdict["recording_id"] == "recording"
    assert verdict["qualified"] and verdict["reason"] is None
    assert verdict["sys_offset_ns"] == OFFSET and verdict["max_deviation_ns"] == 0
    assert verdict["assets"] == [
        {
            "audio_asset_id": "audio",
            "source": "mic",
            "sample_rate": RATE,
            "written_frames": FRAMES,
            "monotonic_start_ns": T0,
        },
        {
            "audio_asset_id": "audio_sys",
            "source": "sys",
            "sample_rate": RATE,
            "written_frames": FRAMES,
            "monotonic_start_ns": T0 + OFFSET,
        },
    ]


def test_system_starting_first_gives_a_negative_offset():
    verdict = derive(
        entries={
            "audio": entry("audio", T0 + OFFSET),
            "audio_sys": entry("audio_sys", T0),
        }
    )
    assert verdict["qualified"] and verdict["sys_offset_ns"] == -OFFSET


def test_small_reanchors_within_tolerance_still_qualify():
    # A drift re-anchor 4 ms off the line in each source: 8 ms combined.
    line = T0 + 960 * 1_000_000_000 // RATE
    verdict = derive(
        entries={
            "audio": entry("audio", T0, [[0, T0], [960, line + 4 * MS]]),
            "audio_sys": entry(
                "audio_sys",
                T0 + OFFSET,
                [[0, T0 + OFFSET], [960, line + OFFSET - 4 * MS]],
            ),
        }
    )
    assert verdict["qualified"] and verdict["max_deviation_ns"] == 8 * MS


def line_at(frame, start=T0):
    return start + frame * 1_000_000_000 // RATE


def stepped(stem, start, steps):
    """Anchors every 480 frames, each ``steps[i]`` ns further off the line."""
    anchors, off = [[0, start]], 0
    for index, step in enumerate(steps, start=1):
        off += step
        anchors.append([index * 480, line_at(index * 480, start) + off])
    return entry(stem, start, anchors)


@pytest.mark.parametrize(
    ("mic_steps", "sys_steps", "reason"),
    [
        ([15 * MS], [-6 * MS], "drift"),
        ([12 * MS, 12 * MS], [-12 * MS], "drift"),
        ([0], [150 * MS], "timing_gap"),
        ([-150 * MS - 1], [0], "timing_gap"),
    ],
)
def test_anchor_off_the_line_is_unqualified(mic_steps, sys_steps, reason):
    verdict = derive(
        entries={
            "audio": stepped("audio", T0, mic_steps),
            "audio_sys": stepped("audio_sys", T0 + OFFSET, sys_steps),
        }
    )
    assert not verdict["qualified"] and verdict["reason"] == reason
    assert verdict["sys_offset_ns"] is None


def test_sources_drifting_together_qualify_however_far_they_drift():
    # Twelve 11 ms re-anchors in each source: 132 ms from the host clock, but
    # Mic and System never differ by more than one step at a re-anchor.
    steps = [11 * MS] * 12
    verdict = derive(
        entries={
            "audio": stepped("audio", T0, steps),
            "audio_sys": stepped("audio_sys", T0 + OFFSET, steps),
        }
    )
    assert verdict["qualified"] and verdict["sys_offset_ns"] == OFFSET
    assert verdict["max_deviation_ns"] == 11 * MS


@pytest.mark.parametrize(
    ("assets", "reason"),
    [
        ([asset("audio"), asset("audio_seg2"), asset("audio_sys")], "segmented"),
        ([asset("audio"), asset("audio_sys"), asset("audio_sys_seg2")], "segmented"),
        ([asset("audio")], "missing_source"),
        ([asset("audio_sys")], "missing_source"),
        ([], "missing_source"),
        ([asset("audio"), asset("audio_sys", status="incomplete")], "unaligned"),
        ([asset("audio"), asset("audio_sys", frames=0)], "unaligned"),
    ],
)
def test_source_layout_decides_before_timing(assets, reason):
    verdict = derive(assets=assets)
    assert not verdict["qualified"] and verdict["reason"] == reason


def test_typed_aec_near_support_does_not_count_as_a_mixed_source():
    support = {
        **asset("aec_near_input", frames=160),
        "sample_rate": 16000,
        "asset_role": "aec_near_support",
    }
    verdict = derive(assets=[asset("audio"), asset("audio_sys"), support])
    assert verdict["qualified"] and [
        a["audio_asset_id"] for a in verdict["assets"]
    ] == [
        "audio",
        "audio_sys",
    ]


@pytest.mark.parametrize(
    "change",
    [
        lambda e: e.pop("audio_sys"),
        lambda e: e["audio"].update(monotonic_start_ns=None, anchors=[[480, T0]]),
        lambda e: e["audio"].update(
            unknown_reason="nonmonotonic archive acknowledgement"
        ),
        lambda e: e["audio_sys"].update(anchors_truncated=True),
        lambda e: e["audio_sys"].update(mapped_end_frame=FRAMES - 1),
    ],
)
def test_incomplete_alignment_is_unaligned(change):
    entries = {
        "audio": entry("audio", T0),
        "audio_sys": entry("audio_sys", T0 + OFFSET),
    }
    change(entries)
    verdict = derive(entries=entries)
    assert not verdict["qualified"] and verdict["reason"] == "unaligned"


def test_every_reason_is_a_published_code():
    assert set(REASONS) == {
        "segmented",
        "missing_source",
        "unaligned",
        "timing_gap",
        "drift",
    }
    assert MIXED_TOLERANCE_NS == 20 * MS


# --- Publication through the registry --------------------------------------


def context(stem):
    return ClockContext(
        "recording",
        1,
        "sys" if "_sys" in stem else "mic",
        "1",
        stem,
        stem,
        RATE,
        ("ch0",),
        "a" * 64,
        None,
        None,
        stem,
    )


def ack(stem, start, begin, frames=480):
    return ClockEnvelope(
        context(stem),
        frames,
        start,
        begin,
        begin + frames * 1_000_000_000 // RATE,
        "available",
        evidence_kind="archive_write_ack",
    )


def finish(session, registry, stem, *, aligned=True, start=T0):
    ctx = context(stem)
    sf.write(session.session_dir / f"{stem}.wav", np.zeros(FRAMES, np.int16), RATE)
    alignment = None
    if aligned:
        method = SYS_STAMP_METHOD if "_sys" in stem else MIC_STAMP_METHOD
        alignment = ArchiveAlignment(method, RATE)
        for frame in range(0, FRAMES, 480):
            alignment.observe(ack(stem, frame, start + frame * 1_000_000_000 // RATE))
    registry.terminal(ctx, FRAMES, True, alignment=alignment)


def verdict_file(session):
    return json.loads((session.session_dir / MIXED_NAME).read_text())


def begin(tmp_path):
    session = Session(base_dir=tmp_path)
    registry = session.begin_archive_spans("recording")
    for stem in ("audio", "audio_sys"):
        registry.register(context(stem))
    return session, registry


def test_registry_rederives_the_verdict_on_every_terminal(tmp_path):
    session, registry = begin(tmp_path)
    finish(session, registry, "audio")
    # The system asset is still recording: the interim verdict is unqualified.
    assert verdict_file(session)["reason"] == "unaligned"
    finish(session, registry, "audio_sys", start=T0 + OFFSET)
    verdict = verdict_file(session)
    assert verdict["qualified"] and verdict["sys_offset_ns"] == OFFSET
    session.drain_archive_spans(time.monotonic() + 2)


def test_unstamped_recording_publishes_an_unqualified_verdict(tmp_path):
    session, registry = begin(tmp_path)
    finish(session, registry, "audio", aligned=False)
    finish(session, registry, "audio_sys", aligned=False)
    verdict = verdict_file(session)
    assert not verdict["qualified"] and verdict["reason"] == "unaligned"
    session.drain_archive_spans(time.monotonic() + 2)


def test_failed_verdict_write_removes_the_previous_one(tmp_path, monkeypatch):
    session, registry = begin(tmp_path)
    finish(session, registry, "audio")
    assert (session.session_dir / MIXED_NAME).exists()

    def fail(path, value):
        raise OSError("synthetic verdict failure")

    monkeypatch.setattr(module, "atomic_json", fail)
    finish(session, registry, "audio_sys", start=T0 + OFFSET)
    assert not (session.session_dir / MIXED_NAME).exists()
    session.drain_archive_spans(time.monotonic() + 2)
