"""Capture-control commands and compatibility dispatch on the sole coordinator."""

from __future__ import annotations

import uuid
from collections.abc import Mapping

from scarecrow.capture_executor import RuntimeCommandError
from scarecrow.runtime_protocol import (
    ARCHIVE_COMMANDS,
    CommandName,
    RuntimeCommand,
    RuntimeErrorCode,
    RuntimeResponse,
    _request_id,
    capture_control_projection,
    capture_control_request,
)

from .primitives import _attempted_command


class RuntimeCaptureControlsMixin:
    """Route reads and revision-checked intent to the existing owner."""

    def _dispatch_capture_controls(self, command: RuntimeCommand) -> dict[str, object]:
        name, payload = command.name, command.payload
        try:
            action, args, options, detailed = capture_control_request(name, payload)
        except ValueError as exc:
            raise RuntimeCommandError(
                RuntimeErrorCode.INVALID_COMMAND, str(exc)
            ) from exc
        result = self._call_capture_with(action, *args, **options)
        if name is CommandName.CAPTURE_PREFERENCES_UPDATE and detailed == 1:
            result = self._call_capture_with(
                "capture_controls_snapshot", routing_details_version=1
            )
        return capture_control_projection(name, result, detailed)

    def _call_capture(
        self, action: str, payload: Mapping[str, object] | None = None
    ) -> object:
        method = getattr(self.capture, action, None)
        if not callable(method):
            raise RuntimeError(f"capture owner does not implement {action}()")
        return method(payload or {}) if action == "start" else method()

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
            # Compatibility for untyped collaborators outside the capture executor:
            # audio_app_inventory.py and tap_routing.py.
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
            state, state_sequence = self._state_with_sequence()
            return RuntimeResponse(
                request_id=_request_id(None),
                ok=False,
                state=state,
                state_sequence=state_sequence,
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
            state, state_sequence = self._state_with_sequence()
            return RuntimeResponse(
                parsed.request_id,
                False,
                state,
                state_sequence=state_sequence,
                error_code=code,
                error=message,
                command=parsed.name.value,
            )
        state, state_sequence = self._state_with_sequence()
        return RuntimeResponse(
            parsed.request_id,
            True,
            state,
            state_sequence=state_sequence,
            payload=result if isinstance(result, Mapping) else {"result": result},
            command=parsed.name.value,
        )
