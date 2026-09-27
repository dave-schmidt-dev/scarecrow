"""
Build a mocked AudioRecorder/SystemAudioCapture, pre-set to recording state, for feeding
synthetic chunks through the real callback path.
"""

from __future__ import annotations

from pathlib import Path

from scarecrow.config import Config
from scarecrow.recorder import AudioRecorder
from scarecrow.sys_audio import SystemAudioCapture

from .audio_mocks import _mock_sd

# ---------------------------------------------------------------------------
# Recorder / capture factory
# ---------------------------------------------------------------------------


def _make_mic_recorder(cfg: Config) -> AudioRecorder:
    """Build an AudioRecorder with mocked I/O, manually set to recording state."""
    recorder = AudioRecorder(output_path=Path("/dev/null"), cfg=cfg)

    # Bypass start() — it opens real sounddevice/soundfile streams.
    # Manually replicate just the state changes needed for _callback_inner:
    recorder._recording = True
    recorder._paused = False
    # The write queue and buffer_lock are already initialised in __init__.
    # No writer thread needed — we're not writing to disk.
    return recorder


def _make_sys_capture(
    cfg: Config, sample_rate: int, channels: int
) -> SystemAudioCapture:
    """Build a SystemAudioCapture with mocked I/O at the given sample rate."""
    # SystemAudioCapture.__init__ calls sd.query_devices() — mock it.
    _mock_sd.query_devices.return_value = {
        "default_samplerate": float(sample_rate),
        "max_input_channels": channels,
    }
    capture = SystemAudioCapture(output_path=Path("/dev/null"), device=0)
    # Manually set recording state (same bypass as mic recorder)
    capture._recording = True
    capture._paused = False
    # Note: As of 2026-04-05 fix, FLAC files now contain pre-gain audio,
    # so replay signal levels match live capture exactly. Gain is only
    # applied to the transcription buffer, not to disk.
    return capture
