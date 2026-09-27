"""
Batch (STT-rate) buffer drain/resample/pre-gain path and the device-loss watchdog's
pinned-vs-default restart_stream behavior.
"""

from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from scarecrow.recorder import AudioRecorder
from tests._recorder_support import mock_sd as mock_sd
from tests._recorder_support import mock_sf as mock_sf
from tests._recorder_support import output_path as output_path

# ---------------------------------------------------------------------------
# Bug: batch transcription gets 44100Hz audio but Parakeet expects 16000Hz
# ---------------------------------------------------------------------------


def test_drain_buffer_returns_float32(tmp_path: Path) -> None:
    """drain_buffer must return float32 audio normalized to [-1, 1]."""
    from scarecrow.recorder import AudioRecorder

    with patch.dict(
        "sys.modules", {"sounddevice": MagicMock(), "soundfile": MagicMock()}
    ):
        recorder = AudioRecorder(tmp_path / "audio.wav", sample_rate=44100)
        recorder.start()

        # Simulate audio callback with int16 data
        indata = (np.random.randn(1024, 1) * 10000).astype("int16")
        recorder._callback(indata, 1024, None, None)

        audio = recorder.drain_buffer()
        assert audio is not None
        assert audio.dtype == np.float32
        assert audio.max() <= 1.0
        assert audio.min() >= -1.0
        recorder.stop()


def test_drain_buffer_resamples_to_stt_rate(tmp_path: Path) -> None:
    """drain_buffer downsamples 48kHz recording audio to 16kHz for STT."""
    from scarecrow.config import Config
    from scarecrow.recorder import AudioRecorder

    cfg = Config(SAMPLE_RATE=16000, RECORDING_SAMPLE_RATE=48000)

    with patch.dict(
        "sys.modules", {"sounddevice": MagicMock(), "soundfile": MagicMock()}
    ):
        recorder = AudioRecorder(tmp_path / "audio.wav", sample_rate=48000, cfg=cfg)
        recorder.start()

        # Simulate 1 second of audio at 48000Hz: 48 chunks of 1024 = 49152 samples
        for _ in range(48):
            indata = np.zeros((1024, 1), dtype="int16")
            recorder._callback(indata, 1024, None, None)

        audio = recorder.drain_buffer()
        assert audio is not None
        # Output should be ~1/3 of input length (16kHz vs 48kHz)
        assert len(audio) == pytest.approx(49152 // 3, rel=0.05)
        recorder.stop()


def test_finalize_audio_no_resample_when_rates_match(tmp_path: Path) -> None:
    """drain_buffer output length is unchanged when recording and STT rates match."""
    from scarecrow.config import Config
    from scarecrow.recorder import AudioRecorder

    cfg = Config(SAMPLE_RATE=16000, RECORDING_SAMPLE_RATE=16000)

    with patch.dict(
        "sys.modules", {"sounddevice": MagicMock(), "soundfile": MagicMock()}
    ):
        recorder = AudioRecorder(tmp_path / "audio.wav", sample_rate=16000, cfg=cfg)
        recorder.start()

        for _ in range(16):
            indata = np.zeros((1024, 1), dtype="int16")
            recorder._callback(indata, 1024, None, None)

        audio = recorder.drain_buffer()
        assert audio is not None
        assert len(audio) == 16 * 1024
        recorder.stop()


# ---------------------------------------------------------------------------
# Bug: audio buffer not populated (callback doesn't buffer when paused)
# ---------------------------------------------------------------------------


def test_callback_does_not_buffer_when_paused(tmp_path: Path) -> None:
    """Paused callback should NOT accumulate audio in the batch buffer."""
    from scarecrow.recorder import AudioRecorder

    with patch.dict(
        "sys.modules", {"sounddevice": MagicMock(), "soundfile": MagicMock()}
    ):
        recorder = AudioRecorder(tmp_path / "audio.wav")
        recorder.start()
        recorder.pause()

        indata = np.zeros((1024, 1), dtype="int16")
        recorder._callback(indata, 1024, None, None)

        audio = recorder.drain_buffer()
        assert audio is None


def test_callback_buffers_when_recording(tmp_path: Path) -> None:
    """Recording callback must accumulate audio in the batch buffer."""
    from scarecrow.config import Config
    from scarecrow.recorder import AudioRecorder

    cfg = Config(SAMPLE_RATE=16000, RECORDING_SAMPLE_RATE=16000)
    with patch.dict(
        "sys.modules", {"sounddevice": MagicMock(), "soundfile": MagicMock()}
    ):
        recorder = AudioRecorder(tmp_path / "audio.wav", sample_rate=16000, cfg=cfg)
        recorder.start()

        indata = np.ones((1024, 1), dtype="int16") * 500
        recorder._callback(indata, 1024, None, None)

        audio = recorder.drain_buffer()
        assert audio is not None
        assert len(audio) == 1024


# ---------------------------------------------------------------------------
# Bug: drain_buffer empties on second call (double-drain returns nothing)
# ---------------------------------------------------------------------------


def test_drain_buffer_empties_after_drain(tmp_path: Path) -> None:
    """drain_buffer should return None on second call with no new audio."""
    from scarecrow.recorder import AudioRecorder

    with patch.dict(
        "sys.modules", {"sounddevice": MagicMock(), "soundfile": MagicMock()}
    ):
        recorder = AudioRecorder(tmp_path / "audio.wav")
        recorder.start()

        indata = np.zeros((1024, 1), dtype="int16")
        recorder._callback(indata, 1024, None, None)

        first = recorder.drain_buffer()
        assert first is not None

        second = recorder.drain_buffer()
        assert second is None
        recorder.stop()


# ---------------------------------------------------------------------------
# Audio level meter: peak_level tracks mic input
# ---------------------------------------------------------------------------


def test_peak_level_updates_on_audio(tmp_path: Path) -> None:
    """peak_level should reflect the loudest sample in the last callback."""
    from scarecrow.config import Config
    from scarecrow.recorder import AudioRecorder

    # Explicit cfg so the test is isolated from global config mutations
    # (e.g. context-menu tests leaving MIC_GAIN=2.0 on the singleton).
    cfg = Config(SAMPLE_RATE=16000, RECORDING_SAMPLE_RATE=16000, MIC_GAIN=1.0)
    with patch.dict(
        "sys.modules", {"sounddevice": MagicMock(), "soundfile": MagicMock()}
    ):
        recorder = AudioRecorder(tmp_path / "audio.wav", cfg=cfg)
        recorder.start()

        assert recorder.peak_level == 0.0

        # Simulate loud audio (half of int16 max)
        indata = np.ones((1024, 1), dtype="int16") * 16384
        recorder._callback(indata, 1024, None, None)

        assert recorder.peak_level == pytest.approx(0.5, abs=0.01)
        recorder.stop()


def test_peak_level_zero_when_paused(tmp_path: Path) -> None:
    """peak_level should be 0 when paused."""
    from scarecrow.config import Config
    from scarecrow.recorder import AudioRecorder

    cfg = Config(SAMPLE_RATE=16000, RECORDING_SAMPLE_RATE=16000, MIC_GAIN=1.0)
    with patch.dict(
        "sys.modules", {"sounddevice": MagicMock(), "soundfile": MagicMock()}
    ):
        recorder = AudioRecorder(tmp_path / "audio.wav", cfg=cfg)
        recorder.start()
        recorder.pause()

        indata = np.ones((1024, 1), dtype="int16") * 16384
        recorder._callback(indata, 1024, None, None)

        assert recorder.peak_level == 0.0
        recorder.stop()


# ---------------------------------------------------------------------------
# Bug: drain_buffer overlap caused duplicate words in batch transcripts
# The 2s overlap meant the same words appeared at end of one batch and
# start of the next. drain_buffer must clear completely.
# ---------------------------------------------------------------------------


def test_drain_buffer_clears_completely(tmp_path: Path) -> None:
    """drain_buffer must return all audio and leave buffer empty — no overlap."""
    from scarecrow.recorder import AudioRecorder

    with patch.dict(
        "sys.modules", {"sounddevice": MagicMock(), "soundfile": MagicMock()}
    ):
        recorder = AudioRecorder(tmp_path / "audio.wav", sample_rate=16000)
        recorder.start()

        # Simulate 3 seconds of audio (48 chunks of 1024 = 49152 samples)
        for _ in range(48):
            indata = np.ones((1024, 1), dtype="int16") * 100
            recorder._callback(indata, 1024, None, None)

        first = recorder.drain_buffer()
        assert first is not None
        assert len(first) == 48 * 1024

        # Second drain must be empty — no overlap retained
        second = recorder.drain_buffer()
        assert second is None
        recorder.stop()


# ---------------------------------------------------------------------------
# Pre-gain FLAC invariant: disk=pre-gain, buffer=post-gain, RMS=pre-gain
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Bug: device-loss watchdog reverted explicit mic selections every tick.
# default_device_changed compared the current default against the *opened*
# device, so any hand-picked off-default mic looked "changed" on every 1s tick
# and restart_stream (which omitted device=) reverted it to the system default
# — the chosen mic never registered audio. (HISTORY 2026-06-25)
# ---------------------------------------------------------------------------


def test_default_device_changed_false_for_pinned_off_default_device(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """A pinned device that isn't the system default must not look 'changed'.

    This is the exact failure: user selects a non-default mic; the watchdog
    used to see default != opened and revert the selection within one tick.
    """
    mock_sd_module, _ = mock_sd
    mock_sd_module.default.device = [3, 5]  # system default input is device 3
    recorder = AudioRecorder(output_path, device=7)  # user explicitly pinned 7
    recorder.start()

    # default (3) != opened (7), but 7 was an intentional pick — not a fault.
    assert recorder.default_device_changed is False
    recorder.stop()


def test_default_device_changed_true_when_tracking_default_shifts(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """With no pinned device, a genuine default shift must still be detected."""
    mock_sd_module, _ = mock_sd
    mock_sd_module.default.device = [3, 5]
    recorder = AudioRecorder(output_path)  # device=None → follow the default
    recorder.start()

    assert recorder.default_device_changed is False  # unchanged so far

    mock_sd_module.default.device = [9, 5]  # default input moved 3 → 9
    assert recorder.default_device_changed is True
    recorder.stop()


def test_restart_stream_reopens_on_pinned_device(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """restart_stream must reopen on the pinned device, not the default.

    Regression: restart_stream omitted device=, so recovery silently reverted
    a hand-picked mic to the system default.
    """
    mock_sd_module, _ = mock_sd
    mock_sd_module.default.device = [3, 5]
    recorder = AudioRecorder(output_path, device=7)
    recorder.start()
    mock_sd_module.InputStream.reset_mock()

    recorder.restart_stream()

    _, kwargs = mock_sd_module.InputStream.call_args
    assert kwargs["device"] == 7
    assert recorder._opened_device_id == 7
    recorder.stop()


def test_restart_stream_follows_default_when_unpinned(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """Unpinned restart re-snapshots the new default and clears the change."""
    mock_sd_module, _ = mock_sd
    mock_sd_module.default.device = [3, 5]
    recorder = AudioRecorder(output_path)  # follow the default
    recorder.start()

    mock_sd_module.default.device = [9, 5]  # default moved while open
    assert recorder.default_device_changed is True

    recorder.restart_stream()

    _, kwargs = mock_sd_module.InputStream.call_args
    assert kwargs["device"] is None  # still following the default
    assert recorder._opened_device_id == 9  # reopened on the new default
    assert recorder.default_device_changed is False  # baseline re-snapshotted
    recorder.stop()


def test_callback_disk_pregain_buffer_postgain(tmp_path: Path) -> None:
    """Three-way invariant when MIC_GAIN != 1.0:
    1. Write queue (disk) receives pre-gain audio (original samples).
    2. Transcription buffer receives post-gain audio (gain-adjusted).
    3. RMS (chunk_energies) is computed from pre-gain audio.
    """
    from scarecrow.config import Config
    from scarecrow.recorder import AudioRecorder

    cfg = Config(SAMPLE_RATE=16000, RECORDING_SAMPLE_RATE=16000, MIC_GAIN=0.5)
    mocks = {"sounddevice": MagicMock(), "soundfile": MagicMock()}
    with patch.dict("sys.modules", mocks):
        recorder = AudioRecorder(
            tmp_path / "audio.wav",
            sample_rate=16000,
            cfg=cfg,
        )
        # Bypass start() to avoid writer thread consuming queue items.
        recorder._recording = True

        indata = np.full((1024, 1), 1000, dtype=np.int16)
        recorder._callback(indata, 1024, None, None)

        # 1. Disk queue receives pre-gain audio (1000)
        tag, queued = recorder._write_queue.get_nowait()
        assert tag == "audio"
        assert queued.shape == indata.shape
        assert np.all(queued == 1000), "write queue: pre-gain"

        # 2. Transcription buffer receives post-gain (500)
        assert len(recorder._audio_chunks) == 1
        chunk = recorder._audio_chunks[0]
        assert np.all(chunk == 500), "audio_chunks: post-gain"

        # 3. RMS from pre-gain signal (1000 / 32768)
        assert len(recorder._chunk_energies) == 1
        pregain = np.full((1024, 1), 1000, dtype=np.float32)
        expected_rms = float(
            np.sqrt(np.mean((pregain / 32768.0) ** 2)),
        )
        assert recorder._chunk_energies[0] == pytest.approx(
            expected_rms,
            rel=1e-5,
        )
