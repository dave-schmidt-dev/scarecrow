"""
Open the aggregate as a sounddevice InputStream and capture a fixed duration; shared by
all three run_* subcommands.
"""

from __future__ import annotations

import time

import numpy as np

from .constants import LOG, TARGET_SAMPLE_RATE
from .handle import MicTapHandle

# ---------------------------------------------------------------------------
# Capture
# ---------------------------------------------------------------------------


def _capture(handle: MicTapHandle, duration_s: float) -> tuple[np.ndarray, float, int]:
    """Open the aggregate as a sounddevice InputStream and capture `duration_s` seconds.

    Args:
        handle: an active mic+tap aggregate handle.
        duration_s: how long to capture, in wall-clock seconds.

    Returns:
        `(audio, elapsed_s, max_input_channels)` where `audio` is
        `[frames, channels]` float32 and `elapsed_s` is the actual
        wall-clock time the stream was open -- used, together with
        `audio.shape[0]`, to compute the ACTUAL delivered sample rate
        (frames / elapsed_s), independent of whatever rate the device
        claims to be running at (see module docstring's known hazard).
    """
    import sounddevice as sd

    info = sd.query_devices(handle.device_index)
    max_channels = int(info["max_input_channels"])
    blocks: list[np.ndarray] = []

    def _callback(
        indata: np.ndarray, frames: int, time_info: object, status: object
    ) -> None:
        if status:
            LOG.warning("stream status: %s", status)
        blocks.append(indata.copy())

    with sd.InputStream(
        device=handle.device_index,
        samplerate=TARGET_SAMPLE_RATE,
        channels=max_channels,
        dtype="float32",
        blocksize=0,
        callback=_callback,
    ):
        start = time.monotonic()
        time.sleep(duration_s)
        elapsed = time.monotonic() - start

    if not blocks:
        return np.zeros((0, max_channels), dtype=np.float32), elapsed, max_channels
    audio = np.concatenate(blocks, axis=0)
    return audio, elapsed, max_channels
