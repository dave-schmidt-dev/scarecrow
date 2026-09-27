"""
Task 1.3 bleed (K-3) protocol: STT line counting and the two bleed subcommand drivers
(single-file transcribe, full playback+record+transcribe run).
"""

from __future__ import annotations

import argparse
import queue
import threading
import time
from typing import TYPE_CHECKING

import numpy as np
from vpio_capture_spike import (
    VPIO_TAP_BUFFER_SIZE,
    WRITE_QUEUE_MAXSIZE,
    WRITER_JOIN_TIMEOUT_S,
    RmsAccumulator,
    StreamHealth,
    _make_vpio_tap,
    _setup_vpio,
    _suppress,
    _wav_writer_thread,
)

from .audio_utils import (
    _build_transcriber,
    _load_mono_16k,
    _start_playback,
    _stop_playback,
)
from .constants import LOG

if TYPE_CHECKING:
    from scarecrow.transcriber import Transcriber


def _count_bleed_lines(
    transcriber: Transcriber, audio_16k: np.ndarray, sr: int, chunk_seconds: float
) -> tuple[int, int, int]:
    """Chunk audio into chunk_seconds windows, transcribe each, count non-empty lines.

    Returns (nonempty_count, total_chunks, error_count). CR-1: never logs or
    returns transcript text -- counts only.
    """
    chunk_frames = max(1, int(chunk_seconds * sr))
    nonempty = 0
    errors = 0
    total = 0
    for start in range(0, len(audio_16k), chunk_frames):
        chunk = audio_16k[start : start + chunk_frames]
        if len(chunk) == 0:
            continue
        total += 1
        elapsed = int(start / sr)
        text = transcriber.transcribe_batch(
            chunk, elapsed, source="mic", emit_callback=False
        )
        if text is None:
            errors += 1
            LOG.warning(
                "chunk @%ds: transcription failed after retries (daemon error)", elapsed
            )
        elif text.strip():
            nonempty += 1
    return nonempty, total, errors


# ---------------------------------------------------------------------------
# `bleed` subcommand (Task 1.3 / K-3)
# ---------------------------------------------------------------------------
def cmd_bleed(args: argparse.Namespace) -> int:
    if args.transcribe_file is not None:
        return _bleed_transcribe_file(args)
    return _bleed_full_run(args)


def _bleed_transcribe_file(args: argparse.Namespace) -> int:
    """Offline verification path: transcribe a given file directly. No playback, no capture."""
    LOG.info("=== bleed: offline transcribe-file verification (STT plumbing only) ===")
    path = args.transcribe_file
    if not path.exists():
        LOG.error("--transcribe-file not found: %s", path)
        return 2

    audio_16k, sr = _load_mono_16k(path, channel=None)
    LOG.info(
        "loaded %s -- %.1fs @ %dHz after downmix+resample",
        path,
        len(audio_16k) / sr,
        sr,
    )
    transcriber = _build_transcriber()
    nonempty, total, errors = _count_bleed_lines(
        transcriber, audio_16k, sr, args.chunk_seconds
    )
    LOG.info(
        "non_empty_lines=%d (of %d chunks @ %.1fs, %d transcription error(s))",
        nonempty,
        total,
        args.chunk_seconds,
        errors,
    )
    return 0


def _bleed_full_run(args: argparse.Namespace) -> int:
    if args.audio is None:
        LOG.error("--audio is required for a full bleed run (or use --transcribe-file)")
        return 2
    if not args.audio.exists():
        LOG.error("--audio file not found: %s", args.audio)
        return 2

    run_id = time.strftime("run_%Y%m%d_%H%M%S")
    run_dir = args.evidence_dir / f"bleed_{run_id}"
    run_dir.mkdir(parents=True, exist_ok=True)
    vpio_wav_path = run_dir / "vpio_processed.wav"

    LOG.info("=== Bleed measurement (Task 1.3 / K-3) ===")
    LOG.info(
        "audio=%s duration=%.0fs evidence_dir=%s (gitignored -- CR-1)",
        args.audio,
        args.duration,
        run_dir,
    )

    # --- VPIO (processed) stream setup -- mirrors vpio_capture_spike.py's
    # main() exactly (same tap/writer/RMS shape); bleed only needs the VPIO
    # stream, not the raw coexistence probe (that's Task 1.1's concern).
    engine, input_node, vpio_fmt, vpio_sr, vpio_ch = _setup_vpio(agc="on")
    vpio_write_queue: queue.Queue = queue.Queue(maxsize=WRITE_QUEUE_MAXSIZE)
    vpio_health = StreamHealth(name="vpio")
    rms_acc = RmsAccumulator()
    vpio_writer = threading.Thread(
        target=_wav_writer_thread,
        args=(vpio_write_queue, vpio_wav_path, vpio_sr, vpio_ch, "FLOAT", "vpio"),
        name="vpio-wav-writer",
        daemon=True,
    )
    vpio_writer.start()
    tap = _make_vpio_tap(vpio_write_queue, vpio_health, rms_acc)
    input_node.installTapOnBus_bufferSize_format_block_(
        0, VPIO_TAP_BUFFER_SIZE, vpio_fmt, tap
    )
    engine.prepare()
    ok, err = engine.startAndReturnError_(None)
    if not ok:
        LOG.error("engine.startAndReturnError_ failed: %s", err)
        with _suppress():
            input_node.removeTapOnBus_(0)
        vpio_write_queue.put(None)
        vpio_writer.join(timeout=WRITER_JOIN_TIMEOUT_S)
        return 1
    LOG.info("VPIO AVAudioEngine started -- capturing for %.0fs", args.duration)

    playback_proc = _start_playback(args.audio)

    try:
        time.sleep(args.duration)
        if playback_proc.poll() is not None:
            LOG.warning(
                "afplay exited before capture finished (audio shorter than --duration?)"
            )
    finally:
        LOG.info("stopping streams...")
        with _suppress():
            input_node.removeTapOnBus_(0)
        with _suppress():
            engine.stop()
        vpio_write_queue.put(None)
        vpio_writer.join(timeout=WRITER_JOIN_TIMEOUT_S)
        if vpio_writer.is_alive():
            LOG.error(
                "VPIO writer thread did not exit within %.1fs", WRITER_JOIN_TIMEOUT_S
            )
        _stop_playback(playback_proc)

    LOG.info("evidence written: %s", vpio_wav_path)

    # channel 0 -- see module docstring's PM-9 footgun note.
    audio_16k, sr = _load_mono_16k(vpio_wav_path, channel=0)
    transcriber = _build_transcriber()
    nonempty, total, errors = _count_bleed_lines(
        transcriber, audio_16k, sr, args.chunk_seconds
    )

    LOG.info("=== K-3 bleed result ===")
    LOG.info(
        "non-empty transcript lines: %d (of %d chunks @ %.1fs, %d transcription error(s))",
        nonempty,
        total,
        args.chunk_seconds,
        errors,
    )
    if nonempty == 0:
        LOG.info(
            "PASS-hint: 0 non-empty lines during sys-only playback -> clean "
            "(K-3 likely satisfied)."
        )
    else:
        LOG.info(
            "PASS-hint: %d non-empty line(s) -> bleed present, K-3 likely "
            "failing (investigate; owner call).",
            nonempty,
        )
    return 0
