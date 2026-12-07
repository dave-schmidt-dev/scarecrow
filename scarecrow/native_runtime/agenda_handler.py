"""Runtime handler, event builder, and lifecycle owner for live agenda commands."""

from __future__ import annotations

import contextlib
import logging
import math
import os
import threading
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path

from scarecrow import agenda_coverage
from scarecrow import session_layout as layout
from scarecrow.agenda import (
    AgendaDocument,
    AgendaStore,
    CoverageStore,
    uncovered_priority,
    validate,
)
from scarecrow.capture_executor import RuntimeCommandError
from scarecrow.live_speaker_labels import read_ops
from scarecrow.live_transcript_projection import (
    ProjectionDeferredError,
    project_document,
)
from scarecrow.recording_document import (
    DocumentCapacityError,
    DocumentCorruptError,
    DocumentRevisionConflictError,
    DocumentValidationError,
    RecordingDocument,
    RecordingDocumentError,
)
from scarecrow.recording_document_io import load_source_entries
from scarecrow.runtime_protocol import EventName, RuntimeErrorCode, RuntimeState

log = logging.getLogger(__name__)

MAX_EVIDENCE_ITEMS = 5
MAX_REASONS = 8
MAX_ENTRY_ID_CHARS = 256
CURRENT_ITEM_WINDOW_SECONDS = 120.0
COVERAGE_MODES = frozenset({"on", "off", "unavailable"})
_AGENDA_SET_KEYS = frozenset({"document", "expected_revision", "session_id"})
_AGENDA_SNAPSHOT_KEYS = frozenset({"session_id"})


def _nonneg_float(value: object) -> float:
    """Return a finite non-negative float, or ``0.0`` when invalid."""
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        return 0.0
    return float(value)


def _normalize_reasons(raw: object) -> list[str]:
    """Return deduplicated non-empty string reason names."""
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
        return []
    reasons = dict.fromkeys(
        item for item in raw if isinstance(item, str) and 0 < len(item) <= 64
    )
    return list(reasons)[:MAX_REASONS]


def _item_citations(
    raw_rows: object, visible: set[str] | None
) -> list[tuple[int, str, float, float]]:
    """Extract ``(row_idx, entry_id, elapsed, seconds)`` tuples for one item."""
    if not isinstance(raw_rows, Sequence) or isinstance(raw_rows, (str, bytes)):
        return []
    kept: list[tuple[int, str, float, float]] = []
    for row_idx, row in enumerate(raw_rows):
        if not isinstance(row, Mapping):
            continue
        entry_id = row.get("entry_id")
        if not isinstance(entry_id, str) or not entry_id:
            continue
        if len(entry_id) > MAX_ENTRY_ID_CHARS:
            continue
        if visible is not None and entry_id not in visible:
            continue
        elapsed = _nonneg_float(row.get("elapsed", 0.0))
        seconds = _nonneg_float(row.get("seconds", 0.0))
        kept.append((row_idx, entry_id, elapsed, seconds))
    return kept


def agenda_event(
    session_id: str,
    document: AgendaDocument | Mapping[str, object],
    coverage: Mapping[str, object] | None,
    visible_entry_ids: Collection[str] | None,
    now: float,
    coverage_mode: str = "off",
) -> dict[str, object]:
    """Build one bounded ``agenda`` event payload from document and coverage state.

    Args:
        session_id: Active recording session identifier (same value used by
            ``live_summary`` events).
        document: Validated :class:`AgendaDocument` or raw document mapping.
        coverage: Coverage store state mapping, or ``None`` for empty coverage.
        visible_entry_ids: When provided, citations whose ``entry_id`` is not
            in this collection are dropped before computing counts, seconds,
            states, evidence, and ``current_item_id``.
        now: Current recording elapsed seconds.
        coverage_mode: One of ``"on"``, ``"off"``, or ``"unavailable"``.

    Returns:
        JSON-serializable payload dictionary for :attr:`EventName.AGENDA`.
    """
    if coverage_mode not in COVERAGE_MODES:
        raise ValueError(f"invalid agenda coverage mode: {coverage_mode!r}")
    doc = document if isinstance(document, AgendaDocument) else validate(document)
    now_val = _nonneg_float(now)
    cov = coverage if isinstance(coverage, Mapping) else {}
    horizon_elapsed = _nonneg_float(cov.get("horizon_elapsed", 0.0))
    raw_citations = cov.get("citations")
    citations_map = raw_citations if isinstance(raw_citations, Mapping) else {}
    reasons_fired = _normalize_reasons(cov.get("reasons_fired"))
    visible = set(visible_entry_ids) if visible_entry_ids is not None else None

    items_payload: list[dict[str, object]] = []
    item_states: dict[str, str] = {}
    current_item_id: str | None = None
    best_key: tuple[float, int, int] | None = None

    for item_idx, item in enumerate(doc.items):
        kept = _item_citations(citations_map.get(item.id), visible)
        cited_count = len(kept)
        seconds = float(sum(row[3] for row in kept)) if kept else 0.0
        state = agenda_coverage.item_state(seconds, cited_count)
        item_states[item.id] = state

        ordered = sorted(kept, key=lambda row: (row[2], row[0]))
        evidence = [
            {"entry_id": entry_id, "elapsed": elapsed}
            for _row_idx, entry_id, elapsed, _sec in ordered[-MAX_EVIDENCE_ITEMS:]
        ]
        for row_idx, _entry_id, elapsed, _sec in kept:
            if now_val - elapsed <= CURRENT_ITEM_WINDOW_SECONDS:
                candidate_key = (elapsed, item_idx, row_idx)
                if best_key is None or candidate_key > best_key:
                    best_key = candidate_key
                    current_item_id = item.id

        items_payload.append(
            {
                **item.to_dict(),
                "state": state,
                "seconds": seconds,
                "cited_count": cited_count,
                "evidence": evidence,
            }
        )

    uncovered = uncovered_priority(doc, item_states)
    horizon_lag_seconds = max(0.0, now_val - horizon_elapsed)
    return {
        "session_id": str(session_id),
        "schema": doc.schema,
        "revision": doc.revision,
        "planned_end": doc.planned_end,
        "coverage": coverage_mode,
        "horizon_elapsed": horizon_elapsed,
        "current_item_id": current_item_id,
        "items": items_payload,
        "wrap_up": {
            "reasons_fired": reasons_fired,
            "uncovered": uncovered,
            "horizon_lag_seconds": horizon_lag_seconds,
        },
    }


class AgendaRuntime:
    """Per-recording owner of ``AgendaStore``, ``CoverageStore``, and events."""

    def __init__(
        self,
        session_dir: Path | str,
        *,
        coordinator: object | None = None,
        session_id: str | None = None,
    ) -> None:
        self.session_dir = Path(session_dir)
        self.session_id = (
            str(session_id) if session_id is not None else str(self.session_dir)
        )
        self._coordinator = coordinator
        self.agenda_store = AgendaStore(self.session_dir)
        self.coverage_store = CoverageStore(self.session_dir)
        self._lock = threading.Lock()
        self._stopped = False

    @property
    def stopped(self) -> bool:
        """Whether :meth:`stop` has been called on this runtime."""
        with self._lock:
            return self._stopped

    def stop(self) -> None:
        """Mark the runtime stopped and close its coverage store before teardown."""
        with self._lock:
            self._stopped = True
        self.coverage_store.close()

    def coverage_mode(self) -> str:
        """Return the active coverage mode (``'off'`` until live tracking lands)."""
        return "off"

    def _current_elapsed(self) -> float:
        capture = getattr(self._coordinator, "capture", None)
        raw = getattr(capture, "elapsed", 0.0)
        if callable(raw):
            try:
                raw = raw()
            except Exception:
                return 0.0
        return _nonneg_float(raw)

    def _visible_entry_ids(self) -> frozenset[str] | None:
        transcript_path = self.session_dir / "transcript.jsonl"
        if not transcript_path.is_file():
            return None
        try:
            store = getattr(self._coordinator, "document_store", None)
            if (
                store is not None
                and self.session_dir.parent.resolve() == store.recordings_root.resolve()
            ):
                doc = store.load_document(self.session_dir.name, _resolve_summary=False)
            else:
                source_sha256, entries = load_source_entries(self.session_dir)
                doc = RecordingDocument(
                    session_id=self.session_dir.name,
                    source_sha256=source_sha256,
                    entries=list(entries),
                )
            if not any(entry.entry_type == "transcript" for entry in doc.entries):
                return None
            ops, _ = read_ops(self.session_dir)
            projection = project_document(doc, ops, session_dir=self.session_dir)
        except (ProjectionDeferredError, RecordingDocumentError, OSError, ValueError):
            return None
        return frozenset(line.entry_id for line in projection.lines)

    def emit(self, *, now: float | None = None) -> dict[str, object] | None:
        """Build and emit one ``agenda`` event if ``agenda.json`` exists and active."""
        if self.stopped or not os.path.lexists(layout.AGENDA.at(self.session_dir)):
            return None
        doc = self.agenda_store.load()
        coverage = self.coverage_store.load()
        visible = self._visible_entry_ids()
        resolved_now = self._current_elapsed() if now is None else _nonneg_float(now)
        frame = agenda_event(
            self.session_id,
            doc,
            coverage,
            visible,
            resolved_now,
            self.coverage_mode(),
        )
        # A Stop that raced this build has moved the directory: never publish
        # the empty document a vanished file loads as.
        if self.stopped or not os.path.lexists(layout.AGENDA.at(self.session_dir)):
            return None
        emit_fn = getattr(self._coordinator, "_emit", None)
        if callable(emit_fn):
            emit_fn(EventName.AGENDA, **frame)
        return frame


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
    coordinator, session_path: Path, session_id: str, *, attach: bool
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
    runtime_obj = AgendaRuntime(
        session_path, coordinator=coordinator, session_id=session_id
    )
    if attach and capture is not None:
        capture.agenda_runtime = runtime_obj
    return runtime_obj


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
        runtime_obj = _resolve_agenda_runtime(
            coordinator, session_path, session_id, attach=False
        )
        previous = runtime_obj.agenda_store.load()
        updated = runtime_obj.agenda_store.replace(
            payload["document"], payload["expected_revision"]
        )
        capture = getattr(coordinator, "capture", None)
        if capture is not None:
            capture.agenda_runtime = runtime_obj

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
        runtime_obj = _resolve_agenda_runtime(
            coordinator, session_path, active, attach=False
        )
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
