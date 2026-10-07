"""
EchoCancelledCapture, composed: construction, mic-tap start/stop/restart lifecycle,
drain/query API.
"""

from __future__ import annotations

import atexit
import contextlib
import queue
import threading
import time
from typing import TYPE_CHECKING

import numpy as np

from scarecrow import config
from scarecrow.audio_tap import create_mic_tap_aggregate, destroy_mic_tap_aggregate
from scarecrow.audio_util import ChunkBuffer, ResidualEchoReference
from scarecrow.config import Config

from .components import FarFrameSinkHolder, _StreamResampler
from .constants import (
    _QUEUE_MAXSIZE,
    APM_SAMPLE_RATE,
    FRAME_MS,
    STALENESS_THRESHOLD_SECONDS,
    log,
)
from .corpus import (
    CorpusWriterMixin,
)
from .processing import ProcessingMixin

if TYPE_CHECKING:
    from collections.abc import Callable

    import sounddevice as sd

    from scarecrow.audio_tap import MicTapHandle


class EchoCancelledCapture(CorpusWriterMixin, ProcessingMixin):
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

    def drain_buffer_with_spans(self):
        """Flush-all drain paired atomically with its frozen source span map."""
        return self._buffer.drain_buffer_with_spans()

    def drain_to_silence_with_spans(
        self,
        silence_threshold: float | None = None,
        min_silence_ms: int | None = None,
        max_buffer_seconds: float | None = None,
    ):
        """``drain_to_silence`` returning a ``SourceDrain`` (audio + span map)."""
        if silence_threshold is None:
            silence_threshold = self._cfg.VAD_SILENCE_THRESHOLD
        if min_silence_ms is None:
            min_silence_ms = self._cfg.VAD_MIN_SILENCE_MS
        if max_buffer_seconds is None:
            max_buffer_seconds = self._cfg.VAD_MAX_BUFFER_SECONDS
        return self._buffer.drain_to_silence_with_spans(
            silence_threshold, min_silence_ms, max_buffer_seconds
        )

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
