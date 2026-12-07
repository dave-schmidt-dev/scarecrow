"""Bridge command handlers for ``agenda_set`` and ``agenda_snapshot``."""

from __future__ import annotations

import contextlib
import logging
import os
from collections.abc import Mapping
from pathlib import Path

from scarecrow import session_layout as layout
from scarecrow.capture_executor import RuntimeCommandError
from scarecrow.recording_document import (
    DocumentCapacityError,
    DocumentCorruptError,
    DocumentRevisionConflictError,
    DocumentValidationError,
)
from scarecrow.runtime_protocol import RuntimeErrorCode, RuntimeState

from .agenda_runtime import AgendaRuntime

log = logging.getLogger(__name__)

_AGENDA_SET_KEYS = frozenset({"document", "expected_revision", "session_id"})
_AGENDA_SNAPSHOT_KEYS = frozenset({"session_id"})


@contextlib.contextmanager
def _translate_agenda_error(action: str):
    """Map agenda document/store failures to ``RuntimeCommandError``."""
    try:
        yield
    except RuntimeCommandError:
        raise
    except (DocumentValidationError, DocumentCorruptError) as exc:
        raise RuntimeCommandError(
            RuntimeErrorCode.DOCUMENT_VALIDATION, str(exc)
        ) from exc
    except DocumentCapacityError as exc:
        raise RuntimeCommandError(RuntimeErrorCode.DOCUMENT_CAPACITY, str(exc)) from exc
    except DocumentRevisionConflictError as exc:
        raise RuntimeCommandError(RuntimeErrorCode.STALE, str(exc)) from exc
    except Exception as exc:
        log.exception("Agenda %s failed unexpectedly", action)
        raise RuntimeCommandError(
            RuntimeErrorCode.UNAVAILABLE, f"agenda {action} unavailable"
        ) from exc


def _resolve_agenda_runtime(
    coordinator, session_path: Path, session_id: str
) -> AgendaRuntime:
    """Return the active capture's ``AgendaRuntime`` or construct a fresh one."""
    capture = getattr(coordinator, "capture", None)
    existing = getattr(capture, "agenda_runtime", None)
    if (
        isinstance(existing, AgendaRuntime)
        and not existing.stopped
        and existing.session_dir == session_path
    ):
        return existing
    return AgendaRuntime(session_path, coordinator=coordinator, session_id=session_id)


def _register_agenda_runtime(coordinator, runtime_obj: AgendaRuntime) -> None:
    """Make *runtime_obj* the recording's agenda runtime and start its work.

    Registration attaches model coverage and starts the wrap-up timer. It runs
    once an agenda file exists: after a successful ``agenda_set``, or on a
    snapshot when the worker restarted during a recording that has an agenda.
    """
    capture = getattr(coordinator, "capture", None)
    if capture is None:
        return
    if getattr(capture, "agenda_runtime", None) is not runtime_obj:
        capture.agenda_runtime = runtime_obj
        runtime_obj.attach_scheduler()
    runtime_obj.start_timer()


def handle_agenda_set(
    coordinator, payload: Mapping[str, object] | None
) -> dict[str, object]:
    """Replace the active recording's live agenda and emit an ``agenda`` event.

    Args:
        coordinator: Active ``RuntimeCoordinator`` or ``CommandRouter`` instance.
        payload: Mapping containing ``document`` and ``expected_revision`` (and
            optional ``session_id`` matching the active recording).

    Returns:
        The emitted ``agenda`` event payload dictionary.

    Raises:
        RuntimeCommandError: With ``invalid_state``, ``document_validation``,
            ``document_capacity``, ``stale``, or ``unavailable``.
    """
    with _translate_agenda_error("set"):
        with coordinator._lock:
            state = coordinator._state
        if state not in {RuntimeState.RECORDING, RuntimeState.PAUSED}:
            raise RuntimeCommandError(
                RuntimeErrorCode.INVALID_STATE,
                f"cannot set agenda while runtime is {state.value}",
            )
        session_id = str(coordinator._capture_session_id() or "")
        if not session_id:
            raise RuntimeCommandError(
                RuntimeErrorCode.INVALID_STATE,
                "no active capture session for agenda_set",
            )
        if not isinstance(payload, Mapping):
            raise DocumentValidationError("agenda_set payload must be an object")
        unknown = set(payload) - _AGENDA_SET_KEYS
        if unknown:
            raise DocumentValidationError(
                f"unexpected agenda_set field(s): {', '.join(sorted(unknown))}"
            )
        if "session_id" in payload and payload["session_id"] is not None:
            raw_sid = payload["session_id"]
            if not isinstance(raw_sid, str):
                raise DocumentValidationError("session_id must be a string")
            if raw_sid.strip() and raw_sid.strip() != session_id:
                raise RuntimeCommandError(
                    RuntimeErrorCode.INVALID_STATE,
                    "agenda_set names a session that is not live",
                )
        if "document" not in payload or "expected_revision" not in payload:
            raise DocumentValidationError(
                "agenda_set requires 'document' and 'expected_revision'"
            )

        session_path = Path(session_id)
        runtime_obj = _resolve_agenda_runtime(coordinator, session_path, session_id)
        previous = runtime_obj.agenda_store.load()
        updated = runtime_obj.agenda_store.replace(
            payload["document"], payload["expected_revision"]
        )
        # Register before the first event so it reports the real coverage mode.
        _register_agenda_runtime(coordinator, runtime_obj)
        new_ids = {item.id for item in updated.items}
        cov_before = runtime_obj.coverage_store.load()
        removed_ids = (
            {item.id for item in previous.items}
            | set(cov_before.get("citations", {}).keys())
            | set(cov_before.get("line_owner", {}).values())
        ) - new_ids
        if removed_ids:
            runtime_obj.coverage_store.release_items(sorted(removed_ids))

        frame = runtime_obj.emit()
        if frame is None:
            raise RuntimeCommandError(
                RuntimeErrorCode.UNAVAILABLE, "agenda event unavailable"
            )
        return dict(frame)


def handle_agenda_snapshot(
    coordinator, payload: Mapping[str, object] | None
) -> dict[str, object]:
    """Re-emit the current ``agenda`` event for the active session off-lease.

    Args:
        coordinator: Active ``RuntimeCoordinator`` or ``CommandRouter`` instance.
        payload: Optional mapping with optional ``session_id`` matching the
            active recording.

    Returns:
        ``{"ok": True, "revision": <int>}``; revision is ``0`` when no
        ``agenda.json`` exists for the recording.

    Raises:
        RuntimeCommandError: On invalid command payload, inactive/mismatched
            session, corrupt sidecar, or unexpected failure.
    """
    with _translate_agenda_error("snapshot"):
        if payload is not None and not isinstance(payload, Mapping):
            raise RuntimeCommandError(
                RuntimeErrorCode.INVALID_COMMAND, "payload must be an object"
            )
        requested = ""
        if isinstance(payload, Mapping):
            unknown = set(payload) - _AGENDA_SNAPSHOT_KEYS
            if unknown:
                raise RuntimeCommandError(
                    RuntimeErrorCode.INVALID_COMMAND,
                    "unexpected agenda_snapshot payload field",
                )
            raw_sid = payload.get("session_id")
            if raw_sid is not None:
                if not isinstance(raw_sid, str):
                    raise RuntimeCommandError(
                        RuntimeErrorCode.INVALID_COMMAND,
                        "session_id must be a string",
                    )
                requested = raw_sid.strip()
        active = str(coordinator._capture_session_id() or "")
        if not active:
            raise RuntimeCommandError(
                RuntimeErrorCode.INVALID_STATE,
                "no active capture session for agenda snapshot",
            )
        if requested and requested != active:
            raise RuntimeCommandError(
                RuntimeErrorCode.INVALID_STATE,
                "agenda snapshot names a session that is not live",
            )
        session_path = Path(active)
        if not os.path.lexists(layout.AGENDA.at(session_path)):
            return {"ok": True, "revision": 0}
        runtime_obj = _resolve_agenda_runtime(coordinator, session_path, active)
        _register_agenda_runtime(coordinator, runtime_obj)
        frame = runtime_obj.emit()
        rev = int(frame["revision"]) if frame is not None else 0
        return {"ok": True, "revision": rev}


class AgendaMixin:
    """Mixin adding ``agenda_set`` and ``agenda_snapshot`` handling to runtime."""

    def handle_agenda_set(
        self, payload: Mapping[str, object] | None
    ) -> dict[str, object]:
        """Dispatch an ``agenda_set`` command."""
        return handle_agenda_set(self, payload)

    def handle_agenda_snapshot(
        self, payload: Mapping[str, object] | None
    ) -> dict[str, object]:
        """Dispatch an ``agenda_snapshot`` command."""
        return handle_agenda_snapshot(self, payload)
