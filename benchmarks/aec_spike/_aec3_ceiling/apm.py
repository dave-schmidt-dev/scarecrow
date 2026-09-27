"""
WebRTC AEC3 (AudioProcessingModule) frame processing, evidence WAV writing, and chunked
STT transcription.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

from .constants import FRAME_MS, FRAME_SAMPLES, LOG

if TYPE_CHECKING:
    import soundfile as sf  # noqa: F401
    from livekit import rtc  # noqa: F401

    from scarecrow.transcriber import Transcriber


# ---------------------------------------------------------------------------
# AEC3 processing
# ---------------------------------------------------------------------------
def _run_apm(mic: np.ndarray, sys_ref: np.ndarray, sr: int) -> np.ndarray:
    """Frame-by-frame (10ms) AEC3 cleaning. mic/sys_ref: float32 [-1,1], equal length.

    Returns cleaned mic, float32 [-1,1], length = whole number of 10ms
    frames (any trailing partial frame is dropped -- see module docstring's
    SIGABRT footgun: NEVER feed this a non-exact-10ms-multiple frame).
    """
    from livekit import rtc

    if sr * int(FRAME_MS) % 1000 != 0:
        raise ValueError(
            f"sample rate {sr} does not divide evenly into {FRAME_MS}ms frames -- "
            "refuse to risk an APM SIGABRT (see module docstring)"
        )

    n_frames = min(len(mic), len(sys_ref)) // FRAME_SAMPLES
    usable = n_frames * FRAME_SAMPLES
    dropped = min(len(mic), len(sys_ref)) - usable
    if dropped:
        # DEBUG, not INFO -- the drift sweep calls this dozens of times per
        # run and this line would otherwise dominate the log.
        LOG.debug(
            "trimming %d trailing sample(s) (%.1f ms) -- not a whole 10ms frame",
            dropped,
            1000.0 * dropped / sr,
        )

    mic_i16 = np.clip(mic[:usable] * 32767.0, -32768, 32767).astype(np.int16)
    sys_i16 = np.clip(sys_ref[:usable] * 32767.0, -32768, 32767).astype(np.int16)

    apm = rtc.AudioProcessingModule(echo_cancellation=True)
    # Alignment already done at the array level (see _align_tracks) -- 0 is
    # correct here, not a placeholder. Still required: "must be called if
    # and only if echo processing is enabled" (AudioProcessingModule docs).
    apm.set_stream_delay_ms(0)

    cleaned = np.zeros(usable, dtype=np.int16)
    for i in range(n_frames):
        s = i * FRAME_SAMPLES
        e = s + FRAME_SAMPLES
        far_frame = rtc.AudioFrame(sys_i16[s:e].tobytes(), sr, 1, FRAME_SAMPLES)
        near_frame = rtc.AudioFrame(mic_i16[s:e].tobytes(), sr, 1, FRAME_SAMPLES)
        apm.process_reverse_stream(far_frame)
        apm.process_stream(near_frame)
        cleaned[s:e] = np.frombuffer(near_frame.data, dtype=np.int16)

    return cleaned.astype(np.float32) / 32768.0


def _write_evidence_wav(path: Path, audio: np.ndarray, sr: int) -> None:
    import soundfile as sf

    path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(path), audio, sr, subtype="PCM_16")


# ---------------------------------------------------------------------------
# Measurement: chunked transcription + bleed classification (CR-1: counts only)
# ---------------------------------------------------------------------------
def _transcribe_chunks(
    transcriber: Transcriber, audio: np.ndarray, sr: int, chunk_seconds: float
) -> tuple[list[tuple[float, str]], int, int]:
    """Chunk-transcribe *audio*. Returns ([(start_s, text) for non-empty chunks], total, errors).

    CR-1: the returned text is for IN-PROCESS classification only (bleed vs
    near-end matching, word counts) -- callers must never print/log it.
    Same chunking shape as measure.py's _count_bleed_lines, extended to
    keep the (timestamp, text) pairs a classifier needs instead of just a
    count.
    """
    chunk_frames = max(1, int(chunk_seconds * sr))
    out: list[tuple[float, str]] = []
    total = 0
    errors = 0
    for start in range(0, len(audio), chunk_frames):
        chunk = audio[start : start + chunk_frames]
        if len(chunk) == 0:
            continue
        total += 1
        elapsed_s = start / sr
        text = transcriber.transcribe_batch(
            chunk, int(elapsed_s), source="mic", emit_callback=False
        )
        if text is None:
            errors += 1
            LOG.warning(
                "chunk @%.1fs: transcription failed after retries (daemon error)",
                elapsed_s,
            )
        elif text.strip():
            out.append((elapsed_s, text.strip()))
    return out, total, errors
