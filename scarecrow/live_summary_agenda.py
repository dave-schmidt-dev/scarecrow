"""Agenda coverage scheduling, batch selection, and fenced result landing."""

from __future__ import annotations

import hashlib
import logging
import os
from collections.abc import Callable

from scarecrow import agenda_coverage
from scarecrow.agenda import AgendaStore, CoverageStore
from scarecrow.live_speaker_split import split_parent
from scarecrow.live_summary_requests import Request
from scarecrow.live_summary_sections import _Line, format_stamp
from scarecrow.recording_document import DocumentCorruptError

log = logging.getLogger(__name__)

AGENDA_MAX_TOKENS = 512
AGENDA_MIN_INTERVAL = 30.0
AGENDA_BACKOFF_BASE = 1.0
AGENDA_BACKOFF_MAX = 30.0
AGENDA_MAX_BATCH_FAILURES = 3


def _agenda_text_digest(text: str) -> str:
    """Return a stable digest for an agenda item's cited text."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _agenda_coverage_enabled() -> bool:
    """Return False when ``SCARECROW_AGENDA_COVERAGE`` disables coverage."""
    raw = os.environ.get("SCARECROW_AGENDA_COVERAGE")
    if raw is None:
        return True
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def _rendered_line_bytes(index: int, line: _Line) -> int:
    """Return UTF-8 byte length of one numbered line as ``build_request`` renders it."""
    collapsed = " ".join(line.text.splitlines()).strip()
    rendered = f"[{index}] {format_stamp(line.elapsed)} {collapsed}"
    return len(rendered.encode("utf-8"))


def _select_agenda_batch(lines: list[_Line]) -> tuple[list[_Line], list[_Line]]:
    """Split leading oversized lines and one bounded batch from *lines*."""
    oversized: list[_Line] = []
    idx = 0
    while (
        idx < len(lines)
        and _rendered_line_bytes(1, lines[idx]) > agenda_coverage.BATCH_BYTES
    ):
        oversized.append(lines[idx])
        idx += 1

    batch: list[_Line] = []
    used_bytes = 0
    for line in lines[idx : idx + agenda_coverage.MAX_BATCH_LINES]:
        sep = 1 if batch else 0
        encoded_len = _rendered_line_bytes(len(batch) + 1, line)
        if batch and used_bytes + sep + encoded_len > agenda_coverage.BATCH_BYTES:
            break
        batch.append(line)
        used_bytes += sep + encoded_len
    return batch, oversized


class LiveSummaryAgendaMixin:
    """Agenda coverage job selection, execution, and fencing on the summary child."""

    def _reset_agenda(self) -> None:
        """Clear attached agenda state, slot, cooldown, and every failure count."""
        self._agenda_store: AgendaStore | None = None
        self._agenda_coverage_store: CoverageStore | None = None
        self._agenda_emit: Callable[[], object] | None = None
        self._agenda_token: object | None = None
        self._agenda_slot = False
        self._agenda_next = 0.0
        self._agenda_unavailable = False
        self._agenda_drops = []
        self._transport_failures.pop("agenda", None)
        self._agenda_backoff_failures = 0
        self._agenda_batch_key: tuple[tuple[str, str], ...] | None = None
        self._agenda_batch_failures = 0
        self._agenda_idle_key: tuple[int, tuple[str, ...]] | None = None
        self._agenda_unavailable_emitted = False
        self._agenda_cited_ids: set[str] = set()

    def attach_agenda(
        self,
        agenda_store: AgendaStore,
        coverage_store: CoverageStore,
        emit: Callable[[], object],
    ) -> None:
        """Attach the active recording's agenda stores and event emitter."""
        with self._lock:
            self._agenda_store = agenda_store
            self._agenda_coverage_store = coverage_store
            self._agenda_emit = emit
            self._agenda_token = object()
            self._agenda_backoff_failures = 0
            self._agenda_batch_key = None
            self._agenda_batch_failures = 0
            self._agenda_idle_key = None
            self._agenda_unavailable_emitted = False
            self._agenda_cited_ids = set()

    def detach_agenda(self) -> None:
        """Detach agenda stores and clear slot, cooldown, and failure counters."""
        with self._lock:
            self._reset_agenda()

    def _agenda_attached(self) -> bool:
        """Return True while all three attached references are set (lock held)."""
        return (
            self._agenda_store is not None
            and self._agenda_coverage_store is not None
            and self._agenda_emit is not None
        )

    def agenda_coverage_mode(self) -> str:
        """Return ``'on'``, ``'unavailable'``, or ``'off'`` for the active session."""
        with self._lock:
            attached = self._agenda_attached() and _agenda_coverage_enabled()
            # A failed summary child cannot run coverage either: say so rather
            # than report "on" for items that will never be checked.
            if self._agenda_unavailable or (attached and self._child_failed):
                return "unavailable"
            return "on" if attached else "off"

    def _agenda_parent_id(self, entry_id: str) -> str:
        """Resolve *entry_id* to its parent entry id across splits."""
        return (
            self._projection_parents.get(entry_id) or split_parent(entry_id) or entry_id
        )

    def _agenda_visible_lines_locked(self) -> list[_Line]:
        """Return visible non-empty transcript lines in order (lock held)."""
        if not self._projection_ready:
            return []
        if self._document_provider is not None:
            return [line for line in self._all_lines if line.text.strip()]
        excluded = (
            set(self._fold(self._speaker_ops, list(self._entries)).excluded)
            if self._speaker_ops
            else set()
        )
        return [
            line
            for line in self._all_lines
            if line.text.strip() and line.entry_id not in excluded
        ]

    def _agenda_visible_ids_locked(self) -> frozenset[str]:
        """Return visible entry ids including parent ids of visible split lines."""
        lines = self._agenda_visible_lines_locked()
        return frozenset(
            {line.entry_id for line in lines}
            | {self._agenda_parent_id(line.entry_id) for line in lines}
        )

    def _call_agenda_emit(self, emit_fn: Callable[[], object]) -> None:
        """Invoke the attached agenda emitter outside the scheduler lock."""
        try:
            emit_fn()
        except Exception:
            log.warning("Agenda coverage emit failed", exc_info=True)

    def _agenda_reconcile(self) -> None:
        """Emit unavailable status once, or re-emit when a cited line disappears."""
        with self._lock:
            if not self._agenda_attached() or not _agenda_coverage_enabled():
                return
            emit_fn = self._agenda_emit
            if self._agenda_unavailable:
                if self._agenda_unavailable_emitted:
                    return
                self._agenda_unavailable_emitted = True
            elif self._agenda_cited_ids and self._projection_ready:
                gone = self._agenda_cited_ids - self._agenda_visible_ids_locked()
                if not gone:
                    return
                self._agenda_cited_ids -= gone
            else:
                return
        self._call_agenda_emit(emit_fn)

    def _agenda_candidate(self):
        """Return the next bounded agenda coverage batch, or None if ineligible.

        Called with the scheduler lock held. The agenda read checks its
        revision on every poll; once idle, the coverage sidecar is skipped
        until the agenda revision or visible line set changes.
        """
        if not _agenda_coverage_enabled() or self._agenda_unavailable:
            return None
        if (
            not self._agenda_attached()
            or not self._projection_ready
            or self._clock() < self._agenda_next
        ):
            return None
        visible_lines = self._agenda_visible_lines_locked()
        if not visible_lines:
            return None
        try:
            doc = self._agenda_store.load()
        except (DocumentCorruptError, OSError):
            return None
        # Check the agenda revision each poll so edits invalidate the cached
        # idle state; the coverage sidecar remains skipped until that changes.
        idle_key = (doc.revision, tuple(line.entry_id for line in visible_lines))
        if idle_key == self._agenda_idle_key:
            return None
        if not doc.items:
            return None
        processed = set(
            self._agenda_coverage_store.load().get("processed_entry_ids", ())
        )
        unprocessed = [
            line
            for line in visible_lines
            if line.entry_id not in processed
            and self._agenda_parent_id(line.entry_id) not in processed
        ]
        batch, oversized = _select_agenda_batch(unprocessed)
        if not batch and not oversized:
            self._agenda_idle_key = idle_key
            return None
        return doc.items, batch, oversized, processed

    def _start_agenda(self, candidate) -> None:
        """Start one bounded agenda coverage worker on the single scheduler child."""
        import scarecrow.live_summary_scheduling as scheduling

        self._in_flight = True
        self._generation += 1
        self._job_id += 1
        self._job_kind = "agenda"
        self._agenda_slot = False
        fence = (
            self._generation,
            self._session_epoch,
            self._job_id,
            self._agenda_token,
        )
        stores = (self._agenda_store, self._agenda_coverage_store, self._agenda_emit)
        self._set_activity("preparing", reason="new_conversation")
        worker = scheduling.threading.Thread(
            target=self._execute_agenda,
            args=(candidate, stores, fence),
            daemon=True,
        )
        self._worker = worker
        worker.start()

    def _record_agenda_failure_locked(self, batch: list[_Line]) -> bool:
        """Advance backoff and the per-batch streak; True when the batch is spent."""
        self._agenda_backoff_failures += 1
        exponent = min(self._agenda_backoff_failures - 1, 5)
        delay = min(AGENDA_BACKOFF_MAX, AGENDA_BACKOFF_BASE * (2**exponent))
        self._agenda_next = max(self._agenda_next, self._clock() + delay)
        batch_key = tuple((line.entry_id, line.text) for line in batch)
        if self._agenda_batch_key == batch_key:
            self._agenda_batch_failures += 1
        else:
            self._agenda_batch_key = batch_key
            self._agenda_batch_failures = 1
        if self._agenda_batch_failures < AGENDA_MAX_BATCH_FAILURES:
            return False
        self._agenda_batch_key = None
        self._agenda_batch_failures = 0
        return True

    def _processed_ids_for(
        self, lines: list[_Line], already_processed: set[str]
    ) -> list[str]:
        """Return entry ids and completed parent ids to mark processed (lock held)."""
        covered = already_processed | {line.entry_id for line in lines}
        visible_by_parent: dict[str, list[str]] = {}
        for visible in self._agenda_visible_lines_locked():
            parent_id = self._agenda_parent_id(visible.entry_id)
            visible_by_parent.setdefault(parent_id, []).append(visible.entry_id)

        result: list[str] = []
        seen: set[str] = set()
        for line in lines:
            if line.entry_id not in seen:
                seen.add(line.entry_id)
                result.append(line.entry_id)
            parent_id = self._agenda_parent_id(line.entry_id)
            siblings = visible_by_parent.get(parent_id, [line.entry_id])
            if parent_id not in seen and all(eid in covered for eid in siblings):
                seen.add(parent_id)
                result.append(parent_id)
        return result

    def _agenda_job_live(self, fence: tuple) -> bool:
        """Return True only when this agenda job still owns the active session."""
        generation, epoch, job, token = fence
        return (
            epoch == self._session_epoch
            and job == self._job_id
            and self._job_kind == "agenda"
            and token is not None
            and self._agenda_token is token
            and not self._abandoned_current
            and self._abandoned_generation != generation
            and self._valid_generation(generation)
            and _agenda_coverage_enabled()
        )

    def _land_agenda(
        self,
        fence: tuple,
        stores: tuple,
        lines: list[_Line],
        already_processed: set[str],
        *,
        skipped: int,
        parsed: dict[str, list[str]] | None = None,
        item_text_digests: dict[str, str] | None = None,
    ) -> tuple[list[str], set[str]] | None:
        """Write citations and the processed batch if the job still owns the session.

        Fence check and store writes share one scheduler-lock hold, so a detach,
        ``begin()`` or ``end()`` can never interleave between them. Model output
        reaches only the coverage store, never ``agenda.json``.

        Returns:
            ``(processed_ids, cited_entry_ids)``, or None when the result is
            stale, the store is closed, or the agenda document is unreadable.
        """
        agenda_store, coverage_store, _emit = stores
        with self._lock:
            if not self._agenda_job_live(fence) or coverage_store.closed:
                return None
            processed_ids = self._processed_ids_for(lines, already_processed)
            cited: set[str] = set()
            if parsed:
                try:
                    live_items = {item.id: item for item in agenda_store.load().items}
                except (DocumentCorruptError, OSError):
                    return None
                visible = self._agenda_visible_ids_locked()
                by_id = {line.entry_id: line for line in lines}
                rows: dict[str, list[dict[str, object]]] = {}
                for item_id, entry_ids in parsed.items():
                    live_item = live_items.get(item_id)
                    if live_item is None:
                        continue
                    requested_digest = (item_text_digests or {}).get(item_id)
                    if (
                        requested_digest is not None
                        and requested_digest != _agenda_text_digest(live_item.text)
                    ):
                        continue
                    for entry_id in entry_ids:
                        line = by_id.get(entry_id)
                        if line is None or entry_id not in visible:
                            continue
                        cited.add(entry_id)
                        rows.setdefault(item_id, []).append(
                            {
                                "entry_id": entry_id,
                                "elapsed": max(0.0, float(line.elapsed)),
                                "seconds": agenda_coverage.line_seconds(line),
                            }
                        )
                if rows:
                    coverage_store.add_citations(rows)
            horizon = max(max(0.0, float(line.elapsed)) for line in lines)
            coverage_store.mark_processed(
                processed_ids, horizon_elapsed=horizon, skipped=skipped
            )
            return processed_ids, cited

    def _execute_agenda(self, candidate, stores, fence: tuple) -> None:
        """Run one agenda coverage exchange, fence stale results, and persist."""
        items, batch, oversized, already_processed = candidate
        generation, epoch, job, _token = fence
        emit_fn = stores[2]
        with self._lock:
            started = self._clock()
            suspended = self._suspended_now()
        try:
            if oversized:
                landed = self._land_agenda(
                    fence, stores, oversized, already_processed, skipped=len(oversized)
                )
                if landed is None or not batch:
                    return
                already_processed = already_processed | set(landed[0])
            system, prompt, item_map, line_map = agenda_coverage.build_request(
                [(item.id, item.text) for item in items], batch
            )
            item_text_digests = {
                item.id: _agenda_text_digest(item.text) for item in items
            }
            request = Request(
                system=system,
                prompt=prompt,
                schema=agenda_coverage.output_schema(),
                max_tokens=AGENDA_MAX_TOKENS,
                kind="agenda",
            )
            raw, outcome, child = self._exchange(request, generation)
            metadata = getattr(child, "last_completion_metadata", None) or {}
            parsed = (
                agenda_coverage.parse_matches(raw, metadata, item_map, line_map)
                if outcome == "content"
                else None
            )
            if parsed is None:
                with self._lock:
                    if not self._agenda_job_live(fence):
                        return
                    spent = self._record_agenda_failure_locked(batch)
                if spent:
                    self._land_agenda(
                        fence, stores, batch, already_processed, skipped=len(batch)
                    )
                return
            landed = self._land_agenda(
                fence,
                stores,
                batch,
                already_processed,
                skipped=0,
                parsed=parsed,
                item_text_digests=item_text_digests,
            )
            if landed is None:
                return
            with self._lock:
                if not self._agenda_job_live(fence):
                    return
                ended = self._clock()
                active = max(
                    0.0, (ended - started) - (self._suspended_now() - suspended)
                )
                self._agenda_next = ended + max(AGENDA_MIN_INTERVAL, 2.0 * active)
                self._agenda_backoff_failures = 0
                self._agenda_batch_key = None
                self._agenda_batch_failures = 0
                self._agenda_cited_ids |= landed[1]
            self._call_agenda_emit(emit_fn)
        except Exception:
            log.warning("Agenda coverage job failed", exc_info=True)
        finally:
            with self._lock:
                if (
                    epoch == self._session_epoch
                    and job == self._job_id
                    and self._job_kind == "agenda"
                ):
                    self._set_activity(None)
                    self._in_flight = False
                    self._abandoned_current = False
                    self._abandoned_generation = 0
                    self._job_kind = None
