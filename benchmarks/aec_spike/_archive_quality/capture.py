"""The raw and VPIO capture backends and the `capture` subcommand that drives either."""

from __future__ import annotations

import argparse
import math
import queue
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np
from measure import (
    _WindowRms,
)
from vpio_capture_spike import (
    RAW_CHANNELS,
    RAW_DTYPE,
    RAW_SAMPLE_RATE,
    RAW_SUBTYPE,
    VPIO_TAP_BUFFER_SIZE,
    WRITE_QUEUE_MAXSIZE,
    WRITER_JOIN_TIMEOUT_S,
    RmsAccumulator,
    StreamHealth,
    _make_raw_callback,
    _make_vpio_tap,
    _setup_vpio,
    _suppress,
    _wav_writer_thread,
)

from .constants import LOG, EmptyCaptureError

if TYPE_CHECKING:
    import sounddevice as sd  # noqa: F401


def _validate_label(label: str) -> str | None:
    """Return an error message if *label* is unusable as a filename component, else None."""
    if not label or "/" in label or "\\" in label:
        return (
            f"--label must be a non-empty string with no path separators, got {label!r}"
        )
    return None


def _raw_format_str() -> str:
    return f"{RAW_SAMPLE_RATE}Hz/{RAW_CHANNELS}ch/{RAW_DTYPE}"


def _vpio_format_str(vpio_sr: int, vpio_ch: int) -> str:
    return f"{vpio_sr}Hz/1ch/FLOAT (from {vpio_ch}ch VPIO tap, channel 0 only)"


# ---------------------------------------------------------------------------
# RMS helper
# ---------------------------------------------------------------------------
def _rms_to_dbfs(rms: float) -> float:
    """Convert a linear (full-scale = 1.0) RMS value to dBFS.

    Returns -inf for a literal zero RMS (digital silence) rather than
    raising on log(0) -- printed as-is, still a valid number for the caller.
    """
    if rms <= 0.0:
        return float("-inf")
    return 20.0 * math.log10(rms)


# ---------------------------------------------------------------------------
# `capture` subcommand
# ---------------------------------------------------------------------------
def _capture_raw(
    wait_for_stop: Callable[[], None], out_path: Path
) -> tuple[float, float]:
    """Capture --vpio off: plain sounddevice.InputStream, 48k/1ch/int16.

    Mirrors vpio_capture_spike.py's raw stream config exactly (same as
    scarecrow/recorder.py's AudioRecorder) -- this IS the unprocessed
    reference capture the compare subcommand measures VPIO's processed
    capture against. Builds the InputStream inline (not via
    vpio_capture_spike._setup_raw_stream) the same way measure.py's
    cmd_ducking does, so a per-run resettable RMS accumulator (_WindowRms)
    can hook the same callback that already writes to disk.

    *wait_for_stop* decides how long to record: `cmd_capture` passes a fixed
    `time.sleep(duration)`; `cmd_session` passes an interactive "block until
    ENTER" helper. This is the shared capture body both subcommands call --
    only the stop signal differs (spec: factor the capture body into a
    helper both call, don't copy-paste).

    Returns (actual_elapsed_seconds, rms_dbfs).

    Raises:
        EmptyCaptureError: if zero frames were captured (e.g. an interactive
            stop fired before any audio arrived). The (empty) WAV is removed
            before raising so a retry doesn't leave stale evidence behind.
    """
    import sounddevice as sd

    write_queue: queue.Queue = queue.Queue(maxsize=WRITE_QUEUE_MAXSIZE)
    health = StreamHealth(name="raw")
    rms_acc = _WindowRms()

    base_cb = _make_raw_callback(write_queue, health)

    def cb(indata, frames, time_info, status) -> None:
        base_cb(indata, frames, time_info, status)
        rms_acc.accumulate(indata.reshape(-1))

    writer = threading.Thread(
        target=_wav_writer_thread,
        args=(write_queue, out_path, RAW_SAMPLE_RATE, RAW_CHANNELS, RAW_SUBTYPE, "raw"),
        name="archqual-raw-writer",
        daemon=True,
    )
    writer.start()

    stream = sd.InputStream(
        samplerate=RAW_SAMPLE_RATE,
        channels=RAW_CHANNELS,
        dtype=RAW_DTYPE,
        callback=cb,
    )
    LOG.info("raw capture started -> %s", out_path)
    t0 = time.monotonic()
    stream.start()
    try:
        wait_for_stop()
    finally:
        elapsed = time.monotonic() - t0
        with _suppress():
            stream.stop()
            stream.close()
        write_queue.put(None)
        writer.join(timeout=WRITER_JOIN_TIMEOUT_S)
        if writer.is_alive():
            LOG.error(
                "raw writer thread did not exit within %.1fs", WRITER_JOIN_TIMEOUT_S
            )

    rms = rms_acc.rms()
    if rms is None:
        out_path.unlink(missing_ok=True)
        raise EmptyCaptureError("raw capture produced zero audio frames")
    return elapsed, _rms_to_dbfs(rms)


def _capture_vpio(
    wait_for_stop: Callable[[], None], out_path: Path
) -> tuple[float, float, int, int]:
    """Capture --vpio on: _setup_vpio + tap, mono-ized to channel 0.

    Reuses _make_vpio_tap VERBATIM -- its CoreAudio floatChannelData pointer
    extraction (see that function's own footgun note about as_buffer(n)
    taking an element count, not a byte count) is already solved and
    verified there; this function does not touch that code path at all. A
    background drain thread (off the real-time CoreAudio tap thread) slices
    each (frames, n_channels) block down to channel 0 before handing it to
    the WAV writer -- see module docstring's channel-0 footgun.

    *wait_for_stop* -- see _capture_raw's docstring; same shared-body design.

    Returns (actual_elapsed_seconds, channel0_rms_dbfs, vpio_channel_count,
    vpio_sample_rate).

    Raises:
        EmptyCaptureError: if zero frames were captured on channel 0. The
            (empty) WAV is removed before raising.
    """
    engine, input_node, vpio_fmt, vpio_sr, vpio_ch = _setup_vpio(agc="on")

    tap_queue: queue.Queue = queue.Queue(maxsize=WRITE_QUEUE_MAXSIZE)
    mono_queue: queue.Queue = queue.Queue(maxsize=WRITE_QUEUE_MAXSIZE)
    health = StreamHealth(name="vpio")
    rms_acc = RmsAccumulator()

    tap = _make_vpio_tap(tap_queue, health, rms_acc)
    input_node.installTapOnBus_bufferSize_format_block_(
        0, VPIO_TAP_BUFFER_SIZE, vpio_fmt, tap
    )

    def _drain_channel0() -> None:
        """Slice each buffer to channel 0 only; forward to the WAV writer.

        Terminates on the None sentinel put into tap_queue during teardown
        below -- never guesses at "done" via a timeout, so no risk of
        dropping trailing audio during shutdown.
        """
        while True:
            item = tap_queue.get()
            if item is None:
                break
            mono_queue.put(np.ascontiguousarray(item[:, 0]))
        mono_queue.put(None)

    drain_thread = threading.Thread(
        target=_drain_channel0, name="archqual-vpio-drain", daemon=True
    )
    drain_thread.start()

    writer = threading.Thread(
        target=_wav_writer_thread,
        args=(mono_queue, out_path, vpio_sr, 1, "FLOAT", "vpio_mono"),
        name="archqual-vpio-writer",
        daemon=True,
    )
    writer.start()

    engine.prepare()
    ok, err = engine.startAndReturnError_(None)
    if not ok:
        with _suppress():
            input_node.removeTapOnBus_(0)
        tap_queue.put(None)
        drain_thread.join(timeout=WRITER_JOIN_TIMEOUT_S)
        writer.join(timeout=WRITER_JOIN_TIMEOUT_S)
        raise RuntimeError(f"engine.startAndReturnError_ failed: {err}")

    LOG.info(
        "VPIO capture started, tap format %dHz/%dch -> channel 0 only -> %s",
        vpio_sr,
        vpio_ch,
        out_path,
    )
    t0 = time.monotonic()
    try:
        wait_for_stop()
    finally:
        elapsed = time.monotonic() - t0
        with _suppress():
            input_node.removeTapOnBus_(0)
        with _suppress():
            engine.stop()
        # Explicit disable (not just engine.stop()) -- belt-and-suspenders:
        # `session` runs two rounds in ONE process, so leaving VPIO enabled
        # on the input node after round 2 would be a lingering global mic
        # side effect for anything else sharing the process/mic afterward.
        with _suppress():
            input_node.setVoiceProcessingEnabled_error_(False, None)
        tap_queue.put(None)  # unblocks _drain_channel0's get(); signals EOF
        drain_thread.join(timeout=WRITER_JOIN_TIMEOUT_S)
        writer.join(timeout=WRITER_JOIN_TIMEOUT_S)
        if writer.is_alive():
            LOG.error(
                "VPIO writer thread did not exit within %.1fs", WRITER_JOIN_TIMEOUT_S
            )

    rms_per_ch = rms_acc.rms_per_channel()
    if not rms_per_ch:
        out_path.unlink(missing_ok=True)
        raise EmptyCaptureError("VPIO capture produced zero audio frames")
    return elapsed, _rms_to_dbfs(rms_per_ch[0]), vpio_ch, vpio_sr


def cmd_capture(args: argparse.Namespace) -> int:
    label_err = _validate_label(args.label)
    if label_err:
        LOG.error(label_err)
        return 2

    args.evidence_dir.mkdir(parents=True, exist_ok=True)
    out_path = args.evidence_dir / f"archqual_{args.label}_{args.vpio}.wav"

    LOG.info("=== archive-quality capture ===")
    LOG.info(
        "vpio=%s duration=%.0fs label=%s evidence_dir=%s (gitignored -- CR-1)",
        args.vpio,
        args.duration,
        args.label,
        args.evidence_dir,
    )
    LOG.warning(
        "FOOTGUN reminder: this run captures ONLY vpio=%s. VPIO processes "
        "the shared mic globally -- run the other side as a SEPARATE "
        "process, never concurrently with this one.",
        args.vpio,
    )

    def wait_for_stop() -> None:
        time.sleep(args.duration)

    try:
        if args.vpio == "off":
            elapsed, rms_dbfs = _capture_raw(wait_for_stop, out_path)
            fmt = _raw_format_str()
        else:
            elapsed, rms_dbfs, vpio_ch, vpio_sr = _capture_vpio(wait_for_stop, out_path)
            fmt = _vpio_format_str(vpio_sr, vpio_ch)
    except EmptyCaptureError as exc:
        LOG.error("%s -- no evidence written", exc)
        return 1

    LOG.info("=== capture complete ===")
    LOG.info("duration=%.2fs format=%s rms_dbfs=%.2f", elapsed, fmt, rms_dbfs)
    LOG.info("evidence written: %s", out_path)
    return 0
