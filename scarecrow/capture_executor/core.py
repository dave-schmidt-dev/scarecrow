"""
HeadlessCaptureExecutor, composed from the mixins: init and the
start/stop/pause/resume/discard lifecycle entry points.
"""

from __future__ import annotations

import contextlib
import threading
import time
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING

from scarecrow.aec_recovery import (
    AECRecoveryPolicy,
)
from scarecrow.capture_factories import CaptureFactories
from scarecrow.capture_resources import ResourceState
from scarecrow.runtime_protocol import (
    RuntimeErrorCode,
)

from .aec_recovery import AecRecoveryMixin
from .base import CaptureExecutor
from .controls import CaptureControlsMixin
from .devices import DeviceControlMixin
from .monitoring import MonitoringMixin
from .postprocessing import PostprocessingMixin
from .primitives import (
    _SLOW_PAUSE_RESOURCE,
    RuntimeCommandError,
    log,
)
from .rotation import RotationMixin
from .status import StatusMixin
from .teardown import TeardownMixin

if TYPE_CHECKING:
    from scarecrow.native_runtime import RuntimeCoordinator


class HeadlessCaptureExecutor(
    StatusMixin,
    DeviceControlMixin,
    MonitoringMixin,
    RotationMixin,
    AecRecoveryMixin,
    TeardownMixin,
    PostprocessingMixin,
    CaptureExecutor,
):
    """Own real Scarecrow capture, batching, recovery, and teardown.

    This is the concrete owner used by the native bridge and can also be
    embedded by the TUI.  Imports of audio/model implementations stay lazy so
    protocol tests do not open devices or require a speech daemon.  Factories
    are injectable for deterministic tests, but the default path constructs
    the same ``Session``/``AudioRecorder``/AEC/aggregate stack as Scarecrow's
    attended recorder.
    """

    # These resource effects belong to the concrete headless owner; the base
    # adapter deliberately exposes only the presentation control contract.
    _init_system_boundary = CaptureControlsMixin._init_system_boundary
    _close_system_boundary = CaptureControlsMixin._close_system_boundary
    _resume_system_boundary = CaptureControlsMixin._resume_system_boundary
    _start_controlled_source = CaptureControlsMixin._start_controlled_source

    _WARMUP_SECONDS = 10.0
    _CAPTURE_STALE_SECONDS = 2.0
    # Writers get twice the callback deadline so normal queue scheduling and
    # short filesystem flushes cannot outpace a healthy capture false-positive.
    _WRITER_STALE_SECONDS = 4.0
    _RECOVERY_BACKOFF_SECONDS = 3.0
    _MAX_RECOVERY_ATTEMPTS = 3

    def __init__(
        self,
        *,
        cfg=None,
        preferences_store=None,
        app_inventory=None,
        routing_binding=None,
        system_provenance=None,
        strict_system_routing: bool = False,
        transcriber=None,
        sys_audio: bool = True,
        mic_muted: bool = False,
        sys_muted: bool = False,
        mic_tap_handle: object | None = None,
        session_factory: Callable[..., object] | None = None,
        recorder_factory: Callable[..., object] | None = None,
        sys_capture_factory: Callable[..., object] | None = None,
        aec_factory: Callable[..., object] | None = None,
        batch_factory: Callable[..., object] | None = None,
        device_provider: Callable[[], object] | None = None,
        input_switcher: Callable[[int], object] | None = None,
        factories: CaptureFactories | None = None,
        monotonic_clock: Callable[[], float] = time.monotonic,
    ) -> None:
        CaptureExecutor.__init__(
            self, preferences_store=preferences_store, app_inventory=app_inventory
        )
        if routing_binding is not None:
            self._tap_routing.adapter = routing_binding
        self._init_system_boundary(system_provenance, strict_system_routing)
        self._cfg = cfg
        self._transcriber = transcriber
        self._sys_audio = bool(sys_audio)
        self._mic_muted = bool(mic_muted)
        self._sys_muted = bool(sys_muted)
        self._mic_tap_handle = mic_tap_handle
        self._factories = factories or CaptureFactories.defaults()
        # Keep the individual keyword seams for compatibility with the
        # existing native tests and callers.  They are overlays on the typed
        # bundle, not a second construction path.
        self._session_factory = session_factory or self._factories.session_factory
        self._recorder_factory = recorder_factory or self._factories.recorder_factory
        self._sys_capture_factory = (
            sys_capture_factory or self._factories.system_capture_factory
        )
        self._aec_factory = aec_factory or self._factories.aec_factory
        self._batch_factory = batch_factory
        self._aggregate_factory = self._factories.aggregate_factory
        self._device_provider = device_provider or self._factories.device_provider
        self._input_switcher = input_switcher or self._prepare_input_switch
        self._monotonic = monotonic_clock

        self._runtime: RuntimeCoordinator | None = None
        self._address_book = None  # injected by bind_runtime (native path only)
        # LiveSessionBinder (on_turn target), injected by bind_runtime with the
        # runtime's LivePublisher; None means no live publication.
        self.live_turn_sink = None
        self._session = None
        self._audio_recorder = None
        self._sys_capture = None
        self._aec_capture = None
        self._far_sink_holder = None
        self._batch = None
        self._recording = False
        self._paused = False
        self._discarded = False
        self._post_processing_pending = False
        self._lock = threading.RLock()
        self._pause_drain_thread: threading.Thread | None = None
        self._pause_drain_error: Exception | None = None
        self._capture_generation = 0
        self._stop_event = threading.Event()
        self._poll_thread: threading.Thread | None = None
        self._last_active_lease_log_at = float("-inf")
        self._last_active_lease_kind: str | None = None
        self._started_at = 0.0
        # Wall clock, not the monotonic capture clock: it is the anchor a
        # client labels transcript lines against, and it must survive a
        # pause (which freezes ``elapsed`` while wall time keeps running).
        self._session_started_at = 0.0
        self._elapsed = 0
        self._aec_policy = AECRecoveryPolicy()
        # Last reading of the RAW mic's health, published by
        # _monitor_capture_liveness. Recovery needs it to tell an idle
        # aggregate from a dead one, and _progress_health is not idempotent
        # (it emits incidents), so the value is cached rather than recomputed.
        self._raw_mic_healthy: bool | None = None
        self._last_meter = 0.0
        self._segment = 1
        self._mic_device_id: int | None = None
        self._aggregate_sample_rate: int = 0
        self._pipeline_thread: threading.Thread | None = None
        self._pipeline_retry_requested = False
        self._postprocessing_resumable = True
        self._recovery_warning: str | None = None
        self._skip_summary: bool = False
        self._word_count: int = 0
        self._annotation_history: list[dict[str, object]] = []
        # Monotonic within a session, bumped on every APPLIED annotation
        # change. A reconnecting client uses it to reject a snapshot that
        # raced past a newer local edit; a no-op mutation must not bump it,
        # or every rejected duplicate would look like fresh state.
        self._annotation_revision: int = 0
        self._liveness_alerts: set[str] = set()
        self._liveness_source_ids: dict[str, int] = {}
        self._liveness_rearm: dict[str, float] = {}
        self._aec_liveness_started_at = 0.0
        self._sync_resource_projection()

    def _sync_resource_projection(self, *, state: ResourceState | None = None) -> None:
        """Publish the headless owner's actual handles without changing epoch."""
        with self._lock:
            if state is None:
                if self._recording:
                    state = ResourceState.LIVE
                elif self._session is not None:
                    state = ResourceState.CLOSED
                else:
                    state = ResourceState.EMPTY
            session = self._session
            session_id = (
                str(getattr(session, "session_dir", "")) if session is not None else ""
            )
            self.commit_resources(
                generation=self._capture_generation,
                session=session,
                session_id=session_id,
                segment=self._segment,
                state=state,
                mic=self._audio_recorder,
                system=self._sys_capture,
                aec=self._aec_capture,
                aggregate=self._far_sink_holder,
                topology=self._mic_tap_handle,
                mic_tap=self._mic_tap_handle,
            )

    def bind_runtime(self, runtime: object) -> None:
        """Attach the typed event owner used for live native/TUI events."""
        super().bind_runtime(runtime)
        self._runtime = runtime
        build = getattr(runtime, "build_address_book", None)
        if callable(build):
            self._address_book = build()
        publisher = getattr(runtime, "live_publisher", None)
        if publisher is not None:
            from scarecrow.batch_jobs.live_sink import LiveSessionBinder

            self.live_turn_sink = LiveSessionBinder(publisher)

    @property
    def session(self):
        """The active or most recently completed session."""
        return self._session

    @property
    def audio_recorder(self):
        """The raw microphone archive recorder, when active."""
        return self._audio_recorder

    @property
    def sys_capture(self):
        """The aggregate/system archive recorder, when active."""
        return self._sys_capture

    @property
    def aec_capture(self):
        """The cleaned microphone capture, when active."""
        return self._aec_capture

    @property
    def elapsed(self) -> int:
        """Elapsed recording seconds owned by this capture service."""
        with self._lock:
            if self._recording and not self._paused:
                return max(0, int(time.monotonic() - self._started_at))
            return self._elapsed

    @property
    def post_processing_pending(self) -> bool:
        """Whether the completed session still owns its live marker."""
        with self._lock:
            return self._post_processing_pending

    def _runtime_status(
        self, message: str, *, warning: bool = False, error: bool = False
    ) -> None:
        runtime = self._runtime
        if runtime is not None:
            runtime.emit_status(message, warning=warning, error=error)

    def _default_cfg(self):
        if self._cfg is None:
            from scarecrow import config

            self._cfg = config.config
        return self._cfg

    def start(self, payload: Mapping[str, object]) -> object:
        """Open one raw archive plus optional aggregate/AEC sources."""
        with self._controls_lock, self._lock:
            if self._recording:
                raise RuntimeError("capture is already active")
            CaptureControlsMixin._reconcile_startup_gains(self)
            self._mic_device_id = None
            self._discarded = False
            self._post_processing_pending = False
            self._annotation_history = []
            self._annotation_revision = 0
            self._postprocessing_resumable = True
            self._recovery_warning = None
            self._skip_summary = False
            self._word_count = 0
            self._stop_event.clear()
            self._session = self._make_session(payload)
            self._register_session_address(self._session)
            self._audio_recorder = self._make_recorder(self._session)
            self._far_sink_holder = None
            handle = self._prepare_tap()
            if self._sys_audio or handle is not None:
                from scarecrow.aec_capture import FarFrameSinkHolder

                self._far_sink_holder = FarFrameSinkHolder(required=self._sys_audio)
                self._far_sink_holder.boundary = self._system_boundary
            try:
                CaptureControlsMixin._start_controlled_source(
                    self, self._audio_recorder, "mic"
                )
                self._sys_capture = self._make_system_capture(self._session, handle)
                if self._sys_capture is not None:
                    if self._system_boundary is not None:
                        self._system_boundary.bind(
                            self._sys_capture,
                            generation=self._capture_generation + 1,
                            segment=1,
                            revision=self._preferences_store.snapshot().revision,
                        )
                        proof = self._system_boundary.fresh_proof()
                        if proof is not None:
                            self._system_boundary.resume(proof)
                    CaptureControlsMixin._start_controlled_source(
                        self, self._sys_capture, "sys"
                    )
                    self._far_sink_holder.target = self._sys_capture.ingest_frames
                self._mic_tap_handle = None
                self._aec_capture = self._make_aec(handle)
                CaptureControlsMixin._start_controlled_source(
                    self, self._aec_capture, "aec"
                )
                self._batch = self._build_batch()
            except Exception:
                self._teardown_sources()
                if self.live_turn_sink is not None:
                    self.live_turn_sink.end()
                if self._session is not None:
                    with contextlib.suppress(Exception):
                        self._session.finalize()
                    with contextlib.suppress(Exception):
                        self._session.release_active_marker()
                self._session = None
                self._sync_resource_projection(state=ResourceState.EMPTY)
                raise
            self._recording = True
            self._paused = False
            self._capture_generation += 1
            self._started_at = self._monotonic()
            self._session_started_at = time.time()
            self._aec_liveness_started_at = self._started_at
            self._elapsed = 0
            self._segment = 1
            opened_device_id = getattr(self._audio_recorder, "_opened_device_id", None)
            self._mic_device_id = (
                opened_device_id
                if isinstance(opened_device_id, int)
                and not isinstance(opened_device_id, bool)
                else None
            )
            self._sync_resource_projection(state=ResourceState.LIVE)
            cfg = self._default_cfg()
            self._aggregate_sample_rate = int(
                getattr(handle, "sample_rate", None) or cfg.RECORDING_SAMPLE_RATE
            )
            self._aec_policy.reset_for_new_session()
            self._raw_mic_healthy = None
            self._reset_liveness()
            self._poll_thread = threading.Thread(
                target=self._poll_loop, name="scarecrow-headless-poll", daemon=True
            )
            self._poll_thread.start()
            self._runtime_status("Recording")
            return str(self._session.session_dir)

    def _stt_source(self):
        aec = self._aec_capture
        if (
            aec is not None
            and bool(getattr(aec, "is_alive", False))
            and bool(getattr(aec, "has_received_callback", False))
        ):
            return aec
        return self._audio_recorder

    _ROTATION_POLL_LIMIT: int = 100  # 10 s at 0.1 s intervals

    def pause(self) -> object:
        """Pause active sources immediately, then drain the VAD window."""
        with self._lock:
            if not self._recording:
                raise RuntimeError("capture is not active")
            if self._paused:
                return None
            batch = self._batch
            mic = self._stt_source()
            system = self._sys_capture
            session = self._session
            generation = self._capture_generation
            elapsed = self.elapsed
            resources = (
                self._aec_capture,
                self._audio_recorder,
                self._sys_capture,
            )
        for resource in resources:
            pause = getattr(resource, "pause", None)
            if not callable(pause):
                continue
            resource_kind = (
                "aec"
                if resource is self._aec_capture
                else "mic"
                if resource is self._audio_recorder
                else "sys"
            )
            started = self._monotonic()
            with contextlib.suppress(Exception):
                if resource is self._aec_capture:
                    pause(mic=not self._mic_muted, far=not self._sys_muted)
                else:
                    pause()
            duration = max(0.0, self._monotonic() - started)
            if duration >= _SLOW_PAUSE_RESOURCE:
                log.warning(
                    "Slow Pause resource blocking: resource=%s duration=%.3fs",
                    resource_kind,
                    duration,
                )
        with self._lock:
            self._elapsed = elapsed
            self._paused = True
            self._pause_drain_error = None
            self._reset_liveness()
            if batch is not None:
                thread = threading.Thread(
                    target=self._run_pause_drain,
                    args=(batch, mic, system, elapsed, generation, session),
                    name="scarecrow-pause-drain",
                    daemon=True,
                )
                self._pause_drain_thread = thread
                thread.start()
        self._runtime_status("Paused")
        # Emit zero meters promptly for both sources: the recorders are now
        # paused and will not produce new audio, so any non-zero peak_level
        # they still carry from before the pause is stale.  A connected client
        # would otherwise see the last non-zero meter frozen until it reconnects.
        runtime = self._runtime
        if runtime is not None:
            with contextlib.suppress(TypeError, ValueError):
                runtime.emit_meter(
                    0.0, 0.0, elapsed=elapsed, word_count=self.word_count
                )
        return None

    def resume(self) -> object:
        """Resume all unmuted sources after a pause."""
        self._join_pause_drain_locked()
        with self._lock:
            if not self._recording:
                raise RuntimeError("capture is not active")
            if not self._paused:
                return None
            if self._pause_drain_error is not None:
                raise RuntimeCommandError(
                    RuntimeErrorCode.CAPTURE_FAILURE,
                    f"pause transcript drain failed: {self._pause_drain_error}",
                )
            self._paused = False
            self._started_at = self._monotonic() - self._elapsed
            self._aec_liveness_started_at = self._monotonic()
            # Same instance, restarted clock: drop its alive run so the
            # warm-up grace applies on the way back.
            self._aec_policy.note_warmup_restarted()
            self._reset_liveness()
            resources = (
                self._audio_recorder,
                self._aec_capture,
                self._sys_capture,
            )
        for resource in resources:
            resume = getattr(resource, "resume", None)
            if not callable(resume):
                continue
            if resource is self._aec_capture:
                resume(mic=not self._mic_muted, far=not self._sys_muted)
            elif not (
                (resource is self._audio_recorder and self._mic_muted)
                or (resource is self._sys_capture and self._sys_muted)
            ):
                resume()
        self._runtime_status("Recording")
        return None

    def stop(self) -> object:
        """Flush batches and durably close every capture before finalizing."""
        return self._run_terminal("stop", self._stop_impl)

    @property
    def word_count(self) -> int:
        """Running total of whitespace-separated words across final transcripts."""
        with self._lock:
            return self._word_count

    def discard(self) -> object:
        """Stop without transcribing, then move the session to ``.discarded``."""
        return self._run_terminal("discard", self._discard_impl)
