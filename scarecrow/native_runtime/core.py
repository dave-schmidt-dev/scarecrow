"""
RuntimeCoordinator, composed from the mixins: init, the dispatch/dispatch_operation
entry points, and shutdown.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import Future
from pathlib import Path

from scarecrow.capture_executor import (
    CaptureOwner,
    RuntimeCommandError,
    _PreparedInputSwitch,  # noqa: F401 - compatibility import path
)
from scarecrow.capture_executor.imported_postprocessing import (
    ImportedPostprocessingMixin,
)
from scarecrow.capture_lifecycle import (
    CaptureLifecycle,
    OperationHandle,
    OperationKind,
    OperationOutcome,
    OperationState,
    OperationToken,
)
from scarecrow.components import ReadinessService
from scarecrow.decision_runtime import (
    DecisionAdapter,
    DurableDecisionAdapter,  # noqa: F401 - compatibility import path
    QueueDecisionAdapter,
)
from scarecrow.enrichment.coordinator import EnrichmentMixin
from scarecrow.enrichment.coordinator import initialize as initialize_enrichment
from scarecrow.runtime_protocol import (
    ARCHIVE_COMMANDS,
    COMPONENT_COMMANDS,
    DEFAULT_EVENT_CAPACITY,
    VOICE_CLIP_COMMANDS,
    VOICE_INFERENCE_COMMANDS,
    CommandName,
    EventName,
    RuntimeCommand,
    RuntimeErrorCode,
    RuntimeEvent,
    RuntimeResponse,
    RuntimeState,
    _request_id,
)

from .archive_component_jobs import ArchiveComponentJobsMixin
from .archive_operations import (
    ArchiveOperationsMixin,
    dispatch_archive_operation,
    is_read_only_snapshot,
    recovery_admission,
)
from .audio_import import RuntimeAudioImportMixin
from .capture_controls import RuntimeCaptureControlsMixin
from .command_router import CommandRouterMixin
from .component_configuration import configure_components
from .components import RuntimeComponentsMixin
from .events_state import EventsStateMixin
from .postprocessing_decisions import PostprocessingDecisionsMixin
from .primitives import (
    EventBuffer,
    NullCaptureOwner,
    WriterLease,
    _attempted_command,
    log,
)
from .recording_documents import RecordingDocumentsMixin
from .summary_admission import SummaryAdmissionMixin
from .summary_versions import SummaryVersionsMixin
from .voice_inference import RuntimeVoiceInferenceMixin
from .voices import RuntimeVoicesMixin

_READ_ONLY_COMMANDS = frozenset(
    {
        CommandName.CAPTURE_SNAPSHOT,
        CommandName.CAPTURE_PREFERENCES,
        CommandName.CAPTURE_INVENTORY,
        CommandName.LIVE_SUMMARY_SNAPSHOT,
        CommandName.AGENDA_SNAPSHOT,
        CommandName.INPUT_DEVICES,
        CommandName.ANNOTATIONS,
        CommandName.STATUS,
        CommandName.HEARTBEAT,
        CommandName.SPEAKER_RECALL,
        CommandName.ARCHIVE_JOB_STATUS,
        CommandName.COMPONENT_INSPECT,
        CommandName.COMPONENT_LIST,
        CommandName.COMPONENT_STATUS,
        CommandName.IMPORT_AUDIO_STATUS,
        CommandName.PHONE_IMPORT_STATUS,
        CommandName.PHONE_RESULT_SNAPSHOT,
        CommandName.RECORDING_DOCUMENT,
        CommandName.RECORDING_READ,
        CommandName.RECORDING_REPORT_STATUS,
        CommandName.RECORDING_REPORT_TEMPLATES,
        CommandName.RECORDING_SEARCH,
        CommandName.RECORDING_SNAPSHOT,
        CommandName.RECORDING_SUMMARY_LIST,
        CommandName.RECORDING_SUMMARY_READ,
        CommandName.RECORDING_TRASH_STATUS,
        CommandName.RECORDING_VOICE_READ,
        CommandName.VOICE_INFERENCE_STATUS,
    }
)
"""Commands whose failure never moves the runtime to ERROR: they change no state."""


class RuntimeCoordinator(
    EnrichmentMixin,
    ArchiveOperationsMixin,
    SummaryAdmissionMixin,
    ArchiveComponentJobsMixin,
    ImportedPostprocessingMixin,
    RuntimeAudioImportMixin,
    SummaryVersionsMixin,
    RuntimeVoicesMixin,
    RuntimeVoiceInferenceMixin,
    RuntimeComponentsMixin,
    RuntimeCaptureControlsMixin,
    CommandRouterMixin,
    EventsStateMixin,
    PostprocessingDecisionsMixin,
    RecordingDocumentsMixin,
):
    """Headless lifecycle owner consumed by TUI and native bridge clients."""

    def __init__(
        self,
        *,
        capture: CaptureOwner | None = None,
        decision_adapter: DecisionAdapter | None = None,
        event_capacity: int = DEFAULT_EVENT_CAPACITY,
        event_sink: Callable[[RuntimeEvent], object] | None = None,
        writer_lease: WriterLease | None = None,
        owner_id: str = "runtime",
        operation_executor=None,
        operation_scheduler=None,
        operation_clock: Callable[[], float] = time.monotonic,
        operation_deadline: float = 30.0,
        recordings_root: Path | str | None = None,
        archive_workers: int = 2,
        voice_clip_test_provider=None,
        voice_clip_clock=time.monotonic,
        voice_inference_pin=None,
        voice_inference_kwargs=None,
        voice_reference_path=None,
        readiness_service: ReadinessService | None = None,
        component_settings_store=None,
        component_processing_owner=None,
        component_project_root: Path | None = None,
        component_state_root: Path | None = None,
        **enrichment_options,
    ) -> None:
        self.owner_id = _request_id(owner_id)
        self.capture: CaptureOwner = capture or NullCaptureOwner()
        self.decision_adapter = decision_adapter or QueueDecisionAdapter()
        self.events = EventBuffer(event_capacity)
        self.writer_lease = writer_lease or WriterLease()
        self._event_sink = event_sink
        self._state = RuntimeState.IDLE
        self._sequence = 0
        self._lock = threading.RLock()
        self._accepting = True
        self._active_payload: dict[str, object] = {}
        self._closed = threading.Event()
        self._postprocessing_ready = False
        self._terminal_operation_lock = threading.Lock()
        self._terminal_operation_handle: OperationHandle | None = None
        self.lifecycle = CaptureLifecycle(
            executor=operation_executor,
            scheduler=operation_scheduler,
            clock=operation_clock,
            default_deadline=operation_deadline,
            on_progress=self._on_lifecycle_progress,
        )
        self._init_recording_documents(
            recordings_root=recordings_root, max_workers=archive_workers
        )
        self._init_voice_clips(voice_clip_test_provider, voice_clip_clock)
        self._init_voice_inference(
            voice_inference_pin, voice_inference_kwargs, voice_reference_path
        )
        configure_components(
            self,
            readiness_service,
            component_settings_store,
            component_processing_owner,
            component_project_root,
            component_state_root,
        )
        self._init_archive_jobs()
        self._init_audio_import_jobs()
        initialize_enrichment(self, **enrichment_options)
        bind_runtime = getattr(self.capture, "bind_runtime", None)
        if callable(bind_runtime):
            bind_runtime(self)
        from .automatic_report_recovery import recover_automatic_reports_on_startup

        recover_automatic_reports_on_startup(self)

    @property
    def state(self) -> RuntimeState:
        with self._lock:
            return self._state

    @property
    def accepting(self) -> bool:
        with self._lock:
            return self._accepting

    def bind_event_sink(self, sink: Callable[[RuntimeEvent], object] | None) -> None:
        """Attach or replace the presentation event sink."""
        with self._lock:
            self._event_sink = sink

    def _emit(self, name: EventName, **payload: object) -> RuntimeEvent:
        with self._lock:
            event = self._collect_event_locked(name, payload)
            sink = self._event_sink
        self._deliver_event(event, sink)
        return event

    def _collect_event_locked(
        self, name: EventName, payload: Mapping[str, object]
    ) -> RuntimeEvent:
        """Assign and publish one event while the runtime lock is held."""
        self._sequence += 1
        event = RuntimeEvent(
            sequence=self._sequence,
            name=name,
            state=self._state,
            timestamp=time.time(),
            payload=dict(payload),
        )
        self.events.publish(event)
        return event

    @staticmethod
    def _deliver_event(
        event: RuntimeEvent, sink: Callable[[RuntimeEvent], object] | None
    ) -> None:
        """Call an event sink only after releasing the runtime lock."""
        if sink is not None:
            try:
                sink(event)
            except Exception:
                log.exception("runtime event sink failed")

    def drain_events(self, limit: int | None = None) -> list[RuntimeEvent]:
        return self.events.drain(limit)

    @staticmethod
    def _replay_terminal_completion(
        handle: OperationHandle,
        request_id: str,
        on_complete: Callable[[OperationOutcome], object] | None,
    ) -> None:
        """Deliver an existing terminal outcome to one additional caller."""
        if on_complete is None:
            return

        def deliver(completed) -> None:
            try:
                outcome = completed.result()
                on_complete(
                    RuntimeCoordinator._readdress_terminal_outcome(outcome, request_id)
                )
            except Exception:
                log.exception("terminal completion callback failed")

        if handle.done:
            deliver(handle.future)
        else:
            handle.future.add_done_callback(deliver)

    def dispatch_operation(
        self,
        command: RuntimeCommand | Mapping[str, object],
        *,
        operation_id: str | None = None,
        deadline: float | None = None,
        on_complete: Callable[[OperationOutcome], object] | None = None,
        inline: bool = False,
        voice_clip_owner=None,
    ) -> OperationHandle:
        """Admit and execute one lifecycle command off the caller's thread.

        ``dispatch`` remains the synchronous compatibility entrypoint.  The
        handle returned here is complete only after the command's terminal
        response, or a bounded failure/quarantine outcome.
        """
        try:
            parsed = (
                command
                if isinstance(command, RuntimeCommand)
                else RuntimeCommand.from_message(command)
            )
        except (ValueError, TypeError) as exc:
            # Protocol rejection must not acquire the capture START lane.
            now = time.monotonic()
            raw_id = command.get("request_id") if isinstance(command, Mapping) else None
            try:
                request_id = _request_id(raw_id)
            except ValueError:
                request_id = _request_id(None)
            token = OperationToken(
                operation_id=operation_id or request_id,
                generation=0,
                kind=OperationKind.COMMAND,
                admitted_at=now,
                deadline=now,
            )
            state, state_sequence = self._state_with_sequence()
            response = RuntimeResponse(
                request_id=request_id,
                ok=False,
                state=state,
                state_sequence=state_sequence,
                error_code=RuntimeErrorCode.INVALID_COMMAND,
                error=str(exc),
                command=_attempted_command(command),
            )
            outcome = OperationOutcome(
                operation_id=token.operation_id,
                generation=0,
                kind=OperationKind.COMMAND,
                state=OperationState.FAILED,
                ok=False,
                result=response,
                admitted_at=now,
                completed_at=now,
            )
            future = Future()
            future.set_result(outcome)
            if on_complete is not None:
                try:
                    on_complete(outcome)
                except Exception:
                    log.exception("runtime on_complete failed")
            return OperationHandle(token, future)
        if parsed.name in VOICE_CLIP_COMMANDS:
            return self.dispatch_voice_clip_operation(
                parsed,
                owner=voice_clip_owner,
                deadline=deadline,
                on_complete=on_complete,
            )
        if parsed.name in VOICE_INFERENCE_COMMANDS:
            return self.dispatch_voice_inference_operation(
                parsed, deadline=deadline, on_complete=on_complete
            )
        if parsed.name in COMPONENT_COMMANDS:
            return self.dispatch_component_operation(
                parsed,
                operation_id=operation_id,
                deadline=deadline,
                on_complete=on_complete,
            )
        kind = self._operation_kind(parsed.name)
        requested_id = operation_id or str(parsed.payload.get("operation_id", ""))
        requested_id = requested_id or parsed.request_id

        if parsed.name in ARCHIVE_COMMANDS or is_read_only_snapshot(parsed):
            return dispatch_archive_operation(
                self,
                parsed,
                requested_id,
                deadline=deadline,
                on_complete=on_complete,
                inline=inline,
            )

        def execute(_token: OperationToken) -> object:
            bind = getattr(self.capture, "bind_operation", None)
            release = getattr(self.capture, "release_operation", None)
            if callable(bind):
                bind(_token)
            try:
                try:
                    with recovery_admission(self, parsed):
                        payload = self._dispatch_validated(parsed)
                    state, state_sequence = self._state_with_sequence()
                    return RuntimeResponse(
                        parsed.request_id,
                        True,
                        state,
                        state_sequence=state_sequence,
                        payload=payload,
                        command=parsed.name.value,
                    )
                except RuntimeCommandError as exc:
                    state, state_sequence = self._state_with_sequence()
                    return RuntimeResponse(
                        parsed.request_id,
                        False,
                        state,
                        state_sequence=state_sequence,
                        error_code=exc.code,
                        error=str(exc),
                        command=parsed.name.value,
                    )
                except Exception as exc:
                    log.exception("runtime command %s failed", parsed.name.value)
                    if parsed.name not in _READ_ONLY_COMMANDS:
                        self._transition(RuntimeState.ERROR)
                    self._emit(
                        EventName.ERROR,
                        code=RuntimeErrorCode.CAPTURE_FAILURE.value,
                        message=str(exc),
                    )
                    state, state_sequence = self._state_with_sequence()
                    return RuntimeResponse(
                        parsed.request_id,
                        False,
                        state,
                        state_sequence=state_sequence,
                        error_code=RuntimeErrorCode.CAPTURE_FAILURE,
                        error=str(exc),
                        command=parsed.name.value,
                    )
            finally:
                if parsed.name.value in {"start", "recover"}:
                    with self._archive_jobs_lock:
                        self._archive_start_pending = False
                if callable(release):
                    release(_token.operation_id)

        terminal = kind in {
            OperationKind.STOP,
            OperationKind.DISCARD,
            OperationKind.SHUTDOWN,
            OperationKind.DISCARD_QUIT,
            OperationKind.CLEANUP_AFTER_EXIT,
        }
        if terminal:
            with self._terminal_operation_lock:
                if self._terminal_operation_handle is not None:
                    handle = self._terminal_operation_handle
                else:
                    active = self.lifecycle.active
                    if active is not None:
                        self.lifecycle.expire(
                            active.token.operation_id,
                            reason="superseded by terminal capture operation",
                        )
                    handle = self.lifecycle.dispatch_operation(
                        kind,
                        execute,
                        operation_id=requested_id,
                        deadline=deadline,
                        metadata=parsed.payload,
                        success=lambda response: (
                            isinstance(response, RuntimeResponse) and response.ok
                        ),
                        on_complete=on_complete,
                        inline=inline,
                    )
                    self._terminal_operation_handle = handle
                    return handle
            self._replay_terminal_completion(handle, parsed.request_id, on_complete)
            return handle
        return self.lifecycle.dispatch_operation(
            kind,
            execute,
            operation_id=requested_id,
            deadline=deadline,
            metadata=parsed.payload,
            success=lambda response: (
                isinstance(response, RuntimeResponse) and response.ok
            ),
            on_complete=on_complete,
            inline=inline,
        )

    def shutdown(self) -> None:
        gap_repair_scheduler = getattr(self, "_saved_gap_repair_scheduler", None)
        if gap_repair_scheduler is not None:
            gap_repair_scheduler.stop()
        if (
            self._archive_jobs
            or self._archive_model_child is not None
            or self._audio_import_jobs
        ):
            try:
                # An import RPC may be completing its bounded 60-second warmup.
                self.drain_archive_jobs_for_start(timeout_seconds=75.0)
            except Exception:
                # Shutdown still fences publication below. A late import worker
                # may finish its RPC, but cannot publish after the fence.
                log.exception("archive work did not drain before shutdown")
        self.shutdown_voice_clips()
        self.shutdown_voice_inference()
        self.shutdown_components()
        self.fence_recording_documents()
        active_operation = self.lifecycle.active
        self.lifecycle.stop_admission(
            expire_active=(
                active_operation is None
                or active_operation.token.kind is not OperationKind.SHUTDOWN
            )
        )
        with self._lock:
            if not self._accepting:
                return
            self._accepting = False
            active = self._state in {
                RuntimeState.RECORDING,
                RuntimeState.PAUSED,
                RuntimeState.PROCESSING,
            }
        if active:
            try:
                durable_close = getattr(self.capture, "durable_close", None)
                if callable(durable_close):
                    durable_close()
                else:
                    self._call_capture("stop")
            except Exception:
                log.exception("capture teardown failed during runtime shutdown")
            finally:
                self.writer_lease.release(self.owner_id)
        self._transition(RuntimeState.STOPPED)
        close_controls = getattr(self.capture, "close_capture_controls", None)
        if callable(close_controls):
            close_controls()
        self.shutdown_recording_documents()
        self._emit(EventName.LIFECYCLE, action="shutdown")
        self._closed.set()
        if active_operation is None:
            self.lifecycle.close()
