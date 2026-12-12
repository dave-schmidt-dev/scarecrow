"""Bridge commands that admit verified phone imports into the shared processor."""

from __future__ import annotations

from scarecrow.recording_document import DocumentConflictError
from scarecrow.runtime_protocol import (
    CommandName,
    RuntimeCommand,
    RuntimeErrorCode,
    RuntimeResponse,
)
from scarecrow.session.phone_import_processing import (
    admit_phone_import,
    hold_phone_import,
    phone_import_status,
)
from scarecrow.session.phone_import_reconciliation import reconcile_phone_imports


class PhoneImportCommandMixin:
    """Expose pair-bound phone import admission without a second processor."""

    def dispatch_phone_import_command(self, command: RuntimeCommand) -> RuntimeResponse:
        try:
            payload = dict(command.payload)
            if command.name is CommandName.PHONE_IMPORT_RECONCILE:
                if payload:
                    raise ValueError("invalid_phone_import_command_fields")
                try:
                    result = reconcile_phone_imports(self)
                except DocumentConflictError as exc:
                    # Discard stale results. The Mac backs off and scans the
                    # new index, where an active processor keeps its claim.
                    raise ValueError("phone_import_busy") from exc
            elif command.name is CommandName.PHONE_IMPORT_HOLD:
                if set(payload) != {"directory"}:
                    raise ValueError("invalid_phone_import_command_fields")
                if type(payload["directory"]) is not str:
                    raise ValueError("invalid_phone_import_command_types")
                result = hold_phone_import(self, directory=payload["directory"])
            elif command.name is CommandName.PHONE_IMPORT_STATUS:
                required = {"directory", "intent_id", "intent_digest"}
                if set(payload) != required:
                    raise ValueError("invalid_phone_import_command_fields")
                if any(type(payload[key]) is not str for key in required):
                    raise ValueError("invalid_phone_import_command_types")
                result = phone_import_status(
                    self,
                    directory=payload["directory"],
                    intent_id=payload["intent_id"],
                    intent_digest=payload["intent_digest"],
                )
            elif command.name in {
                CommandName.PHONE_IMPORT_ADMIT,
                CommandName.PHONE_IMPORT_RESUME,
            }:
                required = {"directory", "pair_id", "intent_id", "intent_digest"}
                if set(payload) - {"resume"} != required:
                    raise ValueError("invalid_phone_import_command_fields")
                if any(type(payload[key]) is not str for key in required):
                    raise ValueError("invalid_phone_import_command_types")
                if "resume" in payload and type(payload["resume"]) is not bool:
                    raise ValueError("invalid_phone_import_command_types")
                # Only the explicit Resume command grants hold-release authority.
                # Keep validating the legacy flag, but never let auto-admit payloads
                # claim that authority.
                resume = command.name is CommandName.PHONE_IMPORT_RESUME
                result = admit_phone_import(
                    self,
                    directory=payload["directory"],
                    pair_id=payload["pair_id"],
                    intent_id=payload["intent_id"],
                    intent_digest=payload["intent_digest"],
                    resume=resume,
                )
            else:
                raise ValueError("invalid_phone_import_command_fields")
            return RuntimeResponse(
                request_id=command.request_id,
                ok=True,
                state=self.state,
                payload=result,
                command=command.name.value,
            )
        except (ValueError, TypeError, KeyError, OSError, RuntimeError) as exc:
            detail = str(exc)
            code = RuntimeErrorCode.INVALID_COMMAND
            if "busy" in detail:
                code = RuntimeErrorCode.BUSY
                error = "phone_import_busy"
            elif "unavailable" in detail or "missing" in detail:
                code = RuntimeErrorCode.UNAVAILABLE
                error = "phone_import_unavailable"
            elif (
                detail.startswith("phone_import_") and detail.replace("_", "").isalnum()
            ):
                error = detail[:100]
            else:
                error = "phone_import_request_rejected"
            return RuntimeResponse(
                request_id=command.request_id,
                ok=False,
                state=self.state,
                error_code=code,
                error=error,
                command=command.name.value,
            )


__all__ = ["PhoneImportCommandMixin"]
