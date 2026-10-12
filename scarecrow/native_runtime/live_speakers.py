"""Runtime handler for live speaker operations crossing the bridge.

This module validates live speaker operations, writes them to the session's
journal, reconciles assignments, and emits bounded bridge events.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from scarecrow.capture_executor import RuntimeCommandError
from scarecrow.live_speaker_labels import (
    LiveSpeakerState,
    append_op,
    current_source_entries,
    fold,
    journal_transaction,
    read_ops,
    snapshot,
    speaker_entries,
    validate_op,
)
from scarecrow.recording_document import RecordingDocumentError
from scarecrow.runtime_protocol import EventName, RuntimeErrorCode, RuntimeState
from scarecrow.session.active_marker import session_is_live


def _read_session_entries(session_path: Path):
    """Read transcript entries through existing document loader."""
    return current_source_entries(session_path)


def handle_live_speaker_op(
    coordinator, payload: Mapping[str, object] | None
) -> dict[str, object]:
    """Execute one live speaker operation against the active recording session.

    Args:
        coordinator: The active RuntimeCoordinator or CommandRouter instance.
        payload: Command payload dictionary.

    Returns:
        Snapshot dictionary of the current speaker state.

    Raises:
        RuntimeCommandError: If runtime state is invalid or command arguments fail
            validation.
    """
    with coordinator._lock:
        state = coordinator._state
    if state not in {RuntimeState.RECORDING, RuntimeState.PAUSED}:
        raise RuntimeCommandError(
            RuntimeErrorCode.INVALID_STATE,
            f"cannot perform live speaker op while runtime is {state.value}",
        )

    session_id = coordinator._capture_session_id()
    if not session_id:
        raise RuntimeCommandError(
            RuntimeErrorCode.INVALID_STATE,
            "no active capture session for live speaker op",
        )

    session_path = Path(session_id)
    if not session_is_live(session_path):
        raise RuntimeCommandError(
            RuntimeErrorCode.INVALID_STATE,
            f"session is not live: {session_id}",
        )

    if not isinstance(payload, Mapping):
        raise RuntimeCommandError(
            RuntimeErrorCode.INVALID_COMMAND,
            "payload must be an object",
        )

    op_type = payload.get("op")
    if not isinstance(op_type, str) or not op_type:
        raise RuntimeCommandError(
            RuntimeErrorCode.INVALID_COMMAND,
            "op must be a non-empty string",
        )

    appended_op_id: object = None
    try:
        with journal_transaction(session_path) as transaction:
            entries = _read_session_entries(session_path)
            spoken = speaker_entries(entries)
            operation = dict(payload)
            create_new = operation.pop("create_new", False)
            if type(create_new) is not bool or (
                "create_new" in payload and operation.get("op") != "assign"
            ):
                raise ValueError("create_new is supported only for assignment")
            if op_type != "snapshot":
                written = append_op(
                    session_path,
                    operation,
                    entries=spoken,
                    create_new=create_new,
                    transaction=transaction,
                )
                appended_op_id = written["op_id"]
            else:
                validate_op(operation)
            ops, skipped = read_ops(session_path)
            speaker_state = fold(ops, spoken)
            if skipped:
                speaker_state = LiveSpeakerState(
                    speakers=speaker_state.speakers,
                    assignments=speaker_state.assignments,
                    notices=skipped,
                    splits=speaker_state.splits,
                )
    except (RecordingDocumentError, OSError) as exc:
        raise RuntimeCommandError(
            RuntimeErrorCode.UNAVAILABLE,
            "Speaker changes unavailable: transcript source could not be validated; "
            "retry after capture settles or repair the recording.",
        ) from exc
    except ValueError as exc:
        raise RuntimeCommandError(RuntimeErrorCode.INVALID_COMMAND, str(exc)) from exc

    snap = snapshot(speaker_state)
    coordinator._emit(EventName.LIVE_SPEAKERS, session_id=session_id, **snap)
    # The reply names the appended op so the client can target it with undo.
    return {**snap, "op_id": appended_op_id, "session_id": session_id}


class LiveSpeakersMixin:
    """Mixin adding live speaker operation handling to native runtime."""

    def handle_live_speaker_op(
        self, payload: Mapping[str, object] | None
    ) -> dict[str, object]:
        """Dispatch a live speaker op command."""
        return handle_live_speaker_op(self, payload)
