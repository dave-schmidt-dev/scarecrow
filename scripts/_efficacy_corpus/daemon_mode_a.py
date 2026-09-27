"""Mode (a): ungated raw-propensity baseline against the resident speech daemon."""

from __future__ import annotations

import time
from pathlib import Path

import numpy as np
from corpus_replay import CorpusReplayMic

from .constants_models import (
    _BUSY_MAX_RETRIES,
    _BUSY_RETRY_DELAY_SECONDS,
    _STT_TIMEOUT_SECONDS,
    EXPECTED_SILENCE,
    BufferResult,
    ClipResult,
)
from .corpus_loading import _read_wav_float32


def _check_daemon_ready(cfg) -> None:
    """Fail fast with a clear message if the speech daemon is unreachable.

    A real (tiny) inference through ``stt_pcm``, mirroring
    ``scarecrow.transcriber.Transcriber.preload_batch_model`` -- a bare
    liveness probe would miss a broker that answers but has a broken model.

    Raises:
        SystemExit: the daemon is unreachable (``DaemonUnavailable``).
    """
    from speech_stack import client

    try:
        client.stt_pcm(
            np.zeros(cfg.SAMPLE_RATE, dtype=np.float32),
            sample_rate=cfg.SAMPLE_RATE,
            model=cfg.PARAKEET_MODEL,
        )
    except client.DaemonUnavailable as exc:
        print(
            f"ERROR: speech daemon is not available ({exc}). Mode (a) requires "
            "the resident daemon (see speech-stack's README / "
            "`make install-daemon`) -- it uses the exact same STT route the "
            "live pipeline uses, not an in-process model load."
        )
        raise SystemExit(1) from None


def _decode_buffer(audio: np.ndarray, cfg) -> tuple[str, bool]:
    """Decode one drained buffer via the daemon.

    Retries a handful of times on ``Busy`` (transient backpressure, not a
    transcription failure) before giving up on this one buffer. Any other
    daemon exception (``DaemonUnavailable`` mid-run, ``Timeout``,
    ``ConnectionLost``, ``WorkerError``, ``GpuAborted``/``GpuSegfault``,
    ``ProtocolMismatch``) aborts the whole run loudly -- a silently skipped
    buffer would understate the hallucination count mode (a) exists to
    measure.

    Returns:
        ``(text, skipped)`` -- ``skipped`` is True iff every Busy retry was
        exhausted; ``text`` is ``""`` in that case.
    """
    from speech_stack import client

    for attempt in range(_BUSY_MAX_RETRIES + 1):
        try:
            output = client.stt_pcm(
                audio,
                sample_rate=cfg.SAMPLE_RATE,
                model=cfg.PARAKEET_MODEL,
                timeout=_STT_TIMEOUT_SECONDS,
            )
            return (
                output.get("text", "") if isinstance(output, dict) else str(output)
            ), False
        except client.Busy:
            if attempt == _BUSY_MAX_RETRIES:
                print(
                    f"    WARNING: daemon busy after {_BUSY_MAX_RETRIES} "
                    "retries -- skipping this buffer"
                )
                return "", True
            time.sleep(_BUSY_RETRY_DELAY_SECONDS)
        except client.DaemonUnavailable as exc:
            print(f"ERROR: speech daemon became unavailable mid-run: {exc}")
            raise SystemExit(1) from None
        except Exception as exc:
            print(f"ERROR: daemon decode failed ({type(exc).__name__}: {exc})")
            raise SystemExit(1) from None
    # Unreachable -- the loop above always returns or raises.
    raise AssertionError("unreachable")


def _run_mode_a(
    corpus_dir: Path,
    resolved_labels: dict[str, str],
    cfg,
    *,
    verbose: bool,
) -> list[ClipResult]:
    """Mode (a): ungated raw-propensity baseline (Task C.1). See module docstring."""
    results: list[ClipResult] = []
    for filename in sorted(resolved_labels):
        label = resolved_labels[filename]
        clip_path = corpus_dir / filename
        audio, sample_rate = _read_wav_float32(clip_path)
        duration_seconds = len(audio) / sample_rate if sample_rate else 0.0

        print(f"{filename}: label={label} duration={duration_seconds:.2f}s")

        mic = CorpusReplayMic(clip_path, cfg=cfg)
        clip_result = ClipResult(
            filename=filename, label=label, duration_seconds=duration_seconds
        )
        for i, (buf_audio, _chunk_energies) in enumerate(mic.iter_drained_buffers()):
            buf_duration = len(buf_audio) / cfg.SAMPLE_RATE
            text, skipped = _decode_buffer(buf_audio, cfg)
            buf_result = BufferResult(
                index=i, duration_seconds=buf_duration, text=text, skipped=skipped
            )
            clip_result.buffers.append(buf_result)

            preview = (
                text if verbose else (text[:80] + ("..." if len(text) > 80 else ""))
            )
            status = (
                "SKIPPED"
                if skipped
                else (
                    "HALLUCINATION"
                    if buf_result.non_empty and label == EXPECTED_SILENCE
                    else "ok"
                )
            )
            print(
                f"  buf[{i}] dur={buf_duration:.2f}s non_empty={buf_result.non_empty} "
                f"status={status} text={preview!r}"
            )

        results.append(clip_result)
        skipped_suffix = (
            f", {clip_result.skipped_buffer_count} skipped"
            if clip_result.skipped_buffer_count
            else ""
        )
        print(
            f"  -> {clip_result.drained_buffer_count} drained buffers, "
            f"{clip_result.non_empty_buffer_count} non-empty, "
            f"{clip_result.hallucinated_buffer_count} hallucination fragments"
            f"{skipped_suffix}"
        )
        print()

    return results
