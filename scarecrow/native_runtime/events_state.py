"""Session/telemetry state, terminal-outcome replay addressing, and event emission."""

from __future__ import annotations

import contextlib
import time
from collections.abc import Callable, Mapping
from concurrent.futures import Future
from dataclasses import replace
from threading import get_ident

from scarecrow.capture_executor import (
    ANNOTATION_TAGS,
    RuntimeCommandError,
    _PreparedInputSwitch,  # noqa: F401 - compatibility import path
)
from scarecrow.capture_lifecycle import (
    OperationHandle,
    OperationKind,
    OperationOutcome,
    OperationState,
    OperationToken,
)
from scarecrow.decision_runtime import (
    DurableDecisionAdapter,  # noqa: F401 - compatibility import path
)
from scarecrow.runtime_protocol import (
    EventName,
    ProcessingStepUpdate,
    RuntimeErrorCode,
    RuntimeEvent,
    RuntimeResponse,
    RuntimeState,
    _bounded_text,
)

from .primitives import log

#: Terminal kinds whose successful completion proves the capture closed.
_CAPTURE_TEARDOWN_KINDS = frozenset({OperationKind.STOP, OperationKind.DISCARD})


class EventsStateMixin:
    """
    Session/telemetry state, terminal-outcome replay addressing, terminal
    latch admission, and event emission.
    """

    def _on_lifecycle_progress(self, progress) -> None:
        """Publish bounded admission progress without touching capture state."""
        self.emit_status(
            f"{progress.kind.value} operation {progress.stage}",
            operation_id=progress.operation_id,
            generation=progress.generation,
            remaining=progress.remaining,
        )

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
        payload.setdefault("session_id", self._capture_session_id())
        payload.setdefault("started_at", self._capture_session_started_at())
        with self._lock:
            event, sink = self._transition_locked(state, payload)
        self._deliver_event(event, sink)

    def _transition_locked(
        self, state: RuntimeState, payload: dict[str, object]
    ) -> tuple[RuntimeEvent, Callable[[RuntimeEvent], object] | None]:
        """Collect a state event and assign its sequence under the runtime lock."""
        payload["state"] = state.value
        self._state = state
        return self._collect_event_locked(EventName.STATE, payload), self._event_sink

    def _state_with_sequence(self) -> tuple[RuntimeState, int]:
        """Read the visible state and latest event sequence atomically."""
        with self._lock:
            return self._state, self._sequence

    @staticmethod
    def _terminal_request_key(
        kind: OperationKind, command: str, payload: Mapping[str, object] | None
    ) -> tuple[object, ...]:
        """Match terminal retries by command and effect-shaping payload."""
        meaningful = dict(payload or {})
        # Transport retries can allocate a fresh operation ID for the same
        # command. Compare the remaining fields independently of key order.
        meaningful.pop("operation_id", None)
        return kind, command, meaningful

    def _dispatch_terminal_latched(
        self,
        kind: OperationKind,
        command: str,
        request_id: str,
        operation: Callable[[OperationToken], object],
        *,
        operation_id: str | None,
        deadline: float | None,
        metadata: Mapping[str, object] | None,
        success: Callable[[object], bool] | None,
        on_complete: Callable[[OperationOutcome], object] | None,
        inline: bool = False,
    ) -> OperationHandle:
        """Admit one terminal operation and replay only an equivalent request."""
        key = self._terminal_request_key(kind, command, metadata)
        current_thread = get_ident()
        while True:
            with self._terminal_operation_condition:
                pending = self._terminal_operation_pending
                if pending is not None:
                    pending_key, pending_thread, _ = pending
                    if (
                        pending_thread != current_thread
                        and not inline
                        and self._terminal_operation_condition.wait(0.25)
                    ):
                        continue
                    conflict = "busy"
                    latched = None
                    owner_key = pending_key
                    admit = False
                else:
                    latched = self._terminal_operation_handle
                    owner_key = self._terminal_operation_key
                    if latched is None or (
                        kind is OperationKind.SHUTDOWN
                        and latched.done
                        and owner_key is not None
                        and owner_key[0] is not OperationKind.SHUTDOWN
                    ):
                        reservation = object()
                        self._terminal_operation_pending = (
                            key,
                            current_thread,
                            reservation,
                        )
                        admit = True
                        expire_active = latched is None
                        conflict = None
                    elif owner_key == key:
                        admit = False
                        conflict = None
                    else:
                        admit = False
                        conflict = "busy" if not latched.done else "invalid_state"

            if admit:
                try:
                    if expire_active:
                        active = self.lifecycle.active
                        if active is not None:
                            self.lifecycle.expire(
                                active.token.operation_id,
                                reason="superseded by terminal capture operation",
                            )
                    handle = self.lifecycle.dispatch_operation(
                        kind,
                        operation,
                        operation_id=operation_id,
                        deadline=deadline,
                        metadata=metadata,
                        success=success,
                        on_complete=on_complete,
                        inline=inline,
                    )
                except BaseException:
                    with self._terminal_operation_condition:
                        pending = self._terminal_operation_pending
                        if pending is not None and pending[2] is reservation:
                            self._terminal_operation_pending = None
                        self._terminal_operation_condition.notify_all()
                    raise
                with self._terminal_operation_condition:
                    pending = self._terminal_operation_pending
                    is_current_reservation = (
                        pending is not None and pending[2] is reservation
                    )
                    if is_current_reservation:
                        self._terminal_operation_pending = None
                    outcome = handle.future.result() if handle.done else None
                    rejected = outcome is not None and outcome.error_code in {
                        "busy",
                        "closed",
                    }
                    if is_current_reservation and not rejected:
                        self._terminal_operation_handle = handle
                        self._terminal_operation_key = key
                        if kind in _CAPTURE_TEARDOWN_KINDS:
                            self._terminal_capture_teardown_handle = handle
                    self._terminal_operation_condition.notify_all()
                return handle

            if conflict:
                error_code = (
                    RuntimeErrorCode.BUSY
                    if conflict == "busy"
                    else RuntimeErrorCode.INVALID_STATE
                )
                owner = str(owner_key[1]) if owner_key else "terminal"
                error = (
                    f"{command} conflicts with in-progress {owner} operation"
                    if conflict == "busy"
                    else f"{command} conflicts with completed {owner} teardown"
                )
                return self._correlated_error_handle(
                    kind,
                    request_id,
                    command,
                    error_code,
                    error,
                    on_complete,
                    outcome_error_code=error_code.value,
                )
            self._replay_terminal_completion(latched, request_id, on_complete)
            return latched

    def _correlated_error_handle(
        self,
        kind: OperationKind,
        request_id: str,
        command: str,
        error_code: RuntimeErrorCode,
        error: str,
        on_complete: Callable[[OperationOutcome], object] | None,
        *,
        operation_id: str | None = None,
        outcome_error_code: str | None = None,
    ) -> OperationHandle:
        """Build an immediate, correlated protocol error without capture work."""
        now = time.monotonic()
        state, sequence = self._state_with_sequence()
        response = RuntimeResponse(
            request_id,
            False,
            state,
            state_sequence=sequence,
            error_code=error_code,
            error=error,
            command=command,
        )
        token = OperationToken(operation_id or request_id, 0, kind, now, now)
        outcome = OperationOutcome(
            operation_id=token.operation_id,
            generation=0,
            kind=kind,
            state=OperationState.FAILED,
            ok=False,
            result=response,
            error=error if outcome_error_code is not None else None,
            error_code=outcome_error_code,
            admitted_at=now,
            completed_at=now,
        )
        future: Future[OperationOutcome] = Future()
        future.set_result(outcome)
        if on_complete is not None:
            try:
                on_complete(outcome)
            except Exception:
                log.exception("runtime error completion callback failed")
        return OperationHandle(token, future)

    def _capture_teardown_committed(self) -> bool:
        """Whether this session's terminal command already proved capture closed.

        Shutdown can own the current terminal command. Only the earlier
        capture operation's completed handle proves that capture closed.
        """
        handle = self._terminal_capture_teardown_handle
        if handle is None or not handle.done:
            return False
        try:
            return bool(handle.future.result().ok)
        except Exception:
            return False

    def _reset_terminal_latches_for_new_session(self) -> None:
        """Scope terminal-operation replay to the newly admitted session."""
        with self._terminal_operation_condition:
            self._terminal_operation_handle = None
            self._terminal_operation_key = None
            self._terminal_capture_teardown_handle = None
            self._terminal_operation_pending = None
            self._terminal_operation_condition.notify_all()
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

    def emit_recording_live(self, **payload: object) -> RuntimeEvent:
        """Publish one bounded live projection event (wire shape: live_publication)."""
        return self._emit(EventName.RECORDING_LIVE, **payload)

    def emit_recording_audio_repaired(self, address: str) -> RuntimeEvent:
        """Notify the library that this recording has newly compacted audio."""
        return self._emit(EventName.RECORDING_AUDIO_REPAIRED, recording_address=address)

    def emit_processing_step(self, update: ProcessingStepUpdate) -> RuntimeEvent:
        """Publish one Process step update (wire shape: scarecrow.processing_steps)."""
        return self._emit(EventName.PROCESSING_STEP, **update.to_payload())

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
