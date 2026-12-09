"""Read-only annotation, session, telemetry, and speaker-recall views."""

from __future__ import annotations

import dataclasses
import time
import uuid
from pathlib import Path

from scarecrow.annotations import active_annotations, project_annotations
from scarecrow.meeting_types import normalize_meeting_type
from scarecrow.runtime_protocol import RuntimeErrorCode

from .primitives import (
    ANNOTATION_TAGS,
    RuntimeCommandError,
    _annotation_snapshot_item,
    _null_speaker_recall,
    log,
)


class StatusMixin:
    """Read-only annotation, session, telemetry, and speaker-recall views."""

    def _event_provenance(self, source: str) -> dict[str, object]:
        return {
            "source": source,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "elapsed": self.elapsed,
        }

    @staticmethod
    def _annotation_id(
        value: object | None = None,
        *,
        field_name: str = "annotation_id",
        generate: bool = True,
        require_uuid: bool = False,
    ) -> str:
        """Validate a client ID, generating one only for legacy create callers.

        UUID-parsable values return the canonical form. With ``require_uuid``
        (new notes) any other value is rejected; update/delete targets accept
        any bounded non-empty string so legacy notes stay editable.
        """
        if value is None:
            if generate:
                return str(uuid.uuid4())
            raise ValueError(f"{field_name} must be a UUID")
        if not isinstance(value, str):
            raise ValueError(f"{field_name} must be a string")
        stripped = value.strip()
        try:
            return str(uuid.UUID(stripped))
        except ValueError as exc:
            if require_uuid:
                raise ValueError(f"{field_name} must be a UUID") from exc
        if not stripped or len(stripped) > 128:
            raise ValueError(
                f"{field_name} must be non-empty and at most 128 characters"
            )
        return stripped

    @staticmethod
    def _operation_id(value: object) -> str:
        """Validate a bounded, non-empty mutation operation ID."""
        if not isinstance(value, str):
            raise ValueError("operation_id must be a string")
        result = value.strip()
        if not result or len(result) > 128:
            raise ValueError(
                "operation_id must be non-empty and at most 128 characters"
            )
        return result

    def _prior_annotation_operation(self, operation_id: str) -> dict | None:
        for prior in self._annotation_history:
            prior_operation_id = prior.get("operation_id")
            if (
                prior.get("type") in {"annotation_update", "annotation_delete"}
                and isinstance(prior_operation_id, str)
                and prior_operation_id.strip() == operation_id
            ):
                return prior
        return None

    def _refresh_active_annotations(self, session: object) -> list[dict]:
        """Project history and keep pending filename aligned with active Names.

        The effective Name is the last active NAME note.
        """
        active = active_annotations(self._annotation_history)
        names = [note.get("text") for note in active if note.get("tag") == "NAME"]
        pending_name = names[-1] if names else None
        setter = getattr(session, "set_pending_name", None)
        if callable(setter):
            setter(pending_name)
        return active

    def append_annotation(
        self, kind: str, text: str, *, source: str, annotation_id: str | None = None
    ) -> object:
        """Persist one presentation-neutral annotation in canonical JSONL."""
        with self._lock:
            session = self._session
            if not self._recording or session is None:
                raise RuntimeCommandError(
                    RuntimeErrorCode.INVALID_STATE, "capture is not active"
                )
            event = {
                "type": "note",
                "tag": ANNOTATION_TAGS[kind],
                "text": text,
                "annotation_id": self._annotation_id(annotation_id, require_uuid=True),
                **self._event_provenance(source),
            }
            if session.append_event(event) is not True:
                raise RuntimeError("annotation could not be persisted")
            session.force_flush()
            self._annotation_history.append(event)
            self._annotation_revision += 1
            self._refresh_active_annotations(session)
        return event

    def set_meeting_type(self, meeting_type: str) -> object:
        """Persist a runtime meeting type change in canonical JSONL."""
        normalized = normalize_meeting_type(meeting_type, strict=True)
        with self._lock:
            session = self._session
            if not self._recording or session is None:
                raise RuntimeCommandError(
                    RuntimeErrorCode.INVALID_STATE, "capture is not active"
                )
            event = {
                "type": "meeting_type",
                "meeting_type": normalized,
                "elapsed": int(self.elapsed),
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
            }
            session.append_event(event)
            session.force_flush()
        return event

    def update_annotation(
        self, annotation_id: str, text: str, *, operation_id: str, source: str
    ) -> object:
        """Append an update control event and return its projected outcome."""
        with self._lock:
            session = self._session
            if not self._recording or session is None:
                raise RuntimeCommandError(
                    RuntimeErrorCode.INVALID_STATE, "capture is not active"
                )
            normalized_operation_id = self._operation_id(operation_id)
            duplicate = self._prior_annotation_operation(normalized_operation_id)
            if duplicate is not None:
                return {
                    "event": duplicate,
                    "applied": False,
                    **self._annotation_snapshot_locked(session),
                }
            event = {
                "type": "annotation_update",
                "annotation_id": self._annotation_id(annotation_id, generate=False),
                "operation_id": normalized_operation_id,
                "text": text,
                **self._event_provenance(source),
            }
            if not any(
                note.get("annotation_id") == event["annotation_id"]
                for note in active_annotations(self._annotation_history)
            ):
                raise RuntimeCommandError(
                    RuntimeErrorCode.STALE, "annotation target is stale or inactive"
                )
            before = project_annotations(self._annotation_history)
            self._annotation_history.append(event)
            after = project_annotations(self._annotation_history)
            session.append_event(event)
            session.force_flush()
            applied = before != after
            if applied:
                self._annotation_revision += 1
            self._refresh_active_annotations(session)
            return {
                "event": event,
                "applied": applied,
                **self._annotation_snapshot_locked(session),
            }

    def delete_annotation(
        self, annotation_id: str, *, operation_id: str, source: str
    ) -> object:
        """Append a delete control event and return its projected outcome."""
        with self._lock:
            session = self._session
            if not self._recording or session is None:
                raise RuntimeCommandError(
                    RuntimeErrorCode.INVALID_STATE, "capture is not active"
                )
            normalized_operation_id = self._operation_id(operation_id)
            duplicate = self._prior_annotation_operation(normalized_operation_id)
            if duplicate is not None:
                return {
                    "event": duplicate,
                    "applied": False,
                    **self._annotation_snapshot_locked(session),
                }
            event = {
                "type": "annotation_delete",
                "annotation_id": self._annotation_id(annotation_id, generate=False),
                "operation_id": normalized_operation_id,
                **self._event_provenance(source),
            }
            if not any(
                note.get("annotation_id") == event["annotation_id"]
                for note in active_annotations(self._annotation_history)
            ):
                raise RuntimeCommandError(
                    RuntimeErrorCode.STALE, "annotation target is stale or inactive"
                )
            before = project_annotations(self._annotation_history)
            self._annotation_history.append(event)
            after = project_annotations(self._annotation_history)
            session.append_event(event)
            session.force_flush()
            applied = before != after
            if applied:
                self._annotation_revision += 1
            self._refresh_active_annotations(session)
            return {
                "event": event,
                "applied": applied,
                **self._annotation_snapshot_locked(session),
            }

    def _annotation_snapshot_locked(self, session: object) -> dict[str, object]:
        """Snapshot fields for a caller that already holds ``self._lock``."""
        return {
            "session_id": str(getattr(session, "session_dir", "") or ""),
            "revision": self._annotation_revision,
        }

    @property
    def session_id(self) -> str:
        """Identity of the live session, or "" when nothing is recording.

        Carried on the state event so a client can tell whether a reply it is
        holding belongs to the session currently on screen.
        """
        with self._lock:
            session = self._session
            if not self._recording or session is None:
                return ""
            return str(getattr(session, "session_dir", "") or "")

    @property
    def session_started_at(self) -> float:
        """Wall-clock epoch seconds this session began, or 0.0 when idle.

        ``elapsed`` deliberately excludes paused time, so a client deriving
        its anchor as ``now - elapsed`` moves it forward by the length of
        every pause -- relabelling transcript lines that were recorded before
        the pause.  This is the recorder's own answer, so it does not move.
        """
        with self._lock:
            if not self._recording:
                return 0.0
            return self._session_started_at

    @property
    def capture_telemetry(self) -> dict[str, object]:
        """Counters this owner actually measures, and nothing else.

        The batch loss ledger is merged in only when the live coordinator
        keeps one.  A caller that finds no loss keys has been told the truth
        -- that nothing counted them -- rather than being handed zeroes.
        """
        with self._lock:
            telemetry: dict[str, object] = {
                "segment": self._segment,
                "paused": self._paused,
            }
            batch = self._batch
        telemetry["elapsed"] = self.elapsed
        if batch is None:
            return telemetry
        try:
            # The snapshot walks live futures owned by the batch worker; a
            # failure here costs only the loss keys, never the whole status.
            loss = batch.snapshot.loss
            counters = (
                dataclasses.asdict(loss) if dataclasses.is_dataclass(loss) else {}
            )
        except Exception:
            log.debug("batch loss ledger unavailable", exc_info=True)
            return telemetry
        telemetry.update(
            (key, value)
            for key, value in counters.items()
            if isinstance(value, int | float) and not isinstance(value, bool)
        )
        return telemetry

    def annotation_snapshot(self) -> object:
        """Return the canonical annotation projection for a (re)connecting UI.

        A Mac client keeps its annotation list optimistically, so a client that
        attaches to a capture already in progress — or one that reconnects
        after a dropped socket — has no way to learn what is actually durable.
        Replaying the projection is the only correct answer: reissuing the
        mutation commands would duplicate operations, and trusting the client's
        local list would resurrect deleted notes.

        The reply carries ``session_id`` and ``revision`` so the client can
        fence it. A snapshot for a different session, or one older than an
        edit the client has already applied, must be discarded rather than
        rendered — otherwise a reply that arrives late overwrites a newer edit.
        """
        with self._lock:
            session = self._session
            if not self._recording or session is None:
                raise RuntimeCommandError(
                    RuntimeErrorCode.INVALID_STATE, "capture is not active"
                )
            return {
                "annotations": [
                    _annotation_snapshot_item(note)
                    for note in active_annotations(self._annotation_history)
                    if note.get("annotation_id")
                ],
                **self._annotation_snapshot_locked(session),
            }

    def recall_speaker_hint(self) -> object:
        """Recall the prior same-tag session's ``/sp`` names for this session.

        Returns ``{"hint": <names>, "prior_session": <slug>}`` where *names*
        is the TUI's recalled hint string with its leading ``/sp `` prefix
        stripped, so a native editor receives only the speaker names.  When
        no prior session matches -- or the lookup fails for any reason -- the
        null result ``{"hint": None, "prior_session": None}`` is returned
        instead of raising: a missing recall must never break a live capture.
        """
        with self._lock:
            session = self._session
            if not self._recording or session is None:
                raise RuntimeCommandError(
                    RuntimeErrorCode.INVALID_STATE, "capture is not active"
                )
            base_dir = self._default_cfg().DEFAULT_RECORDINGS_DIR
            session_dir = session.session_dir
        # The lookup walks every sibling session directory and may read a
        # transcript, so it runs outside the owner lock that poll/meter share.
        try:
            from scarecrow.speaker_recall import (
                RecallScanTimeoutError,
                recall_speaker_hint,
            )

            recalled = recall_speaker_hint(Path(base_dir), Path(session_dir))
        except RecallScanTimeoutError as exc:
            # Reported, not swallowed: "the library was too slow to finish"
            # is worth retrying and "there is nothing to recall" is not, so
            # the client must be able to tell them apart.
            log.warning("speaker recall timed out for %s: %s", session_dir, exc)
            return {**_null_speaker_recall(), "timed_out": True}
        except Exception:
            log.exception("speaker recall failed for %s", session_dir)
            return _null_speaker_recall()
        if not recalled:
            return _null_speaker_recall()
        hint, prior_session = recalled
        names = str(hint).strip().removeprefix("/sp ").strip()
        if not names:
            return _null_speaker_recall()
        return {"hint": names, "prior_session": str(prior_session)}
