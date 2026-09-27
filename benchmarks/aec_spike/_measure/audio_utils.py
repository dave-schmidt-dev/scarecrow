"""
Shared audio-file/harness building blocks reused by aec3_ceiling.py, archive_quality.py,
and mic_tap_aggregate.py: windowed RMS, playback start/stop, linear resample, mono-16k
loading, and deferred Transcriber construction.
"""

from __future__ import annotations

import math
import subprocess
import threading
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

from .constants import LOG

if TYPE_CHECKING:
    import soundfile as sf  # noqa: F401

    from scarecrow.transcriber import Transcriber


# ---------------------------------------------------------------------------
# Per-window resettable RMS (distinct from the harness's RmsAccumulator,
# which is a single running average across an entire capture -- ducking
# needs a fresh RMS per alternating VPIO-on/VPIO-off window)
# ---------------------------------------------------------------------------
class _WindowRms:
    """Resettable RMS accumulator for raw int16 mono blocks."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sum_sq = 0.0
        self._count = 0

    def accumulate(self, block: np.ndarray) -> None:
        """`block` is 1-D int16 samples (raw mono capture)."""
        norm = block.astype(np.float64) / 32768.0
        sq = float(np.sum(np.square(norm)))
        with self._lock:
            self._sum_sq += sq
            self._count += block.shape[0]

    def reset(self) -> None:
        with self._lock:
            self._sum_sq = 0.0
            self._count = 0

    def rms(self) -> float | None:
        with self._lock:
            if self._count == 0:
                return None
            return math.sqrt(self._sum_sq / self._count)


# ---------------------------------------------------------------------------
# Playback (shared by both subcommands)
# ---------------------------------------------------------------------------
def _start_playback(audio: Path) -> subprocess.Popen:
    """Fire-and-forget afplay to the DEFAULT OUTPUT device (see module footgun note)."""
    LOG.info("starting playback: afplay %s (background, -> default output)", audio)
    try:
        return subprocess.Popen(
            ["afplay", str(audio)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
    except FileNotFoundError as exc:
        raise RuntimeError(
            "afplay not found -- expected on macOS; environment problem"
        ) from exc


def _stop_playback(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        proc.kill()


# ---------------------------------------------------------------------------
# STT plumbing (bleed subcommand only) -- all scarecrow imports deferred
# ---------------------------------------------------------------------------
def _resample_linear(audio: np.ndarray, src_sr: int, dst_sr: int) -> np.ndarray:
    """Linear-interp resample.

    Mirrors scarecrow/recorder.py's AudioRecorder._finalize_audio EXACTLY
    (same algorithm) -- the STT daemon expects audio actually AT
    cfg.SAMPLE_RATE, not merely labeled with that rate, so this has to match
    production's own resampling, not just be "a" resampler.
    """
    if src_sr == dst_sr:
        return audio.astype(np.float32, copy=False)
    duration = len(audio) / src_sr
    new_length = int(duration * dst_sr)
    old_times = np.linspace(0, duration, num=len(audio), endpoint=False)
    new_times = np.linspace(0, duration, num=new_length, endpoint=False)
    return np.interp(new_times, old_times, audio).astype(np.float32)


def _load_mono_16k(path: Path, *, channel: int | None) -> tuple[np.ndarray, int]:
    """Read *path*, downmix/select a channel, resample to the STT rate.

    channel=None downmixes by averaging all channels (used for the sys-audio
    fixture FLAC, which is plain stereo). channel=<int> selects one channel
    only (used for the VPIO capture -- see module docstring's PM-9 footgun:
    channel-duplication is not yet verified, so this picks channel 0 rather
    than assume duplicates and average).
    """
    import soundfile as sf

    from scarecrow.config import config as _cfg

    data, sr = sf.read(str(path), dtype="float32", always_2d=True)
    mono = data[:, channel] if channel is not None else data.mean(axis=1)
    return _resample_linear(mono, sr, _cfg.SAMPLE_RATE), _cfg.SAMPLE_RATE


def _build_transcriber() -> Transcriber:
    """Deferred import + construction -- keeps --help fast and daemon-independent."""
    from scarecrow.transcriber import Transcriber

    transcriber = Transcriber()
    transcriber.prepare()
    return transcriber
