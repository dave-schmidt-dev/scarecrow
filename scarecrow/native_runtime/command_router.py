"""Validated command execution and capture-operation dispatch classification."""

from __future__ import annotations

from collections.abc import Callable, Mapping

from scarecrow.capture_executor import (
    RuntimeCommandError,
    _null_speaker_recall,
    _PreparedInputSwitch,  # noqa: F401 - compatibility import path
)
from scarecrow.capture_lifecycle import (
    OperationHandle,
    OperationKind,
    OperationOutcome,
    OperationToken,
)
from scarecrow.decision_runtime import (
    DurableDecisionAdapter,  # noqa: F401 - compatibility import path
)
from scarecrow.runtime_protocol import (
    ARCHIVE_COMMANDS,
    COMPONENT_COMMANDS,
    VOICE_CLIP_COMMANDS,
    VOICE_INFERENCE_COMMANDS,
    CommandName,
    EventName,
    RuntimeCommand,
    RuntimeErrorCode,
    RuntimeState,
    _bounded_text,
)

from .agenda_handler import AgendaMixin
from .live_speakers import LiveSpeakersMixin
from .live_summary_handler import LiveSummaryMixin
from .primitives import _SOURCE_LABELS, ScarecrowHeadlessCaptureOwner


class CommandRouterMixin(LiveSpeakersMixin, LiveSummaryMixin, AgendaMixin):
    """Validated command execution and capture-operation dispatch classification."""

    def dispatch_archive_command(self, command):
        """Route prior-context work through the existing archive executor."""
        if command.name in {
            CommandName.IMPORT_AUDIO_BEGIN,
            CommandName.IMPORT_AUDIO_STATUS,
            CommandName.IMPORT_AUDIO_CANCEL,
            CommandName.IMPORT_AUDIO_RESUME,
        }:
            return self.dispatch_import_audio_command(command)
        if command.name in {
            CommandName.PHONE_IMPORT_ADMIT,
            CommandName.PHONE_IMPORT_STATUS,
            CommandName.PHONE_IMPORT_HOLD,
            CommandName.PHONE_IMPORT_RESUME,
            CommandName.PHONE_IMPORT_RECONCILE,
        }:
            return self.dispatch_phone_import_command(command)
        if command.name is CommandName.PRIOR_CONTEXT:
            from .prior_context import dispatch_prior_context_command

            return dispatch_prior_context_command(self, command)
        if command.name is CommandName.RECORDING_AGENDA:
            from .recording_agenda import dispatch_recording_agenda_command

            return dispatch_recording_agenda_command(self, command)
        if command.name is CommandName.RECORDING_ATTACHMENTS:
            from .recording_attachments import (
                dispatch_recording_attachments_command,
            )

            return dispatch_recording_attachments_command(self, command)
        return super().dispatch_archive_command(command)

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
        kind = self.lifecycle._normalize_kind(kind)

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
            return self._dispatch_terminal_latched(
                kind,
                kind.value,
                operation_id or kind.value,
                execute,
                operation_id=operation_id,
                deadline=deadline,
                metadata=metadata,
                success=None,
                on_complete=on_complete,
            )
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
        if name in VOICE_CLIP_COMMANDS:
            outcome = self.dispatch_voice_clip_operation(command).future.result()
            if not outcome.response.ok:
                raise RuntimeCommandError(
                    outcome.response.error_code, outcome.response.error
                )
            return outcome.response.payload
        if name in VOICE_INFERENCE_COMMANDS:
            outcome = self.dispatch_voice_inference_operation(command).future.result()
            if not outcome.response.ok:
                raise RuntimeCommandError(
                    outcome.response.error_code, outcome.response.error
                )
            return outcome.response.payload
        if name in COMPONENT_COMMANDS:
            return self._dispatch_components(command)
        if name is CommandName.LIVE_SPEAKER_OP:
            return self.handle_live_speaker_op(payload)
        if name is CommandName.LIVE_SUMMARY_SNAPSHOT:
            return self.handle_live_summary_snapshot(payload)
        if name is CommandName.AGENDA_SET:
            return self.handle_agenda_set(payload)
        if name is CommandName.AGENDA_SNAPSHOT:
            return self.handle_agenda_snapshot(payload)
        if name in {
            CommandName.CAPTURE_SNAPSHOT,
            CommandName.CAPTURE_PREFERENCES,
            CommandName.CAPTURE_PREFERENCES_UPDATE,
            CommandName.CAPTURE_INVENTORY,
        }:
            return self._dispatch_capture_controls(command)
        if name is CommandName.START:
            capture_selection = self.component_selection_snapshot()
            transcription_selection = self.transcription_model_snapshot()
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
                self.freeze_capture_component_selection(capture_selection)
                self.freeze_capture_transcription_selection(transcription_selection)
            # Reset after both lifecycle and coordinator admission succeed,
            # before the capture owner opens the new resource graph.
            self._reset_terminal_latches_for_new_session()
            try:
                result = self._call_capture("start", payload)
            except Exception:
                self.writer_lease.release(self.owner_id)
                self.freeze_capture_component_selection(None)
                self.freeze_capture_transcription_selection(None)
                raise
            with self._lock:
                self.bind_started_capture_selection(capture_selection)
                self.bind_started_capture_transcription_selection(
                    transcription_selection
                )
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
                    # Only this freshly stopped session may compact its audio.
                    self._compaction_fresh_session = getattr(
                        self.capture, "session", None
                    )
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
                operation_id = ScarecrowHeadlessCaptureOwner._operation_id(
                    payload.get("operation_id")
                )
                annotation_id = ScarecrowHeadlessCaptureOwner._annotation_id(
                    payload.get("annotation_id"), generate=False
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
            notes = self.speakers_note_ids()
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
            roster = self.sync_roster(result=result) if annotation_id in notes else {}
            return {
                "annotation_id": annotation_id,
                "operation_id": operation_id,
                "result": result,
                **roster,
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
                    payload.get("annotation_id"), require_uuid=True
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
            roster = self.sync_roster(text) if name is CommandName.SPEAKER else {}
            return {
                "text": text,
                "source": source,
                "annotation_id": annotation_id,
                "result": result,
                **roster,
            }
        if name is CommandName.MEETING_TYPE:
            # RuntimeCommand already validated the value strictly.
            self._require_state(
                {RuntimeState.RECORDING, RuntimeState.PAUSED}, name.value
            )
            meeting_type = payload["meeting_type"]
            result = self._call_capture_with("set_meeting_type", meeting_type)
            with self._lock:
                self._active_payload["meeting_type"] = meeting_type
            return {"meeting_type": meeting_type, "result": result}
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
            from scarecrow.capture_executor import legacy_reprocessing as legacy

            try:
                raw_session_dir, digest = legacy.validate_recovery_selection(payload)
            except ValueError as error:
                raise RuntimeCommandError(
                    RuntimeErrorCode.INVALID_COMMAND, str(error)
                ) from error
            if digest is not None:
                try:
                    self.reprocess_legacy(raw_session_dir, digest)
                except Exception as error:
                    raise RuntimeCommandError(
                        RuntimeErrorCode.UNAVAILABLE, str(error)
                    ) from error
                return {"result": "reprocessing", "session_dir": raw_session_dir}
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
        if name in ARCHIVE_COMMANDS:
            dispatch_archive = getattr(self, "dispatch_archive_command", None)
            if callable(dispatch_archive):
                resp = dispatch_archive(command)
                if not resp.ok:
                    raise RuntimeCommandError(
                        resp.error_code or RuntimeErrorCode.CAPTURE_FAILURE,
                        resp.error or "archive operation failed",
                    )
                return resp.payload
            raise RuntimeCommandError(
                RuntimeErrorCode.UNAVAILABLE, "archive document service unavailable"
            )
        raise RuntimeCommandError(
            RuntimeErrorCode.INVALID_COMMAND, f"unsupported command {name.value}"
        )
