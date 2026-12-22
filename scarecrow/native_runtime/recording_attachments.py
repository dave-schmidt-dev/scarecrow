"""Archive-lane command handler for saved recording attachments.

The command only reads and writes the recording's attachment folder and
manifest. It never mutates transcript, summary, or recording document state,
never returns or logs absolute paths, and maps every refusal to a short
plain-English message and stable runtime error code.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from pathlib import Path

from scarecrow.recording_attachment_manifest import (
    MESSAGE_SOURCE_CHANGED,
    MESSAGE_SOURCE_INVALID,
    MESSAGE_TOO_LARGE,
    MESSAGE_TOO_MANY,
    MESSAGE_UNSUPPORTED_TYPE,
)
from scarecrow.recording_attachments import (
    AttachmentInvalidSourceError,
    AttachmentLimitError,
    AttachmentSourceChangedError,
    AttachmentStore,
    AttachmentTooLargeError,
    AttachmentUnsupportedTypeError,
)
from scarecrow.recording_document import (
    DocumentCapacityError,
    DocumentCorruptError,
    DocumentNotFoundError,
    DocumentReadOnlyError,
    DocumentValidationError,
    RecordingDocumentError,
)
from scarecrow.runtime_protocol import CommandName, RuntimeErrorCode, RuntimeResponse
from scarecrow.session.active_marker import session_is_live

log = logging.getLogger(__name__)

MESSAGE_INVALID_REQUEST = "Invalid attachments request."
MESSAGE_UNAVAILABLE = "Attachments are unavailable."
MESSAGE_ADDRESS_UNAVAILABLE = "That recording isn't available."
MESSAGE_ACTIVE = "This recording is still active."
MESSAGE_CORRUPT = "The attachments for this recording can't be read."
MESSAGE_NOT_FOUND = "That attachment doesn't exist."
MESSAGE_BUSY = "The recording is busy. Try again."
MESSAGE_WRITE_FAILED = "This attachment can't be added."

_ACTION_KEYS = {
    "list": frozenset({"action", "address"}),
    "add": frozenset({"action", "address", "source_path"}),
    "remove": frozenset({"action", "address", "attachment_id"}),
}


class _CommandError(Exception):
    """Expected command rejection with a stable code and plain message."""

    def __init__(self, code: RuntimeErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _validate_payload(payload: object) -> dict[str, object]:
    """Validate exact action keys and field types; raise ``INVALID_COMMAND``."""
    if not isinstance(payload, Mapping):
        raise _CommandError(RuntimeErrorCode.INVALID_COMMAND, MESSAGE_INVALID_REQUEST)
    action = payload.get("action")
    if type(action) is not str or action not in _ACTION_KEYS:
        raise _CommandError(RuntimeErrorCode.INVALID_COMMAND, MESSAGE_INVALID_REQUEST)
    if set(payload) != _ACTION_KEYS[action]:
        raise _CommandError(RuntimeErrorCode.INVALID_COMMAND, MESSAGE_INVALID_REQUEST)
    address = payload.get("address")
    if type(address) is not str or not address.strip():
        raise _CommandError(RuntimeErrorCode.INVALID_COMMAND, MESSAGE_INVALID_REQUEST)
    if action == "add":
        source = payload.get("source_path")
        if type(source) is not str or not source:
            raise _CommandError(
                RuntimeErrorCode.INVALID_COMMAND, MESSAGE_INVALID_REQUEST
            )
    if action == "remove":
        attachment_id = payload.get("attachment_id")
        if type(attachment_id) is not str or not attachment_id:
            raise _CommandError(
                RuntimeErrorCode.INVALID_COMMAND, MESSAGE_INVALID_REQUEST
            )
    return dict(payload)


def _recording_active(session_dir: Path) -> bool:
    """Return True when the recording carries an active marker or live owner."""
    if os.path.lexists(session_dir / ".active"):
        return True
    try:
        return session_is_live(session_dir)
    except OSError:
        return True


def _list_payload(session_dir: Path) -> dict[str, object]:
    """Return revision and bridge item rows without mutating anything."""
    document = AttachmentStore(session_dir).load()
    return {
        "revision": document.revision,
        "items": [item.to_dict() for item in document.items],
    }


def _add_payload(session_dir: Path, source_path: str) -> dict[str, object]:
    """Add one attachment and report whether it duplicated an existing one."""
    store = AttachmentStore(session_dir)
    before = store.load()
    item = store.add(source_path)
    duplicate = any(existing.id == item.id for existing in before.items)
    updated = store.load()
    return {
        "revision": updated.revision,
        "items": [existing.to_dict() for existing in updated.items],
        "attachment_id": item.id,
        "duplicate": duplicate,
    }


def _remove_payload(session_dir: Path, attachment_id: str) -> dict[str, object]:
    """Remove one manifest row and return the updated list."""
    updated = AttachmentStore(session_dir).remove(attachment_id)
    return {
        "revision": updated.revision,
        "items": [item.to_dict() for item in updated.items],
    }


def _success(runtime, command, payload: Mapping[str, object]) -> RuntimeResponse:
    return RuntimeResponse(
        command.request_id,
        True,
        runtime.state,
        payload=dict(payload),
        command=CommandName.RECORDING_ATTACHMENTS.value,
    )


def _failure(runtime, command, code: RuntimeErrorCode, message: str) -> RuntimeResponse:
    return RuntimeResponse(
        command.request_id,
        False,
        runtime.state,
        error_code=code,
        error=message,
        command=CommandName.RECORDING_ATTACHMENTS.value,
    )


def dispatch_recording_attachments_command(runtime, command) -> RuntimeResponse:
    """Validate and execute one ``recording_attachments`` command.

    Args:
        runtime: Runtime coordinator or command router owning ``document_store``.
        command: Incoming :class:`RuntimeCommand` with action ``list``, ``add``,
            or ``remove``.

    Returns:
        A :class:`RuntimeResponse` with ``revision`` and item rows on success;
        failures carry a bounded error code and plain message, never an
        absolute path. No exception escapes this boundary.
    """
    try:
        payload = _validate_payload(command.payload)
        store = getattr(runtime, "document_store", None)
        if store is None:
            raise _CommandError(RuntimeErrorCode.UNAVAILABLE, MESSAGE_UNAVAILABLE)
        try:
            session_dir = store.validate_address(str(payload["address"]))
        except (RecordingDocumentError, OSError):
            raise _CommandError(
                RuntimeErrorCode.UNAVAILABLE, MESSAGE_ADDRESS_UNAVAILABLE
            ) from None
        action = payload["action"]
        if action == "list":
            return _success(runtime, command, _list_payload(session_dir))
        with store._lock_session(session_dir, timeout=1.0):
            if _recording_active(session_dir):
                raise _CommandError(RuntimeErrorCode.INVALID_STATE, MESSAGE_ACTIVE)
            if action == "add":
                result = _add_payload(session_dir, str(payload["source_path"]))
            else:
                result = _remove_payload(session_dir, str(payload["attachment_id"]))
        return _success(runtime, command, result)
    except _CommandError as exc:
        return _failure(runtime, command, exc.code, exc.message)
    except AttachmentUnsupportedTypeError:
        return _failure(
            runtime,
            command,
            RuntimeErrorCode.DOCUMENT_VALIDATION,
            MESSAGE_UNSUPPORTED_TYPE,
        )
    except AttachmentTooLargeError:
        return _failure(
            runtime, command, RuntimeErrorCode.DOCUMENT_CAPACITY, MESSAGE_TOO_LARGE
        )
    except AttachmentLimitError:
        return _failure(
            runtime, command, RuntimeErrorCode.DOCUMENT_CAPACITY, MESSAGE_TOO_MANY
        )
    except AttachmentInvalidSourceError:
        return _failure(
            runtime,
            command,
            RuntimeErrorCode.DOCUMENT_VALIDATION,
            MESSAGE_SOURCE_INVALID,
        )
    except AttachmentSourceChangedError:
        return _failure(
            runtime,
            command,
            RuntimeErrorCode.DOCUMENT_VALIDATION,
            MESSAGE_SOURCE_CHANGED,
        )
    except DocumentCorruptError:
        return _failure(
            runtime, command, RuntimeErrorCode.DOCUMENT_VALIDATION, MESSAGE_CORRUPT
        )
    except DocumentNotFoundError:
        return _failure(
            runtime, command, RuntimeErrorCode.INVALID_COMMAND, MESSAGE_NOT_FOUND
        )
    except DocumentCapacityError as exc:
        if "timed out waiting" in str(exc) or "Trash reader drain" in str(exc):
            return _failure(runtime, command, RuntimeErrorCode.BUSY, MESSAGE_BUSY)
        return _failure(
            runtime, command, RuntimeErrorCode.DOCUMENT_CAPACITY, MESSAGE_WRITE_FAILED
        )
    except (DocumentReadOnlyError, DocumentValidationError, OSError):
        return _failure(
            runtime, command, RuntimeErrorCode.UNAVAILABLE, MESSAGE_UNAVAILABLE
        )
    except Exception as exc:
        log.warning("recording attachments command failed (%s)", type(exc).__name__)
        return _failure(
            runtime, command, RuntimeErrorCode.UNAVAILABLE, MESSAGE_UNAVAILABLE
        )
