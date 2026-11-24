"""
HeadlessCaptureExecutor, composed from the mixins: init and the
start/stop/pause/resume/discard lifecycle entry points.
"""

from __future__ import annotations

import contextlib
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path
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
from .capture_health import CaptureHealthMixin
from .capture_signals import CaptureSignalsMixin
from .controls import CaptureControlsMixin
from .devices import DeviceControlMixin
from .live_summary import LiveSummaryCaptureMixin
from .monitoring import MonitoringMixin
from .postprocessing import PostprocessingMixin
from .primitives import (
    _SLOW_PAUSE_RESOURCE,
    RuntimeCommandError,
    log,
)
from .rotation import RotationMixin
from .startup import StartupMixin
from .status import StatusMixin
from .teardown import TeardownMixin
from .topology import TopologyMixin

if TYPE_CHECKING:
    from scarecrow.native_runtime import RuntimeCoordinator

_AEC_RESUME_FAILED_STATUS = (
    "Echo cancellation did not restart after pause; continuing with raw mic"
)


class HeadlessCaptureExecutor(
    StatusMixin,
    StartupMixin,
    DeviceControlMixin,
    MonitoringMixin,
    CaptureSignalsMixin,
    CaptureHealthMixin,
    LiveSummaryCaptureMixin,
    RotationMixin,
    TopologyMixin,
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
        health_path: Path | None = None,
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
        # Live status sidecar (capture_health.py); the production bridge sets it.
        self._health_path = health_path

        self._runtime: RuntimeCoordinator | None = None
        self._address_book = None  # injected by bind_runtime (native path only)
        # LiveSessionBinder (on_turn target), injected by bind_runtime with the
        # runtime's LivePublisher; None means no live publication.
        self.live_turn_sink = None
        # LiveSummaryScheduler, built by bind_runtime when the live summary
        # flag is on; None means no running summary for this executor.
        self.live_summary_scheduler = None
        self._session = None
        self._audio_recorder = None
        self._sys_capture = None
        self._aec_capture = None
        self._stt_source_session = None
        self._stt_source_kind = None
        self._pending_raw_flush = False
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
        self._ca_device_count: int | None = None
        self._ca_device_uids: frozenset[str] | None = None
        self._ca_baseline_session = None
        self._mic_device_id: int | None = None
        self._aggregate_sample_rate: int = 0
        self._pipeline_thread: threading.Thread | None = None
        self._pipeline_retry_requested = False
        self._postprocessing_resumable = True
        self._recovery_warning: str | None = None
        self._skip_summary: bool = False
        self._word_count: int = 0
        self._recorded_keys: OrderedDict[tuple[str, int, str], None] = OrderedDict()
        self._transcript_pending: set[tuple[str, int, str]] = set()
        self._divider_pending = False
        self._last_divider_elapsed = -self._default_cfg().DIVIDER_INTERVAL
        self._annotation_history: list[dict[str, object]] = []
        # Monotonic within a session, bumped on every APPLIED annotation
        # change. A reconnecting client uses it to reject a snapshot that
        # raced past a newer local edit; a no-op mutation must not bump it,
        # or every rejected duplicate would look like fresh state.
        self._annotation_revision: int = 0
        self._liveness_alerts: set[str] = set()
        # source -> (resource, reported drop total, reported at)
        self._drop_reports: dict[str, tuple[object, int, float]] = {}
        self._tap_failure_reason: str | None = None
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
            from scarecrow.live_speaker_runtime import detector_for_runtime as det
            from scarecrow.live_summary import LiveSummaryScheduler

            cfg = self._default_cfg()
            detector = det(runtime, cfg)
            self.live_turn_sink = LiveSessionBinder(
                publisher,
                detector=detector,
                enrichment=getattr(runtime, "enrichment", None),
            )
            if getattr(cfg, "LIVE_SUMMARY", False):
                self.live_summary_scheduler = LiveSummaryScheduler(
                    gguf_path=cfg.LIVE_SUMMARY_GGUF,
                    detector=detector,
                    transcriber=self._transcriber,
                    format_emit=self._emit_transcript_format,
                    document_provider=lambda directory: (
                        runtime.document_store.load_document(
                            directory.name, _resolve_summary=False
                        )
                    ),
                )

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
        self,
        message: str,
        *,
        warning: bool = False,
        error: bool = False,
        code: str | None = None,
    ) -> None:
        if warning:
            self._append_timeline_event("warning", text=message)
        runtime = self._runtime
        if runtime is not None:
            # Event payloads carry the machine code as ``code``. The Mac
            # client decodes that field as ``event.errorCode``.
            fields: dict[str, object] = {}
            if code is not None:
                fields["code"] = code
            runtime.emit_status(message, warning=warning, error=error, **fields)

    def begin_archive_model_job(self, worker, *, on_release=None) -> bool:
        """Use the existing post-session worker slot without a capture marker."""
        with self._lock:
            if (
                self._recording
                or self._post_processing_pending
                or (
                    self._pipeline_thread is not None
                    and self._pipeline_thread.is_alive()
                )
            ):
                return False

            def run():
                try:
                    worker()
                finally:
                    with self._lock:
                        self._pipeline_thread = None
                        self._archive_pipeline_active = False
                    if on_release is not None:
                        on_release()

            self._archive_pipeline_active = True
            self._pipeline_thread = threading.Thread(
                target=run, name="scarecrow-native-post-session", daemon=True
            )
            self._pipeline_thread.start()
            return True

    def drain_archive_model_job(self, deadline) -> bool:
        """Join only archive work; a held post-capture pipeline keeps its lease."""
        resident = getattr(self, "_archive_resident_child", None)
        if resident is not None:
            reap = getattr(resident, "terminate_and_reap", None)
            if not callable(reap) or not reap(max(0.0, deadline - time.monotonic())):
                return False
            self._archive_resident_child = None
        with self._lock:
            archive = getattr(self, "_archive_pipeline_active", False)
            thread = self._pipeline_thread if archive else None
        if thread is not None:
            thread.join(max(0.0, deadline - time.monotonic()))
            return not thread.is_alive()
        return True

    def release_archive_resident_model(self, deadline) -> bool:
        """Prove the existing live child released its weights before archive load."""
        scheduler = self.live_summary_scheduler
        if scheduler is None:
            return True
        with scheduler._lock:
            child = scheduler._child
        self._archive_resident_child = child
        scheduler.end()
        if child is None:
            return True
        reap = getattr(child, "terminate_and_reap", None)
        released = callable(reap) and reap(max(0.0, deadline - time.monotonic()))
        if released:
            self._archive_resident_child = None
        return released

    def _append_timeline_event(self, kind: str, *, text: str | None = None) -> None:
        """Persist recording timeline facts without changing physical outcomes."""
        with self._lock:
            session = self._session
            if (
                not self._recording
                or session is None
                or self._terminal_done
                or self._terminal_error is not None
            ):
                return
            event = {"type": kind, **self._event_provenance("native")}
            if text is not None:
                event["text"] = text
        try:
            if session.append_event(event) is False:
                raise OSError(f"{kind} timeline persistence failed")
        except Exception as error:
            message = f"Could not persist {kind} timeline event: {error}"
            log.error(message, exc_info=True)
            if self._runtime is not None:
                with contextlib.suppress(Exception):
                    self._runtime.emit_status(message, error=True)

    def _default_cfg(self):
        if self._cfg is None:
            from scarecrow import config

            self._cfg = config.config
        return self._cfg

    def _stt_source(self):
        """Resolve the ready source and remember one raw-to-AEC handoff."""
        if self._stt_source_session is not self._session:
            self._stt_source_session = self._session
            self._stt_source_kind = None
            self._pending_raw_flush = False
        aec = self._aec_capture
        ready = (
            aec is not None
            and bool(getattr(aec, "is_alive", False))
            and bool(getattr(aec, "has_received_callback", False))
        )
        boundary = self._system_boundary
        if boundary is not None and not boundary.reference_ready:
            ready = False
        kind = "aec" if ready else "raw"
        if kind == "aec" and self._stt_source_kind == "raw":
            self._pending_raw_flush = True
        self._stt_source_kind = kind
        return aec if ready else self._audio_recorder

    def _discard_raw_if_aec_alive(self):
        """Submit the fallback tail once, then bound the mirrored raw buffer."""
        aec = self._aec_capture
        raw = self._audio_recorder
        if (
            self._mic_muted
            # Act only on this poll's routing decision: AEC can come alive
            # between _stt_source and here, and discarding then would drop
            # the whole raw fallback window before its handoff flush
            # (owner recording 2026-10-21_15-17-38 lost its first 26 s).
            or self._stt_source_kind != "aec"
            or aec is None
            or not aec.is_alive
            or not aec.has_received_callback
            or raw is None
            or (
                self._system_boundary is not None
                and not self._system_boundary.reference_ready
            )
        ):
            return
        if self._pending_raw_flush:
            batch = self._batch
            if batch is None:
                return
            drain = raw.drain_buffer_with_spans()
            self._pending_raw_flush = False
            if drain is not None and len(drain.audio) > 0:
                batch.submit(
                    "mic",
                    drain.audio,
                    self._elapsed,
                    drain.span_map,
                    window_boundary=True,
                )
            return
        raw.drain_buffer()

    _ROTATION_POLL_LIMIT: int = 100  # 10 s at 0.1 s intervals

    def _pause_resource(self, resource: object) -> None:
        """Quiesce one source, including the AEC stream that owns the mic."""
        pause = getattr(resource, "pause", None)
        if callable(pause):
            with contextlib.suppress(Exception):
                if resource is self._aec_capture:
                    pause(mic=not self._mic_muted, far=not self._sys_muted)
                    suspend = getattr(resource, "suspend_stream", None)
                    if callable(suspend):
                        suspend()
                else:
                    pause()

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
            self._pause_resource(resource)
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
        self._append_timeline_event("pause")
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
        self._assert_hardware_open_admitted()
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
            started_at = self._monotonic() - self._elapsed
            self._stamp_aec_started("resume")
            self._reset_liveness()
            resources = (
                self._audio_recorder,
                self._aec_capture,
                self._sys_capture,
            )
        attempted = []
        for resource in resources:
            if resource is None or (
                (resource is self._audio_recorder and self._mic_muted)
                or (resource is self._sys_capture and self._sys_muted)
            ):
                continue
            resume = getattr(resource, "resume", None)
            # A source may change its pause flags before its device start raises.
            attempted.append(resource)
            try:
                if resource is self._aec_capture:
                    self._resume_aec_stream(resource)
                    if callable(resume):
                        resume(mic=not self._mic_muted, far=not self._sys_muted)
                elif callable(resume):
                    resume()
            except Exception as exc:
                for source in reversed(attempted):
                    self._pause_resource(source)
                if isinstance(exc, RuntimeCommandError):
                    raise
                raise RuntimeCommandError(
                    RuntimeErrorCode.CAPTURE_FAILURE, str(exc)
                ) from exc
            if callable(resume):
                self._assert_hardware_open_admitted(resource=resource)
        with self._lock:
            self._started_at = started_at
            self._paused = False
            # Same instance, restarted clock: drop its alive run so the
            # warm-up grace applies on the way back.
            self._aec_policy.note_warmup_restarted()
            self._log_aec_started("resume")
            self._last_divider_elapsed = -self._default_cfg().DIVIDER_INTERVAL
        self._append_timeline_event("resume")
        self._runtime_status("Recording")
        return None

    def _resume_aec_stream(self, capture: object) -> None:
        """Restart the stream Pause suspended; warn once when it stays stopped."""
        resume_stream = getattr(capture, "resume_stream", None)
        if not callable(resume_stream):
            return
        if not resume_stream():
            log.warning(_AEC_RESUME_FAILED_STATUS)
            self._runtime_status(_AEC_RESUME_FAILED_STATUS, warning=True)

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
        try:
            return self._run_terminal("discard", self._discard_impl)
        finally:  # the binder ends in _discard_impl; also stop detection's child
            if (detector := getattr(self.live_turn_sink, "detector", None)) is not None:
                detector.end()
            self._end_live_summary()
