#!/usr/bin/env python3
"""AEC spike measurement runner -- Tasks 1.2 (ducking/K-1) and 1.3 (bleed/K-3).

THROWAWAY SPIKE. Not part of the scarecrow production package. Full context:
TASKS.md's active-plan pointer ->
~/Documents/Projects/.plans/scarecrow/signal-level-aec-2026-07-19-tasks.md
(Tasks 1.2/1.3) and the companion plan doc (signal-level-aec-2026-07-19.md,
Sec.5 "1.2 Ducking measurement" / "1.3 Bleed attenuation protocol").

This script automates the *scriptable* half of each measurement protocol. It
deliberately does NOT automate two things that need a human:

  * Task 1.2's listen-back is CO-PRIMARY (CR-10) -- an RMS delta alone cannot
    prove "sounds clean to the owner's ear". The `ducking` subcommand's
    PASS-hint always says so.
  * Task 1.3's double-talk check (K-6, a 10-sentence scripted read against
    live playback) needs a human voice in the loop. It is NOT implemented
    here (YAGNI -- out of scope for this runner; see plan Task 1.3). Only the
    sys-only bleed line-count (K-3) is automated.

Run contract:
    uv run --with pyobjc-framework-AVFoundation \\
        benchmarks/aec_spike/measure.py <ducking|bleed> [args]

`--help` (top-level and per-subcommand) completes before any AVAudioEngine
construction, microphone access, CoreAudio library load, or STT-daemon
contact -- see the deferred imports throughout this module. This mirrors
vpio_capture_spike.py's discipline exactly (see that module's docstring).

Building blocks (StreamHealth, RmsAccumulator, _wav_writer_thread,
_setup_vpio, _make_vpio_tap, _setup_raw_stream's raw-config constants,
_make_raw_callback) are imported from vpio_capture_spike.py (Task 1.1,
already verified on this machine) rather than copy-pasted -- see the
"reuse, not clone" note by each import use below for the one place this
runner deliberately does NOT call a harness function verbatim.

CR-1 (hard safety rule): this script's own stdout/log output is METRICS AND
VERDICTS ONLY -- never transcript text, never PHI. Captured audio is written
only under the gitignored evidence/ subdirectory (benchmarks/aec_spike/
.gitignore covers `*.wav`, `*.flac`, `evidence/`). The `bleed` subcommand
calls scarecrow's real STT path (Transcriber.transcribe_batch) but only ever
prints a non-empty-line COUNT, never the transcribed text itself.

Footguns worth knowing before reading the code below:

  * afplay is fire-and-forget to the DEFAULT OUTPUT device. That default
    output IS the far-end reference VPIO echo-cancels against -- if the
    default output changes mid-run (headphones plugged in, AirPlay, etc.)
    the measurement silently stops meaning what you think it means. Not
    guarded against here (device-switch scenarios are spike Task 1.5).
  * VPIO's post-enable tap format is 48kHz/5ch/non-interleaved float32 on
    this machine (Task 1.1 finding) -- channel 0 is used for the `bleed`
    STT path since Task 1.5's "extra channels are duplicates" question is
    still open (PM-9); this is a spike-scoped judgment call, not a verified
    production channel-selection policy.
  * kAudioDevicePropertyVolumeScalar is frequently NOT implemented on a
    device's master element (sometimes not at all on built-in mics) --
    `read_input_volume_scalar()` degrades to `None` rather than raising;
    every caller must treat `None` as "unavailable", not "0.0".
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.util
import logging
import math
import queue
import subprocess
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

# Reused harness building blocks (Task 1.1, verified on this machine).
# Importing -- not copy-pasting -- keeps the raw-stream config, VPIO setup,
# and WAV-writing behavior identical between the two spike scripts. Same
# directory, so this works whether run via `uv run .../measure.py` (script's
# own dir goes on sys.path[0]) or `python -m` from within aec_spike/.
from vpio_capture_spike import (
    DEFAULT_EVIDENCE_DIR,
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

if TYPE_CHECKING:
    import sounddevice as sd  # noqa: F401
    import soundfile as sf  # noqa: F401

    from scarecrow.transcriber import Transcriber

LOG = logging.getLogger("aec_measure")

# ---------------------------------------------------------------------------
# Shared defaults
# ---------------------------------------------------------------------------
DEFAULT_DUCKING_WINDOW_S = 8.0
DEFAULT_DUCKING_CYCLES = 3
# K-1 PASS threshold per plan Task 1.2: "raw-mic sustained RMS delta < ~1 dB".
DUCKING_PASS_DELTA_DB = 1.0
# CR-10 de-confounding tolerance: VolumeScalar readings within this band are
# treated as "stable" (float32 property + measurement jitter, not a real
# device-gain shift).
VOLUME_SCALAR_STABLE_EPS = 0.005

DEFAULT_BLEED_AUDIO = Path.home() / "recordings" / "example_session" / "audio_sys.flac"
DEFAULT_BLEED_DURATION_S = 120.0
# Line-count granularity: matches scarecrow.config.Config.BATCH_INTERVAL (5s)
# -- not imported directly (that import is deferred like everything else
# scarecrow-side; see module docstring), just numerically aligned so the
# "line" unit means roughly what it means in production batching.
DEFAULT_BLEED_CHUNK_S = 5.0


# ---------------------------------------------------------------------------
# CoreAudio: read-only VolumeScalar probe (CR-10 de-confounding)
#
# Mirrors scarecrow/_coreaudio.py's ctypes pattern (AudioObjectPropertyAddress
# struct, AudioObjectGetPropertyData signature, FourCC-via-int.from_bytes
# constants -- see get_default_output_device there) but is self-contained
# here rather than imported: this spike does not import from `scarecrow`
# except for the one deliberate exception (Transcriber, in the bleed
# subcommand -- see _build_transcriber). READ ONLY: never calls
# AudioObjectSetPropertyData.
# ---------------------------------------------------------------------------
class _AudioObjectPropertyAddress(ctypes.Structure):
    _fields_ = [
        ("mSelector", ctypes.c_uint32),
        ("mScope", ctypes.c_uint32),
        ("mElement", ctypes.c_uint32),
    ]


_SYSTEM_OBJECT = 1
_PROP_DEFAULT_INPUT = int.from_bytes(
    b"dIn ", "big"
)  # kAudioHardwarePropertyDefaultInputDevice
_PROP_VOLUME_SCALAR = int.from_bytes(b"volm", "big")  # kAudioDevicePropertyVolumeScalar
_SCOPE_GLOBAL = int.from_bytes(b"glob", "big")  # kAudioObjectPropertyScopeGlobal
_SCOPE_INPUT = int.from_bytes(b"inpt", "big")  # kAudioObjectPropertyScopeInput
_ELEMENT_MAIN = 0  # kAudioObjectPropertyElementMain

_CA_HANDLE: ctypes.CDLL | None = None
_VOLUME_UNAVAILABLE_LOGGED = False


def _get_coreaudio() -> ctypes.CDLL:
    """Lazily load + configure the CoreAudio ctypes handle (first real call only)."""
    global _CA_HANDLE
    if _CA_HANDLE is None:
        lib = ctypes.util.find_library("CoreAudio")
        if lib is None:
            raise RuntimeError("CoreAudio library not found (not macOS?)")
        ca = ctypes.cdll.LoadLibrary(lib)
        ca.AudioObjectGetPropertyData.argtypes = [
            ctypes.c_uint32,
            ctypes.POINTER(_AudioObjectPropertyAddress),
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.c_void_p,
        ]
        ca.AudioObjectGetPropertyData.restype = ctypes.c_int32
        _CA_HANDLE = ca
    return _CA_HANDLE


def _get_default_input_device_id(ca: ctypes.CDLL) -> int | None:
    prop = _AudioObjectPropertyAddress(
        _PROP_DEFAULT_INPUT, _SCOPE_GLOBAL, _ELEMENT_MAIN
    )
    size = ctypes.c_uint32(4)
    dev_id = ctypes.c_uint32(0)
    status = ca.AudioObjectGetPropertyData(
        _SYSTEM_OBJECT,
        ctypes.byref(prop),
        0,
        None,
        ctypes.byref(size),
        ctypes.byref(dev_id),
    )
    if status != 0 or dev_id.value == 0:
        return None
    return dev_id.value


def read_input_volume_scalar() -> float | None:
    """Read the default input device's kAudioDevicePropertyVolumeScalar (input scope).

    Read-only (CR-10 de-confounding probe; never sets device gain). Tries
    the master element first, then channel 1 -- many devices (especially
    VPIO's own private aggregate) only implement volume per-channel, not on
    the master element, and some implement neither. Degrades gracefully on
    any failure: logs "VolumeScalar unavailable" once, then returns None on
    every subsequent call without raising or spamming the log. Never crashes
    the run.
    """
    global _VOLUME_UNAVAILABLE_LOGGED
    try:
        ca = _get_coreaudio()
        dev_id = _get_default_input_device_id(ca)
        if dev_id is None:
            raise RuntimeError("no default input device")
        for element in (_ELEMENT_MAIN, 1):
            prop = _AudioObjectPropertyAddress(
                _PROP_VOLUME_SCALAR, _SCOPE_INPUT, element
            )
            size = ctypes.c_uint32(4)
            value = ctypes.c_float(0.0)
            status = ca.AudioObjectGetPropertyData(
                dev_id,
                ctypes.byref(prop),
                0,
                None,
                ctypes.byref(size),
                ctypes.byref(value),
            )
            if status == 0:
                return float(value.value)
        raise RuntimeError(
            f"kAudioDevicePropertyVolumeScalar not readable on device {dev_id} "
            "(tried master element + channel 1)"
        )
    except Exception as exc:
        if not _VOLUME_UNAVAILABLE_LOGGED:
            LOG.warning(
                "VolumeScalar unavailable (%s) -- CR-10 de-confounding degraded "
                "for this run (treated as 'unavailable', not '0.0')",
                exc,
            )
            _VOLUME_UNAVAILABLE_LOGGED = True
        else:
            LOG.debug("VolumeScalar read failed: %s", exc)
        return None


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


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "AEC spike measurement runner -- Tasks 1.2 (ducking/K-1) and 1.3 "
            "(bleed/K-3), Signal-Level AEC plan. Automates the scriptable half "
            "of each protocol; the owner's listen-back (ducking, CR-10) and "
            "the scripted double-talk read (bleed/K-6) are NOT automated -- "
            "see signal-level-aec-2026-07-19.md Sec.5, Tasks 1.2/1.3."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--verbose", "-v", action="store_true", help="DEBUG-level logging"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    ducking = sub.add_parser(
        "ducking",
        help="Task 1.2 / K-1: does enabling VPIO duck other apps' audio?",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ducking.add_argument(
        "--audio",
        type=Path,
        default=None,
        help="podcast/music file to play over speakers (required unless --no-playback)",
    )
    ducking.add_argument(
        "--window",
        type=float,
        default=DEFAULT_DUCKING_WINDOW_S,
        help=f"seconds per VPIO-on/VPIO-off window (default: {DEFAULT_DUCKING_WINDOW_S:g})",
    )
    ducking.add_argument(
        "--cycles",
        type=int,
        default=DEFAULT_DUCKING_CYCLES,
        help=f"on/off cycle repeats (default: {DEFAULT_DUCKING_CYCLES})",
    )
    ducking.add_argument(
        "--evidence-dir",
        type=Path,
        default=DEFAULT_EVIDENCE_DIR,
        help=f"directory for captured WAVs (default: {DEFAULT_EVIDENCE_DIR}); "
        "gitignored -- never commit its contents (CR-1)",
    )
    ducking.add_argument(
        "--no-playback",
        action="store_true",
        help="dry mode -- skip afplay, still run the capture/measure control flow",
    )
    ducking.set_defaults(func=cmd_ducking)

    bleed = sub.add_parser(
        "bleed",
        help="Task 1.3 / K-3: does speaker audio leak into the VPIO-processed mic stream?",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    bleed.add_argument(
        "--audio",
        type=Path,
        default=DEFAULT_BLEED_AUDIO,
        help=f"sys audio to play over speakers (default: fixture {DEFAULT_BLEED_AUDIO})",
    )
    bleed.add_argument(
        "--duration",
        type=float,
        default=DEFAULT_BLEED_DURATION_S,
        help=f"capture duration in seconds (default: {DEFAULT_BLEED_DURATION_S:g})",
    )
    bleed.add_argument(
        "--evidence-dir",
        type=Path,
        default=DEFAULT_EVIDENCE_DIR,
        help=f"directory for the captured VPIO WAV (default: {DEFAULT_EVIDENCE_DIR}); "
        "gitignored -- never commit its contents (CR-1)",
    )
    bleed.add_argument(
        "--chunk-seconds",
        type=float,
        default=DEFAULT_BLEED_CHUNK_S,
        help="line-count chunk width in seconds "
        f"(default: {DEFAULT_BLEED_CHUNK_S:g}, matches scarecrow's BATCH_INTERVAL)",
    )
    bleed.add_argument(
        "--transcribe-file",
        type=Path,
        default=None,
        help="verification-only: transcribe this file directly (no playback, no "
        "capture), print ONLY the non-empty line count",
    )
    bleed.set_defaults(func=cmd_bleed)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    # --help exits inside parse_args(), before any hardware/daemon touch.
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )

    if getattr(args, "audio", None) is not None:
        args.audio = args.audio.expanduser()
    if getattr(args, "transcribe_file", None) is not None:
        args.transcribe_file = args.transcribe_file.expanduser()
    if getattr(args, "evidence_dir", None) is not None:
        args.evidence_dir = args.evidence_dir.expanduser()

    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
