"""Runtime handler for live speaker operations crossing the bridge.

This module validates live speaker operations, writes them to the session's
journal, reconciles assignments, and emits bounded bridge events.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path

from scarecrow.capture_executor import RuntimeCommandError
from scarecrow.live_speaker_journal_view import journal_facts, session_fold
from scarecrow.live_speaker_labels import (
    append_op,
    current_source_entries,
    journal_transaction,
    last_speakers_note,
    read_ops,
    snapshot,
    speaker_entries,
    validate_op,
)
from scarecrow.live_speaker_metadata_ops import (
    fold_metadata,
    require_metadata_links,
    roster_identity,
)
from scarecrow.live_speaker_roster import (
    MAX_ROSTER_MEMBERS,
    check_admission,
    current_members,
    roster_op_from_names,
)
from scarecrow.live_speaker_roster_detection import roster_pick
from scarecrow.live_speaker_suggestions import (
    SUGGESTION_DETECTION_UNAVAILABLE,
    SUGGESTION_LIBRARY_UNAVAILABLE,
)
from scarecrow.native_runtime.live_speaker_recall_op import (
    RECALL_ORGANIZATION_OP,
    recall_organization_reply,
)
from scarecrow.native_runtime.live_speaker_suggestion_ops import (
    _guarded_assignment,
    _validate_binding_payload,
    _validate_suggestion_binding,
)
from scarecrow.recording_document import RecordingDocumentError, compute_digest
from scarecrow.runtime_protocol import EventName, RuntimeErrorCode, RuntimeState
from scarecrow.session.active_marker import session_is_live

log = logging.getLogger(__name__)

WARNING_OVER_LIMIT = "participants_over_limit"
WARNING_ROSTER_UNAVAILABLE = "roster_unavailable"


def _read_session_entries(session_path: Path):
    """Read transcript entries through existing document loader."""
    return current_source_entries(session_path)


def _roster_op_from_note(
    session_path: Path, payload: Mapping[str, object]
) -> tuple[dict[str, object], list[str]]:
    """Resolve a ``{"op": "roster", "note": text}`` payload to the op to append.

    Must run inside the journal transaction: the fresh ``ls:<n>`` ids come from
    the journal as read under that lock, so a concurrent detector append cannot
    take the same id. Returns the full ``roster`` op, or a ``snapshot`` no-op
    when the member list is unchanged. A note naming more than 12 people is
    treated as an empty list (an empty ``roster`` op if a roster is active, so
    the journal returns to open-set; nothing otherwise) and the reply carries
    the typed ``participants_over_limit`` warning.
    """
    from scarecrow.diarizer.speakers_note import speakers_note_homes

    note = payload.get("note")
    if not isinstance(note, str) or set(payload) != {"op", "note"}:
        raise ValueError("roster takes exactly a text note")
    entries: list[tuple[str, str]] = []
    seen: set[str] = set()
    for name, home in speakers_note_homes(note):
        if name.casefold() not in seen:
            seen.add(name.casefold())
            entries.append((name, home))
    warnings: list[str] = []
    if len(entries) > MAX_ROSTER_MEMBERS:
        # No closed set can hold them all: go back to open-set, say so.
        entries, warnings = [], [WARNING_OVER_LIMIT]
    ops, _ = read_ops(session_path)
    current = [(m["name"], m["home"]) for m in current_members(ops)]
    if entries == current:
        return {"op": "snapshot"}, warnings
    return roster_op_from_names(entries, ops), warnings


def _new_speaker_name(operation: dict[str, object], create_new: bool) -> str | None:
    """Pop the optional ``name`` of a create-new assignment.

    ``label`` ops carry their own ``name`` and other ops reject the field at
    validation, so only ``assign`` is intercepted. ``append_op`` validates the
    name as a ``label`` before it writes the assign, and writes both together.
    """
    if operation.get("op") != "assign" or "name" not in operation:
        return None
    name = operation.pop("name")
    if not create_new:
        raise ValueError("name is supported only when assigning a new speaker")
    if not isinstance(name, str):
        raise ValueError("name must be a non-empty string")
    return name


SUGGESTION_QUERY_KEYS = frozenset(
    {"op", "entry_id", "source", "refresh", "cluster_key", "library_fingerprint"}
)


def _suggestion_query(
    payload: Mapping[str, object],
) -> tuple[str, str | None, bool, str | None, str | None]:
    """Validate one read-only suggestion query; the request fields bind the reply."""
    if set(payload) - SUGGESTION_QUERY_KEYS:
        raise ValueError(
            "suggestions takes entry_id, source, refresh, cluster_key and "
            "library_fingerprint"
        )
    entry_id = payload.get("entry_id")
    if not isinstance(entry_id, str) or not entry_id or len(entry_id) > 128:
        raise ValueError("suggestions requires a current entry_id")
    source = payload.get("source")
    if source is not None and (
        not isinstance(source, str) or not source or len(source) > 32
    ):
        raise ValueError("source must be a non-empty string")
    refresh = payload.get("refresh", False)
    if type(refresh) is not bool:
        raise ValueError("refresh must be a boolean")
    for key in ("cluster_key", "library_fingerprint"):
        value = payload.get(key)
        if value is not None and (
            not isinstance(value, str) or not value or len(value) > 128
        ):
            raise ValueError(f"{key} must be a bounded string")
    return (
        entry_id,
        source,
        refresh,
        payload.get("cluster_key"),
        payload.get("library_fingerprint"),
    )


def _manual_suggestion_reply(
    session_id: str, entry_id: str, source: str | None, status: str, reason: str
) -> dict[str, object]:
    """A bounded reply with no recognition evidence; manual choices stay live."""
    return {
        "session_id": session_id,
        "entry_id": entry_id,
        "source": source,
        "status": status,
        "cluster_key": None,
        "library_fingerprint": "none",
        "suggestions": [],
        "saved_names": [],
        "reason": reason,
    }


def _suggestions_reply(
    coordinator,
    *,
    session_id: str,
    entry_id: str,
    source: str | None,
    refresh: bool,
    expected_cluster_key: str | None,
    expected_library_fingerprint: str | None,
) -> dict[str, object]:
    """Ask the live detector for saved-name evidence without writing the journal."""
    detector = getattr(coordinator, "live_speaker_detector", None)
    if detector is None or not callable(getattr(detector, "session_suggestions", None)):
        return _manual_suggestion_reply(
            session_id,
            entry_id,
            source,
            SUGGESTION_DETECTION_UNAVAILABLE,
            "detection_off",
        )
    try:
        result = detector.session_suggestions(
            entry_id,
            source,
            refresh=refresh,
            expected_cluster_key=expected_cluster_key,
            expected_library_fingerprint=expected_library_fingerprint,
        )
    except (RecordingDocumentError, OSError) as exc:
        raise RuntimeCommandError(
            RuntimeErrorCode.UNAVAILABLE,
            "Saved voice names are unavailable: transcript evidence could not be "
            "validated; retry after capture settles.",
        ) from exc
    except Exception as exc:
        log.debug("Live speaker suggestions failed", exc_info=True)
        raise RuntimeCommandError(
            RuntimeErrorCode.UNAVAILABLE,
            "Saved voice names are unavailable right now.",
        ) from exc
    if not isinstance(result, dict):
        return _manual_suggestion_reply(
            session_id,
            entry_id,
            source,
            SUGGESTION_DETECTION_UNAVAILABLE,
            "detection_off",
        )
    reply = {**result, "session_id": session_id}
    reply.setdefault("entry_id", entry_id)
    reply.setdefault("source", source)
    reply.setdefault("status", SUGGESTION_LIBRARY_UNAVAILABLE)
    reply.setdefault("cluster_key", None)
    reply.setdefault("library_fingerprint", "none")
    reply.setdefault("suggestions", [])
    reply.setdefault("saved_names", [])
    return reply


def handle_live_speaker_op(
    coordinator, payload: Mapping[str, object] | None
) -> dict[str, object]:
    """Execute one live speaker operation against the active recording session.

    Args:
        coordinator: The active RuntimeCoordinator or CommandRouter instance.
        payload: Command payload dictionary.

    Returns:
        Snapshot dictionary of the current speaker state, or the bounded
        saved-name reply for a read-only ``suggestions`` query, or the
        organization found by a read-only ``recall_organization`` query.

    Raises:
        RuntimeCommandError: If runtime state is invalid or command arguments fail
            validation.
    """
    with coordinator._lock:
        state = coordinator._state
    if state is RuntimeState.PROCESSING:
        op = payload.get("op") if isinstance(payload, Mapping) else None
        try:
            check_admission({"op": op}, None, (), processing=True)
        except ValueError as exc:
            raise RuntimeCommandError(RuntimeErrorCode.INVALID_STATE, str(exc)) from exc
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

    if op_type == "suggestions":
        try:
            (
                entry_id,
                source,
                refresh,
                expected_cluster_key,
                expected_library_fingerprint,
            ) = _suggestion_query(payload)
        except ValueError as exc:
            raise RuntimeCommandError(
                RuntimeErrorCode.INVALID_COMMAND, str(exc)
            ) from exc
        return _suggestions_reply(
            coordinator,
            session_id=session_id,
            entry_id=entry_id,
            source=source,
            refresh=refresh,
            expected_cluster_key=expected_cluster_key,
            expected_library_fingerprint=expected_library_fingerprint,
        )

    if op_type == RECALL_ORGANIZATION_OP:
        return recall_organization_reply(coordinator, session_path, payload)

    appended_op_id: object = None
    warnings: list[str] = []
    try:
        with journal_transaction(session_path) as transaction:
            entries = _read_session_entries(session_path)
            spoken = speaker_entries(entries)
            if op_type in {"validate_suggestion_binding", "assign_saved_name"}:
                _validate_binding_payload(payload)
                operation, validation_only = _guarded_assignment(payload)
                _validate_suggestion_binding(
                    coordinator, session_path, payload, entries
                )
                op_type = "snapshot" if validation_only else "assign"
            else:
                if op_type == "roster" and "note" in payload:
                    payload, warnings = _roster_op_from_note(session_path, payload)
                    op_type = str(payload["op"])
                operation = dict(payload)
            note_digest = compute_digest(last_speakers_note(entries) or "")
            if op_type == "participant_metadata":
                require_metadata_links(
                    operation, read_ops(session_path)[0], note_digest
                )
            create_new = operation.pop("create_new", False)
            if type(create_new) is not bool or (
                "create_new" in payload and operation.get("op") != "assign"
            ):
                raise ValueError("create_new is supported only for assignment")
            name = _new_speaker_name(operation, create_new)
            if op_type != "snapshot":
                written = None
                if operation.get("op") == "split" and current_members(
                    read_ops(session_path)[0]
                ):
                    raise ValueError("split is not allowed while a roster is active")
                if op_type == "assign" and not create_new:  # roster-mode pick
                    written = roster_pick(
                        coordinator, session_path, operation, spoken, transaction
                    )
                written = written or append_op(
                    session_path,
                    operation,
                    entries=spoken,
                    create_new=create_new,
                    name=name,  # labels the new speaker in the same write
                    transaction=transaction,
                )
                appended_op_id = written["op_id"]
            else:
                validate_op(operation)
            ops, skipped = read_ops(session_path)
            # Resumed from the previous fold while only lines and detections grew.
            speaker_state = session_fold(session_path, ops, spoken)
            facts = journal_facts(session_path, ops)
            if skipped:
                speaker_state = replace(speaker_state, notices=skipped)
    except (RecordingDocumentError, OSError) as exc:
        raise RuntimeCommandError(
            RuntimeErrorCode.UNAVAILABLE,
            "Speaker changes unavailable: transcript source could not be validated; "
            "retry after capture settles or repair the recording.",
        ) from exc
    except ValueError as exc:
        raise RuntimeCommandError(RuntimeErrorCode.INVALID_COMMAND, str(exc)) from exc

    snap = snapshot(speaker_state)
    _, roster_revision = roster_identity(facts.raw_human)
    snap["participant_metadata_context"] = {
        "version": 1,
        "note_sha256": note_digest,
        "roster_revision": roster_revision,
    }
    metadata = fold_metadata(
        ops, list(speaker_state.roster), note_digest, active=facts.human
    )
    if metadata:
        snap["participant_metadata"] = metadata
    coordinator._emit(EventName.LIVE_SPEAKERS, session_id=session_id, **snap)
    # The reply names the appended op so the client can target it with undo.
    reply = {**snap, "op_id": appended_op_id, "session_id": session_id}
    return {**reply, "warnings": warnings} if warnings else reply


class LiveSpeakersMixin:
    """Mixin adding live speaker operation handling to native runtime."""

    def handle_live_speaker_op(
        self, payload: Mapping[str, object] | None
    ) -> dict[str, object]:
        """Dispatch a live speaker op command."""
        return handle_live_speaker_op(self, payload)

    def _speakers_notes(self) -> list[tuple[str, str]] | None:
        """``(annotation_id, text)`` of each active SPEAKERS note, or ``None``."""
        try:
            snap = self._call_capture_with("annotation_snapshot")
        except RuntimeCommandError:
            return None
        notes = snap.get("annotations") if isinstance(snap, Mapping) else None
        return [
            (str(item.get("annotation_id")), str(item.get("text", "")))
            for item in notes or ()
            if isinstance(item, Mapping) and item.get("tag") == "SPEAKERS"
        ]

    def speakers_note_ids(self) -> frozenset[str]:
        """Annotation ids of the active SPEAKERS notes (empty when unknown)."""
        return frozenset(note_id for note_id, _ in self._speakers_notes() or ())

    def sync_roster(
        self, fallback: str | None = None, result: object = None
    ) -> dict[str, object]:
        """Journal one roster op for the latest active SPEAKERS note.

        Called after a speakers note is created, updated or deleted. The note
        is already durable, so a failure here never fails that command: it is
        logged (without the names) and returned as a ``roster_unavailable``
        warning. ``fallback`` stands in for the note when the capture owner
        cannot list annotations; ``result`` is the owner's reply, whose
        ``applied: false`` marks an edit that changed nothing.

        Returns reply fields to merge into the command reply: ``{}``, or
        ``{"warnings": [...]}`` with ``participants_over_limit`` or
        ``roster_unavailable``.
        """
        if isinstance(result, Mapping) and result.get("applied") is False:
            return {}
        notes = self._speakers_notes()
        note = fallback if notes is None else (notes[-1][1] if notes else "")
        unavailable = {"warnings": [WARNING_ROSTER_UNAVAILABLE]}
        if note is None:
            return unavailable
        try:
            reply = self.handle_live_speaker_op({"op": "roster", "note": note})
        except RuntimeCommandError as exc:
            log.warning("Participants roster not updated (%s)", exc.code.value)
            return unavailable
        warnings = reply.get("warnings")
        return {"warnings": list(warnings)} if warnings else {}
