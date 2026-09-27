"""
Task 1.2 ducking (K-1) protocol driver: cyclic playback against live VolumeScalar +
windowed-RMS measurement.
"""

from __future__ import annotations

import argparse
import math
import queue
import subprocess
import threading
import time
from typing import TYPE_CHECKING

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

from .audio_utils import _start_playback, _stop_playback, _WindowRms
from .constants import DUCKING_PASS_DELTA_DB, LOG, VOLUME_SCALAR_STABLE_EPS
from .coreaudio import read_input_volume_scalar

if TYPE_CHECKING:
    import sounddevice as sd  # noqa: F401


# ---------------------------------------------------------------------------
# `ducking` subcommand (Task 1.2 / K-1)
# ---------------------------------------------------------------------------
def cmd_ducking(args: argparse.Namespace) -> int:
    if not args.no_playback:
        if args.audio is None:
            LOG.error("--audio is required unless --no-playback is set")
            return 2
        if not args.audio.exists():
            LOG.error("--audio file not found: %s", args.audio)
            return 2

    run_id = time.strftime("run_%Y%m%d_%H%M%S")
    run_dir = args.evidence_dir / f"ducking_{run_id}"
    run_dir.mkdir(parents=True, exist_ok=True)
    raw_wav_path = run_dir / "raw_archive.wav"

    LOG.info("=== Ducking measurement (Task 1.2 / K-1) ===")
    LOG.info(
        "window=%.1fs cycles=%d playback=%s evidence_dir=%s (gitignored -- CR-1)",
        args.window,
        args.cycles,
        "OFF (--no-playback)" if args.no_playback else args.audio,
        run_dir,
    )

    import sounddevice as sd  # first hardware/TCC touch below

    # --- raw mic: continuous capture across the whole run. Uses the raw-
    # config constants + StreamHealth + _wav_writer_thread from the harness,
    # but wraps (rather than calls verbatim) _make_raw_callback / mirrors
    # _setup_raw_stream's body: we need a per-window RESETTABLE RMS, and the
    # harness's raw callback/setup pair has no hook for that (only the VPIO
    # tap accumulates RMS in the harness). Deliberate deviation, noted here
    # per the reuse-first instruction.
    raw_write_queue: queue.Queue = queue.Queue(maxsize=WRITE_QUEUE_MAXSIZE)
    raw_health = StreamHealth(name="raw")
    window_rms = _WindowRms()
    raw_writer = threading.Thread(
        target=_wav_writer_thread,
        args=(
            raw_write_queue,
            raw_wav_path,
            RAW_SAMPLE_RATE,
            RAW_CHANNELS,
            RAW_SUBTYPE,
            "raw",
        ),
        name="raw-wav-writer",
        daemon=True,
    )
    raw_writer.start()

    base_raw_cb = _make_raw_callback(raw_write_queue, raw_health)

    def raw_cb(indata, frames, time_info, status) -> None:
        base_raw_cb(indata, frames, time_info, status)
        window_rms.accumulate(indata.reshape(-1))

    raw_stream = sd.InputStream(
        samplerate=RAW_SAMPLE_RATE,
        channels=RAW_CHANNELS,
        dtype=RAW_DTYPE,
        callback=raw_cb,
    )
    raw_stream.start()
    LOG.info(
        "raw mic capture started (continuous; %d Hz, %d ch, %s -- mirrors recorder.py)",
        RAW_SAMPLE_RATE,
        RAW_CHANNELS,
        RAW_DTYPE,
    )

    # --- VPIO engine: built + tap installed ONCE; only start()/stop() toggles
    # per window (avoids repeated mic-access/TCC churn from tearing the whole
    # engine down and rebuilding it every window). The tap's audio itself is
    # not needed for K-1 (that's Task 1.3's concern) -- a background thread
    # drains and discards it so the bounded write_queue never fills and spams
    # "queue full" status events.
    engine, input_node, vpio_fmt, _vpio_sr, _vpio_ch = _setup_vpio(agc="on")
    vpio_write_queue: queue.Queue = queue.Queue(maxsize=WRITE_QUEUE_MAXSIZE)
    vpio_health = StreamHealth(name="vpio")
    vpio_rms_acc = RmsAccumulator()
    tap = _make_vpio_tap(vpio_write_queue, vpio_health, vpio_rms_acc)
    input_node.installTapOnBus_bufferSize_format_block_(
        0, VPIO_TAP_BUFFER_SIZE, vpio_fmt, tap
    )
    engine.prepare()

    drain_stop = threading.Event()

    def _drain_vpio_loop() -> None:
        while not drain_stop.is_set():
            try:
                vpio_write_queue.get(timeout=0.5)
            except queue.Empty:
                continue

    drain_thread = threading.Thread(
        target=_drain_vpio_loop, name="vpio-queue-drain", daemon=True
    )
    drain_thread.start()

    playback_proc: subprocess.Popen | None = None
    if not args.no_playback:
        playback_proc = _start_playback(args.audio)

    volume_readings: list[float] = []

    def _snapshot_volume(tag: str) -> None:
        vol = read_input_volume_scalar()
        if vol is not None:
            volume_readings.append(vol)
        LOG.info(
            "VolumeScalar[%s] = %s",
            tag,
            f"{vol:.4f}" if vol is not None else "unavailable",
        )

    on_rms: list[float] = []
    off_rms: list[float] = []
    total_windows = args.cycles * 2
    window_idx = 0
    playback_exit_warned = False

    try:
        for _cycle in range(args.cycles):
            for phase in ("on", "off"):
                window_idx += 1
                _snapshot_volume(f"w{window_idx}-{phase}-before")

                if phase == "on":
                    if not engine.isRunning():
                        ok, err = engine.startAndReturnError_(None)
                        if not ok:
                            LOG.error("engine.startAndReturnError_ failed: %s", err)
                            return 1
                    LOG.info(
                        "[window %d/%d] VPIO ON  (%.1fs)",
                        window_idx,
                        total_windows,
                        args.window,
                    )
                else:
                    if engine.isRunning():
                        engine.stop()
                    LOG.info(
                        "[window %d/%d] VPIO OFF (%.1fs)",
                        window_idx,
                        total_windows,
                        args.window,
                    )

                if (
                    playback_proc is not None
                    and playback_proc.poll() is not None
                    and not playback_exit_warned
                ):
                    LOG.warning(
                        "afplay exited early -- remaining windows have no far-end "
                        "audio to duck (playback file shorter than the full run)"
                    )
                    playback_exit_warned = True

                _snapshot_volume(f"w{window_idx}-{phase}-during")
                window_rms.reset()
                time.sleep(args.window)
                rms = window_rms.rms()
                _snapshot_volume(f"w{window_idx}-{phase}-after")

                if rms is None:
                    LOG.warning(
                        "[window %d] no raw-mic samples captured this window",
                        window_idx,
                    )
                else:
                    LOG.info(
                        "[window %d] raw-mic RMS (%s) = %.6f", window_idx, phase, rms
                    )
                    (on_rms if phase == "on" else off_rms).append(rms)
    finally:
        LOG.info("stopping streams...")
        with _suppress():
            input_node.removeTapOnBus_(0)
        with _suppress():
            engine.stop()
        with _suppress():
            raw_stream.stop()
            raw_stream.close()
        drain_stop.set()
        drain_thread.join(timeout=WRITER_JOIN_TIMEOUT_S)
        raw_write_queue.put(None)
        raw_writer.join(timeout=WRITER_JOIN_TIMEOUT_S)
        if raw_writer.is_alive():
            LOG.error(
                "raw writer thread did not exit within %.1fs", WRITER_JOIN_TIMEOUT_S
            )
        _stop_playback(playback_proc)

    # --- K-1 metric ---
    LOG.info("=== K-1 ducking result ===")
    if not on_rms or not off_rms:
        LOG.error(
            "insufficient data to compute a delta -- on=%d off=%d windows measured",
            len(on_rms),
            len(off_rms),
        )
        return 1

    mean_on = sum(on_rms) / len(on_rms)
    mean_off = sum(off_rms) / len(off_rms)
    LOG.info(
        "mean raw-mic RMS: VPIO-on=%.6f (n=%d)  VPIO-off=%.6f (n=%d)",
        mean_on,
        len(on_rms),
        mean_off,
        len(off_rms),
    )

    delta_db: float | None
    if mean_on > 0 and mean_off > 0:
        delta_db = 20.0 * math.log10(mean_on / mean_off)
        LOG.info("sustained RMS delta (VPIO-on vs VPIO-off): %+.2f dB", delta_db)
    else:
        delta_db = None
        LOG.warning(
            "delta undefined -- one side has zero RMS (silent room / no capture)"
        )

    if not volume_readings:
        volume_stable: bool | None = None
        LOG.info("VolumeScalar across run: unavailable -- CR-10 de-confounding skipped")
    else:
        spread = max(volume_readings) - min(volume_readings)
        volume_stable = spread <= VOLUME_SCALAR_STABLE_EPS
        LOG.info(
            "VolumeScalar across run: %s (range %.4f-%.4f)",
            "stable" if volume_stable else "SHIFTED",
            min(volume_readings),
            max(volume_readings),
        )

    clean = (
        delta_db is not None
        and abs(delta_db) < DUCKING_PASS_DELTA_DB
        and volume_stable is not False
    )
    if clean:
        LOG.info(
            "PASS-hint: |delta| < %.1f dB and VolumeScalar %s -> likely clean. "
            "Listen-back is the CO-PRIMARY check (CR-10) and is NOT automated -- "
            "confirm by ear before calling K-1 PASS.",
            DUCKING_PASS_DELTA_DB,
            "stable" if volume_stable else "unavailable",
        )
    else:
        LOG.info(
            "PASS-hint: delta and/or VolumeScalar suggest possible ducking -- "
            "investigate. Listen-back (co-primary, CR-10) is NOT automated "
            "regardless of this hint -- confirm by ear either way."
        )

    LOG.info("evidence written: %s", raw_wav_path)
    return 0
