"""Durable AEC near-input support assets and writer-ticket provenance."""

from __future__ import annotations

import hashlib
import json
import time

import numpy as np
import pytest
import soundfile as sf

from scarecrow.aec_capture.support_archive import (
    SupportArchive,
    exact_input_ratio,
)
from scarecrow.audio_util import ChunkBuffer
from scarecrow.session import Session
from scarecrow.session.archive_spans import (
    ArchiveSpanError,
    load_archive_spans,
    resolve_archive_asset,
    validate_archive_interval,
)
from scarecrow.source_sample_clock import ClockContext, canonical_digest


def support_context(asset_id="aec_near_input", segment="1"):
    return ClockContext(
        "recording",
        1,
        "mic",
        segment,
        asset_id,
        f"epoch-{asset_id}",
        16000,
        ("ch0",),
        canonical_digest(
            {"asset_role": "aec_near_support", "input_rate": 48000, "apm_rate": 16000}
        ),
        None,
        "webrtc-aec3-near-input-v1",
        f"resource-{asset_id}",
    )


def raw_context():
    return ClockContext(
        "recording",
        1,
        "mic",
        "1",
        "audio",
        "raw-epoch",
        48000,
        ("ch0",),
        "a" * 64,
        None,
        None,
        "raw-resource",
    )


def drain_for(span):
    buffer = ChunkBuffer(16000, 16000, input_format="float32")
    buffer.append_with_spans(np.zeros(160, dtype=np.float32), 0.0, span)
    return buffer.drain_buffer_with_spans()


def close_session(session):
    session.drain_archive_spans(time.monotonic() + 3)


def complete_support_archive(tmp_path):
    session = Session(base_dir=tmp_path)
    registry = session.begin_archive_spans("recording")
    support = SupportArchive(
        session.session_dir, registry, support_context(), input_rate=48000
    )
    callback_id = support.callback_extent(
        480,
        epoch=7,
        mic_muted=False,
        far_muted=False,
        overflow=False,
    )
    support.submit_frame(
        np.zeros(160, dtype=np.int16).tobytes(),
        callback_extents=((callback_id, 480),),
        epoch=7,
        muted=False,
    )
    assert support.finish(
        dsp_exited=True,
        residuals={
            "near_carry_samples": 0,
            "far_carry_samples": 0,
            "near_resampler_tail": False,
            "far_resampler_tail": False,
            "near_carry_callback_extents": [],
        },
        deadline=time.monotonic() + 3,
    )
    return session


def test_ticket_archives_exact_pre_apm_bytes_and_binds_the_ledger_digest(tmp_path):
    session = Session(base_dir=tmp_path)
    registry = session.begin_archive_spans("recording")
    support = SupportArchive(
        session.session_dir, registry, support_context(), input_rate=48000
    )
    callback_id = support.callback_extent(
        480,
        epoch=7,
        mic_muted=False,
        far_muted=False,
        overflow=True,
    )
    pcm = np.arange(160, dtype=np.int16)
    span = support.submit_frame(
        pcm.tobytes(),
        callback_extents=((callback_id, 480),),
        epoch=7,
        muted=False,
    )
    drain = drain_for(span)
    assert support.finish(
        dsp_exited=True,
        residuals={
            "near_carry_samples": 0,
            "far_carry_samples": 0,
            "near_resampler_tail": False,
            "far_resampler_tail": False,
            "near_carry_callback_extents": [],
        },
        deadline=time.monotonic() + 3,
    )

    registry_value = load_archive_spans(session.session_dir, "recording")
    asset = registry_value["assets"][0]
    assert asset["audio_asset_id"] == "aec_near_input"
    assert asset["asset_role"] == "aec_near_support"
    assert asset["sample_rate"] == 16000 and asset["written_frames"] == 160
    mapped = support.resolve(drain).span_map.spans[0]
    path, start, end = validate_archive_interval(
        session.session_dir, registry_value, mapped
    )
    assert path.name == "aec_near_input.wav" and (start, end) == (0, 160)
    audio, rate = sf.read(path, dtype="int16", always_2d=True)
    assert rate == 16000 and audio[:, 0].tolist() == pcm.tolist()

    sidecar = session.session_dir / asset["provenance_file"]
    rows = [json.loads(line) for line in sidecar.read_text().splitlines()]
    callback = next(row for row in rows if row["type"] == "callback_extent")
    assert callback["callback_id"] == callback_id
    assert callback["frames"] == 480 and callback["input_rate"] == 48000
    assert callback["overflow_reported"] is True
    assert callback["overflow_missing_frames"] is None
    ack = next(row for row in rows if row["type"] == "writer_ack")
    assert ack["archive_start"] == 0 and ack["frames_written"] == 160
    assert ack["successful"] is True

    sidecar.write_bytes(sidecar.read_bytes() + b'{"tampered":true}\n')
    with pytest.raises(ArchiveSpanError, match="provenance"):
        load_archive_spans(session.session_dir, "recording")
    close_session(session)


def test_short_support_write_stays_incomplete_without_poisoning_raw_archive(
    tmp_path, monkeypatch
):
    session = Session(base_dir=tmp_path)
    registry = session.begin_archive_spans("recording")
    raw = raw_context()
    registry.register(raw)
    sf.write(
        session.session_dir / "audio.wav",
        np.zeros(480, dtype=np.int16),
        48000,
        subtype="PCM_16",
    )
    registry.terminal(raw, 480, True)

    support = SupportArchive(
        session.session_dir, registry, support_context(), input_rate=48000
    )
    callback_id = support.callback_extent(
        480,
        epoch=None,
        mic_muted=False,
        far_muted=False,
        overflow=False,
    )
    span = support.submit_frame(
        np.ones(160, dtype=np.int16).tobytes(),
        callback_extents=((callback_id, 480),),
        epoch=None,
        muted=False,
    )
    drain = drain_for(span)
    original_write = sf.SoundFile.write

    def short_write(writer, samples):
        return original_write(writer, samples[:80])

    monkeypatch.setattr(sf.SoundFile, "write", short_write)
    assert not support.finish(
        dsp_exited=True,
        residuals={
            "near_carry_samples": 0,
            "far_carry_samples": 0,
            "near_resampler_tail": False,
            "far_resampler_tail": False,
            "near_carry_callback_extents": [],
        },
        deadline=time.monotonic() + 3,
    )
    unavailable = support.resolve(drain).span_map.spans[0]
    assert unavailable.archive_sample_start is None
    assert unavailable.availability == "unavailable"
    registry_value = load_archive_spans(session.session_dir, "recording")
    assert (
        resolve_archive_asset(session.session_dir, registry_value, "audio").name
        == "audio.wav"
    )
    support_row = next(
        row
        for row in registry_value["assets"]
        if row.get("asset_role") == "aec_near_support"
    )
    assert support_row["terminal_status"] == "incomplete"
    close_session(session)


def test_support_namespace_requires_exact_rate_ratio_and_canonical_segments():
    assert exact_input_ratio(48000) == 3
    assert exact_input_ratio(48000.0) == 3
    assert exact_input_ratio(44100) is None
    assert exact_input_ratio(48000.5) is None
    assert exact_input_ratio(True) is None


@pytest.mark.parametrize(
    ("input_rate", "integer_ratio"),
    [(0, 0), (-16000, -1), (16000, True)],
)
def test_support_header_requires_positive_exact_integer_mapping(
    tmp_path, input_rate, integer_ratio
):
    session = complete_support_archive(tmp_path)
    try:
        sidecar = session.session_dir / "aec_near_input.provenance.jsonl"
        header, rows = sidecar.read_bytes().split(b"\n", 1)
        value = json.loads(header)
        value["input_rate"] = input_rate
        value["integer_ratio"] = integer_ratio
        changed = json.dumps(value, separators=(",", ":")).encode() + b"\n" + rows
        sidecar.write_bytes(changed)

        registry_path = session.session_dir / "archive_spans.json"
        registry = json.loads(registry_path.read_bytes())
        registry["assets"][0]["provenance_sha256"] = hashlib.sha256(changed).hexdigest()
        registry_path.write_text(json.dumps(registry, separators=(",", ":")))

        with pytest.raises(ArchiveSpanError, match="binding mismatch"):
            load_archive_spans(session.session_dir, "recording")
    finally:
        close_session(session)
