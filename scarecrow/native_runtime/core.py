"""
RuntimeCoordinator, composed from the mixins: init, the dispatch/dispatch_operation
entry points, and shutdown.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Callable, Mapping
from concurrent.futures import Future
from pathlib import Path

from scarecrow.capture_executor import (
    CaptureOwner,
    RuntimeCommandError,
    _PreparedInputSwitch,  # noqa: F401 - compatibility import path
)
from scarecrow.capture_lifecycle import (
    CaptureLifecycle,
    OperationHandle,
    OperationKind,
    OperationOutcome,
    OperationState,
    OperationToken,
)
from scarecrow.decision_runtime import (
    DecisionAdapter,
    DurableDecisionAdapter,  # noqa: F401 - compatibility import path
    QueueDecisionAdapter,
    TUIDecisionAdapter,  # noqa: F401 - legacy import path for TUI callers
)
from scarecrow.runtime_protocol import (
    ARCHIVE_COMMANDS,
    DEFAULT_EVENT_CAPACITY,
    EventName,
    RuntimeCommand,
    RuntimeErrorCode,
    RuntimeEvent,
    RuntimeResponse,
    RuntimeState,
    _request_id,
)

from .command_router import CommandRouterMixin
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


class RuntimeCoordinator(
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
        bind_runtime = getattr(self.capture, "bind_runtime", None)
        if callable(bind_runtime):
            bind_runtime(self)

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
            self._sequence += 1
            event = RuntimeEvent(
                sequence=self._sequence,
                name=name,
                state=self._state,
                timestamp=time.time(),
                payload=dict(payload),
            )
            self.events.publish(event)
        if self._event_sink is not None:
            try:
                self._event_sink(event)
            except Exception:
                log.exception("runtime event sink failed")
        return event

    def drain_events(self, limit: int | None = None) -> list[RuntimeEvent]:
        return self.events.drain(limit)

    def _call_capture(
        self, action: str, payload: Mapping[str, object] | None = None
    ) -> object:
        method = getattr(self.capture, action, None)
        if not callable(method):
            raise RuntimeError(f"capture owner does not implement {action}()")
        return method(payload or {}) if action == "start" else method()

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

    def _call_capture_with(self, action: str, *args, **kwargs) -> object:
        method = getattr(self.capture, action, None)
        if not callable(method):
            raise RuntimeCommandError(
                RuntimeErrorCode.UNAVAILABLE,
                f"capture owner does not implement {action}()",
            )
        try:
            return method(*args, **kwargs)
        except RuntimeCommandError:
            raise
        except (RuntimeError, OSError) as exc:
            message = str(exc)
            if "busy" in message:
                code = RuntimeErrorCode.BUSY
            elif "stale" in message:
                code = RuntimeErrorCode.STALE
            elif "not active" in message:
                code = RuntimeErrorCode.INVALID_STATE
            elif "unavailable" in message:
                code = RuntimeErrorCode.UNAVAILABLE
            else:
                code = RuntimeErrorCode.CAPTURE_FAILURE
            raise RuntimeCommandError(code, message) from exc
        except (TypeError, ValueError) as exc:
            raise RuntimeCommandError(
                RuntimeErrorCode.INVALID_COMMAND, str(exc)
            ) from exc

    def dispatch(
        self,
        command: RuntimeCommand | Mapping[str, object],
        *,
        inline: bool = False,
    ) -> RuntimeResponse:
        """Validate and execute one command without touching a terminal.

        ``inline`` is reserved for the attended TUI, whose event-loop caller
        cannot synchronously wait while an admitted worker marshals an effect
        back to that same loop. Native bridge callers keep the default
        asynchronous lifecycle worker path.
        """
        try:
            parsed = (
                command
                if isinstance(command, RuntimeCommand)
                else RuntimeCommand.from_message(command)
            )
        except (ValueError, TypeError) as exc:
            return RuntimeResponse(
                request_id=_request_id(None),
                ok=False,
                state=self.state,
                error_code=RuntimeErrorCode.INVALID_COMMAND,
                error=str(exc),
                command=_attempted_command(command),
            )
        if parsed.name in ARCHIVE_COMMANDS:
            return self.dispatch_archive_command(parsed)
        # The synchronous compatibility entrypoint may receive a reused
        # transport request id from older clients.  Lifecycle operation IDs
        # remain unique here; explicit async callers still control replay IDs.
        handle = self.dispatch_operation(
            parsed,
            operation_id=f"sync-{uuid.uuid4().hex}",
            deadline=30.0,
            inline=inline,
        )
        try:
            outcome = handle.wait(timeout=32.0)
        except Exception as exc:
            return RuntimeResponse(
                parsed.request_id,
                False,
                self.state,
                error_code=RuntimeErrorCode.CAPTURE_FAILURE,
                error=str(exc),
                command=parsed.name.value,
            )
        result = outcome.result
        if isinstance(result, RuntimeResponse):
            return self._readdress_terminal_response(result, parsed.request_id)
        if not outcome.ok:
            message = outcome.error or "capture operation failed"
            code = (
                RuntimeErrorCode.BUSY
                if "operation is active" in message
                else RuntimeErrorCode.STALE
                if "stale" in message
                else RuntimeErrorCode.CAPTURE_FAILURE
            )
            return RuntimeResponse(
                parsed.request_id,
                False,
                self.state,
                error_code=code,
                error=message,
                command=parsed.name.value,
            )
        return RuntimeResponse(
            parsed.request_id,
            True,
            self.state,
            payload=result if isinstance(result, Mapping) else {"result": result},
            command=parsed.name.value,
        )

    def dispatch_operation(
        self,
        command: RuntimeCommand | Mapping[str, object],
        *,
        operation_id: str | None = None,
        deadline: float | None = None,
        on_complete: Callable[[OperationOutcome], object] | None = None,
        inline: bool = False,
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
            response = RuntimeResponse(
                request_id=request_id,
                ok=False,
                state=self.state,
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
        kind = self._operation_kind(parsed.name)
        requested_id = operation_id or str(parsed.payload.get("operation_id", ""))
        requested_id = requested_id or parsed.request_id

        if parsed.name in ARCHIVE_COMMANDS:
            now = time.monotonic()
            rel_deadline = deadline if deadline is not None else 30.0
            abs_deadline = now + rel_deadline
            token = OperationToken(
                operation_id=requested_id,
                generation=0,
                kind=OperationKind.COMMAND,
                admitted_at=now,
                deadline=abs_deadline,
            )
            future: Future[OperationOutcome] = Future()

            if getattr(self, "_archive_shutting_down", False) or not getattr(
                self, "_accepting", True
            ):
                outcome = OperationOutcome(
                    operation_id=requested_id,
                    generation=0,
                    kind=OperationKind.COMMAND,
                    state=OperationState.FAILED,
                    ok=False,
                    error="archive service is shutting down",
                    error_code=RuntimeErrorCode.SHUTTING_DOWN.value,
                    result=RuntimeResponse(
                        parsed.request_id,
                        False,
                        self.state,
                        error_code=RuntimeErrorCode.SHUTTING_DOWN,
                        error="archive service is shutting down",
                        command=parsed.name.value,
                    ),
                    admitted_at=now,
                    completed_at=time.monotonic(),
                )
                future.set_result(outcome)
                if on_complete is not None:
                    try:
                        on_complete(outcome)
                    except Exception:
                        log.exception("runtime on_complete failed")
                return OperationHandle(token, future)

            with self._archive_pending_lock:
                if self._archive_pending >= self._archive_max_pending:
                    outcome = OperationOutcome(
                        operation_id=requested_id,
                        generation=0,
                        kind=OperationKind.COMMAND,
                        state=OperationState.FAILED,
                        ok=False,
                        error="archive task queue full",
                        error_code=RuntimeErrorCode.BUSY.value,
                        result=RuntimeResponse(
                            parsed.request_id,
                            False,
                            self.state,
                            error_code=RuntimeErrorCode.BUSY,
                            error="archive task queue full",
                            command=parsed.name.value,
                        ),
                        admitted_at=now,
                        completed_at=time.monotonic(),
                    )
                    future.set_result(outcome)
                    if on_complete is not None:
                        try:
                            on_complete(outcome)
                        except Exception:
                            log.exception("runtime on_complete failed")
                    return OperationHandle(token, future)
                self._archive_pending += 1

            def run_archive() -> None:
                try:
                    if time.monotonic() >= abs_deadline:
                        response = RuntimeResponse(
                            request_id=parsed.request_id,
                            command=parsed.name.value,
                            ok=False,
                            state=self.state,
                            error_code=RuntimeErrorCode.TIMEOUT,
                            error="archive deadline expired before execution",
                        )
                    else:
                        response = self.dispatch_archive_command(parsed)
                    outcome = OperationOutcome(
                        operation_id=requested_id,
                        generation=0,
                        kind=OperationKind.COMMAND,
                        state=(
                            OperationState.COMPLETED
                            if response.ok
                            else OperationState.FAILED
                        ),
                        ok=response.ok,
                        result=response,
                        admitted_at=now,
                        completed_at=time.monotonic(),
                    )
                    future.set_result(outcome)
                    if on_complete is not None:
                        try:
                            on_complete(outcome)
                        except Exception:
                            log.exception("archive on_complete failed")
                except Exception as exc:
                    log.exception("archive execution failed")
                    outcome = OperationOutcome(
                        operation_id=requested_id,
                        generation=0,
                        kind=OperationKind.COMMAND,
                        state=OperationState.FAILED,
                        ok=False,
                        error=str(exc),
                        error_code=RuntimeErrorCode.CAPTURE_FAILURE.value,
                        result=RuntimeResponse(
                            parsed.request_id,
                            False,
                            self.state,
                            error_code=RuntimeErrorCode.CAPTURE_FAILURE,
                            error=str(exc),
                            command=parsed.name.value,
                        ),
                        admitted_at=now,
                        completed_at=time.monotonic(),
                    )
                    future.set_result(outcome)
                    if on_complete is not None:
                        try:
                            on_complete(outcome)
                        except Exception:
                            log.exception("archive on_complete failed")
                finally:
                    with self._archive_pending_lock:
                        self._archive_pending = max(0, self._archive_pending - 1)

            if inline:
                run_archive()
            else:
                try:
                    self._archive_executor.submit(run_archive)
                except RuntimeError as exc:
                    with self._archive_pending_lock:
                        self._archive_pending = max(0, self._archive_pending - 1)
                    admission_code = (
                        RuntimeErrorCode.BUSY
                        if str(exc) == "archive executor queue full"
                        else RuntimeErrorCode.SHUTTING_DOWN
                    )
                    outcome = OperationOutcome(
                        operation_id=requested_id,
                        generation=0,
                        kind=OperationKind.COMMAND,
                        state=OperationState.FAILED,
                        ok=False,
                        error=str(exc),
                        error_code=admission_code.value,
                        result=RuntimeResponse(
                            parsed.request_id,
                            False,
                            self.state,
                            error_code=admission_code,
                            error=str(exc),
                            command=parsed.name.value,
                        ),
                        admitted_at=now,
                        completed_at=time.monotonic(),
                    )
                    future.set_result(outcome)
                    if on_complete is not None:
                        try:
                            on_complete(outcome)
                        except Exception:
                            log.exception("runtime on_complete failed")
            return OperationHandle(token, future)

        def execute(_token: OperationToken) -> object:
            bind = getattr(self.capture, "bind_operation", None)
            release = getattr(self.capture, "release_operation", None)
            if callable(bind):
                bind(_token)
            try:
                try:
                    payload = self._dispatch_validated(parsed)
                    return RuntimeResponse(
                        parsed.request_id,
                        True,
                        self.state,
                        payload=payload,
                        command=parsed.name.value,
                    )
                except RuntimeCommandError as exc:
                    return RuntimeResponse(
                        parsed.request_id,
                        False,
                        self.state,
                        error_code=exc.code,
                        error=str(exc),
                        command=parsed.name.value,
                    )
                except Exception as exc:
                    log.exception("runtime command %s failed", parsed.name.value)
                    with self._lock:
                        self._state = RuntimeState.ERROR
                    self._emit(
                        EventName.ERROR,
                        code=RuntimeErrorCode.CAPTURE_FAILURE.value,
                        message=str(exc),
                    )
                    return RuntimeResponse(
                        parsed.request_id,
                        False,
                        self.state,
                        error_code=RuntimeErrorCode.CAPTURE_FAILURE,
                        error=str(exc),
                        command=parsed.name.value,
                    )
            finally:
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
        with self._lock:
            self._state = RuntimeState.STOPPED
        self.shutdown_recording_documents()
        self._emit(EventName.LIFECYCLE, action="shutdown")
        self._closed.set()
        if active_operation is None:
            self.lifecycle.close()

    def wait_closed(self, timeout: float | None = None) -> bool:
        return self._closed.wait(timeout)
