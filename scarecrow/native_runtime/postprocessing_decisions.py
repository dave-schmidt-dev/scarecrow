"""Post-processing resumption and speaker/summary/task decision requests."""

from __future__ import annotations

import time
from collections.abc import Mapping

from scarecrow.capture_executor import (
    RuntimeCommandError,
    _PreparedInputSwitch,  # noqa: F401 - compatibility import path
)
from scarecrow.decision_runtime import (
    DurableDecisionAdapter,  # noqa: F401 - compatibility import path
    QueueDecisionAdapter,
    TUIDecisionAdapter,  # noqa: F401 - legacy import path for TUI callers
)
from scarecrow.runtime_protocol import (
    MAX_DECISION_WAIT_SECONDS,
    DecisionKind,
    DecisionRequest,
    DecisionResult,
    EventName,
    RuntimeErrorCode,
    RuntimeState,
    _bounded_text,
    _request_id,
)


class PostprocessingDecisionsMixin:
    """Post-processing resumption and speaker/summary/task decision requests."""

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
