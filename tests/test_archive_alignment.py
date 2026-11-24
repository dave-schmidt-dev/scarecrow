"""Host-clock alignment sidecar: publication, strict reading and legacy reads."""

from __future__ import annotations

import json
import time

import numpy as np
import pytest
import soundfile as sf

from scarecrow.session import Session
from scarecrow.session import archive_alignment as module
from scarecrow.session.archive_alignment import (
    ALIGNMENT_NAME,
    frame_to_monotonic_ns,
    load_archive_alignment,
)
from scarecrow.session.archive_spans import (
    REGISTRY_NAME,
    ArchiveSpanError,
    load_archive_spans,
)
from scarecrow.source_clock_stamp import (
    MIC_STAMP_METHOD,
    SYS_STAMP_METHOD,
    ArchiveAlignment,
)
from scarecrow.source_sample_clock import ClockContext, ClockEnvelope

RATE = 48000
T0 = 7_000_000_000
STEP = 10_000_000


def context(stem):
    source = "sys" if "_sys" in stem else "mic"
    return ClockContext(
        "recording",
        1,
        source,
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


def record(tmp_path, *, aligned=True, frames=1440):
    session = Session(base_dir=tmp_path)
    registry = session.begin_archive_spans("recording")
    for stem, method, offset in (
        ("audio", MIC_STAMP_METHOD, 0),
        ("audio_sys", SYS_STAMP_METHOD, 3_000_000),
    ):
        ctx = context(stem)
        registry.register(ctx)
        sf.write(
            session.session_dir / f"{stem}.wav",
            np.zeros(frames, dtype=np.int16),
            RATE,
            subtype="PCM_16",
        )
        alignment = None
        if aligned:
            alignment = ArchiveAlignment(method, RATE)
            alignment.observe(ack(stem, 0, T0 + offset))
            alignment.observe(ack(stem, 480, T0 + offset + STEP))
            # A dropped chunk: frame 960 holds audio from 30 ms, not 20 ms.
            alignment.observe(ack(stem, 960, T0 + offset + 3 * STEP))
        registry.terminal(ctx, frames, True, alignment=alignment)
    session.drain_archive_spans(time.monotonic() + 2)
    return session


def loaded(session):
    registry = load_archive_spans(session.session_dir, "recording")
    return registry, load_archive_alignment(session.session_dir, registry)


def test_sidecar_round_trip_maps_both_sources_to_one_clock(tmp_path):
    session = record(tmp_path)
    _registry, alignment = loaded(session)
    mic, sys = alignment["audio"], alignment["audio_sys"]
    assert (mic["method"], sys["method"]) == (MIC_STAMP_METHOD, SYS_STAMP_METHOD)
    assert mic["clock"] == "time.monotonic_ns"
    assert mic["monotonic_start_ns"] == T0
    assert sys["monotonic_start_ns"] - mic["monotonic_start_ns"] == 3_000_000
    assert mic["anchors"] == [[0, T0], [960, T0 + 3 * STEP]]
    assert mic["mapped_end_frame"] == 1440 and mic["unknown_reason"] is None
    assert frame_to_monotonic_ns(mic, 0) == T0
    assert frame_to_monotonic_ns(mic, 959) == T0 + 959 * 1_000_000_000 // RATE
    assert frame_to_monotonic_ns(mic, 960) == T0 + 3 * STEP
    assert frame_to_monotonic_ns(mic, 1440) is None
    assert frame_to_monotonic_ns(mic, -1) is None


def test_recording_without_sidecar_reads_exactly_as_before(tmp_path):
    aligned = record(tmp_path / "a")
    legacy = record(tmp_path / "b", aligned=False)
    assert not (legacy.session_dir / ALIGNMENT_NAME).exists()

    # Remove the newer stop-witness fields to model a registry written by an
    # older release. The reader must continue to treat that asset as valid.
    legacy_path = legacy.session_dir / REGISTRY_NAME
    legacy_registry = json.loads(legacy_path.read_text())
    for asset in legacy_registry["assets"]:
        asset.pop("audio_sha256", None)
        asset.pop("audio_identity", None)
    legacy_path.write_text(json.dumps(legacy_registry))
    registry, alignment = loaded(legacy)
    assert alignment is None
    assert set(registry) == {"schema_version", "recording_id", "assets"}
    # New readers can still load an authentic pre-witness registry unchanged.
    a = json.loads((aligned.session_dir / REGISTRY_NAME).read_text())
    for asset in a["assets"]:
        asset.pop("audio_sha256", None)
        asset.pop("audio_identity", None)
    assert registry == legacy_registry
    assert registry == a


def test_incomplete_asset_never_gains_alignment(tmp_path):
    session = Session(base_dir=tmp_path)
    registry = session.begin_archive_spans("recording")
    ctx = context("audio")
    registry.register(ctx)
    alignment = ArchiveAlignment(MIC_STAMP_METHOD, RATE)
    alignment.observe(ack("audio", 0, T0))
    registry.terminal(ctx, 480, False, alignment=alignment)
    assert not (session.session_dir / ALIGNMENT_NAME).exists()
    session.drain_archive_spans(time.monotonic() + 2)


def test_sidecar_failure_leaves_the_registry_complete(tmp_path, monkeypatch):
    def fail(*_args, **_kwargs):
        raise OSError("synthetic sidecar failure")

    monkeypatch.setattr(module, "publish_archive_alignment", fail)
    session = record(tmp_path)
    assert not (session.session_dir / ALIGNMENT_NAME).exists()
    registry = load_archive_spans(session.session_dir, "recording")
    assert {a["terminal_status"] for a in registry["assets"]} == {"complete"}


def test_unstamped_asset_records_an_explicit_reason(tmp_path):
    session = Session(base_dir=tmp_path)
    registry = session.begin_archive_spans("recording")
    ctx = context("audio")
    registry.register(ctx)
    sf.write(session.session_dir / "audio.wav", np.zeros(480, np.int16), RATE)
    registry.terminal(
        ctx, 480, True, alignment=ArchiveAlignment(MIC_STAMP_METHOD, RATE)
    )
    session.drain_archive_spans(time.monotonic() + 2)
    _registry, alignment = loaded(session)
    entry = alignment["audio"]
    assert entry["anchors"] == [] and entry["monotonic_start_ns"] is None
    assert entry["unknown_reason"] == "no stamped write acknowledged"
    assert frame_to_monotonic_ns(entry, 0) is None


def mutate_entry(change):
    def apply(value):
        change(value["assets"][0])

    return apply


@pytest.mark.parametrize(
    "mutate",
    [
        lambda v: v.update(schema="scarecrow.archive_alignment.v2"),
        lambda v: v.update(recording_id="other"),
        lambda v: v.update(extra=1),
        lambda v: v.update(assets={}),
        lambda v: v["assets"].append(dict(v["assets"][0])),
        mutate_entry(lambda e: e.update(audio_asset_id="audio_seg2")),
        mutate_entry(lambda e: e.update(extra=None)),
        mutate_entry(lambda e: e.pop("method")),
        mutate_entry(lambda e: e.update(method="adc_time")),
        mutate_entry(lambda e: e.update(clock="time.time_ns")),
        mutate_entry(lambda e: e.update(written_frames=9999)),
        mutate_entry(lambda e: e.update(sample_rate=44100)),
        mutate_entry(lambda e: e.update(anchors=[[960, T0], [0, T0]])),
        mutate_entry(lambda e: e.update(anchors=[[0, T0], [960, T0]])),
        mutate_entry(lambda e: e.update(anchors=[[0, T0], [1440, T0 + 1]])),
        mutate_entry(lambda e: e.update(anchors=[[0, True]])),
        mutate_entry(lambda e: e.update(anchors=[[0, -1]])),
        mutate_entry(lambda e: e.update(anchors=[[0, T0, 1]])),
        mutate_entry(lambda e: e.update(monotonic_start_ns=T0 + 1)),
        mutate_entry(lambda e: e.update(mapped_end_frame=99999)),
        mutate_entry(lambda e: e.update(mapped_end_frame=960)),
        mutate_entry(lambda e: e.update(anchors_truncated=0)),
        mutate_entry(lambda e: e.update(max_residual_ns=-1)),
        mutate_entry(lambda e: e.update(unknown_reason="")),
        mutate_entry(
            lambda e: e.update(anchors=[], monotonic_start_ns=None, unknown_reason=None)
        ),
    ],
)
def test_strict_reader_rejects_malformed_sidecars(tmp_path, mutate):
    session = record(tmp_path)
    path = session.session_dir / ALIGNMENT_NAME
    value = json.loads(path.read_text())
    mutate(value)
    path.write_text(json.dumps(value))
    registry = load_archive_spans(session.session_dir, "recording")
    with pytest.raises(ArchiveSpanError):
        load_archive_alignment(session.session_dir, registry)


def test_strict_reader_rejects_symlink_and_non_json(tmp_path):
    session = record(tmp_path)
    registry = load_archive_spans(session.session_dir, "recording")
    path = session.session_dir / ALIGNMENT_NAME
    target = tmp_path / "elsewhere.json"
    target.write_text(path.read_text())
    path.unlink()
    path.symlink_to(target)
    with pytest.raises(ArchiveSpanError):
        load_archive_alignment(session.session_dir, registry)
    path.unlink()
    path.write_text("{not json")
    with pytest.raises(ArchiveSpanError):
        load_archive_alignment(session.session_dir, registry)
