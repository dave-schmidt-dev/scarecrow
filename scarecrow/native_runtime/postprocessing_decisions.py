"""Post-processing resumption and speaker/summary/task decision requests."""

from __future__ import annotations

import time
from collections.abc import Mapping
from pathlib import Path

from scarecrow.capture_executor import (
    RuntimeCommandError,
    _PreparedInputSwitch,  # noqa: F401 - compatibility import path
)
from scarecrow.decision_runtime import (
    DurableDecisionAdapter,  # noqa: F401 - compatibility import path
    QueueDecisionAdapter,
    parse_decision_result,
)
from scarecrow.processing_steps import NOT_NEEDED
from scarecrow.runtime_protocol import (
    MAX_DECISION_WAIT_SECONDS,
    DecisionKind,
    DecisionRequest,
    DecisionResult,
    EventName,
    ProcessingStepName,
    RuntimeErrorCode,
    RuntimeState,
    _bounded_text,
    _request_id,
)

from .audio_compaction_trigger import (
    compact_finished_recording,
    schedule_compaction_resume,
)


class PostprocessingDecisionsMixin:
    """Post-processing resumption and speaker/summary/task decision requests."""

    def schedule_saved_gap_recovery(self) -> bool:
        """Queue stale saved-gap sessions outside the capture command path."""
        from scarecrow.native_runtime.recording_repair_scheduler import (
            schedule_saved_gap_recovery,
        )

        return schedule_saved_gap_recovery(self)

    def start_pending_postprocessing(self) -> bool:
        """Start the prepared worker after the durable Stop response is queued."""
        with self._lock:
            if not self._postprocessing_ready:
                return False
            self._postprocessing_ready = False
            session = getattr(self.capture, "session", None)
            fresh = session is not None and session is getattr(
                self, "_compaction_fresh_session", None
            )
            # Consume freshness so a later Recover in this process is never fresh.
            self._compaction_fresh_session = None
        begin = getattr(self.capture, "begin_postprocessing", None)
        if not callable(begin):
            return False

        def complete(
            success: bool,
            error: str | None,
            summary_skipped: bool = False,
            processing_skipped: bool = False,
            discarded: bool = False,
            recording_address: str | None = None,
            review_timed_out: bool = False,
            speaker_publication_completed: bool = False,
        ) -> None:
            try:
                steps = getattr(self.capture, "processing_steps", None)
                reason = NOT_NEEDED
                if (
                    fresh
                    and success
                    and not discarded
                    and not processing_skipped
                    and not review_timed_out
                    and isinstance(recording_address, str)
                    and recording_address
                ):
                    reason = compact_finished_recording(self, recording_address, steps)
                if steps is not None:
                    if reason is None:
                        steps.done(ProcessingStepName.COMPRESS)
                    else:
                        steps.skip(ProcessingStepName.COMPRESS, detail=reason)
                    steps.close()
                with self._lock:
                    if success:
                        self._transition(
                            RuntimeState.DISCARDED
                            if discarded
                            else RuntimeState.STOPPED
                        )
                    elif (
                        session is not None
                        and session
                        is getattr(self.capture, "_import_processing_session", None)
                        and not self.capture.post_processing_pending
                    ):
                        self._transition(RuntimeState.STOPPED)
                self._emit(
                    EventName.PIPELINE_FINISHED,
                    success=success,
                    error=error,
                    summary_skipped=summary_skipped,
                    processing_skipped=processing_skipped,
                    discarded=discarded,
                    recording_address=recording_address,
                    review_timed_out=review_timed_out,
                )
                if success:
                    self._emit(
                        EventName.LIFECYCLE,
                        action="discarded" if discarded else "stopped",
                    )
                    if not discarded:
                        schedule_compaction_resume(self)
                        if recording_address:
                            from .automatic_reports import (
                                maybe_schedule_automatic_report,
                            )

                            maybe_schedule_automatic_report(
                                self,
                                recording_address,
                                processing_skipped=processing_skipped,
                                summary_skipped=summary_skipped,
                                speaker_publication_completed=speaker_publication_completed,
                            )
                        resume = getattr(self, "resume_deferred_archive_jobs", None)
                        if callable(resume):
                            resume()
            finally:
                observer = getattr(self, "_saved_gap_repair_completion_observer", None)
                notify = getattr(observer, "notify", None)
                if callable(notify):
                    notify(success)

        return bool(begin(complete))

    def reprocess_legacy(self, session_name: str, expected_digest: str) -> None:
        """Queue one explicitly reviewed legacy recording without decision replay."""
        prepare = getattr(self.capture, "prepare_legacy_reprocessing", None)
        if not callable(prepare):
            raise ValueError("legacy reprocessing is unavailable")
        with self._lock:
            prior_state = self._state
        try:
            prepare(session_name, expected_digest)
            payload = {
                "state": RuntimeState.PROCESSING.value,
                "session_id": self._capture_session_id(),
                "started_at": self._capture_session_started_at(),
            }
            with self._lock:
                self._postprocessing_ready = True
                state_event, sink = self._transition_locked(
                    RuntimeState.PROCESSING, payload
                )
            self._deliver_event(state_event, sink)
            if not self.start_pending_postprocessing():
                raise RuntimeError("legacy processing worker did not start")
        except Exception:
            rollback = getattr(self.capture, "rollback_legacy_reprocessing_start", None)
            restored = callable(rollback) and rollback()
            with self._lock:
                self._postprocessing_ready = False
            if restored:
                self._transition(prior_state)
            self.emit_status(
                "Legacy reprocessing could not start; recording remains protected",
                warning=True,
                recovery_kind="legacy",
                recovery_count=1,
            )
            raise

    def recover_postprocessing(
        self, session_name: str | None = None, *, announce: bool = True
    ) -> bool:
        """Restore one production-owned protected pipeline after relaunch."""
        capture = self.capture
        recover = getattr(capture, "recover_postprocessing", None)
        if not callable(recover):
            return False
        previous_session = getattr(capture, "session", None)
        outcome = recover(session_name) if session_name is not None else recover()
        if not outcome:
            return False
        session = getattr(capture, "session", None)
        session_dir = getattr(session, "session_dir", None)
        warning = getattr(capture, "recovery_warning", None)
        recovered = outcome in {"resumable", "protected"} and (
            session is not previous_session
            and session_dir is not None
            and (session_name is None or Path(session_dir).name == session_name)
        )
        if recovered:
            bind = getattr(self.decision_adapter, "bind_session", None)
            if callable(bind):
                bind(session_dir)
            if announce:
                payload = {
                    "state": RuntimeState.PROCESSING.value,
                    "session_id": self._capture_session_id(),
                    "started_at": self._capture_session_started_at(),
                }
                with self._lock:
                    self._postprocessing_ready = outcome == "resumable"
                    state_event, sink = self._transition_locked(
                        RuntimeState.PROCESSING, payload
                    )
                self._deliver_event(state_event, sink)
            else:
                with self._lock:
                    self._postprocessing_ready = outcome == "resumable"
        published_warning = getattr(capture, "_legacy_recovery_published_message", None)
        if warning and warning != published_warning:
            self.emit_status(str(warning), warning=True, recovery=True)
        return recovered

    def replay_pending_decisions(self, skip_ids: set[str] | None = None) -> int:
        """Emit unresolved durable requests once for this connection."""
        reconnect = getattr(self.decision_adapter, "reconnect", None)
        replay = getattr(self.decision_adapter, "replay", None)
        if callable(reconnect):
            reconnect()
        if not callable(replay):
            return 0
        skipped = skip_ids or set()
        requests = [req for req in replay() if req.request_id not in skipped]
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
        waiter = None
        created = True
        if isinstance(self.decision_adapter, QueueDecisionAdapter):
            immediate, waiter, created = self.decision_adapter.request_with_waiter(
                request
            )
        else:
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
        if created:
            self._emit(EventName.DECISION_REQUEST, **request.to_payload())
        # Human speaker and summary review stays open until answered or cancelled.
        # A caller-supplied bound remains useful for maintenance and tests.
        wait = (
            None
            if decision_kind in {DecisionKind.SUMMARY, DecisionKind.SPEAKER}
            and timeout is None
            else (
                min(MAX_DECISION_WAIT_SECONDS, max(0.0, timeout))
                if timeout is not None
                else MAX_DECISION_WAIT_SECONDS
            )
        )
        if isinstance(self.decision_adapter, QueueDecisionAdapter):
            result = self.decision_adapter.wait_for_decision(
                request,
                waiter,
                wait=wait,
                clock=time.monotonic,
                heartbeat=lambda: self._decision_wait_heartbeat(request),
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

    def _decision_wait_heartbeat(self, request):
        capture = self.capture
        if getattr(capture, "_import_hold_requested", False) and (
            capture.session is not None
            and capture.session is getattr(capture, "_import_processing_session", None)
        ):
            from scarecrow.pipeline import NativePipelineControlRequestedError

            raise NativePipelineControlRequestedError("hold")
        self.emit_status(
            "Waiting for native decision",
            request_id=request.request_id,
            kind=request.kind.value,
        )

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
        try:
            result = parse_decision_result(payload, request_id)
        except ValueError as exc:
            raise RuntimeCommandError(
                RuntimeErrorCode.INVALID_COMMAND, "decision kind is invalid"
            ) from exc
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
            kind=result.kind.value,
            value=result.value,
            accepted=result.accepted,
        )
        return {"request_id": request_id, "accepted": result.accepted}
