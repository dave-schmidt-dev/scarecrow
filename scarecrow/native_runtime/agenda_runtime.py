"""Per-recording agenda runtime: event projection, emit and wrap-up timer."""

from __future__ import annotations

import logging
import math
import os
import threading
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path

from scarecrow import agenda_coverage, agenda_wrapup
from scarecrow import session_layout as layout
from scarecrow.agenda import (
    AgendaDocument,
    AgendaStore,
    CoverageStore,
    uncovered_priority,
    validate,
)
from scarecrow.live_speaker_labels import read_ops
from scarecrow.live_transcript_projection import (
    Projection,
    ProjectionDeferredError,
    project_document,
)
from scarecrow.recording_document import (
    RecordingDocument,
    RecordingDocumentError,
)
from scarecrow.recording_document_io import load_source_entries
from scarecrow.runtime_protocol import EventName, RuntimeState

log = logging.getLogger(__name__)

MAX_EVIDENCE_ITEMS = 5
MAX_REASONS = 8
MAX_ENTRY_ID_CHARS = 256
CURRENT_ITEM_WINDOW_SECONDS = 120.0
COVERAGE_MODES = frozenset({"on", "off", "unavailable"})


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


def _compute_item_states(
    doc: AgendaDocument,
    citations_map: Mapping[str, object],
    visible: set[str] | None,
) -> dict[str, str]:
    """Compute ``{item_id: state}`` from persisted citations and visibility."""
    item_states: dict[str, str] = {}
    for item in doc.items:
        kept = _item_citations(citations_map.get(item.id), visible)
        cited_count = len(kept)
        seconds = float(sum(row[3] for row in kept)) if kept else 0.0
        item_states[item.id] = agenda_coverage.item_state(seconds, cited_count)
    return item_states


def load_visible_transcript_projection(
    session_dir: Path,
    document_store: object | None = None,
    *,
    require_transcript_entries: bool = False,
) -> Projection | None:
    """Load and project the visible transcript lines for ``session_dir``.

    Args:
        session_dir: Path to the recording directory.
        document_store: Optional ``RecordingDocumentStore`` used when
            ``session_dir`` is a direct child of its ``recordings_root`` so
            owner text corrections and deletions are applied.
        require_transcript_entries: When True, return ``None`` if the loaded
            document contains no transcript entries yet.

    Returns:
        The projected transcript lines, speaker assignments, and split parent
        map, or ``None`` when the transcript or document cannot be projected.
    """
    transcript_path = session_dir / "transcript.jsonl"
    if not transcript_path.is_file():
        return None
    try:
        if (
            document_store is not None
            and session_dir.parent.resolve() == document_store.recordings_root.resolve()
        ):
            doc = document_store.load_document(session_dir.name, _resolve_summary=False)
        else:
            source_sha256, entries = load_source_entries(session_dir)
            doc = RecordingDocument(
                session_id=session_dir.name,
                source_sha256=source_sha256,
                entries=list(entries),
            )
        if require_transcript_entries and not any(
            entry.entry_type == "transcript" for entry in doc.entries
        ):
            return None
        ops, _ = read_ops(session_dir)
        return project_document(doc, ops, session_dir=session_dir)
    except (ProjectionDeferredError, RecordingDocumentError, OSError, ValueError):
        return None


def visible_entry_ids(projection: Projection | None) -> frozenset[str] | None:
    """Return visible transcript entry ids, including split parent ids."""
    if projection is None:
        return None
    # Parent ids keep a processed line's citations after a speaker split.
    return frozenset(
        {line.entry_id for line in projection.lines} | set(projection.parents.values())
    )


class AgendaRuntime:
    """Per-recording owner of ``AgendaStore``, ``CoverageStore``, and events."""

    def __init__(
        self,
        session_dir: Path | str,
        *,
        coordinator: object | None = None,
        session_id: str | None = None,
        scheduler: object | None = None,
        wrapup_interval: float | None = None,
    ) -> None:
        self.session_dir = Path(session_dir)
        self.session_id = (
            str(session_id) if session_id is not None else str(self.session_dir)
        )
        self._coordinator = coordinator
        self._scheduler = scheduler
        self._wrapup_interval = wrapup_interval
        self.agenda_store = AgendaStore(self.session_dir)
        self.coverage_store = CoverageStore(self.session_dir)
        self._lock = threading.Lock()
        self._stopped = False
        self._timer_stop = threading.Event()
        self._timer_thread: threading.Thread | None = None
        self._last_wrap_up: tuple[tuple[str, ...], tuple[str, ...]] | None = None
        self._scheduler_attached = False

    def attach_scheduler(self) -> None:
        """Attach this runtime's stores to the live scheduler for model coverage.

        Only the runtime registered on the capture owner calls this. A runtime
        built for a single reply must not replace the recording's attachment.
        """
        attach = getattr(self._resolve_scheduler(), "attach_agenda", None)
        if callable(attach):
            attach(self.agenda_store, self.coverage_store, self.emit)
            self._scheduler_attached = True

    @property
    def stopped(self) -> bool:
        """Whether :meth:`stop` has been called on this runtime."""
        with self._lock:
            return self._stopped

    def stop(self) -> None:
        """Stop the wrap-up timer and close the coverage store before teardown."""
        with self._lock:
            self._stopped = True
            self._timer_stop.set()
            thread = self._timer_thread
            self._timer_thread = None
        # Join before closing so a tick in flight never writes a closed store.
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        # Detach first so no scheduler job lands after the store is closed.
        detach = (
            getattr(self._resolve_scheduler(), "detach_agenda", None)
            if self._scheduler_attached
            else None
        )
        self._scheduler_attached = False
        if callable(detach):
            try:
                detach()
            except Exception:
                log.warning("Agenda scheduler detach failed", exc_info=True)
        self.coverage_store.close()

    def _resolve_scheduler(self) -> object | None:
        """Return the injected scheduler or the capture owner's live scheduler."""
        if self._scheduler is not None:
            return self._scheduler
        capture = getattr(self._coordinator, "capture", None)
        return getattr(capture, "live_summary_scheduler", None)

    def coverage_mode(self) -> str:
        """Return the scheduler's coverage mode, or ``'off'`` with none attached."""
        mode_fn = getattr(self._resolve_scheduler(), "agenda_coverage_mode", None)
        if not callable(mode_fn):
            return "off"
        try:
            mode = mode_fn()
        except Exception:
            log.debug("Agenda coverage mode unavailable", exc_info=True)
            return "off"
        return mode if mode in COVERAGE_MODES else "off"

    def _is_recording(self) -> bool:
        """Return True only while the owning runtime is in RECORDING."""
        if self.stopped:
            return False
        if self._coordinator is None:
            return True
        return getattr(self._coordinator, "state", None) is RuntimeState.RECORDING

    def start_timer(self) -> None:
        """Start the normal-priority wrap-up daemon timer once per runtime."""
        with self._lock:
            if self._stopped or (
                self._timer_thread is not None and self._timer_thread.is_alive()
            ):
                return
            self._timer_stop.clear()
            thread = threading.Thread(
                target=self._run_timer,
                args=(self._timer_stop,),
                name="scarecrow-agenda-wrapup",
                daemon=True,
            )
            self._timer_thread = thread
        thread.start()

    def _run_timer(self, stop_event: threading.Event) -> None:
        """Poll wrap-up state every 15 s until stopped."""
        raw_interval = (
            agenda_wrapup.WRAPUP_INTERVAL_SECONDS
            if self._wrapup_interval is None
            else self._wrapup_interval
        )
        interval = max(0.005, float(raw_interval))
        while not stop_event.wait(interval):
            try:
                self.tick_wrapup()
            except Exception:
                log.debug("Agenda wrap-up tick failed", exc_info=True)

    def tick_wrapup(self, *, now: float | None = None) -> dict[str, object] | None:
        """Evaluate wrap-up state while RECORDING and emit only on change."""
        if not self._is_recording() or not os.path.lexists(
            layout.AGENDA.at(self.session_dir)
        ):
            return None
        doc = self.agenda_store.load()
        cov_before = self.coverage_store.load()
        visible = self._visible_entry_ids()
        citations_raw = cov_before.get("citations")
        citations_map = citations_raw if isinstance(citations_raw, Mapping) else {}
        item_states = _compute_item_states(
            doc, citations_map, set(visible) if visible is not None else None
        )
        reasons_before = tuple(_normalize_reasons(cov_before.get("reasons_fired")))
        uncovered_before = tuple(uncovered_priority(doc, item_states))
        resolved_now = self._current_elapsed() if now is None else _nonneg_float(now)
        lines = agenda_wrapup.recent_lines(self.session_dir)

        if not self._is_recording():
            return None
        evaluated = agenda_wrapup.evaluate(
            doc, item_states, self.coverage_store, resolved_now, lines
        )
        current_key = (
            tuple(evaluated["reasons_fired"]),
            tuple(evaluated["uncovered"]),
        )
        with self._lock:
            baseline = (
                self._last_wrap_up
                if self._last_wrap_up is not None
                else (reasons_before, uncovered_before)
            )
        if current_key == baseline or not self._is_recording():
            return None
        return self.emit(now=resolved_now)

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
        projection = load_visible_transcript_projection(
            self.session_dir,
            getattr(self._coordinator, "document_store", None),
            require_transcript_entries=True,
        )
        return visible_entry_ids(projection)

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
        wrap_up = frame.get("wrap_up")
        if isinstance(wrap_up, Mapping):
            with self._lock:
                self._last_wrap_up = (
                    tuple(wrap_up.get("reasons_fired", ())),
                    tuple(wrap_up.get("uncovered", ())),
                )
        emit_fn = getattr(self._coordinator, "_emit", None)
        if callable(emit_fn):
            emit_fn(EventName.AGENDA, **frame)
        return frame
