"""Pause latency on the plain mic, measured in samples at each VAD poll."""

import logging
import math
from pathlib import Path

import numpy as np
import pytest

from scarecrow.config import Config
from scarecrow.recorder import AudioRecorder


@pytest.fixture(params=["drain_to_silence", "drain_to_silence_with_spans"])
def mic(request):
    cfg = Config()
    # Match capture and STT rates so returned burst samples can be compared exactly.
    recorder = AudioRecorder(Path("unused.wav"), sample_rate=cfg.SAMPLE_RATE, cfg=cfg)
    # Drive the callback without starting hardware or a writer.
    recorder._recording = True
    drain = getattr(recorder, request.param)
    rng = np.random.default_rng(13)
    frames = cfg.SAMPLE_RATE * cfg.VAD_POLL_INTERVAL_MS // 1000

    def poll(dbfs):
        noise = rng.standard_normal((frames, 1))
        scaled = noise * (10 ** (dbfs / 20) / np.sqrt(np.mean(noise**2)))
        pcm = np.rint(scaled * 32768).clip(-32768, 32767).astype(np.int16)
        recorder._callback(pcm, frames, None, None)
        result = drain()
        audio = None
        if result is not None:
            audio = result[0] if isinstance(result, tuple) else result.audio
        return pcm.ravel().astype(np.float32) / 32768, audio

    return cfg, poll, rng


@pytest.mark.parametrize(
    ("floor_dbfs", "burst_dbfs"),
    [(-45, -20), (-60, -20), (-60, -45)],
    ids=["room-hum", "quiet-room", "quiet-room-soft-speech"],
)
def test_each_pause_delivers_intact_burst(mic, floor_dbfs, burst_dbfs):
    cfg, poll, rng = mic
    interval = cfg.VAD_POLL_INTERVAL_MS

    def floor_levels(count):
        if floor_dbfs != -45:
            return np.full(count, floor_dbfs)
        # Pair offsets to preserve the mean dBFS across each room-tone block.
        offsets = rng.uniform(0, 3, count // 2)
        return floor_dbfs + rng.permutation(
            np.r_[offsets, -offsets, np.zeros(count % 2)]
        )

    # Give the recorder room tone before the first words.
    for level in floor_levels(math.ceil(2000 / interval)):
        poll(level)

    for burst_number in (1, 2):
        burst = []
        for _ in range(math.ceil(2000 / interval)):
            samples, audio = poll(burst_dbfs)
            burst.append(samples)
            if audio is not None and burst_dbfs == -45:
                assert all(chunk.tobytes() not in audio.tobytes() for chunk in burst), (
                    "drained speech mid-burst"
                )
            elif audio is not None:
                assert not np.any(np.abs(audio) > 0.05), "drained speech mid-burst"

        burst_bytes = np.concatenate(burst).tobytes()
        for index, level in enumerate(floor_levels(3000 // interval), start=1):
            elapsed_ms = index * interval
            _, audio = poll(level)
            if audio is None:
                continue
            if (
                burst_bytes in audio.tobytes()
                if burst_dbfs == -45
                else np.any(np.abs(audio) > 0.05)
            ):
                assert elapsed_ms >= cfg.VAD_MIN_SILENCE_MS
                assert burst_bytes in audio.tobytes()
                break
        else:
            pytest.fail(
                f"Burst {burst_number} still buffered 3 s into {floor_dbfs} dBFS gap"
            )


@pytest.mark.parametrize("dbfs", [-20, -30], ids=["continuous-speech", "loud-room"])
def test_continuous_audio_first_drains_at_cap(mic, dbfs):
    cfg, poll, _ = mic
    cap_poll = math.ceil(1000 * cfg.VAD_MAX_BUFFER_SECONDS / cfg.VAD_POLL_INTERVAL_MS)
    chunks = []
    for index in range(1, cap_poll + 1):
        samples, audio = poll(dbfs)
        chunks.append(samples)
        if index < cap_poll:
            assert audio is None, f"Premature drain at poll {index}"
    np.testing.assert_array_equal(audio, np.concatenate(chunks))


@pytest.mark.parametrize(
    ("method", "expected_reason"),
    [
        ("drain_to_silence", "silence"),
        ("drain_to_silence_with_spans", "silence"),
        ("drain_to_silence", "time_limit"),
        ("drain_to_silence_with_spans", "time_limit"),
    ],
)
def test_debug_drain_logs_reason_threshold_and_callback_timing(
    method, expected_reason, caplog, monkeypatch
):
    now_ns = 20_000_000_000
    monkeypatch.setattr("scarecrow.audio_util.time.monotonic_ns", lambda: now_ns)
    cfg = Config()
    source_rate = cfg.SAMPLE_RATE * 2
    recorder = AudioRecorder(Path("unused.wav"), sample_rate=source_rate, cfg=cfg)
    recorder._recording = True
    caplog.set_level(logging.DEBUG, logger="scarecrow.recorder")

    energies = [0.0] + (
        [0.1] * 3 + [0.0] * 6 if expected_reason == "silence" else [0.1] * 9
    )
    callback_base_ns = now_ns - 1_500_000_000
    for index, energy in enumerate(energies):
        samples = np.full((source_rate // 20, 1), int(energy * 32768), dtype=np.int16)
        recorder._buffer.append(
            samples,
            energy,
            callback_entry_ns=callback_base_ns + index * 50_000_000,
        )

    result = getattr(recorder, method)(
        silence_threshold=0.05,
        min_silence_ms=100,
        max_buffer_seconds=0.25,
    )

    assert result is not None
    message = next(
        record.getMessage()
        for record in caplog.records
        if record.name == "scarecrow.recorder"
        and record.getMessage().startswith("mic_silence_drain ")
    )
    assert f"reason={expected_reason}" in message
    assert "threshold=0.050000" in message
    assert "speech_to_batch_s=1.450" in message


@pytest.mark.parametrize("method", ["drain_to_silence", "drain_to_silence_with_spans"])
def test_debug_drain_reports_unknown_timing_without_callback_stamp(method, caplog):
    cfg = Config()
    source_rate = cfg.SAMPLE_RATE * 2
    recorder = AudioRecorder(Path("unused.wav"), sample_rate=source_rate, cfg=cfg)
    recorder._recording = True
    caplog.set_level(logging.DEBUG, logger="scarecrow.recorder")

    for _ in range(10):
        samples = np.full((source_rate // 20, 1), 3277, dtype=np.int16)
        recorder._buffer.append(samples, 0.1, callback_entry_ns=None)

    result = getattr(recorder, method)(
        silence_threshold=0.05,
        min_silence_ms=100,
        max_buffer_seconds=0.25,
    )

    assert result is not None
    messages = [
        record.getMessage()
        for record in caplog.records
        if record.name == "scarecrow.recorder"
        and record.getMessage().startswith("mic_silence_drain ")
    ]
    assert len(messages) == 1
    assert "reason=time_limit" in messages[0]
    assert "speech_to_batch_s=unknown" in messages[0]
