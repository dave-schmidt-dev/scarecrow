"""Signal-level echo-cancelled mic capture (Stage C, Step 3.2).

``EchoCancelledCapture`` duck-types the ``mic`` slot ``BatchCoordinator``
expects (``drain_to_silence``/``drain_buffer``/``buffer_seconds``) so it can
stand in for ``AudioRecorder`` on the STT path with zero coordinator changes
— see the Step 3.0 integration contract, §1
(``~/Documents/Projects/.plans/scarecrow/signal-level-aec-2026-07-19-stepC-integration-contract.md``).

Internally: a mic+tap CoreAudio aggregate
(``scarecrow.audio_tap.create_mic_tap_aggregate``, Step 3.1) feeds one
persistent WebRTC AEC3 ``AudioProcessingModule`` continuously, in the audio
callback's own cadence — 10ms frames, far-then-near, exactly as validated in
``benchmarks/aec_spike/aec3_ceiling.py``'s ``_run_apm`` and
``benchmarks/aec_spike/mic_tap_aggregate.py``'s ``run_aec``.

This module is inert until something constructs an ``EchoCancelledCapture``
and calls ``start()`` — nothing here runs by default. The app wires it into
the STT mic slot during recording startup.

INV-4 (never block recording): any failure to import ``livekit``, build the
mic+tap aggregate, or open the capture stream degrades this capture to dead
— ``is_alive`` False, ``drain_buffer``/``drain_to_silence`` return ``None``,
``start()`` never raises. The caller falls back to the raw ``AudioRecorder``.
"""

from __future__ import annotations

import atexit
import contextlib
import logging
import queue
import threading
import time
import wave
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

from scarecrow import config
from scarecrow.audio_tap import create_mic_tap_aggregate, destroy_mic_tap_aggregate
from scarecrow.audio_util import ChunkBuffer, ResidualEchoReference, frame_rms
from scarecrow.config import Config

if TYPE_CHECKING:
    from collections.abc import Callable

    import sounddevice as sd

    from scarecrow.audio_tap import MicTapHandle

log = logging.getLogger(__name__)

# WebRTC APM's native band -- also scarecrow's own STT rate (Config.SAMPLE_RATE
# default). Matches benchmarks/aec_spike/aec3_ceiling.py's APM_SAMPLE_RATE.
APM_SAMPLE_RATE = 16000
FRAME_MS = 10.0
FRAME_SAMPLES = int(APM_SAMPLE_RATE * FRAME_MS / 1000)  # 160

# Liveness watchdog: no audio callback within this many seconds -> not alive.
# Mirrors AudioRecorder.seconds_since_last_callback's staleness notion; a
# fixed threshold (rather than a cfg field) per the integration contract
# ("a simple >2s staleness -> not alive is fine").
STALENESS_THRESHOLD_SECONDS = 2.0

# Bounded so a stalled processing thread can't grow the callback-side queue
# without limit -- the audio callback drops frames rather than blocking
# (matches AudioRecorder's bounded write queue + put_nowait/suppress pattern).
_QUEUE_MAXSIZE = 200

# Same bounded-queue rationale as _QUEUE_MAXSIZE, for the opt-in post-AEC
# corpus-capture hand-off (Config.AEC_CAPTURE_CORPUS, task A.2): a slow disk
# write on the dedicated "aec-corpus-writer" thread must never back up the
# aec-processing thread -- put_nowait + suppress(queue.Full) drops frames
# instead of blocking.
_CORPUS_QUEUE_MAXSIZE = 512

# Rate-limit for the corpus-queue-overflow WARNING (task A.4): warn on the
# first drop of an overflow episode, then every Nth drop thereafter, so a
# sustained overflow (e.g. a stalled/slow disk unable to keep up with the
# writer's consume rate) can't flood the log at frame rate (10ms/frame ->
# 100/s uncapped).
_CORPUS_OVERFLOW_WARN_EVERY = 100


def _corpus_sink_dir() -> Path:
    """Repo-root ``.logs/aec-corpus/`` -- the post-AEC capture corpus sink.

    A function (not a module-level constant) so tests can monkeypatch it to
    a temp directory without touching the real gitignored ``.logs/`` tree.
    """
    return Path(__file__).resolve().parent.parent / ".logs" / "aec-corpus"


class _StreamResampler:
    """Continuous linear resampler across arbitrary block boundaries.

    ``benchmarks/aec_spike``'s own ``_resample_linear`` treats each call as
    an independent ``[0, duration)`` timeline — correct for the spike's
    offline whole-file resamples, but applying it independently per
    callback-block here would reintroduce a phase discontinuity at every
    block boundary. This keeps one carry sample from the tail of the
    previous block plus a running absolute-sample counter so consecutive
    ``push()`` calls produce the same output a single linear resample of the
    whole concatenated stream would.
    """

    def __init__(self, src_sr: int, dst_sr: int) -> None:
        self._ratio = src_sr / dst_sr
        self._carry_sample: float | None = None  # last raw sample of prior block
        self._total_in = 0  # absolute count of samples fed so far (excl. carry)
        self._next_out_idx = 0  # next dst-rate sample index to emit

    def push(self, block: np.ndarray) -> np.ndarray:
        """Feed one new block of src-rate float32 samples; return dst-rate audio."""
        if len(block) == 0:
            return np.zeros(0, dtype=np.float32)

        block64 = block.astype(np.float64)
        if self._carry_sample is None:
            xp = np.arange(
                self._total_in, self._total_in + len(block), dtype=np.float64
            )
            fp = block64
        else:
            xp = np.arange(
                self._total_in - 1, self._total_in + len(block), dtype=np.float64
            )
            fp = np.concatenate(([self._carry_sample], block64))

        last_abs = self._total_in + len(block) - 1
        max_out_idx = int(last_abs / self._ratio)
        if max_out_idx >= self._next_out_idx:
            out_idx = np.arange(self._next_out_idx, max_out_idx + 1)
            out = np.interp(out_idx * self._ratio, xp, fp).astype(np.float32)
            self._next_out_idx = max_out_idx + 1
        else:
            out = np.zeros(0, dtype=np.float32)

        self._carry_sample = float(block[-1])
        self._total_in += len(block)
        return out


class FarFrameSinkHolder:
    """Stable app-owned target for raw aggregate far frames.

    ``target`` stays a plain assignable attribute (the app swaps writers with
    a single ``holder.target = ...``), but reads/writes go through a lock so a
    rotation cannot interleave with a delivery already under way (AJ-1).

    Without that lock, a tee that has *read* ``target`` but not yet *called*
    it can be descheduled; the loop then swaps the holder and the rotation
    worker stops the outgoing capture (the T2b.1 post-swap ordering). When the
    tee resumes, the old capture's gate is shut, so the frame is refused — and
    the replacement never sees it either. The frame is simply gone. The
    capture-side fence in ``SystemAudioCapture`` cannot recover that case: it
    correctly rejects the frame, which is exactly the loss. Serializing the
    swap against delivery is the only thing that conserves it, so ``deliver``
    holds ``_lock`` across the sink call rather than copying the target out.
    """

    def __init__(self, *, required: bool = False) -> None:
        # Created first: the `target` property setter below needs it.
        self._lock = threading.Lock()
        self._target: Callable[[np.ndarray], None] | None = None
        self.required = required

    @property
    def target(self) -> Callable[[np.ndarray], None] | None:
        """The sink the tee currently feeds, or None when there is none."""
        with self._lock:
            return self._target

    @target.setter
    def target(self, sink: Callable[[np.ndarray], None] | None) -> None:
        with self._lock:
            self._target = sink

    def deliver(self, far_block: np.ndarray) -> bool:
        """Hand ``far_block`` to the current sink; True if one took it.

        Deliberately a plain (non-reentrant) lock: no sink re-enters the
        holder, so "a swap cannot interleave with a delivery" is a property
        that holds by construction rather than by convention. Contention is
        confined to the instant of a rotation; the sink itself must not block
        (``SystemAudioCapture.ingest_frames`` is ``put_nowait``-only), so the
        audio callback never waits on a writer thread through this call.
        """
        with self._lock:
            target = self._target
            if target is None:
                return False
            target(far_block)
            return True


class EchoCancelledCapture:
    """Mic+tap aggregate capture with continuous AEC3 cleaning (Stage C).

    Duck-typed to the ``mic`` slot ``BatchCoordinator`` uses — see module
    docstring. Not a drop-in for the raw archive/meter path: this writes no
    file and exposes no ``peak_level`` (``AudioRecorder`` keeps those, WR-1).
    """

    def __init__(
        self,
        *,
        mic_uid: str = "BuiltInMicrophoneDevice",
        cfg: Config | None = None,
        mic_tap_handle: MicTapHandle | None = None,
        far_sink_holder: FarFrameSinkHolder | None = None,
    ) -> None:
        self._mic_uid = mic_uid
        self._cfg = cfg or config.config
        # Pre-built handle (created before any sounddevice stream opened —
        # see __main__.py / ScarecrowApp._start_recording). Consumed by the
        # first start() call and cleared. Direct/test construction without a
        # preset still builds its own aggregate in start(); production tier-2
        # recovery transfers the already-live handle instead.
        self._preset_handle = mic_tap_handle
        # Keep the stable holder reference, never a copied sink target.
        self._far_sink_holder = far_sink_holder
        self._far_sink_warned = False

        # Cleaned-mic VAD buffer -- float32 @ APM_SAMPLE_RATE in, resampled
        # to the STT rate on drain (PM-5's shared finalize_audio, via
        # ChunkBuffer). Constructed unconditionally so drains are always
        # safe (empty-buffer None) even if start() never succeeds (INV-4).
        self._buffer = ChunkBuffer(
            APM_SAMPLE_RATE, self._cfg.SAMPLE_RATE, input_format="float32"
        )
        # Residual-echo discount for the per-chunk VAD energy (row 0t): the
        # far-end frame is in hand inside _process_frame, so the energy
        # stored alongside each cleaned chunk is the part NOT explained by
        # speaker playback. See ResidualEchoReference for the measurement
        # behind it. Only the energy is adjusted; the audio is untouched.
        self._residual = ResidualEchoReference(
            leak_ratio=self._cfg.AEC_RESIDUAL_LEAK_RATIO,
            tail_chunks=max(1, round(self._cfg.AEC_RESIDUAL_TAIL_MS / FRAME_MS)),
        )

        self._handle: MicTapHandle | None = None
        self._stream: sd.InputStream | None = None
        self._apm = None  # rtc.AudioProcessingModule, set on successful start()
        self._rtc = None  # the livekit.rtc module, bound lazily in start()

        self._queue: queue.Queue[tuple[np.ndarray, np.ndarray, bool] | None] | None = (
            None
        )
        self._processing_thread: threading.Thread | None = None

        # Opt-in post-AEC corpus capture (Config.AEC_CAPTURE_CORPUS, task
        # A.2) -- inactive (both None) unless the flag is on at start().
        # Runs on its OWN dedicated thread/queue, never inline on
        # aec-processing -- see _start_corpus_writer/_corpus_writer_loop.
        self._corpus_queue: queue.Queue[np.ndarray | None] | None = None
        self._corpus_thread: threading.Thread | None = None
        # Count of frames dropped to queue-overflow this session (task A.4) --
        # reset each time _start_corpus_writer() (re)starts the hook. Backs
        # the rate-limited overflow warning in _handle_corpus_queue_full.
        self._corpus_drop_count = 0

        self._near_resampler = _StreamResampler(APM_SAMPLE_RATE, APM_SAMPLE_RATE)
        self._far_resampler = _StreamResampler(APM_SAMPLE_RATE, APM_SAMPLE_RATE)
        self._near_carry = np.zeros(0, dtype=np.float32)
        self._far_carry = np.zeros(0, dtype=np.float32)

        self._mic_channels = 0
        self._lock = threading.Lock()
        self._mic_paused = False
        self._far_paused = False
        self._last_callback_time = 0.0
        # Tracks whether at least one stream callback has arrived since the
        # current stream was (re)started -- mirrors AudioRecorder's
        # _first_callback_received (recorder.py). Needed because
        # seconds_since_last_callback returns 0.0 (not "stale") while this is
        # still False, which would otherwise let is_alive read True forever
        # for a stream that never produces a single callback.
        self._first_callback_received = False
        self._atexit_registered = False

    # -- lifecycle --------------------------------------------------------

    def start(self) -> None:
        """Build the aggregate + APM and open the capture stream.

        Uses the preset ``mic_tap_handle`` from ``__init__`` if one was
        given (the startup path — see ``ScarecrowApp._start_recording``),
        otherwise builds a fresh aggregate here via
        ``create_mic_tap_aggregate`` (the mid-session rebuild path, e.g.
        ``ScarecrowApp._build_fresh_aec``).

        INV-4: never raises. Any failure (missing ``livekit``, aggregate
        construction failure, stream-open failure) leaves this capture dead
        (``is_alive`` False, drains return ``None``) so callers fall back to
        the raw mic recorder for this session.
        """
        if self._stream is not None:
            return  # already started (idempotent, mirrors AudioRecorder.start())

        try:
            from livekit import rtc
        except ImportError:
            log.warning(
                "livekit not installed — signal-level AEC unavailable, "
                "falling back to raw mic capture (INV-4)"
            )
            return
        self._rtc = rtc

        if self._preset_handle is not None:
            handle = self._preset_handle
            self._preset_handle = None
        else:
            handle = create_mic_tap_aggregate(self._mic_uid)
        if handle is None:
            log.warning(
                "mic+tap aggregate unavailable — signal-level AEC disabled "
                "for this session, falling back to raw mic capture (INV-4)"
            )
            return

        import sounddevice as sd

        stream = None
        try:
            self._apm = rtc.AudioProcessingModule(echo_cancellation=True)
            self._near_resampler = _StreamResampler(handle.sample_rate, APM_SAMPLE_RATE)
            self._far_resampler = _StreamResampler(handle.sample_rate, APM_SAMPLE_RATE)
            self._queue = queue.Queue(maxsize=_QUEUE_MAXSIZE)
            self._processing_thread = threading.Thread(
                target=self._processing_loop, name="aec-processing", daemon=True
            )
            self._processing_thread.start()

            if self._cfg.AEC_CAPTURE_CORPUS:
                self._start_corpus_writer()

            self._mic_channels = handle.mic_channels
            stream = sd.InputStream(
                device=handle.device_index,
                samplerate=handle.sample_rate,
                channels=handle.mic_channels + handle.tap_channels,
                dtype="float32",
                callback=self._callback,
            )
            stream.start()
        except Exception:
            log.exception(
                "Failed to start EchoCancelledCapture — falling back to raw "
                "mic capture (INV-4)"
            )
            if stream is not None:
                with contextlib.suppress(Exception):
                    stream.stop()
                    stream.close()
            self._stop_processing_thread()
            self._apm = None
            with contextlib.suppress(Exception):
                destroy_mic_tap_aggregate(handle)
            return

        self._handle = handle
        self._stream = stream

        if not self._atexit_registered:
            atexit.register(self._atexit_cleanup)
            self._atexit_registered = True

    def detach_mic_tap_handle(self) -> MicTapHandle | None:
        """Stop this capture while transferring ownership of its aggregate.

        The returned handle remains live and is owned by the caller. This is
        the tier-2 recovery hand-off: close the old AEC stream and processing
        thread, but do not destroy the mic+tap aggregate before the replacement
        opens its stream against it. A capture with no active or preset handle
        returns ``None``.
        """
        handle = self._handle
        if handle is None:
            handle = self._preset_handle
            self._preset_handle = None
        else:
            stream = self._stream
            if stream is not None:
                stream_error: Exception | None = None
                try:
                    stream.stop()
                except Exception as exc:
                    stream_error = exc
                try:
                    stream.close()
                except Exception as exc:
                    if stream_error is None:
                        stream_error = exc
                if stream_error is not None:
                    # Keep ownership on the old capture when the stream could
                    # not be closed; transferring the aggregate in that state
                    # would leave two live streams on one topology.
                    raise stream_error
                self._stream = None

            self._stop_processing_thread()
            self._handle = None

        if handle is None:
            return None

        self._apm = None
        self._near_carry = np.zeros(0, dtype=np.float32)
        self._far_carry = np.zeros(0, dtype=np.float32)
        return handle

    def stop(self) -> None:
        """Tear down the stream, processing thread, and aggregate.

        Safe to call even if ``start()`` never succeeded (INV-4 dead state).
        """
        if self._stream is not None:
            with contextlib.suppress(Exception):
                self._stream.stop()
                self._stream.close()
            self._stream = None

        self._stop_processing_thread()

        if self._handle is not None:
            with contextlib.suppress(Exception):
                destroy_mic_tap_aggregate(self._handle)
            self._handle = None

        self._apm = None
        self._near_carry = np.zeros(0, dtype=np.float32)
        self._far_carry = np.zeros(0, dtype=np.float32)

    def restart_stream(self, on_phase: Callable[[str], None] | None = None) -> None:
        """Reopen the capture stream in place, on the SAME existing aggregate.

        Lightweight recovery for a same-topology callback-staleness stall
        (e.g. a cold-start mic warm-up stalling the stream) -- mirrors
        ``AudioRecorder.restart_stream()`` (recorder.py), which closes and
        reopens only its own ``sd.InputStream``, not the physical device.

        Deliberately does NOT rebuild the mic+tap CoreAudio aggregate. A
        rebuild can force a PortAudio reinitialization while other streams are
        open, so this lightweight path stays on the existing aggregate and
        only cycles its AEC input stream. The app accounts for the resulting
        far-audio gap before tier-2 rebuilds; this tier-1 path is intentionally
        kept small and does not create another tap.

        ``on_phase``, if given, is called with a phase name at each boundary
        of the cycle -- ``"pre_close"``, ``"closed"``, ``"opened"``,
        ``"started"`` -- so the app watchdog can correlate the stream cycle
        with raw-mic callback freshness. Diagnostic only: exceptions from the
        hook are suppressed, and the restart proceeds identically whether or
        not it is supplied.

        Raises ``RuntimeError`` if there is no aggregate to reopen against
        (``start()`` never succeeded, or ``stop()`` already tore it down) --
        callers must fall back to a full rebuild (``stop()`` + a fresh
        ``EchoCancelledCapture``) in that case. The processing thread, APM,
        and resampler carries are untouched -- only the audio stream feeding
        them is cycled.
        """
        if self._handle is None:
            raise RuntimeError(
                "EchoCancelledCapture.restart_stream: no aggregate to reopen "
                "against (start() never succeeded or stop() already ran)"
            )

        import sounddevice as sd

        def _phase(name: str) -> None:
            # Diagnostic hook must never be able to break a recovery (INV-4).
            if on_phase is not None:
                with contextlib.suppress(Exception):
                    on_phase(name)

        _phase("pre_close")
        if self._stream is not None:
            with contextlib.suppress(Exception):
                self._stream.stop()
                self._stream.close()
            self._stream = None
        _phase("closed")

        stream = sd.InputStream(
            device=self._handle.device_index,
            samplerate=self._handle.sample_rate,
            channels=self._handle.mic_channels + self._handle.tap_channels,
            dtype="float32",
            callback=self._callback,
        )
        _phase("opened")
        # Assign BEFORE start(): if start() raises, self._stream must still
        # reference the constructed (if unstarted) stream so a subsequent
        # stop() -- e.g. the tier-2 rebuild's old_aec.stop() teardown, when
        # this raise sends the caller down that fallback path -- actually
        # closes it instead of leaking the PortAudio handle in an orphaned
        # local variable.
        self._stream = stream
        self._first_callback_received = False
        stream.start()
        _phase("started")
        self._last_callback_time = time.monotonic()

    def _stop_processing_thread(self) -> None:
        if self._queue is not None:
            with contextlib.suppress(Exception):
                self._queue.put_nowait(None)
        if self._processing_thread is not None:
            self._processing_thread.join(timeout=2.0)
            self._processing_thread = None
        self._queue = None

        # Mirrors the aec-processing teardown above -- no-op (both already
        # None) when AEC_CAPTURE_CORPUS was never on for this session.
        if self._corpus_queue is not None:
            with contextlib.suppress(Exception):
                self._corpus_queue.put_nowait(None)
        if self._corpus_thread is not None:
            self._corpus_thread.join(timeout=2.0)
            self._corpus_thread = None
        self._corpus_queue = None

    def _start_corpus_writer(self) -> None:
        """Start the dedicated ``aec-corpus-writer`` thread (opt-in).

        Best-effort (INV-6): a failure to create the sink dir or start the
        thread is logged and swallowed -- a corpus-capture problem must
        never prevent or degrade the primary AEC capture path. On failure
        both members are left/reset to None, so the ``_process_frame``
        hand-off guard (``is not None``) stays a correct no-op.
        """
        try:
            sink_dir = _corpus_sink_dir()
            sink_dir.mkdir(parents=True, exist_ok=True)
            self._corpus_queue = queue.Queue(maxsize=_CORPUS_QUEUE_MAXSIZE)
            self._corpus_drop_count = 0
            self._corpus_thread = threading.Thread(
                target=self._corpus_writer_loop,
                args=(sink_dir,),
                name="aec-corpus-writer",
                daemon=True,
            )
            self._corpus_thread.start()
        except Exception:
            log.exception(
                "Failed to start AEC corpus-capture writer -- continuing "
                "without corpus capture (INV-6)"
            )
            self._corpus_queue = None
            self._corpus_thread = None

    def _corpus_writer_loop(self, sink_dir: Path) -> None:
        """Blocking-consume post-AEC frames onto a per-session ``.wav`` sink.

        Runs entirely on the dedicated ``aec-corpus-writer`` thread --
        NEVER inline on ``aec-processing``.

        Durable close (task A.3): writes to a ``.tmp`` path and renames to
        the final ``*.wav`` name ONLY on a clean stop (the ``None``
        sentinel). Phase C's corpus glob matches final ``*.wav`` names, not
        ``*.wav.tmp`` -- so a crash / killed writer / any non-clean exit
        (exception escaping the loop) leaves the ``.tmp`` in place, orphaned
        and invisible to that glob, instead of handing consumers a
        truncated/partial recording under the final name.
        """
        q = self._corpus_queue
        if q is None:
            return

        final_path = sink_dir / f"aec-corpus-{time.strftime('%Y%m%dT%H%M%S')}.wav"
        tmp_path = final_path.with_suffix(final_path.suffix + ".tmp")
        clean_close = False
        try:
            with wave.open(str(tmp_path), "wb") as wav_file:
                wav_file.setnchannels(1)
                wav_file.setsampwidth(2)  # int16 PCM
                wav_file.setframerate(APM_SAMPLE_RATE)

                while True:
                    item = q.get()
                    try:
                        if item is None:
                            clean_close = True
                            break
                        pcm16 = np.clip(item * 32767.0, -32768, 32767).astype(np.int16)
                        wav_file.writeframes(pcm16.tobytes())
                    except Exception as exc:
                        # A genuine write failure (disk full, permission
                        # error, ...) must never propagate into AEC
                        # processing (INV-6). Surface it with a WARNING that
                        # names the failure and DISABLE the hook for the
                        # rest of this session -- nulling _corpus_queue
                        # makes _process_frame's `is not None` hand-off
                        # guard a no-op from here on, so AEC keeps running
                        # with corpus capture simply off. This is NOT a
                        # clean close (clean_close stays False): the .tmp
                        # is left orphaned, same as the crash case above --
                        # a file a failed write touched must never be
                        # exposed under the final *.wav name the Phase C
                        # glob trusts.
                        log.warning(
                            "AEC corpus writer failed to write a frame (%s) "
                            "-- disabling corpus capture for this session "
                            "(INV-6); AEC processing is unaffected",
                            exc,
                        )
                        self._corpus_queue = None
                        break
                    finally:
                        q.task_done()
            # wave.open's context manager has closed/finalized the file by
            # here (WAV header sizes patched in) -- only now is it safe to
            # expose under the final name the Phase C glob matches.
            if clean_close:
                tmp_path.replace(final_path)
        except Exception:
            log.exception("AEC corpus writer failed for sink %s", tmp_path)

    def _atexit_cleanup(self) -> None:
        """Safety net: tear down on process exit (mirrors audio_tap.py's)."""
        with contextlib.suppress(Exception):
            self.stop()

    def pause(self, *, mic: bool = True, far: bool = True) -> None:
        """Pause selected paths while keeping the aggregate/stream alive.

        Cheap resume — no device churn, unlike a stop()/start() cycle.
        """
        with self._lock:
            if mic:
                self._mic_paused = True
            if far:
                self._far_paused = True

    def resume(self, *, mic: bool = True, far: bool = True) -> None:
        """Resume selected paths without reopening the aggregate/stream."""
        with self._lock:
            if mic:
                self._mic_paused = False
            if far:
                self._far_paused = False

    # -- capture path ------------------------------------------------------

    def _callback(self, indata: np.ndarray, _frames: int, _time, status) -> None:
        """PortAudio callback — must stay fast, no DSP here."""
        try:
            self._callback_inner(indata, status)
        except Exception:
            log.exception("Unexpected error in AEC audio callback")

    def _callback_inner(self, indata: np.ndarray, status) -> None:
        self._last_callback_time = time.monotonic()
        self._first_callback_received = True
        if status:
            log.warning("AEC aggregate stream status: %s", status)

        with self._lock:
            mic_paused = self._mic_paused
            far_paused = self._far_paused
        if mic_paused and far_paused:
            return

        mic_channels = self._mic_channels
        far_block = np.ascontiguousarray(
            indata[:, mic_channels:].mean(axis=1), dtype=np.float32
        )
        if not far_paused:
            self._tee_far_frames(far_block)
        if far_paused:
            far_block = np.zeros_like(far_block)
        if not mic_paused:
            mic_block = np.ascontiguousarray(
                indata[:, :mic_channels].mean(axis=1), dtype=np.float32
            )
        else:
            # Keep the near stream frame-for-frame with the live far stream
            # while muted.  An empty near block lets the far resampler/carry
            # run ahead, so the first unmuted block is paired with stale
            # system audio and AEC can feed that audio into the mic lane.
            mic_block = np.zeros_like(far_block)
        if self._queue is not None and (not mic_paused or not far_paused):
            with contextlib.suppress(queue.Full):
                # Carry the pause bit through the queue: the processing thread
                # may observe a later resume before this callback's block is
                # processed, but muted output must never enter the STT buffer.
                self._queue.put_nowait((mic_block, far_block, mic_paused))

    def _tee_far_frames(self, far_block: np.ndarray) -> None:
        """Hand raw far frames to the holder's current sink without waiting.

        Delivery goes through ``holder.deliver`` rather than a read-then-call
        on ``holder.target``: the read and the call must not be separable by a
        rotation swap, or the frame lands in neither segment (see
        ``FarFrameSinkHolder``). Uncontended in the common case -- only a live
        rotation makes this wait, and only for one hand-off.
        """
        holder = self._far_sink_holder
        if holder is None:
            return
        try:
            delivered = holder.deliver(far_block)
        except Exception:
            log.exception("AEC far-frame tee failed (INV-6)")
            return
        if not delivered and holder.required and not self._far_sink_warned:
            self._far_sink_warned = True
            log.error("AEC far-frame tee has no active system-audio sink (INV-6)")

    def _processing_loop(self) -> None:
        q = self._queue
        if q is None:
            return
        while True:
            item = q.get()
            try:
                if item is None:
                    break
                self._process_pair(*item)
            except Exception:
                log.exception("AEC processing loop error")
            finally:
                q.task_done()

    def _process_pair(
        self,
        mic_block: np.ndarray,
        far_block: np.ndarray,
        mic_paused: bool = False,
    ) -> None:
        near_16k = self._near_resampler.push(mic_block)
        far_16k = self._far_resampler.push(far_block)
        self._near_carry = np.concatenate([self._near_carry, near_16k])
        self._far_carry = np.concatenate([self._far_carry, far_16k])

        n_frames = min(len(self._near_carry), len(self._far_carry)) // FRAME_SAMPLES
        for i in range(n_frames):
            s = i * FRAME_SAMPLES
            e = s + FRAME_SAMPLES
            near_chunk = self._near_carry[s:e]
            far_chunk = self._far_carry[s:e]
            # 10ms guard: a non-exact-FRAME_SAMPLES AudioFrame is a Rust
            # SIGABRT (aec3_ceiling.py's module docstring), not a catchable
            # exception -- the slicing above guarantees exact-length frames,
            # this is defense-in-depth against a future refactor breaking that.
            if len(near_chunk) != FRAME_SAMPLES or len(far_chunk) != FRAME_SAMPLES:
                raise RuntimeError(
                    f"AEC frame guard violated: near={len(near_chunk)} "
                    f"far={len(far_chunk)}, expected {FRAME_SAMPLES} samples "
                    "each -- refusing to risk an APM SIGABRT"
                )
            self._process_frame(near_chunk, far_chunk, retain_output=not mic_paused)

        used = n_frames * FRAME_SAMPLES
        self._near_carry = self._near_carry[used:]
        self._far_carry = self._far_carry[used:]

    def _process_frame(
        self,
        near_f32: np.ndarray,
        far_f32: np.ndarray,
        *,
        retain_output: bool = True,
    ) -> None:
        near_i16 = np.clip(near_f32 * 32767.0, -32768, 32767).astype(np.int16)
        far_i16 = np.clip(far_f32 * 32767.0, -32768, 32767).astype(np.int16)

        far_frame = self._rtc.AudioFrame(
            far_i16.tobytes(), APM_SAMPLE_RATE, 1, FRAME_SAMPLES
        )
        near_frame = self._rtc.AudioFrame(
            near_i16.tobytes(), APM_SAMPLE_RATE, 1, FRAME_SAMPLES
        )
        # far (reverse/reference stream) BEFORE near -- proven order in
        # benchmarks/aec_spike/aec3_ceiling.py's _run_apm.
        self._apm.process_reverse_stream(far_frame)
        self._apm.process_stream(near_frame)

        # The muted near frames above are still consumed by AEC so its
        # reference stream remains aligned, but they are never admitted to
        # the transcription buffer or optional corpus sink.
        if not retain_output:
            return

        cleaned_i16 = np.frombuffer(near_frame.data, dtype=np.int16)
        cleaned_f32 = cleaned_i16.astype(np.float32) / 32768.0

        # RMS from the pre-gain cleaned signal, mirroring AudioRecorder's
        # pre-gain RMS convention (recorder.py's _callback_inner), then
        # discounted by the far-end level so residual speaker bleed does not
        # score as speech (row 0t). With no far signal (no system audio)
        # this is exactly the cleaned RMS.
        rms = self._residual.near_energy(frame_rms(cleaned_f32), frame_rms(far_f32))

        # cfg.MIC_GAIN applied exactly as the recorder applies it (PM-8),
        # adapted to this path's float32 domain (recorder gains in int16).
        gain = self._cfg.MIC_GAIN
        if gain != 1.0:
            gained = np.clip(cleaned_f32 * gain, -1.0, 1.0).astype(np.float32)
        else:
            gained = cleaned_f32

        # Opt-in post-AEC corpus capture (Config.AEC_CAPTURE_CORPUS, task
        # A.2): non-blocking hand-off to the dedicated aec-corpus-writer
        # thread -- .copy() because `gained` may alias a reused frame
        # buffer. A full queue (task A.4) drops the OLDEST pending frame
        # rather than the newest -- see _handle_corpus_queue_full -- and
        # this never blocks / never raises into this (aec-processing)
        # thread (INV-6).
        if self._corpus_queue is not None:
            try:
                self._corpus_queue.put_nowait(gained.copy())
            except queue.Full:
                self._handle_corpus_queue_full(gained)

        self._buffer.append(gained, rms)

    def _handle_corpus_queue_full(self, gained: np.ndarray) -> None:
        """Corpus queue is full -- drop the OLDEST pending frame, not the
        newest (task A.4), then admit the newest frame in its place.

        Runs on the aec-processing thread as part of the non-blocking
        hand-off in ``_process_frame`` -- ``get_nowait``/``put_nowait`` only,
        never blocks, and any (queue.Empty/queue.Full) race against the
        concurrently-draining aec-corpus-writer thread is swallowed: if the
        writer already made room between our failed ``put_nowait`` and this
        call, that's fine, we simply admit the new frame directly.

        ``task_done()`` after the manual ``get_nowait()`` is required to
        keep ``queue.Queue``'s internal unfinished-tasks count balanced --
        this thread is "consuming" that dropped item instead of the writer
        thread, but the accounting contract (one ``task_done()`` per
        ``get()``) is the same regardless of which thread does it; skipping
        it would make a caller's ``corpus_queue.join()`` hang forever after
        a drop.

        The WARNING is rate-limited (see ``_CORPUS_OVERFLOW_WARN_EVERY``):
        the first drop of a session always warns, then every Nth drop
        thereafter, so a sustained overflow (e.g. a disk that can't keep up)
        logs steadily instead of flooding at frame rate.
        """
        q = self._corpus_queue
        if q is None:
            return
        with contextlib.suppress(queue.Empty):
            q.get_nowait()
            q.task_done()
        with contextlib.suppress(queue.Full):
            q.put_nowait(gained.copy())

        self._corpus_drop_count += 1
        if (
            self._corpus_drop_count == 1
            or self._corpus_drop_count % _CORPUS_OVERFLOW_WARN_EVERY == 0
        ):
            log.warning(
                "AEC corpus queue full -- dropped oldest pending frame "
                "(drop #%d this session) to admit the newest; sustained "
                "drops mean the corpus writer can't keep up with capture",
                self._corpus_drop_count,
            )

    # -- duck-typed mic-slot surface ---------------------------------------

    def drain_buffer(self) -> np.ndarray | None:
        """Return accumulated cleaned-mic audio since the last drain.

        Float32 normalized to [-1, 1] at ``cfg.SAMPLE_RATE`` — same contract
        as ``AudioRecorder.drain_buffer``. ``None`` when empty, including
        the INV-4 dead-capture case (nothing was ever buffered).
        """
        return self._buffer.drain_buffer()

    def drain_buffer_with_energies(self) -> tuple[np.ndarray, list[float]] | None:
        """Flush everything buffered, returning ``(audio, chunk_energies)``.

        Same contract as ``AudioRecorder.drain_buffer_with_energies`` (A1.1):
        the force-flush call sites in ``BatchCoordinator`` (``pause_drain``
        Stage 2, both ``boundary_drain`` variants) call this on whichever
        object ``ScarecrowApp._stt_mic_source()`` returns, and that is this
        class whenever AEC is live. It was missing here until 2026-09-05
        (row 0t work): those sites raised ``AttributeError`` against a live
        AEC capture. ``None`` when empty.
        """
        return self._buffer.drain_buffer_with_energies()

    def drain_to_silence(
        self,
        silence_threshold: float | None = None,
        min_silence_ms: int | None = None,
        max_buffer_seconds: float | None = None,
    ) -> tuple[np.ndarray, list[float]] | None:
        """Drain audio up to the most recent silence boundary.

        Same contract as ``AudioRecorder.drain_to_silence`` (defaults come
        from this capture's ``Config``); the scan itself is delegated to the
        shared ``ChunkBuffer`` (Stage C extraction).
        """
        if silence_threshold is None:
            silence_threshold = self._cfg.VAD_SILENCE_THRESHOLD
        if min_silence_ms is None:
            min_silence_ms = self._cfg.VAD_MIN_SILENCE_MS
        if max_buffer_seconds is None:
            max_buffer_seconds = self._cfg.VAD_MAX_BUFFER_SECONDS

        return self._buffer.drain_to_silence(
            silence_threshold, min_silence_ms, max_buffer_seconds
        )

    @property
    def buffer_seconds(self) -> float:
        return self._buffer.buffer_seconds

    @property
    def seconds_since_last_callback(self) -> float:
        """Seconds since the last audio callback. High = device/stream loss."""
        if self._last_callback_time == 0.0:
            return 0.0
        return time.monotonic() - self._last_callback_time

    @property
    def has_received_callback(self) -> bool:
        """True if at least one stream callback has arrived since (re)start.

        Mirrors ``AudioRecorder.has_received_callback``. Lets a caller
        distinguish "never warmed up yet" from "was alive, now dead" --
        ``seconds_since_last_callback`` reads 0.0 (not stale) the entire time
        this is False, which would otherwise mask an eternally-stuck cold
        start as indefinitely healthy.
        """
        return self._first_callback_received

    @property
    def aggregate_uid(self) -> str | None:
        """UID of the live mic+tap aggregate, or None if none is open yet.

        Exposed so ``ScarecrowApp`` can exclude its OWN aggregate's UID from the
        device-topology staleness compare. Every rebuild mints a FRESH aggregate
        UID, so without this exclusion the app's own churn would read as an
        external device swap and loop the refresh forever (CR-1). Reads the live
        ``_handle`` first; before ``start()`` consumes it, falls back to the
        preset handle so the UID is queryable across the whole lifecycle.
        """
        if self._handle is not None:
            return self._handle.aggregate_uid
        if self._preset_handle is not None:
            return self._preset_handle.aggregate_uid
        return None

    @property
    def is_alive(self) -> bool:
        """Callback-fresh ∧ stream open ∧ APM healthy (aggregate + thread up)."""
        if self._handle is None or self._stream is None:
            return False
        if self._processing_thread is None or not self._processing_thread.is_alive():
            return False
        return self.seconds_since_last_callback < STALENESS_THRESHOLD_SECONDS
