"""Pause latency on the plain mic, measured in samples at each VAD poll."""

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

    return cfg, poll


@pytest.mark.parametrize("floor_dbfs", [-45, -60], ids=["room-hum", "quiet-room"])
def test_each_pause_delivers_intact_burst(mic, floor_dbfs):
    cfg, poll = mic
    interval = cfg.VAD_POLL_INTERVAL_MS
    # Give the recorder room tone before the first words.
    for _ in range(math.ceil(2000 / interval)):
        poll(floor_dbfs)

    for burst_number in (1, 2):
        burst = []
        for _ in range(math.ceil(2000 / interval)):
            samples, audio = poll(-20)
            burst.append(samples)
            if audio is not None:
                assert not np.any(np.abs(audio) > 0.05), "drained speech mid-burst"

        for elapsed_ms in range(interval, 3001, interval):
            _, audio = poll(floor_dbfs)
            if audio is not None and np.any(np.abs(audio) > 0.05):
                assert elapsed_ms >= cfg.VAD_MIN_SILENCE_MS
                assert np.concatenate(burst).tobytes() in audio.tobytes()
                break
        else:
            pytest.fail(
                f"Burst {burst_number} still buffered 3 s into {floor_dbfs} dBFS gap"
            )


@pytest.mark.parametrize("dbfs", [-20, -30], ids=["continuous-speech", "loud-room"])
def test_continuous_audio_first_drains_at_cap(mic, dbfs):
    cfg, poll = mic
    cap_poll = math.ceil(1000 * cfg.VAD_MAX_BUFFER_SECONDS / cfg.VAD_POLL_INTERVAL_MS)
    chunks = []
    for index in range(1, cap_poll + 1):
        samples, audio = poll(dbfs)
        chunks.append(samples)
        if index < cap_poll:
            assert audio is None, f"Premature drain at poll {index}"
    np.testing.assert_array_equal(audio, np.concatenate(chunks))
