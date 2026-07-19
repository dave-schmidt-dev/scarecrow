#!/usr/bin/env python3
"""VPIO dual-stream capture spike -- Task 1.1, Signal-Level AEC plan.

THROWAWAY SPIKE. Not part of the scarecrow production package: does not
import from `scarecrow`, and is not touched by pyproject.toml / uv.lock.
Full context: TASKS.md's active-plan pointer ->
~/Documents/Projects/.plans/scarecrow/signal-level-aec-2026-07-19-tasks.md
(Task 1.1) and the companion plan doc (signal-level-aec-2026-07-19.md).

Question this harness exists to help answer: does Apple's voice-processing
I/O (VPIO), enabled on an AVAudioEngine input node, produce a mic *STT*
stream with speaker-output bleed removed, while the existing raw-archive
capture path (plain sounddevice.InputStream, unchanged) stays provably
undisturbed alongside it (the INV-1/INV-2 coexistence probe)?

Run contract:
    uv run --with pyobjc-framework-AVFoundation \\
        benchmarks/aec_spike/vpio_capture_spike.py [--duration SECONDS]
        [--agc {on,off}] [--evidence-dir DIR]

`--help` and all argument parsing complete before any AVAudioEngine
construction or microphone access -- see main(): PyObjC/AVFoundation and
sounddevice/soundfile are all imported lazily, inside functions called only
after argparse has returned successfully. This lets `--help` work with no
hardware, no TCC prompt, and no `--with` extras beyond what argparse itself
needs (stdlib only).

Scope (YAGNI -- see plan Task 1.1): this harness ONLY captures the two
streams and logs health/format/RMS data as it goes. It does NOT compute
ducking deltas, count transcript bleed lines, score double-talk, or run a
soak-test orchestration loop -- those are separate owner-run measurement
protocols (plan Tasks 1.2-1.6), driven by hand against the WAVs and logs
this harness produces.

CR-1 (hard safety rule): audio evidence is NEVER committed. WAVs are
written only under the gitignored evidence/ subdirectory --
benchmarks/aec_spike/.gitignore covers `*.wav`, `*.flac`, `evidence/`. This
script never prints transcript text or PHI; only numeric health/format/RMS
data is logged.
"""

from __future__ import annotations

import argparse
import logging
import queue
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np

if TYPE_CHECKING:
    import sounddevice as sd

LOG = logging.getLogger("aec_spike")

DEFAULT_EVIDENCE_DIR = Path(__file__).parent / "evidence"
DEFAULT_DURATION_S = 300.0
DEFAULT_HEALTH_INTERVAL_S = 5.0

# VPIO tap buffer size in frames, per plan Task 1.1(a).
VPIO_TAP_BUFFER_SIZE = 4096

# Raw (coexistence-probe) stream config -- mirrors scarecrow/recorder.py's
# AudioRecorder defaults EXACTLY (RECORDING_SAMPLE_RATE=48000, CHANNELS=1,
# dtype int16, SUBTYPE PCM_16 -- see scarecrow/config.py Config and
# recorder.py AudioRecorder.start()/__init__). This is a true apples-to-
# apples probe of "does VPIO disturb the raw archive path" against the
# production capture config, not some other rate/format.
RAW_SAMPLE_RATE = 48000
RAW_CHANNELS = 1
RAW_DTYPE = "int16"
RAW_SUBTYPE = "PCM_16"

# A callback gap is logged as "dropped" once it exceeds this multiple of the
# stream's own recent average inter-callback interval (self-calibrating --
# we deliberately do NOT hardcode an expected interval, since the raw
# stream's actual block size is PortAudio-chosen, same as recorder.py).
CALLBACK_GAP_WARN_FACTOR = 3.0
_GAP_BASELINE_WINDOW = 50
_GAP_BASELINE_MIN_SAMPLES = 5

WRITE_QUEUE_MAXSIZE = 200
WRITER_JOIN_TIMEOUT_S = 5.0


class _suppress:
    """Tiny best-effort exception swallower for teardown (PyObjC calls that
    may legitimately fail if setup didn't get far enough to need undoing)."""

    def __enter__(self) -> _suppress:
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc is not None:
            LOG.debug("suppressed teardown exception", exc_info=(exc_type, exc, tb))
        return True


# ---------------------------------------------------------------------------
# Health tracking (shared by both streams)
# ---------------------------------------------------------------------------
@dataclass
class StreamHealth:
    """Callback cadence + anomaly tracking for one capture stream.

    Thread-safety: `record_*` methods are called from the audio callback
    thread (CoreAudio real-time thread for VPIO, PortAudio thread for raw);
    `log_summary` is called from the main thread. All mutation goes through
    `_lock`, matching the locking pattern already used by
    scarecrow/recorder.py's AudioRecorder for the same cross-thread shape.
    """

    name: str
    started_at: float = field(default_factory=time.monotonic)
    callback_count: int = 0
    frames_seen: int = 0
    last_callback_at: float | None = None
    recent_gaps: deque[float] = field(
        default_factory=lambda: deque(maxlen=_GAP_BASELINE_WINDOW)
    )
    dropped_gaps: list[float] = field(default_factory=list)
    status_events: list[str] = field(default_factory=list)
    format_changes: list[str] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def record_callback(self, n_frames: int) -> None:
        now = time.monotonic()
        with self._lock:
            if self.last_callback_at is not None:
                gap = now - self.last_callback_at
                if len(self.recent_gaps) >= _GAP_BASELINE_MIN_SAMPLES:
                    baseline = sum(self.recent_gaps) / len(self.recent_gaps)
                    if gap > baseline * CALLBACK_GAP_WARN_FACTOR:
                        self.dropped_gaps.append(gap)
                self.recent_gaps.append(gap)
            self.last_callback_at = now
            self.callback_count += 1
            self.frames_seen += n_frames

    def record_status(self, message: str) -> None:
        with self._lock:
            self.status_events.append(message)

    def record_format_change(self, message: str) -> None:
        with self._lock:
            self.format_changes.append(message)

    def log_summary(self, *, final: bool = False) -> None:
        with self._lock:
            elapsed = time.monotonic() - self.started_at
            cbs = self.callback_count
            frames = self.frames_seen
            dropped = list(self.dropped_gaps)
            statuses = list(self.status_events)
            fmt_changes = list(self.format_changes)
        cbps = cbs / elapsed if elapsed > 0 else 0.0
        worst_gap = max(dropped, default=0.0)
        LOG.info(
            "[%s] %.1fs elapsed | %d callbacks (%.2f/s) | %d frames | "
            "%d dropped-callback gaps (worst=%.3fs) | %d status events | "
            "%d format changes",
            self.name,
            elapsed,
            cbs,
            cbps,
            frames,
            len(dropped),
            worst_gap,
            len(statuses),
            len(fmt_changes),
        )
        if final and dropped:
            LOG.info(
                "[%s] gap durations, most recent (s): %s",
                self.name,
                [f"{g:.3f}" for g in dropped[-10:]],
            )
        if final and statuses:
            LOG.info("[%s] status events, most recent: %s", self.name, statuses[-10:])
        if final and fmt_changes:
            LOG.info("[%s] format-change events: %s", self.name, fmt_changes)


class RmsAccumulator:
    """Running per-channel RMS accumulator (PM-9).

    The "extra channels beyond the first are duplicates" claim is research-
    assumed, not verified -- this measures the actual per-channel signal
    instead of assuming it, so the channel-selection policy for Phase 3 can
    be set from data.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sum_sq: np.ndarray | None = None
        self._count = 0

    def accumulate(self, block: np.ndarray) -> None:
        """`block` is (frames, channels) float32."""
        sq = np.sum(np.square(block, dtype=np.float64), axis=0)
        with self._lock:
            self._sum_sq = sq if self._sum_sq is None else self._sum_sq + sq
            self._count += block.shape[0]

    def rms_per_channel(self) -> list[float]:
        with self._lock:
            if self._sum_sq is None or self._count == 0:
                return []
            return [float(np.sqrt(s / self._count)) for s in self._sum_sq]


# ---------------------------------------------------------------------------
# WAV writer (shared shape for both streams; mirrors recorder.py's
# queue -> dedicated-thread -> SoundFile pattern, one owner per file)
# ---------------------------------------------------------------------------
def _wav_writer_thread(
    write_queue: queue.Queue,
    out_path: Path,
    sample_rate: int,
    channels: int,
    subtype: str,
    stream_name: str,
) -> None:
    """Drain `write_queue` to a WAV file until a `None` sentinel arrives.

    Runs on its own daemon thread; sole owner of the SoundFile handle
    (mirrors recorder.py's INV-2 -- one writer, one owner, no cross-thread
    close races).
    """
    import soundfile as sf

    log = logging.getLogger(f"aec_spike.writer.{stream_name}")
    sound_file = sf.SoundFile(
        str(out_path),
        mode="w",
        samplerate=sample_rate,
        channels=channels,
        subtype=subtype,
    )
    try:
        while True:
            item = write_queue.get()
            if item is None:
                break
            try:
                sound_file.write(item)
            except Exception:
                log.exception("write failed")
    finally:
        sound_file.close()
        log.info("closed %s", out_path)


# ---------------------------------------------------------------------------
# VPIO (processed) stream
# ---------------------------------------------------------------------------
def _setup_vpio(agc: str) -> tuple[Any, Any, Any, int, int]:
    """Build, configure, and start the VPIO AVAudioEngine input tap.

    Returns (engine, input_node, tap_format, sample_rate, channel_count).
    Only called after argparse has returned -- this is where mic/hardware
    access and any TCC prompt actually begin.
    """
    import AVFoundation

    engine = AVFoundation.AVAudioEngine.alloc().init()
    input_node = engine.inputNode()

    # NOTE (TCC): AVAudioEngine's voice-processing path goes through a
    # different Core Audio entry point than PortAudio's plain HAL access
    # (used by the raw stream below). macOS *may* therefore show a second,
    # separate microphone-permission prompt here even if PortAudio's own
    # prompt was already granted earlier in this process -- watch for one
    # vs. two dialogs when running this interactively and note it manually
    # (RESULTS.md, not this script -- no PHI/transcript text here).
    ok, err = input_node.setVoiceProcessingEnabled_error_(True, None)
    if not ok:
        raise RuntimeError(f"setVoiceProcessingEnabled_error_ failed: {err}")
    LOG.info("VPIO enabled on inputNode")

    # Ducking config is macOS 14+ only (voiceProcessingOtherAudioDuckingConfiguration).
    # Guard with try/except so this spike still runs (with default ducking
    # behavior) on older macOS.
    try:
        ducking_cfg = AVFoundation.AVAudioVoiceProcessingOtherAudioDuckingConfiguration(
            enableAdvancedDucking=False,
            duckingLevel=AVFoundation.AVAudioVoiceProcessingOtherAudioDuckingLevelMin,
        )
        input_node.setVoiceProcessingOtherAudioDuckingConfiguration_(ducking_cfg)
        LOG.info(
            "ducking configured: enableAdvancedDucking=False, duckingLevel=min "
            "(Apple does not document .min as *zero* audible ducking -- "
            "Task 1.2 measures the actual delta)"
        )
    except Exception:
        LOG.warning(
            "voiceProcessingOtherAudioDuckingConfiguration unavailable "
            "(macOS < 14?) -- other apps may be ducked at default level "
            "while VPIO is active",
            exc_info=True,
        )

    agc_default = bool(input_node.isVoiceProcessingAGCEnabled())
    LOG.info("isVoiceProcessingAGCEnabled (library default) = %s", agc_default)
    if agc == "off":
        input_node.setVoiceProcessingAGCEnabled_(False)
    LOG.info(
        "isVoiceProcessingAGCEnabled (after --agc=%s) = %s",
        agc,
        bool(input_node.isVoiceProcessingAGCEnabled()),
    )

    # A-5 (CRITICAL): re-read the tap format AFTER enabling voice processing.
    # Never hardcode 48kHz/1ch -- formats are known to shift (e.g. reported
    # 44.1k/1ch -> 3ch, 48k/2ch -> 96k/7ch in the wild). Empirically, even
    # this dev machine reported 48kHz/1ch -> 48kHz/5ch immediately after
    # enabling VPIO, with no tap installed and the engine not yet started.
    fmt = input_node.outputFormatForBus_(0)
    sample_rate = int(fmt.sampleRate())
    channel_count = int(fmt.channelCount())
    LOG.info(
        "post-enable tap format: %d Hz, %d ch, interleaved=%s",
        sample_rate,
        channel_count,
        fmt.isInterleaved(),
    )
    return engine, input_node, fmt, sample_rate, channel_count


def _make_vpio_tap(
    write_queue: queue.Queue, health: StreamHealth, rms_acc: RmsAccumulator
):
    """Build the tap block: pushes each buffer to `write_queue`, tracks health/RMS.

    Runs on a CoreAudio real-time thread -- must never raise back into
    AVFoundation and should stay cheap (matches the existing pattern in
    recorder.py's `_callback`/`_callback_inner` split: a thin try/except
    shell around the real work).
    """
    log = logging.getLogger("aec_spike.vpio_tap")

    def tap(buffer, _when) -> None:
        try:
            n = int(buffer.frameLength())
            if n == 0:
                return
            channel_ptrs = buffer.floatChannelData()
            if channel_ptrs is None:
                return
            n_channels = len(channel_ptrs)

            # FOOTGUN (byte stride): AVAudioPCMBuffer.floatChannelData()
            # returns one pointer PER CHANNEL (non-interleaved storage);
            # each pointer already starts at that channel's own contiguous
            # run of `frameLength` float32 samples -- there is no cross-
            # channel stride to add. The PyObjC pointer's `.as_buffer(n)`
            # call takes an ELEMENT count here, NOT a byte count: empirically
            # verified against a live pyobjc-framework-AVFoundation buffer
            # (as_buffer(frameLength) returns exactly frameLength float32
            # samples for channel 0; as_buffer(frameLength * 4) overruns
            # into channel 1's — and then channel 2's — data). One of the
            # two reference implementations this spike is modeled on uses
            # the `* 4` form; do not copy that call verbatim.
            channels_data = np.empty((n, n_channels), dtype=np.float32)
            for c in range(n_channels):
                channels_data[:, c] = np.frombuffer(
                    channel_ptrs[c].as_buffer(n), dtype=np.float32
                )

            health.record_callback(n)
            rms_acc.accumulate(channels_data)
            try:
                write_queue.put_nowait(channels_data)
            except queue.Full:
                health.record_status("write queue full -- dropped a VPIO buffer")
        except Exception:
            # Never let an exception propagate back into the CoreAudio
            # real-time thread.
            log.exception("tap callback error")

    return tap


def _install_config_change_observer(
    engine: Any, input_node: Any, health: StreamHealth, baseline: tuple[int, int]
) -> tuple[Any, Any]:
    """Observe AVAudioEngineConfigurationChangeNotification (A-6).

    Logs which thread the callback fires on (never assume main-thread
    delivery -- Phase 3's rebuild bridge design depends on this being
    verified, not assumed) and whether the tap format actually changed.
    Returns (notification_center, observer_token) so the caller can remove
    the observer at shutdown.
    """
    import AVFoundation
    import Foundation

    baseline_sr, baseline_ch = baseline

    def on_config_change(_notification) -> None:
        thread = threading.current_thread()
        is_main = thread is threading.main_thread()
        try:
            fmt = input_node.outputFormatForBus_(0)
            sr, ch = int(fmt.sampleRate()), int(fmt.channelCount())
            changed = (sr, ch) != (baseline_sr, baseline_ch)
            detail = (
                f"format now {sr}Hz/{ch}ch (baseline {baseline_sr}Hz/"
                f"{baseline_ch}ch, changed={changed})"
            )
        except Exception as exc:  # re-read can itself fail mid-teardown
            detail = f"format re-read failed: {exc!r}"
        msg = (
            f"AVAudioEngineConfigurationChangeNotification fired on "
            f"thread={thread.name!r} (is_main_thread={is_main}); {detail}"
        )
        LOG.warning(msg)
        health.record_format_change(msg)

    center = Foundation.NSNotificationCenter.defaultCenter()
    token = center.addObserverForName_object_queue_usingBlock_(
        AVFoundation.AVAudioEngineConfigurationChangeNotification,
        engine,
        None,  # nil queue -> delivered synchronously on the posting thread
        on_config_change,
    )
    return center, token


# ---------------------------------------------------------------------------
# Raw (coexistence-probe) stream -- mirrors scarecrow/recorder.py exactly
# ---------------------------------------------------------------------------
def _make_raw_callback(write_queue: queue.Queue, health: StreamHealth):
    def callback(indata, frames, _time_info, status) -> None:
        if status:
            health.record_status(str(status))
        health.record_callback(frames)
        try:
            write_queue.put_nowait(indata.copy())
        except queue.Full:
            health.record_status("write queue full -- dropped a raw buffer")

    return callback


def _setup_raw_stream(write_queue: queue.Queue, health: StreamHealth) -> sd.InputStream:
    """Open the plain sounddevice.InputStream on the default input device.

    Config mirrors scarecrow/recorder.py's AudioRecorder.start() exactly
    (48kHz, 1ch, int16, default device) -- this IS the INV-1/INV-2
    coexistence probe: the raw archive path must be provably undisturbed
    by VPIO's private aggregate device running alongside it.
    """
    import sounddevice as sd

    stream = sd.InputStream(
        samplerate=RAW_SAMPLE_RATE,
        channels=RAW_CHANNELS,
        dtype=RAW_DTYPE,
        callback=_make_raw_callback(write_queue, health),
    )
    # NOTE (TCC): this is PortAudio's own mic-access path, separate from
    # AVAudioEngine's above -- see the TCC note in _setup_vpio.
    stream.start()
    return stream


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "VPIO dual-stream capture spike (Task 1.1, Signal-Level AEC plan). "
            "Captures a VPIO-processed WAV and a plain raw WAV simultaneously "
            "from the same mic, logging format/RMS/health data. Throwaway "
            "harness -- see module docstring for full scope."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--duration",
        type=float,
        default=DEFAULT_DURATION_S,
        help=f"capture duration in seconds (default: {DEFAULT_DURATION_S:g})",
    )
    parser.add_argument(
        "--agc",
        choices=("on", "off"),
        default="on",
        help="VPIO automatic gain control (default: on, matching the library default)",
    )
    parser.add_argument(
        "--evidence-dir",
        type=Path,
        default=DEFAULT_EVIDENCE_DIR,
        help=f"directory for captured WAVs (default: {DEFAULT_EVIDENCE_DIR}); "
        "gitignored -- never commit its contents (CR-1)",
    )
    parser.add_argument(
        "--health-interval",
        type=float,
        default=DEFAULT_HEALTH_INTERVAL_S,
        help=f"seconds between periodic health log lines (default: {DEFAULT_HEALTH_INTERVAL_S:g})",
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="DEBUG-level logging",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    # --help exits inside parse_args(), before any AVFoundation import,
    # AVAudioEngine construction, or mic access below.
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )

    run_id = time.strftime("run_%Y%m%d_%H%M%S")
    run_dir = args.evidence_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    vpio_wav_path = run_dir / "vpio_processed.wav"
    raw_wav_path = run_dir / "raw_archive.wav"

    LOG.info("=== VPIO capture spike (Task 1.1) ===")
    LOG.info(
        "duration=%.0fs agc=%s evidence_dir=%s (gitignored -- CR-1)",
        args.duration,
        args.agc,
        run_dir,
    )

    # --- VPIO (processed) stream setup -- first hardware/TCC touch. ---
    engine, input_node, vpio_fmt, vpio_sr, vpio_ch = _setup_vpio(args.agc)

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

    center, observer_token = _install_config_change_observer(
        engine, input_node, vpio_health, (vpio_sr, vpio_ch)
    )

    engine.prepare()
    ok, err = engine.startAndReturnError_(None)
    if not ok:
        # Clean up what we already spun up before raising.
        with _suppress():
            input_node.removeTapOnBus_(0)
        with _suppress():
            center.removeObserver_(observer_token)
        vpio_write_queue.put(None)
        vpio_writer.join(timeout=WRITER_JOIN_TIMEOUT_S)
        raise RuntimeError(f"engine.startAndReturnError_ failed: {err}")
    LOG.info("VPIO AVAudioEngine started")

    # --- Raw (coexistence-probe) stream setup -- second hardware/TCC touch. ---
    raw_write_queue: queue.Queue = queue.Queue(maxsize=WRITE_QUEUE_MAXSIZE)
    raw_health = StreamHealth(name="raw")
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
    LOG.info(
        "raw stream config: %d Hz, %d ch, dtype=%s (mirrors recorder.py exactly)",
        RAW_SAMPLE_RATE,
        RAW_CHANNELS,
        RAW_DTYPE,
    )
    raw_stream = _setup_raw_stream(raw_write_queue, raw_health)
    LOG.info("raw sounddevice.InputStream started")

    LOG.info(
        "capturing for %.0fs -> %s (Ctrl-C to stop early and finalize cleanly)",
        args.duration,
        run_dir,
    )

    end_at = time.monotonic() + args.duration
    next_health_log = time.monotonic() + args.health_interval
    try:
        while time.monotonic() < end_at:
            time.sleep(max(0.0, min(0.5, next_health_log - time.monotonic())))
            if time.monotonic() >= next_health_log:
                vpio_health.log_summary()
                raw_health.log_summary()
                rms = rms_acc.rms_per_channel()
                if rms:
                    LOG.info(
                        "VPIO per-channel RMS so far (%d ch): %s",
                        vpio_ch,
                        [f"{v:.5f}" for v in rms],
                    )
                next_health_log = time.monotonic() + args.health_interval
    except KeyboardInterrupt:
        LOG.warning("KeyboardInterrupt -- stopping early and finalizing WAVs")
    finally:
        LOG.info("stopping streams...")
        with _suppress():
            input_node.removeTapOnBus_(0)
        with _suppress():
            engine.stop()
        with _suppress():
            center.removeObserver_(observer_token)
        with _suppress():
            raw_stream.stop()
            raw_stream.close()

        vpio_write_queue.put(None)
        raw_write_queue.put(None)
        vpio_writer.join(timeout=WRITER_JOIN_TIMEOUT_S)
        raw_writer.join(timeout=WRITER_JOIN_TIMEOUT_S)
        if vpio_writer.is_alive():
            LOG.error(
                "VPIO writer thread did not exit within %.1fs", WRITER_JOIN_TIMEOUT_S
            )
        if raw_writer.is_alive():
            LOG.error(
                "raw writer thread did not exit within %.1fs", WRITER_JOIN_TIMEOUT_S
            )

        LOG.info("=== final health summary ===")
        vpio_health.log_summary(final=True)
        raw_health.log_summary(final=True)
        rms = rms_acc.rms_per_channel()
        LOG.info(
            "VPIO final per-channel RMS (%d ch): %s", vpio_ch, [f"{v:.5f}" for v in rms]
        )
        LOG.info("evidence written: %s", vpio_wav_path)
        LOG.info("evidence written: %s", raw_wav_path)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
