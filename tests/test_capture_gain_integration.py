"""Integration tests proving callback gain capture and consumer correction."""

from __future__ import annotations

import threading
import types
from pathlib import Path

import numpy as np
import soundfile as sf

from scarecrow.capture_gain import load_capture_gain, publish_capture_gain
from scarecrow.config import Config
from scarecrow.diarizer.diar_pipeline import _prepare_mono_audio
from scarecrow.recorder import AudioRecorder
from scarecrow.roster_replay import cut_turn_pcm
from scarecrow.session.archive_spans import (
    ArchiveRegistry,
    load_archive_spans,
)
from scarecrow.source_sample_clock import ClockContext, canonical_digest


def _make_dummy_session(session_dir: Path, recording_id: str = "rec-int-1"):
    session = types.SimpleNamespace()
    session.session_dir = session_dir
    session._mutation_lock = threading.Lock()
    return session, ArchiveRegistry(session, recording_id)


def _make_context(
    recording_id: str,
    asset: str = "audio",
    source: str = "mic",
    segment: str = "1",
    epoch: str = "epoch-1",
    rate: int = 16000,
) -> ClockContext:
    return ClockContext(
        recording_id=recording_id,
        capture_generation=1,
        source=source,
        segment_id=segment,
        audio_asset_id=asset,
        clock_epoch_id=epoch,
        sample_rate=rate,
        channel_layout=("ch0",),
        config_digest="a" * 64,
        routing_revision=None,
        aec_revision=None,
        resource_incarnation="test-writer",
    )


def test_callback_captured_gain_despite_later_config_change(tmp_path: Path):
    rec_id = tmp_path.name
    _session, registry = _make_dummy_session(tmp_path, rec_id)

    cfg = Config()
    cfg.MIC_GAIN = 2.0
    cfg.MIC_CALL_MODE_GAIN = 1.0

    wav_path = tmp_path / "audio.wav"
    rec = AudioRecorder(wav_path, sample_rate=16000, channels=1, cfg=cfg)
    rec._archive_registry = registry
    context = _make_context(rec_id)
    rec._clock_context = context
    rec._clock = rec._new_source_clock()
    registry.register(context)

    # Start writer thread and soundfile
    rec._sound_file = sf.SoundFile(
        str(wav_path), mode="w", samplerate=16000, channels=1, subtype="PCM_16"
    )
    rec._writer_thread = threading.Thread(
        target=rec._writer_loop, name="test-writer", daemon=True
    )
    rec._recording = True

    # Callback 1 receives raw audio with MIC_GAIN = 2.0
    chunk1 = np.full((100, 1), 100, dtype=np.int16)
    rec._callback(chunk1, 100, None, None)

    # Now change config before writer finishes or before next callback
    cfg.MIC_GAIN = 4.0
    cfg.MIC_CALL_MODE_GAIN = 2.0  # effective 8.0

    # Callback 2 receives raw audio with new effective gain 8.0
    chunk2 = np.full((150, 1), 100, dtype=np.int16)
    rec._callback(chunk2, 150, None, None)

    # Deterministic delay: writer sees the new config for both queued callbacks.
    rec._writer_thread.start()
    # Stop and durable close
    rec.stop()

    # Verify capture_gain.json persisted with exact callback gains
    reg_on_disk = load_archive_spans(tmp_path, rec_id)
    gains = load_capture_gain(tmp_path, reg_on_disk)
    assert gains is not None
    spans = gains["audio"]["spans"]
    assert len(spans) == 2
    # Chunk 1 kept gain 2.0 despite the later change to 8.0
    assert spans[0] == {"start_frame": 0, "end_frame": 100, "gain": 2.0}
    assert spans[1] == {"start_frame": 100, "end_frame": 250, "gain": 8.0}

    # Verify raw byte identity: archive WAV holds unmodified samples (100)
    data, sr = sf.read(str(wav_path), dtype="int16")
    assert sr == 16000
    assert len(data) == 250
    assert np.all(data == 100)

    # Actual gap-fill job consumes one coalesced range crossing both gain spans.
    from scarecrow.gap_fill_job import run_gap_fill
    from scarecrow.session.archive_spans import atomic_json

    (tmp_path / "transcript.jsonl").write_text("")
    (tmp_path / "archive_turn_spans.jsonl").write_text("")
    atomic_json(
        tmp_path / "stt_gaps.json",
        {
            "schema": "scarecrow.stt_gaps.v2",
            "intervals": [
                {
                    "source": "mic",
                    "start_s": 0,
                    "duration_s": 250 / 16000,
                    "bucket": "timeout_drops",
                    "bounds": "audio",
                    "unlocated": [],
                    "ranges": [
                        {
                            "source": "mic",
                            "segment_id": "1",
                            "audio_asset_id": "audio",
                            "sample_rate": 16000,
                            "start_frame": 0,
                            "end_frame": 250,
                        }
                    ],
                }
            ],
        },
    )
    original = wav_path.read_bytes()
    calls = []

    def transcribe(pcm, source, elapsed):
        calls.append(pcm.copy())
        return "recovered"

    outcome = run_gap_fill(tmp_path, transcribe)
    assert outcome.counts == {"filled": 1}
    assert len(calls) == 1
    assert np.allclose(calls[0][:100], 200 / 32768)
    assert np.allclose(calls[0][100:], 800 / 32768)
    assert wav_path.read_bytes() == original


def test_silence_unity_and_segment_rotation(tmp_path: Path):
    rec_id = "rec-rot-1"
    _session, registry = _make_dummy_session(tmp_path, rec_id)

    # Segment 1
    cfg = Config()
    cfg.MIC_GAIN = 2.0
    wav1 = tmp_path / "audio.wav"
    rec1 = AudioRecorder(wav1, sample_rate=16000, channels=1, cfg=cfg)
    rec1._archive_registry = registry
    ctx1 = _make_context(rec_id, asset="audio", segment="1", epoch="epoch-1")
    rec1._clock_context = ctx1
    rec1._clock = rec1._new_source_clock()
    registry.register(ctx1)
    rec1._sound_file = sf.SoundFile(
        str(wav1), mode="w", samplerate=16000, channels=1, subtype="PCM_16"
    )
    rec1._writer_thread = threading.Thread(
        target=rec1._writer_loop, name="test-w1", daemon=True
    )
    rec1._writer_thread.start()
    rec1._recording = True

    # Active audio
    rec1._callback(np.full((100, 1), 50, dtype=np.int16), 100, None, None)
    # Pause -> silence unity (gain 1.0)
    rec1.pause()
    rec1._callback(np.full((100, 1), 50, dtype=np.int16), 100, None, None)
    # Resume -> audio (gain 2.0)
    rec1.resume()
    rec1._callback(np.full((100, 1), 50, dtype=np.int16), 100, None, None)

    rec1.stop()

    # Segment 2
    wav2 = tmp_path / "audio_seg2.wav"
    cfg2 = Config()
    cfg2.MIC_GAIN = 3.0
    rec2 = AudioRecorder(wav2, sample_rate=16000, channels=1, cfg=cfg2)
    rec2._archive_registry = registry
    ctx2 = _make_context(rec_id, asset="audio_seg2", segment="2", epoch="epoch-2")
    rec2._clock_context = ctx2
    rec2._clock = rec2._new_source_clock()
    registry.register(ctx2)
    rec2._sound_file = sf.SoundFile(
        str(wav2), mode="w", samplerate=16000, channels=1, subtype="PCM_16"
    )
    rec2._writer_thread = threading.Thread(
        target=rec2._writer_loop, name="test-w2", daemon=True
    )
    rec2._writer_thread.start()
    rec2._recording = True

    rec2._callback(np.full((200, 1), 70, dtype=np.int16), 200, None, None)
    rec2.stop()

    # Verify both assets persisted in capture_gain.json
    reg_disk = load_archive_spans(tmp_path, rec_id)
    gains = load_capture_gain(tmp_path, reg_disk)
    assert gains is not None
    assert "audio" in gains and "audio_seg2" in gains

    spans1 = gains["audio"]["spans"]
    assert len(spans1) == 3
    assert spans1[0] == {"start_frame": 0, "end_frame": 100, "gain": 2.0}
    # silence unity
    assert spans1[1] == {"start_frame": 100, "end_frame": 200, "gain": 1.0}
    assert spans1[2] == {"start_frame": 200, "end_frame": 300, "gain": 2.0}

    spans2 = gains["audio_seg2"]["spans"]
    assert len(spans2) == 1
    assert spans2[0] == {"start_frame": 0, "end_frame": 200, "gain": 3.0}


def test_gap_fill_gain_correction_and_raw_replay(tmp_path: Path):
    rec_id = "rec-gap-1"
    # Create test WAV
    wav_path = tmp_path / "audio.wav"
    raw_samples = np.full((1000, 1), 1000, dtype=np.int16)
    sf.write(str(wav_path), raw_samples, 16000, subtype="PCM_16")

    asset = {
        "audio_asset_id": "audio",
        "source": "mic",
        "segment_id": "1",
        "sample_rate": 16000,
        "channel_layout": ["ch0"],
        "written_frames": 1000,
        "terminal_status": "complete",
        "unknown_reason": None,
        "contexts": [_make_context(rec_id).wire_identity()],
    }
    registry = {
        "schema_version": 1,
        "recording_id": rec_id,
        "assets": [asset],
    }
    from scarecrow.session.archive_spans import atomic_json

    atomic_json(tmp_path / "archive_spans.json", registry)

    # Publish capture gain with 2.5x gain
    entry = {
        "audio_asset_id": "audio",
        "source": "mic",
        "segment_id": "1",
        "sample_rate": 16000,
        "written_frames": 1000,
        "asset_digest": canonical_digest(asset),
        "spans": [
            {"start_frame": 0, "end_frame": 500, "gain": 2.5},
            {"start_frame": 500, "end_frame": 1000, "gain": 1.0},
        ],
    }
    publish_capture_gain(tmp_path, rec_id, [entry])

    # Build mock TurnAudioMap
    audio_map = types.SimpleNamespace()
    audio_map.session_dir = tmp_path
    audio_map.available = True
    audio_map._registry = registry
    audio_map.segments = [{"audio_asset_id": "audio", "frames": 1000}]
    audio_map.read_range = lambda item, dtype="int16": raw_samples[
        item["start_frame"] : item["end_frame"]
    ]

    turn = {
        "ranges": [
            {
                "source": "mic",
                "audio_asset_id": "audio",
                "segment_id": "1",
                "start_frame": 100,
                "end_frame": 200,
                "sample_rate": 16000,
            }
        ]
    }

    # 1. Default replay/raw playback: apply_gain=False
    raw_pcm = cut_turn_pcm(audio_map, turn, apply_gain=False)
    assert raw_pcm is not None
    # float32: 1000 / 32768.0
    expected_raw = 1000.0 / 32768.0
    assert np.allclose(raw_pcm, expected_raw, atol=1e-5)

    # 2. Gap fill cut: apply_gain=True -> boosted by 2.5
    boosted_pcm = cut_turn_pcm(audio_map, turn, apply_gain=True)
    assert boosted_pcm is not None
    expected_boosted = (1000.0 * 2.5) / 32768.0
    assert np.allclose(boosted_pcm, expected_boosted, atol=1e-5)

    from scarecrow.gap_fill_job import _pcm_pieces

    before = wav_path.read_bytes()
    joined = {**turn["ranges"][0], "start_frame": 400, "end_frame": 600}
    pieces = _pcm_pieces(audio_map, {"ranges": [joined], "unlocated": []})
    assert len(pieces) == 1
    assert np.allclose(pieces[0][:100], expected_boosted)
    assert np.allclose(pieces[0][100:], expected_raw)
    assert wav_path.read_bytes() == before

    # 3. Sys audio range: unboosted even with apply_gain=True
    sys_turn = {
        "ranges": [
            {
                "source": "sys",
                "audio_asset_id": "audio_sys",
                "segment_id": "1",
                "start_frame": 100,
                "end_frame": 200,
                "sample_rate": 16000,
            }
        ]
    }
    sys_pcm = cut_turn_pcm(audio_map, sys_turn, apply_gain=True)
    assert sys_pcm is not None
    assert np.allclose(sys_pcm, expected_raw, atol=1e-5)


def test_diarization_gain_correction(tmp_path: Path):
    rec_id = tmp_path.name
    wav_path = tmp_path / "audio.wav"
    raw_samples = np.full((1000, 1), 0.1, dtype=np.float32)
    sf.write(str(wav_path), raw_samples, 16000, subtype="FLOAT")

    asset = {
        "audio_asset_id": "audio",
        "source": "mic",
        "segment_id": "1",
        "sample_rate": 16000,
        "channel_layout": ["ch0"],
        "written_frames": 1000,
        "terminal_status": "complete",
        "unknown_reason": None,
        "contexts": [_make_context(rec_id).wire_identity()],
    }
    registry = {
        "schema_version": 1,
        "recording_id": rec_id,
        "assets": [asset],
    }
    from scarecrow.session.archive_spans import atomic_json

    atomic_json(tmp_path / "archive_spans.json", registry)

    # Case 1: No capture_gain.json -> returns original path (unboosted)
    tmp_work = tmp_path / "work"
    tmp_work.mkdir()
    res1 = _prepare_mono_audio(wav_path, tmp_work)
    assert res1 == wav_path

    # Case 2: capture_gain.json present with 2.0 gain
    entry = {
        "audio_asset_id": "audio",
        "source": "mic",
        "segment_id": "1",
        "sample_rate": 16000,
        "written_frames": 1000,
        "asset_digest": canonical_digest(asset),
        "spans": [{"start_frame": 0, "end_frame": 1000, "gain": 2.0}],
    }
    publish_capture_gain(tmp_path, rec_id, [entry])

    res2 = _prepare_mono_audio(wav_path, tmp_work)
    assert res2 != wav_path
    boosted_data, _sr = sf.read(str(res2), dtype="float32")
    assert np.allclose(boosted_data, 0.2, atol=1e-5)

    # Case 3: Sys audio is never boosted
    sys_wav = tmp_path / "audio_sys.wav"
    sf.write(str(sys_wav), raw_samples, 16000, subtype="FLOAT")
    res_sys = _prepare_mono_audio(sys_wav, tmp_work)
    assert res_sys == sys_wav


def test_writer_measured_coordinates_with_queue_drop(tmp_path: Path):
    import queue
    import time

    rec_id = "rec-qdrop-1"
    _session, registry = _make_dummy_session(tmp_path, rec_id)

    cfg = Config()
    cfg.MIC_GAIN = 2.0
    wav = tmp_path / "audio.wav"
    rec = AudioRecorder(wav, sample_rate=16000, channels=1, cfg=cfg)
    rec._archive_registry = registry
    ctx = _make_context(rec_id)
    rec._clock_context = ctx
    rec._clock = rec._new_source_clock()
    registry.register(ctx)
    rec._sound_file = sf.SoundFile(
        str(wav), mode="w", samplerate=16000, channels=1, subtype="PCM_16"
    )
    rec._writer_thread = threading.Thread(
        target=rec._writer_loop, name="test-qdrop", daemon=True
    )
    rec._writer_thread.start()
    rec._recording = True

    # 1. First callback written
    rec._callback(np.full((100, 1), 10, dtype=np.int16), 100, None, None)

    # 2. Simulate queue drop
    orig_put = rec._write_queue.put_nowait
    rec._write_queue.put_nowait = lambda item: (_ for _ in ()).throw(queue.Full)
    rec._callback(np.full((100, 1), 20, dtype=np.int16), 100, None, None)
    rec._write_queue.put_nowait = orig_put

    # 3. Third callback written with new gain
    cfg.MIC_GAIN = 3.0
    rec._callback(np.full((150, 1), 30, dtype=np.int16), 150, None, None)

    deadline = time.monotonic() + 5.0
    while not rec._write_queue.empty() and time.monotonic() < deadline:
        time.sleep(0.01)

    rec.stop()

    # Raw audio on disk is preserved and holds exactly writer-confirmed frames (250)
    data, _ = sf.read(str(wav), dtype="int16")
    assert len(data) == 250


def test_failed_write_and_metadata_fail_safe(tmp_path: Path):
    import time

    rec_id = "rec-fail-1"
    _session, registry = _make_dummy_session(tmp_path, rec_id)

    cfg = Config()
    wav = tmp_path / "audio.wav"
    rec = AudioRecorder(wav, sample_rate=16000, channels=1, cfg=cfg)
    rec._archive_registry = registry
    ctx = _make_context(rec_id)
    rec._clock_context = ctx
    rec._clock = rec._new_source_clock()
    registry.register(ctx)
    rec._sound_file = sf.SoundFile(
        str(wav), mode="w", samplerate=16000, channels=1, subtype="PCM_16"
    )
    rec._writer_thread = threading.Thread(
        target=rec._writer_loop, name="test-fail", daemon=True
    )
    rec._writer_thread.start()
    rec._recording = True

    # Successful chunk
    rec._callback(np.full((100, 1), 10, dtype=np.int16), 100, None, None)

    # Induce write failure
    def failing_write(data):
        raise OSError("Simulated disk write failure")

    rec._sound_file.write = failing_write
    rec._callback(np.full((100, 1), 20, dtype=np.int16), 100, None, None)

    deadline = time.monotonic() + 5.0
    while not rec._write_queue.empty() and time.monotonic() < deadline:
        time.sleep(0.01)

    rec.stop()

    assert rec._disk_write_failed is True
    # Audio asset on disk preserved
    assert wav.exists()
