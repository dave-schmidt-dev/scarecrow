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
import uuid
from collections import deque
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

from scarecrow import config
from scarecrow.audio_tap import (
    create_mic_tap_aggregate,
    destroy_mic_tap_aggregate,
    release_held_stream,
)
from scarecrow.audio_tap_allocation import PartialTapAllocationError
from scarecrow.audio_util import ChunkBuffer, ResidualEchoReference
from scarecrow.config import Config
from scarecrow.session_layout import SUPPORT_AUDIO_PREFIX

from .components import (
    AECTerminalError,
    AECTerminalOutcome,
    FarFrameSinkHolder,
    _StreamResampler,
)
from .constants import (
    _QUEUE_MAXSIZE,
    APM_SAMPLE_RATE,
    FRAME_MS,
    log,
)
from .corpus import (
    CorpusWriterMixin,
)
from .processing import ProcessingMixin
from .query import QueryMixin
from .support_archive import SupportArchive, exact_input_ratio
from .suspend import SuspendMixin

if TYPE_CHECKING:
    from collections.abc import Callable

    import sounddevice as sd

    from scarecrow.audio_tap import MicTapHandle


class EchoCancelledCapture(
    CorpusWriterMixin, ProcessingMixin, QueryMixin, SuspendMixin
):
    """Mic+tap aggregate capture with continuous AEC3 cleaning (Stage C).

    Duck-typed to the ``mic`` slot ``BatchCoordinator`` uses — see module
    docstring. It may write a separately typed near-input replay asset when
    bound to a session registry; the raw archive/meter path remains distinct.
    It exposes no ``peak_level`` (``AudioRecorder`` keeps that, WR-1).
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
        self._partial_allocation_error: PartialTapAllocationError | None = None
        self._stream: sd.InputStream | None = None
        self._apm = None  # rtc.AudioProcessingModule, set on successful start()
        self._rtc = None  # the livekit.rtc module, bound lazily in start()

        self._queue: queue.Queue[tuple] | None = None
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
        self._near_provenance_carry: list[tuple[str, int]] = []

        self._mic_channels = 0
        self._lock = threading.Lock()
        self._mic_paused = False
        self._far_paused = False
        self._last_callback_time = 0.0
        self._first_callback_monotonic_ns: int | None = None
        self._callback_silence_diagnostic = {
            "active": False,
            "callbacks": 0,
            "mic_samples": 0,
            "mic_exact_zero_samples": 0,
            "system_samples": 0,
            "system_exact_zero_samples": 0,
        }
        self._is_suspended = False
        self._resume_failed = False
        self._was_alive_at_suspend = False
        # Tracks whether at least one stream callback has arrived since the
        # current stream was (re)started -- mirrors AudioRecorder's
        # _first_callback_received (recorder.py). Needed because
        # seconds_since_last_callback returns 0.0 (not "stale") while this is
        # still False, which would otherwise let is_alive read True forever
        # for a stream that never produces a single callback.
        self._first_callback_received = False
        self._atexit_registered = False
        self._callback_condition = threading.Condition()
        self._callback_admission = False
        self._callbacks_inflight = 0
        self._opens_inflight = 0
        self._opening_thread = None
        self._terminal_requested = False
        # Saturated records retain the first failures for terminal evidence.
        self._callback_errors: deque[str] = deque(maxlen=16)
        self._dsp_errors: deque[str] = deque(maxlen=16)
        self._corpus_errors = []
        # Audio lost before AEC, surfaced by the owner's monitor (drop_counts).
        self._queue_drops = 0
        self._input_overflows = 0
        self._processing_stop = threading.Event()
        self._corpus_stop = threading.Event()
        self._corpus_worker_queue = None
        self._corpus_archive_closed = None
        self._terminal_outcome = None
        self._terminal_lock = threading.Lock()
        self._terminal_thread = None
        self._support_binding = None
        self._support_archive: SupportArchive | None = None
        self._support_archive_closed: bool | None = None
        self._support_context = None

    # -- lifecycle --------------------------------------------------------

    def start(self) -> None:
        """Build one aggregate/APM/stream under source-owned open admission.

        Missing dependencies and safely closed startup failures degrade to raw
        capture. Unproven cleanup raises ``AECTerminalError`` and retains all
        unresolved resources; another start cannot overwrite their ownership.
        """
        if self._terminal_outcome is not None and not self._terminal_outcome.ok:
            raise AECTerminalError(self._terminal_outcome)
        with self._callback_condition:
            if self._opens_inflight:
                raise RuntimeError("AEC source open is already in flight")
            if self._stream is not None:
                return
            if self._terminal_requested:
                if self._terminal_outcome is None or not self._terminal_outcome.ok:
                    raise RuntimeError("AEC source termination is in flight")
                self._terminal_requested = False
        if self._handle is not None or self._processing_thread is not None:
            raise RuntimeError("AEC source retains unresolved startup resources")

        admitted = False
        try:
            with self._open_admission():
                admitted = True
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
                    try:
                        handle = create_mic_tap_aggregate(self._mic_uid)
                    except PartialTapAllocationError as exc:
                        # Retain before _open_admission drops its in-flight count:
                        # a concurrent Stop must observe this ownership failure.
                        with self._callback_condition:
                            self._partial_allocation_error = exc
                        raise
                if handle is None:
                    log.warning(
                        "mic+tap aggregate unavailable — signal-level AEC disabled "
                        "for this session, falling back to raw mic capture (INV-4)"
                    )
                    return
                self._handle = handle
                with self._callback_condition:
                    if self._terminal_requested:
                        raise RuntimeError("AEC startup superseded by termination")
                self._callback_errors.clear()
                self._dsp_errors.clear()
                self._corpus_errors.clear()
                self._corpus_archive_closed = None
                self._processing_stop.clear()
                self._corpus_stop.clear()
                self._near_carry = np.zeros(0, dtype=np.float32)
                self._far_carry = np.zeros(0, dtype=np.float32)
                self._near_provenance_carry = []
                self._processed_policy_epoch = None
                self._first_callback_received = False
                self._last_callback_time = 0.0
                self._first_callback_monotonic_ns = None
                self._is_suspended = False
                self._resume_failed = False
                self._was_alive_at_suspend = False
                self._apm = rtc.AudioProcessingModule(echo_cancellation=True)
                self._near_resampler = _StreamResampler(
                    handle.sample_rate, APM_SAMPLE_RATE
                )
                self._far_resampler = _StreamResampler(
                    handle.sample_rate, APM_SAMPLE_RATE
                )
                self._support_archive = None
                self._support_archive_closed = None
                self._support_context = None
                self._start_support_archive(handle.sample_rate)
                self._queue = queue.Queue(maxsize=_QUEUE_MAXSIZE)
                self._processing_thread = threading.Thread(
                    target=self._processing_loop, name="aec-processing", daemon=True
                )
                self._processing_thread.start()
                if self._cfg.AEC_CAPTURE_CORPUS:
                    self._start_corpus_writer()
                self._mic_channels = handle.mic_channels
                import sounddevice as sd

                stream = sd.InputStream(
                    device=handle.device_index,
                    samplerate=handle.sample_rate,
                    channels=handle.mic_channels + handle.tap_channels,
                    dtype="float32",
                    callback=self._callback,
                )
                self._stream = stream
                release_held_stream(handle)
                with self._callback_condition:
                    if self._terminal_requested:
                        raise RuntimeError("AEC startup superseded by termination")
                    self._callback_admission = True
                stream.start()
                self._is_suspended = False
                self._resume_failed = False
                self._was_alive_at_suspend = False
        except Exception as startup_error:
            if not admitted:
                raise
            log.exception(
                "Failed to start EchoCancelledCapture — falling back to raw "
                "mic capture (INV-4)"
            )
            try:
                self.stop()
            except AECTerminalError as cleanup_error:
                if self._partial_allocation_error is not None:
                    raise cleanup_error from startup_error
                outcome = replace(
                    cleanup_error.outcome, startup_error=str(startup_error)
                )
                self._terminal_outcome = outcome
                raise AECTerminalError(outcome) from startup_error
            return

        if not self._atexit_registered:
            atexit.register(self._atexit_cleanup)
            self._atexit_registered = True

    def _terminate_source(self, *, deadline=None, transfer=False):
        """Retain every unresolved ownership reference on terminal failure."""
        deadline = time.monotonic() + 4.0 if deadline is None else deadline
        if not self._terminal_lock.acquire(
            timeout=max(0.0, deadline - time.monotonic())
        ):
            with self._callback_condition:
                callbacks = self._callbacks_inflight == 0
                opens = self._opens_inflight == 0
            dsp = self._processing_thread
            corpus = self._corpus_thread
            raise AECTerminalError(
                AECTerminalOutcome(
                    callbacks_terminated=callbacks,
                    opens_terminated=opens,
                    dsp_terminated=opens and (dsp is None or not dsp.is_alive()),
                    corpus_terminated=corpus is None or not corpus.is_alive(),
                    deadline_exceeded=True,
                    errors=("terminal operation remains in flight",),
                )
            )
        self._terminal_thread = threading.current_thread()
        try:
            with self._callback_condition:
                cached = self._terminal_outcome
            if cached is not None:
                if not cached.ok:
                    raise AECTerminalError(cached)
                return cached, None
            outcome = self._stop_processing_thread(deadline)
            errors = list(outcome.errors)
            support = self._support_archive
            if support is not None and self._support_archive_closed is None:
                residuals = {
                    "near_carry_samples": outcome.near_residual_samples,
                    "far_carry_samples": outcome.far_residual_samples,
                    "near_resampler_tail": self._near_resampler._carry_sample
                    is not None,
                    "far_resampler_tail": self._far_resampler._carry_sample is not None,
                    "near_carry_callback_extents": [
                        list(row) for row in self._near_provenance_carry
                    ],
                }
                self._support_archive_closed = support.finish(
                    dsp_exited=bool(
                        outcome.callbacks_terminated and outcome.dsp_terminated
                    ),
                    residuals=residuals,
                    deadline=deadline,
                )
            hold = False
            stream_closed = self._stream is None and outcome.opens_terminated
            handle = self._handle
            if handle is None:
                handle = self._preset_handle
            released = handle is None and outcome.opens_terminated
            partial_error = self._partial_allocation_error
            if partial_error is not None:
                released = False
                errors.append(str(partial_error))
            if (
                outcome.callbacks_terminated
                and outcome.opens_terminated
                and outcome.dsp_terminated
            ):
                stream = self._stream
                if stream is not None:
                    stream_errors = []
                    try:
                        stream.stop()
                    except Exception as exc:
                        stream_errors.append(f"stream close: {exc}")
                    late = outcome.deadline_exceeded or time.monotonic() > deadline
                    # A transferred aggregate must keep one stream open, so the
                    # next owner closes this one (MicTapHandle.held_stream). A
                    # transfer that is going to fail closes everything here.
                    hold = (
                        transfer
                        and handle is not None
                        and outcome.corpus_terminated
                        and not (errors or stream_errors or late)
                    )
                    transfer = hold
                    if not hold:
                        try:
                            stream.close()
                        except Exception as exc:
                            stream_errors.append(f"stream close: {exc}")
                    errors.extend(stream_errors)
                    if not stream_errors:
                        if hold:
                            handle.held_stream = stream
                        self._stream = None
                        stream_closed = True
                if stream_closed and outcome.corpus_terminated and handle is not None:
                    try:
                        if not transfer:
                            destroy_mic_tap_aggregate(handle)
                        self._handle = None
                        self._preset_handle = None
                        released = True
                    except Exception as exc:
                        errors.append(f"aggregate close: {exc}")
                if stream_closed and released and outcome.corpus_terminated:
                    self._apm = None
            outcome = replace(
                outcome,
                stream_closed=stream_closed,
                aggregate_released=released,
                # A completed hand-over stands; its deadline was checked above.
                deadline_exceeded=outcome.deadline_exceeded
                or (not hold and time.monotonic() > deadline),
                errors=tuple(errors),
                startup_error=str(partial_error.setup_error)
                if partial_error is not None
                else outcome.startup_error,
            )
            self._terminal_outcome = outcome
            if not outcome.ok:
                raise AECTerminalError(outcome)
            return outcome, handle if transfer else None

        finally:
            self._terminal_thread = None
            self._terminal_lock.release()

    def detach_mic_tap_handle(
        self, *, deadline: float | None = None
    ) -> MicTapHandle | None:
        """Transfer the exact aggregate only after proven source termination.

        The handle carries this capture's stopped stream; whoever starts on or
        destroys the aggregate closes it.
        """
        _, handle = self._terminate_source(deadline=deadline, transfer=True)
        return handle

    def bind_support_archive(
        self, session_dir: Path, recording_id: str, registry, capture_generation: int
    ) -> None:
        """Bind optional support identity before start; no rate is guessed here."""
        if self._stream is not None:
            raise RuntimeError("cannot bind AEC support archive after stream start")
        self._support_binding = (
            Path(session_dir),
            recording_id,
            registry,
            capture_generation,
        )

    def _start_support_archive(self, input_rate: object) -> None:
        """Start support capture only when the real input rate maps by integers."""
        if self._support_binding is None or exact_input_ratio(input_rate) is None:
            return
        from scarecrow.source_sample_clock import ClockContext, canonical_digest

        input_rate = int(input_rate)
        session_dir, recording_id, registry, generation = self._support_binding
        try:
            segment = registry.next_support_segment()
            asset_id = (
                SUPPORT_AUDIO_PREFIX
                if segment == 1
                else f"{SUPPORT_AUDIO_PREFIX}_seg{segment}"
            )
            context = ClockContext(
                recording_id=recording_id,
                capture_generation=generation,
                source="mic",
                segment_id=str(segment),
                audio_asset_id=asset_id,
                clock_epoch_id=uuid.uuid4().hex,
                sample_rate=APM_SAMPLE_RATE,
                channel_layout=("ch0",),
                config_digest=canonical_digest(
                    {
                        "asset_role": "aec_near_support",
                        "input_rate": input_rate,
                        "apm_rate": APM_SAMPLE_RATE,
                    }
                ),
                routing_revision=None,
                aec_revision="webrtc-aec3-near-input-v1",
                resource_incarnation=f"aec-{uuid.uuid4().hex}",
            )
            self._support_context = context
            self._support_archive = SupportArchive(
                session_dir, registry, context, input_rate
            )
            self._support_archive_closed = None
        except Exception as exc:
            log.warning(
                "AEC near support archive not started (%s); transcription continues",
                type(exc).__name__,
            )
            self._support_archive = None
            self._support_context = None

    def stop(self, *, deadline: float | None = None) -> AECTerminalOutcome:
        """Prove terminal quiescence or raise with retained typed evidence.

        The default bound is one shared four-second deadline. Hardware calls
        cannot be cancelled; an elapsed deadline never proves their completion.
        Cleaned buffers and unprocessed near/far residuals survive this call.
        """
        outcome, _ = self._terminate_source(deadline=deadline)
        return outcome

    def restart_stream(self, on_phase: Callable[[str], None] | None = None) -> None:
        """Reopen the capture stream in place, on the SAME existing aggregate.

        Lightweight recovery for a same-topology callback-staleness stall
        (e.g. a cold-start mic warm-up stalling the stream) -- mirrors
        ``AudioRecorder.restart_stream()`` (recorder.py), which closes and
        reopens only its own ``sd.InputStream``, not the physical device.

        Deliberately does NOT rebuild the mic+tap CoreAudio aggregate. A
        rebuild can force a PortAudio reinitialization while other streams are
        open, so this lightweight path stays on the existing aggregate and
        only cycles its AEC input stream. The new stream is opened before the
        old one is closed, because an aggregate whose last stream closes
        delivers only silence afterwards (``MicTapHandle.held_stream``). The app
        accounts for the resulting far-audio gap before tier-2 rebuilds; this
        tier-1 path is intentionally kept small and does not create another tap.

        ``on_phase``, if given, is called with a phase name at each boundary
        of the cycle -- ``"pre_close"``, ``"opened"``, ``"closed"``,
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
        if self._terminal_outcome is not None and not self._terminal_outcome.ok:
            raise AECTerminalError(self._terminal_outcome)
        if getattr(self, "_resume_failed", False):
            raise RuntimeError(
                "EchoCancelledCapture.restart_stream refused: stream resume failed"
            )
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
        if self._support_archive is not None:
            self._support_archive.record_event("stream_restart", phase="pre_close")
        deadline = time.monotonic() + 4.0
        if not self._fence_callbacks(deadline, terminal=False):
            outcome = AECTerminalOutcome(False, False, False, deadline_exceeded=True)
            self._terminal_outcome = outcome
            raise AECTerminalError(outcome)
        with self._open_admission():
            old = self._stream

            def _fail(*errors: str) -> AECTerminalError:
                outcome = AECTerminalOutcome(
                    True,
                    False,
                    False,
                    errors=errors,
                    deadline_exceeded=time.monotonic() > deadline,
                )
                self._terminal_outcome = outcome
                return AECTerminalError(outcome)

            if old is not None:
                try:
                    old.stop()
                except Exception as exc:
                    raise _fail(f"restart stream close: {exc}") from exc
                if time.monotonic() > deadline:
                    raise _fail()
            with self._callback_condition:
                if self._terminal_requested:
                    raise RuntimeError("AEC reopen superseded by termination")
            # If this raises, the stopped old stream stays assigned, so the
            # tier-2 rebuild still finds it and can hold the aggregate open.
            stream = sd.InputStream(
                device=self._handle.device_index,
                samplerate=self._handle.sample_rate,
                channels=self._handle.mic_channels + self._handle.tap_channels,
                dtype="float32",
                callback=self._callback,
            )
            _phase("opened")
            if old is not None:
                try:
                    old.close()
                except Exception as exc:
                    # The old stream stays owned as unproven; drop the unused one.
                    errors = [f"restart stream close: {exc}"]
                    try:
                        stream.close()
                    except Exception as unused_exc:
                        self._handle.held_stream = stream
                        errors.append(f"replacement stream close: {unused_exc}")
                    raise _fail(*errors) from exc
            _phase("closed")
            # Assign BEFORE start(): if start() raises, self._stream must still
            # reference the constructed (if unstarted) stream so a subsequent
            # stop() closes it instead of leaking the PortAudio handle.
            self._stream = stream
            self._first_callback_received = False
            self._first_callback_monotonic_ns = None
            self._arm_callback_silence_diagnostic()
            with self._callback_condition:
                if self._terminal_requested or time.monotonic() > deadline:
                    raise RuntimeError("AEC reopen superseded or past deadline")
                self._callback_admission = True
            try:
                stream.start()
            except Exception:
                with self._callback_condition:
                    self._callback_admission = False
                raise
            _phase("started")
            self._last_callback_time = time.monotonic()
            self._is_suspended = False
            if self._support_archive is not None:
                self._support_archive.record_event("stream_restart", phase="started")

    def pause(self, *, mic: bool = True, far: bool = True) -> None:
        """Pause selected paths while keeping the aggregate/stream alive.

        Cheap resume — no device churn, unlike a stop()/start() cycle.
        """
        with self._lock:
            if mic:
                self._mic_paused = True
            if far:
                self._far_paused = True
            mic_muted, far_muted = self._mic_paused, self._far_paused
        if self._support_archive is not None:
            self._support_archive.record_event(
                "mute_state", mic_muted=mic_muted, far_muted=far_muted
            )

    def resume(self, *, mic: bool = True, far: bool = True) -> None:
        """Resume selected paths without reopening the aggregate/stream."""
        with self._lock:
            if mic:
                self._mic_paused = False
            if far:
                self._far_paused = False
            mic_muted, far_muted = self._mic_paused, self._far_paused
        if self._support_archive is not None:
            self._support_archive.record_event(
                "mute_state", mic_muted=mic_muted, far_muted=far_muted
            )
