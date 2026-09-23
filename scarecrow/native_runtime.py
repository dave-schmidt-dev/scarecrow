"""Headless Scarecrow runtime shared by the TUI and native bridge.

The Textual application and the native macOS shell are presentation layers.
This module owns the small, thread-safe command/event boundary between them:
one capture owner, typed lifecycle commands, bounded live events, and typed
speaker/summary/task decisions.  Hardware is deliberately injected so this
module can be tested without a microphone, terminal, or speech model.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import replace

from scarecrow.capture_executor import (
    ANNOTATION_TAGS,
    CaptureOwner,
    HeadlessCaptureExecutor,
    RuntimeCommandError,
    _null_speaker_recall,
    _PreparedInputSwitch,  # noqa: F401 - compatibility import path
)
from scarecrow.capture_lifecycle import (
    CaptureLifecycle,
    OperationHandle,
    OperationKind,
    OperationOutcome,
    OperationToken,
)
from scarecrow.decision_runtime import (
    DecisionAdapter,
    DurableDecisionAdapter,  # noqa: F401 - compatibility import path
    QueueDecisionAdapter,
    TUIDecisionAdapter,  # noqa: F401 - legacy import path for TUI callers
)
from scarecrow.runtime_protocol import (
    DEFAULT_EVENT_CAPACITY,
    MAX_DECISION_WAIT_SECONDS,
    CommandName,
    DecisionKind,
    DecisionRequest,
    DecisionResult,
    EventName,
    RuntimeCommand,
    RuntimeErrorCode,
    RuntimeEvent,
    RuntimeResponse,
    RuntimeState,
    _bounded_text,
    _request_id,
)

log = logging.getLogger(__name__)


def _attempted_command(command: object) -> str:
    """The command name a rejected frame claimed to be, or "".

    Reported verbatim rather than validated: an unroutable error should still
    be attributable to whatever the sender said it was sending.
    """
    if isinstance(command, RuntimeCommand):
        return command.name.value
    if isinstance(command, Mapping):
        raw = command.get("command", command.get("name"))
        if isinstance(raw, str):
            return raw.strip()[:64]
    return ""


#: Operator-facing names for the two capture sources, matching the TUI's mute
#: and gain banners.
_SOURCE_LABELS: dict[str, str] = {"mic": "Mic", "sys": "System audio"}


class NullCaptureOwner:
    """Safe default used by protocol tests and status-only clients."""

    skip_summary: bool = False
    word_count: int = 0

    def start(self, payload: Mapping[str, object]) -> object:
        return None

    def pause(self) -> object:
        return None

    def resume(self) -> object:
        return None

    def stop(self) -> object:
        return None

    def discard(self) -> object:
        return None

    def append_annotation(
        self, kind: str, text: str, *, source: str, annotation_id: str | None = None
    ) -> object:
        return {
            "kind": kind,
            "text": text,
            "source": source,
            "annotation_id": annotation_id,
        }

    def update_annotation(
        self, annotation_id: str, text: str, *, operation_id: str, source: str
    ) -> object:
        return {
            "annotation_id": annotation_id,
            "operation_id": operation_id,
            "text": text,
            "source": source,
        }

    def delete_annotation(
        self, annotation_id: str, *, operation_id: str, source: str
    ) -> object:
        return {
            "annotation_id": annotation_id,
            "operation_id": operation_id,
            "source": source,
        }

    def recall_speaker_hint(self) -> object:
        return _null_speaker_recall()

    def force_flush(self) -> object:
        return None

    def set_muted(self, source: str, muted: bool) -> object:
        return {"source": source, "muted": muted}

    def set_gain(self, source: str, preset: str) -> object:
        return {"source": source, "preset": preset}

    def input_devices(self) -> object:
        return []

    def switch_input(self, device_id: int) -> object:
        return {"device_id": device_id}


ScarecrowHeadlessCaptureOwner = HeadlessCaptureExecutor


class EventBuffer:
    """Bounded event buffer with meter coalescing and visible overflow."""

    def __init__(self, capacity: int = DEFAULT_EVENT_CAPACITY) -> None:
        if capacity < 4:
            raise ValueError("event capacity must be at least 4")
        self.capacity = capacity
        self._events: deque[RuntimeEvent] = deque()
        self._lock = threading.Lock()
        self.dropped = 0

    def publish(self, event: RuntimeEvent) -> None:
        with self._lock:
            if event.name is EventName.METER:
                # Keep only the newest meter event; a slow native view must not
                # retain hundreds of stale samples.
                self.dropped += sum(
                    item.name is EventName.METER for item in self._events
                )
                self._events = deque(
                    item for item in self._events if item.name is not EventName.METER
                )
            while len(self._events) >= self.capacity:
                removable = next(
                    (item for item in self._events if item.name is EventName.METER),
                    None,
                )
                if removable is None:
                    removable = self._events[0]
                self._events.remove(removable)
                self.dropped += 1
            self._events.append(event)

    def drain(self, limit: int | None = None) -> list[RuntimeEvent]:
        with self._lock:
            if limit is None or limit < 0:
                limit = len(self._events)
            result: list[RuntimeEvent] = []
            while self._events and len(result) < limit:
                result.append(self._events.popleft())
            return result

    def __len__(self) -> int:
        with self._lock:
            return len(self._events)


class WriterLease:
    """Single-writer token shared by adapters in one process."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._owner: str | None = None

    @property
    def owner(self) -> str | None:
        with self._lock:
            return self._owner

    def acquire(self, owner: str) -> None:
        with self._lock:
            if self._owner is not None and self._owner != owner:
                raise RuntimeError(f"capture writer is owned by {self._owner}")
            self._owner = owner

    def release(self, owner: str) -> None:
        with self._lock:
            if self._owner == owner:
                self._owner = None


class RuntimeCoordinator:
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

    def _on_lifecycle_progress(self, progress) -> None:
        """Publish bounded admission progress without touching capture state."""
        self.emit_status(
            f"{progress.kind.value} operation {progress.stage}",
            operation_id=progress.operation_id,
            generation=progress.generation,
            remaining=progress.remaining,
        )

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

    def _capture_session_id(self) -> str:
        """The capture owner's live session id, or "" if it exposes none."""
        try:
            value = getattr(self.capture, "session_id", "")
        except Exception:
            return ""
        return str(value or "")

    def _capture_session_started_at(self) -> float:
        """The capture owner's canonical session wall clock, or 0.0."""
        try:
            value = getattr(self.capture, "session_started_at", 0.0)
        except Exception:
            return 0.0
        try:
            return float(value or 0.0)
        except (TypeError, ValueError):
            return 0.0

    def _capture_telemetry(self) -> dict[str, object] | None:
        """Measured capture counters, or None when the owner has none.

        Returning None rather than an empty dict is the point: a client must
        be able to say "unavailable" instead of rendering a zero that nothing
        actually measured.
        """
        try:
            value = getattr(self.capture, "capture_telemetry", None)
        except Exception:
            return None
        if callable(value):
            try:
                value = value()
            except Exception:
                log.debug("capture telemetry unavailable", exc_info=True)
                return None
        if not isinstance(value, Mapping):
            return None
        return dict(value)

    def _transition(self, state: RuntimeState, **payload: object) -> None:
        self._state = state
        payload.setdefault("session_id", self._capture_session_id())
        payload.setdefault("started_at", self._capture_session_started_at())
        self._emit(EventName.STATE, state=state.value, **payload)

    def _call_capture(
        self, action: str, payload: Mapping[str, object] | None = None
    ) -> object:
        method = getattr(self.capture, action, None)
        if not callable(method):
            raise RuntimeError(f"capture owner does not implement {action}()")
        return method(payload or {}) if action == "start" else method()

    def _reset_terminal_latches_for_new_session(self) -> None:
        """Scope terminal-operation replay to the newly admitted session."""
        with self._terminal_operation_lock:
            self._terminal_operation_handle = None
        reset = getattr(self.capture, "reset_terminal_latch_for_new_session", None)
        if callable(reset):
            reset()

    @staticmethod
    def _readdress_terminal_response(
        response: RuntimeResponse, request_id: str
    ) -> RuntimeResponse:
        """Return a terminal replay response correlated to its current caller."""
        if response.request_id == request_id:
            return response
        return replace(response, request_id=request_id)

    @classmethod
    def _readdress_terminal_outcome(
        cls, outcome: OperationOutcome, request_id: str
    ) -> OperationOutcome:
        """Clone a replay outcome only when it carries a prior caller's reply."""
        if not isinstance(outcome.result, RuntimeResponse):
            return outcome
        response = cls._readdress_terminal_response(outcome.result, request_id)
        if response is outcome.result:
            return outcome
        return replace(outcome, result=response)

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
            # Invalid frames have no lifecycle operation to schedule.  Use a
            # short-lived synthetic operation so adapters still receive a
            # Future-style, inspectable failure rather than a blocking raise.
            error_message = str(exc)
            return self.lifecycle.dispatch_operation(
                OperationKind.START,
                lambda _token: RuntimeResponse(
                    request_id=_request_id(None),
                    ok=False,
                    state=self.state,
                    error_code=RuntimeErrorCode.INVALID_COMMAND,
                    error=error_message,
                    command=_attempted_command(command),
                ),
                operation_id=operation_id,
                deadline=deadline,
                success=lambda response: (
                    isinstance(response, RuntimeResponse) and response.ok
                ),
                on_complete=on_complete,
                inline=inline,
            )
        kind = self._operation_kind(parsed.name)
        requested_id = operation_id or str(parsed.payload.get("operation_id", ""))
        requested_id = requested_id or parsed.request_id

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

    def dispatch_capture_operation(
        self,
        kind: OperationKind | str,
        operation: Callable[[OperationToken], object],
        *,
        operation_id: str | None = None,
        deadline: float | None = None,
        metadata: Mapping[str, object] | None = None,
        on_complete: Callable[[OperationOutcome], object] | None = None,
    ) -> OperationHandle:
        """Admit one internal capture transaction under the shared owner.

        Wire commands continue through :meth:`dispatch_operation`; this seam
        lets internal operations such as segment rotation use the same token,
        generation, lease, and bounded executor without inventing a second
        command on the bridge.
        """

        def execute(token: OperationToken) -> object:
            bind = getattr(self.capture, "bind_operation", None)
            release = getattr(self.capture, "release_operation", None)
            if callable(bind):
                bind(token)
            try:
                return operation(token)
            finally:
                if callable(release):
                    release(token.operation_id)

        terminal = kind in {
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
                        operation_id=operation_id,
                        deadline=deadline,
                        metadata=metadata,
                        on_complete=on_complete,
                    )
                    self._terminal_operation_handle = handle
                    return handle
            self._replay_terminal_completion(
                handle, operation_id or handle.operation_id, on_complete
            )
            return handle
        return self.lifecycle.dispatch_operation(
            kind,
            execute,
            operation_id=operation_id,
            deadline=deadline,
            metadata=metadata,
            on_complete=on_complete,
        )

    @staticmethod
    def _operation_kind(name: CommandName) -> OperationKind:
        mapping = {
            CommandName.START: OperationKind.START,
            CommandName.PAUSE: OperationKind.PAUSE,
            CommandName.RESUME: OperationKind.RESUME,
            CommandName.STOP: OperationKind.STOP,
            CommandName.STOP_WITHOUT_SUMMARY: OperationKind.STOP,
            CommandName.DISCARD: OperationKind.DISCARD,
            CommandName.SHUTDOWN: OperationKind.SHUTDOWN,
            CommandName.SWITCH_INPUT: OperationKind.DEVICE_SWITCH,
        }
        return mapping.get(name, OperationKind.COMMAND)

    def _dispatch_validated(self, command: RuntimeCommand) -> dict[str, object]:
        name = command.name
        payload = command.payload
        if name is CommandName.START:
            with self._lock:
                if not self._accepting:
                    raise RuntimeCommandError(
                        RuntimeErrorCode.SHUTTING_DOWN, "runtime is shutting down"
                    )
                if self._state in {
                    RuntimeState.RECORDING,
                    RuntimeState.PAUSED,
                    RuntimeState.PROCESSING,
                }:
                    raise RuntimeCommandError(
                        RuntimeErrorCode.BUSY, "a recording is already active"
                    )
                self.writer_lease.acquire(self.owner_id)
                self._active_payload = dict(payload)
            # Reset after both lifecycle and coordinator admission succeed,
            # before the capture owner opens the new resource graph.
            self._reset_terminal_latches_for_new_session()
            try:
                result = self._call_capture("start", payload)
            except Exception:
                self.writer_lease.release(self.owner_id)
                raise
            with self._lock:
                self._transition(RuntimeState.RECORDING, result=result)
            self._emit(EventName.LIFECYCLE, action="started")
            return {"result": result} if result is not None else {}
        if name is CommandName.PAUSE:
            self._require_state({RuntimeState.RECORDING}, "pause")
            result = self._call_capture("pause")
            with self._lock:
                self._transition(RuntimeState.PAUSED, result=result)
            self._emit(EventName.LIFECYCLE, action="paused")
            self._emit_event_line("Recording paused")
            return {"result": result} if result is not None else {}
        if name is CommandName.RESUME:
            self._require_state({RuntimeState.PAUSED}, "resume")
            result = self._call_capture("resume")
            with self._lock:
                self._transition(RuntimeState.RECORDING, result=result)
            self._emit(EventName.LIFECYCLE, action="resumed")
            self._emit_event_line("Recording resumed")
            return {"result": result} if result is not None else {}
        if name in {CommandName.STOP, CommandName.STOP_WITHOUT_SUMMARY}:
            with self._lock:
                if self._state in {RuntimeState.PROCESSING, RuntimeState.STOPPED}:
                    return {"state": self._state.value}
            self._require_state(
                {RuntimeState.RECORDING, RuntimeState.PAUSED}, name.value
            )
            with self._lock:
                self._transition(RuntimeState.PROCESSING)
            if name is CommandName.STOP_WITHOUT_SUMMARY and hasattr(
                self.capture, "skip_summary"
            ):
                self.capture.skip_summary = True
            try:
                result = self._call_capture("stop")
            finally:
                self.writer_lease.release(self.owner_id)
            begin = getattr(self.capture, "begin_postprocessing", None)
            pending = bool(getattr(self.capture, "post_processing_pending", False))
            if callable(begin) and pending:
                with self._lock:
                    self._postprocessing_ready = True
                self._emit(EventName.LIFECYCLE, action="capture_closed")
            else:
                with self._lock:
                    self._transition(RuntimeState.STOPPED, result=result)
                self._emit(EventName.LIFECYCLE, action="stopped")
            return {"result": result} if result is not None else {}
        if name is CommandName.DISCARD:
            with self._lock:
                if self._state is RuntimeState.DISCARDED:
                    return {"state": self._state.value}
            self._require_state(
                {RuntimeState.RECORDING, RuntimeState.PAUSED}, "discard"
            )
            try:
                result = self._call_capture("discard")
            finally:
                self.writer_lease.release(self.owner_id)
            with self._lock:
                self._transition(RuntimeState.DISCARDED, result=result)
            self._emit(EventName.LIFECYCLE, action="discarded")
            return {"result": result} if result is not None else {}
        if name in {
            CommandName.SKIP_PROCESSING,
            CommandName.DISCARD_PROCESSING,
        }:
            self._require_state({RuntimeState.PROCESSING}, name.value)
            action = "discard" if name is CommandName.DISCARD_PROCESSING else "skip"
            result = self._call_capture_with("request_processing_control", action)
            effective = (
                str(result.get("action", action))
                if isinstance(result, Mapping)
                else action
            )
            resolver = getattr(
                self.decision_adapter, "resolve_processing_control", None
            )
            unblocked = int(resolver(effective)) if callable(resolver) else 0
            message = (
                "Discard requested; finishing the current processing step safely"
                if effective == "discard"
                else "Skip requested; finishing the current processing step safely"
            )
            self.emit_status(
                message,
                processing_control=effective,
                pending=True,
            )
            return {
                "action": effective,
                "pending": True,
                "decisions_unblocked": unblocked,
            }
        if name is CommandName.STATUS:
            status: dict[str, object] = {
                "state": self.state.value,
                "writer": self.writer_lease.owner,
                "session_id": self._capture_session_id(),
                "started_at": self._capture_session_started_at(),
            }
            telemetry = self._capture_telemetry()
            if telemetry is not None:
                status["telemetry"] = telemetry
            return status
        if name is CommandName.HEARTBEAT:
            self._emit(EventName.STATUS, status="alive")
            return {"state": self.state.value}
        if name is CommandName.SHUTDOWN:
            self.shutdown()
            return {"state": self.state.value}
        if name in {CommandName.ANNOTATION_UPDATE, CommandName.ANNOTATION_DELETE}:
            self._require_state(
                {RuntimeState.RECORDING, RuntimeState.PAUSED}, name.value
            )
            try:
                annotation_id = ScarecrowHeadlessCaptureOwner._annotation_id(
                    payload.get("annotation_id")
                )
                operation_id = ScarecrowHeadlessCaptureOwner._annotation_id(
                    payload.get("operation_id"), field_name="operation_id"
                )
                source = (
                    _bounded_text(
                        payload.get(
                            "source", self._active_payload.get("surface", "native")
                        ),
                        field_name="source",
                    )
                    or "native"
                )
                if name is CommandName.ANNOTATION_UPDATE:
                    text = _bounded_text(payload.get("text", payload.get("value", "")))
                    if not text:
                        raise ValueError("annotation_update text is empty")
            except ValueError as exc:
                raise RuntimeCommandError(
                    RuntimeErrorCode.INVALID_COMMAND, str(exc)
                ) from exc
            if name is CommandName.ANNOTATION_UPDATE:
                result = self._call_capture_with(
                    "update_annotation",
                    annotation_id,
                    text,
                    operation_id=operation_id,
                    source=source,
                )
            else:
                result = self._call_capture_with(
                    "delete_annotation",
                    annotation_id,
                    operation_id=operation_id,
                    source=source,
                )
            return {
                "annotation_id": annotation_id,
                "operation_id": operation_id,
                "result": result,
            }
        if name is CommandName.ANNOTATIONS:
            # Read-only replay for a (re)connecting client. Deliberately NOT
            # gated on RECORDING/PAUSED alone being "safe to mutate": it
            # mutates nothing, and a client that attaches mid-session needs it
            # before it can render anything truthful.
            self._require_state(
                {RuntimeState.RECORDING, RuntimeState.PAUSED}, name.value
            )
            snapshot = self._call_capture_with("annotation_snapshot")
            return dict(snapshot) if isinstance(snapshot, Mapping) else {}
        if name in {
            CommandName.NAME,
            CommandName.NOTE,
            CommandName.CONTEXT,
            CommandName.TASK,
            CommandName.SPEAKER,
        }:
            self._require_state(
                {RuntimeState.RECORDING, RuntimeState.PAUSED}, name.value
            )
            try:
                text = _bounded_text(payload.get("text", payload.get("value", "")))
            except ValueError as exc:
                raise RuntimeCommandError(
                    RuntimeErrorCode.INVALID_COMMAND, str(exc)
                ) from exc
            if not text and name not in {CommandName.TASK, CommandName.CONTEXT}:
                raise RuntimeCommandError(
                    RuntimeErrorCode.INVALID_COMMAND, f"{name.value} text is empty"
                )
            raw_source = payload.get(
                "source", self._active_payload.get("surface", "native")
            )
            try:
                source = _bounded_text(raw_source, field_name="source") or "native"
                annotation_id = ScarecrowHeadlessCaptureOwner._annotation_id(
                    payload.get("annotation_id")
                )
            except ValueError as exc:
                raise RuntimeCommandError(
                    RuntimeErrorCode.INVALID_COMMAND, str(exc)
                ) from exc
            result = self._call_capture_with(
                "append_annotation",
                name.value,
                text,
                source=source,
                annotation_id=annotation_id,
            )
            self._emit(
                EventName.STATUS, annotation=name.value, text=text, source=source
            )
            for line in self._annotation_event_lines(name.value, text):
                self._emit_event_line(line)
            return {
                "text": text,
                "source": source,
                "annotation_id": annotation_id,
                "result": result,
            }
        if name is CommandName.SPEAKER_RECALL:
            self._require_state(
                {RuntimeState.RECORDING, RuntimeState.PAUSED}, "recall speakers"
            )
            recalled = self._call_capture_with("recall_speaker_hint")
            if not isinstance(recalled, Mapping):
                return _null_speaker_recall()
            prior = recalled.get("prior_session")
            if recalled.get("hint") and prior:
                self._emit_event_line(f"\u21bb recalled speakers from {prior}")
            reply: dict[str, object] = {
                "hint": recalled.get("hint"),
                "prior_session": prior,
            }
            if recalled.get("timed_out"):
                self._emit_event_line(
                    "\u21bb speaker recall timed out \u2014 try again"
                )
                reply["timed_out"] = True
            return reply
        if name is CommandName.FLUSH:
            self._require_state({RuntimeState.RECORDING, RuntimeState.PAUSED}, "flush")
            result = self._call_capture_with("force_flush")
            self._emit_event_line("Flushed pending audio")
            return {"result": result}
        if name is CommandName.MUTE:
            self._require_state({RuntimeState.RECORDING, RuntimeState.PAUSED}, "mute")
            source = str(payload.get("source", ""))
            muted = payload.get("muted")
            if not isinstance(muted, bool):
                raise RuntimeCommandError(
                    RuntimeErrorCode.INVALID_COMMAND, "muted must be a boolean"
                )
            result = self._call_capture_with("set_muted", source, muted)
            self._emit_event_line(
                f"{_SOURCE_LABELS.get(source, source)}"
                f" {'muted' if muted else 'unmuted'}"
            )
            return {"result": result}
        if name is CommandName.GAIN:
            self._require_state({RuntimeState.RECORDING, RuntimeState.PAUSED}, "gain")
            source = str(payload.get("source", ""))
            preset = str(payload.get("preset", ""))
            result = self._call_capture_with("set_gain", source, preset)
            self._emit_event_line(
                f"{_SOURCE_LABELS.get(source, source)} gain \u2192 {preset}"
            )
            return {"result": result}
        if name is CommandName.INPUT_DEVICES:
            inventory = self._call_capture_with("input_devices")
            if isinstance(inventory, Mapping) and "devices" in inventory:
                return dict(inventory)
            return {"devices": inventory}
        if name is CommandName.SWITCH_INPUT:
            self._require_state(
                {RuntimeState.RECORDING, RuntimeState.PAUSED}, "switch input"
            )
            raw_device_id = payload.get("device_id", payload.get("id"))
            if isinstance(raw_device_id, bool) or not isinstance(raw_device_id, int):
                raise RuntimeCommandError(
                    RuntimeErrorCode.INVALID_COMMAND, "device_id must be an integer"
                )
            result = self._call_capture_with("switch_input", raw_device_id)
            if not (isinstance(result, Mapping) and result.get("scheduled") is True):
                self._emit_event_line("Input device switched")
            return {"result": result}
        if name is CommandName.DECISION:
            return self._resolve_decision_message(payload)
        if name is CommandName.RECOVER:
            with self._lock:
                state = self._state
            if state in {
                RuntimeState.RECORDING,
                RuntimeState.PAUSED,
                RuntimeState.PROCESSING,
            }:
                raise RuntimeCommandError(
                    RuntimeErrorCode.BUSY,
                    f"cannot recover while runtime is {state.value}",
                )
            raw_session_dir = payload.get("session_dir")
            if (
                not isinstance(raw_session_dir, str)
                or not raw_session_dir.strip()
                or "/" in raw_session_dir
                or "\\" in raw_session_dir
                or raw_session_dir in (".", "..")
            ):
                raise RuntimeCommandError(
                    RuntimeErrorCode.INVALID_COMMAND,
                    "session_dir must be a bare directory name",
                )
            recovered = self.recover_postprocessing(raw_session_dir)
            if not recovered:
                raise RuntimeCommandError(
                    RuntimeErrorCode.UNAVAILABLE,
                    f"no protected session found to recover: {raw_session_dir}",
                )
            self.start_pending_postprocessing()
            warning = getattr(self.capture, "recovery_warning", None)
            self._emit_event_line(
                f"Recovering session {raw_session_dir}" if not warning else str(warning)
            )
            return {"result": "recovered", "warning": warning}
        raise RuntimeCommandError(
            RuntimeErrorCode.INVALID_COMMAND, f"unsupported command {name.value}"
        )

    def _require_state(self, allowed: set[RuntimeState], action: str) -> None:
        with self._lock:
            state = self._state
        if state not in allowed:
            code = (
                RuntimeErrorCode.BUSY
                if state is RuntimeState.PROCESSING
                else RuntimeErrorCode.INVALID_STATE
            )
            raise RuntimeCommandError(
                code,
                f"cannot {action} while runtime is {state.value}",
            )

    def start_pending_postprocessing(self) -> bool:
        """Start the prepared worker after the durable Stop response is queued."""
        with self._lock:
            if not self._postprocessing_ready:
                return False
            self._postprocessing_ready = False
        begin = getattr(self.capture, "begin_postprocessing", None)
        if not callable(begin):
            return False

        def complete(
            success: bool,
            error: str | None,
            summary_skipped: bool = False,
            processing_skipped: bool = False,
            discarded: bool = False,
        ) -> None:
            with self._lock:
                if success:
                    self._transition(
                        RuntimeState.DISCARDED if discarded else RuntimeState.STOPPED
                    )
            self._emit(
                EventName.PIPELINE_FINISHED,
                success=success,
                error=error,
                summary_skipped=summary_skipped,
                processing_skipped=processing_skipped,
                discarded=discarded,
            )
            if success:
                self._emit(
                    EventName.LIFECYCLE,
                    action="discarded" if discarded else "stopped",
                )

        return bool(begin(complete))

    def recover_postprocessing(self, session_name: str | None = None) -> bool:
        """Restore one production-owned protected pipeline after relaunch.

        When `session_name` is given, recover exactly that directory instead
        of requiring auto-discovery to find exactly one candidate.
        """
        recover = getattr(self.capture, "recover_postprocessing", None)
        if not callable(recover):
            return False
        outcome = recover(session_name) if session_name is not None else recover()
        if not outcome:
            return False
        session = getattr(self.capture, "session", None)
        session_dir = getattr(session, "session_dir", None)
        bind = getattr(self.decision_adapter, "bind_session", None)
        if session_dir is not None and callable(bind):
            bind(session_dir)
        with self._lock:
            self._state = RuntimeState.PROCESSING
            self._postprocessing_ready = outcome == "resumable"
        warning = getattr(self.capture, "recovery_warning", None)
        if warning:
            self.emit_status(str(warning), warning=True, recovery=True)
        return True

    def replay_pending_decisions(self, skip_ids: set[str] | None = None) -> int:
        """Emit unresolved durable requests once for this connection."""
        reconnect = getattr(self.decision_adapter, "reconnect", None)
        replay = getattr(self.decision_adapter, "replay", None)
        if callable(reconnect):
            reconnect()
        if not callable(replay):
            return 0
        requests = [
            request
            for request in replay()
            if request.request_id not in (skip_ids or set())
        ]
        for request in requests:
            self._emit(EventName.DECISION_REQUEST, **request.to_payload())
        return len(requests)

    def emit_meter(
        self,
        mic: float,
        system: float | None = None,
        *,
        elapsed: float | None = None,
        word_count: int | None = None,
    ) -> RuntimeEvent:
        """Publish bounded held peak/RMS levels from the active capture."""
        values: dict[str, object] = {"mic": max(0.0, min(1.0, float(mic)))}
        if system is not None:
            values["system"] = max(0.0, min(1.0, float(system)))
        if elapsed is not None:
            values["elapsed"] = max(0.0, float(elapsed))
        if word_count is not None:
            values["word_count"] = max(0, int(word_count))
        return self._emit(EventName.METER, **values)

    def emit_transcript(
        self,
        text: str,
        *,
        source: str = "mic",
        elapsed: float | None = None,
        final: bool = False,
    ) -> RuntimeEvent:
        value = _bounded_text(text)
        if not value:
            raise ValueError("transcript text is empty")
        payload: dict[str, object] = {
            "text": value,
            "source": _bounded_text(source, field_name="source") or "mic",
            "final": bool(final),
        }
        if elapsed is not None:
            payload["elapsed"] = max(0.0, float(elapsed))
        return self._emit(EventName.TRANSCRIPT, **payload)

    def _emit_event_line(self, text: str) -> None:
        """Echo one operator-visible notice into the native event lane.

        The event lane is the native surface's centre column.  It carries what
        the TUI splits between its full-width banner row (segment rotation,
        pause/resume, mute, gain) and its overlay panel (annotation saves,
        speaker recall, flush) -- the native surface has one column for both.
        Segment rotation already arrives this way from the capture owner; this
        routes the command acknowledgements through the same path so a saved
        note leaves a durable mark instead of only a transient toast.

        Never raises: a notice that cannot be rendered must not fail the
        command it is describing.
        """
        value = str(text).strip()
        if not value:
            return
        elapsed: float | None
        try:
            raw_elapsed = getattr(self.capture, "elapsed", None)
            elapsed = None if raw_elapsed is None else float(raw_elapsed)
        except Exception:
            elapsed = None
        with contextlib.suppress(Exception):
            self.emit_transcript(value, source="event", elapsed=elapsed)

    @staticmethod
    def _annotation_event_lines(kind: str, text: str) -> list[str]:
        """Render the event-lane text for one saved annotation.

        Mirrors the TUI's overlay wording minus its timestamp, which the native
        surface carries in its own time column.  The speakers confirmation comes
        from :mod:`scarecrow.diarizer` rather than a second parser, so the line
        the operator reads is produced by the code that will diarize the audio.
        """
        tag = ANNOTATION_TAGS.get(kind, kind.upper())
        body = text.strip()
        if not body:
            return [f"\u2691 [{tag}] moment flagged"]
        lines = [f"[{tag}] {body}"]
        if kind == "speaker":
            try:
                from scarecrow.diarizer import (
                    format_speakers_confirmation,
                    parse_speakers_note,
                )

                lines.append(format_speakers_confirmation(parse_speakers_note(body)))
            except Exception:
                # The names are already saved; only the confirmation is lost.
                log.debug("speakers confirmation unavailable", exc_info=True)
        return lines

    def emit_status(
        self,
        message: str,
        *,
        warning: bool = False,
        error: bool = False,
        **payload: object,
    ) -> RuntimeEvent:
        value = _bounded_text(message, field_name="message")
        if error:
            return self._emit(EventName.ERROR, message=value, **payload)
        if warning:
            return self._emit(EventName.WARNING, message=value, **payload)
        return self._emit(EventName.STATUS, message=value, **payload)

    def request_decision(
        self,
        kind: DecisionKind | str,
        prompt: str,
        *,
        request_id: str | None = None,
        options: tuple[str, ...] | list[str] = (),
        context: Mapping[str, object] | None = None,
        timeout: float | None = None,
    ) -> DecisionResult | None:
        try:
            decision_kind = (
                kind if isinstance(kind, DecisionKind) else DecisionKind(str(kind))
            )
        except ValueError as exc:
            raise ValueError(f"unsupported decision kind: {kind!r}") from exc
        request = DecisionRequest(
            request_id=_request_id(request_id),
            kind=decision_kind,
            prompt=_bounded_text(prompt, field_name="prompt"),
            options=tuple(
                _bounded_text(option, field_name="option") for option in options
            ),
            context=dict(context or {}),
        )
        prepare = getattr(self.capture, "prepare_decision", None)
        if callable(prepare):
            prepare(request)
        already_pending = bool(
            isinstance(self.decision_adapter, QueueDecisionAdapter)
            and self.decision_adapter.has_request(request.request_id)
        )
        immediate = self.decision_adapter.request(request)
        if immediate is not None:
            self._emit(
                EventName.DECISION_RESULT,
                request_id=immediate.request_id,
                kind=immediate.kind.value,
                value=immediate.value,
                accepted=immediate.accepted,
            )
            return immediate
        if not already_pending:
            self._emit(EventName.DECISION_REQUEST, **request.to_payload())
        wait = (
            min(MAX_DECISION_WAIT_SECONDS, max(0.0, timeout))
            if timeout is not None
            else MAX_DECISION_WAIT_SECONDS
        )
        if isinstance(self.decision_adapter, QueueDecisionAdapter):
            deadline = time.monotonic() + wait
            result = None
            while result is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                result = self.decision_adapter.wait(
                    request.request_id, min(5.0, remaining)
                )
                if result is None and remaining > 5.0:
                    self.emit_status(
                        "Waiting for native decision",
                        request_id=request.request_id,
                        kind=request.kind.value,
                    )
            if result is not None:
                self._emit(
                    EventName.DECISION_RESULT,
                    request_id=result.request_id,
                    kind=result.kind.value,
                    value=result.value,
                    accepted=result.accepted,
                )
            return result
        return None

    def request_speaker_decision(
        self,
        prompt: str,
        *,
        options: tuple[str, ...] | list[str] = (),
        context: Mapping[str, object] | None = None,
        timeout: float | None = None,
    ) -> DecisionResult | None:
        """Request the shared speaker decision service."""
        return self.request_decision(
            DecisionKind.SPEAKER,
            prompt,
            options=options,
            context=context,
            timeout=timeout,
        )

    def request_summary_decision(
        self,
        prompt: str,
        *,
        options: tuple[str, ...] | list[str] = (),
        context: Mapping[str, object] | None = None,
        timeout: float | None = None,
    ) -> DecisionResult | None:
        """Request the shared summary decision service."""
        return self.request_decision(
            DecisionKind.SUMMARY,
            prompt,
            options=options,
            context=context,
            timeout=timeout,
        )

    def request_task_decision(
        self,
        prompt: str,
        *,
        options: tuple[str, ...] | list[str] = (),
        context: Mapping[str, object] | None = None,
        timeout: float | None = None,
    ) -> DecisionResult | None:
        """Request the shared task decision service."""
        return self.request_decision(
            DecisionKind.TASK,
            prompt,
            options=options,
            context=context,
            timeout=timeout,
        )

    def _resolve_decision_message(
        self, payload: Mapping[str, object]
    ) -> dict[str, object]:
        request_id = _request_id(payload.get("request_id", payload.get("id")))
        raw_kind = payload.get("kind")
        try:
            kind = (
                raw_kind
                if isinstance(raw_kind, DecisionKind)
                else DecisionKind(str(raw_kind))
            )
        except ValueError as exc:
            raise RuntimeCommandError(
                RuntimeErrorCode.INVALID_COMMAND, "decision kind is invalid"
            ) from exc
        accepted = bool(payload.get("accepted", True))
        result = DecisionResult(
            request_id,
            kind,
            payload.get("value"),
            accepted=accepted,
            note=payload.get("note") if isinstance(payload.get("note"), str) else None,
        )
        resolver = getattr(self.decision_adapter, "resolve", None)
        if not callable(resolver) or not resolver(result):
            raise RuntimeCommandError(
                RuntimeErrorCode.INVALID_COMMAND, "unknown decision request"
            )
        with self._lock:
            if (
                self._state is RuntimeState.PROCESSING
                and bool(getattr(self.capture, "post_processing_pending", False))
                and bool(getattr(self.capture, "postprocessing_resumable", True))
            ):
                self._postprocessing_ready = True
        self._emit(
            EventName.DECISION_RESULT,
            request_id=request_id,
            kind=kind.value,
            value=result.value,
            accepted=accepted,
        )
        return {"request_id": request_id, "accepted": accepted}

    def shutdown(self) -> None:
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
        self._emit(EventName.LIFECYCLE, action="shutdown")
        self._closed.set()
        if active_operation is None:
            self.lifecycle.close()

    def wait_closed(self, timeout: float | None = None) -> bool:
        return self._closed.wait(timeout)


# Names used by the bridge and by older integration callers.  Keeping aliases
# makes the extraction additive while the TUI and Swift client migrate.
NativeRuntime = RuntimeCoordinator
HeadlessRuntime = RuntimeCoordinator
RuntimeOwner = RuntimeCoordinator
