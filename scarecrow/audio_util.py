"""Shared audio finalize helpers.

Extracted from ``AudioRecorder._finalize_audio`` (PM-5) so the signal-level
AEC capture path (``scarecrow/aec_capture.py``, Stage C) can reuse the same
resample logic without depending on ``AudioRecorder``. The two callers differ
only in their input sample format:

- ``AudioRecorder`` buffers raw ``int16`` PortAudio callback data, so its
  chunks need the ``÷32768`` normalization to float32 before resampling.
- The AEC tap path buffers already-float32 cleaned audio (AEC3's
  ``AudioProcessingModule`` output), so it must pass through unscaled —
  applying ``÷32768`` to float32 samples already in ``[-1, 1]`` would nearly
  silence the signal.

``input_format`` makes that distinction explicit at the call site instead of
relying on callers to remember which dtype convention applies.
"""

from __future__ import annotations

import numpy as np


def finalize_audio(
    chunks: list[np.ndarray],
    src_sr: int,
    dst_sr: int,
    *,
    input_format: str,
) -> np.ndarray:
    """Concatenate buffered audio chunks into one float32 array at ``dst_sr``.

    Args:
        chunks: Audio chunks accumulated since the last drain, in
            chronological order.
        src_sr: Sample rate the chunks were captured at.
        dst_sr: Target sample rate (STT rate). When equal to ``src_sr``, no
            resampling is performed.
        input_format: ``"int16"`` for raw PortAudio callback data (scaled by
            ``÷32768`` to reach float32 ``[-1, 1]`` — what ``AudioRecorder``
            buffers), or ``"float32"`` for data already normalized to
            ``[-1, 1]`` (passthrough, no scaling — what the AEC tap path
            buffers after AEC3 processing).

    Returns:
        A 1-D float32 array, normalized to ``[-1, 1]``, resampled to
        ``dst_sr`` via linear interpolation.

    Raises:
        ValueError: if ``input_format`` is not ``"int16"`` or ``"float32"``.
    """
    if input_format not in ("int16", "float32"):
        raise ValueError(
            f"input_format must be 'int16' or 'float32', got {input_format!r}"
        )

    combined = np.concatenate(chunks, axis=0).squeeze()
    if input_format == "int16":
        audio = combined.astype(np.float32) / 32768.0
    else:
        audio = combined.astype(np.float32)

    if src_sr != dst_sr:
        duration = len(audio) / src_sr
        new_length = int(duration * dst_sr)
        old_times = np.linspace(0, duration, num=len(audio), endpoint=False)
        new_times = np.linspace(0, duration, num=new_length, endpoint=False)
        audio = np.interp(new_times, old_times, audio).astype(np.float32)

    return audio
