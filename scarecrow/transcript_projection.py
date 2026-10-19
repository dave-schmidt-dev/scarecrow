"""Live delta adapter: emits bounded deltas only via the canonical projection API.

This module never builds effective fields itself. Every delta is the difference
between two canonical projections, capped in entries and bytes. Per event it
reads the live recording's incremental projection index, so it compares only
the entries that changed since the published base; after the index rebuilds
it compares every entry, exactly like ``projection_delta``.
"""

from __future__ import annotations

import json
import logging

from .recording_document_live import LiveReceipt, LiveRecording, LiveTurn

log = logging.getLogger(__name__)

MAX_DELTA_ENTRIES = 64
MAX_DELTA_BYTES = 64 * 1024


class LiveTranscriptProjector:
    """Wrap one live recording and publish guarded, bounded projection deltas."""

    def __init__(self, live: LiveRecording) -> None:
        self.live = live
        # The consumer's accepted base: entry values and projection digest.
        self._base: dict[str, dict] = {}
        self._base_digest: str | None = None
        # Ids that may differ from the base; None means every entry.
        self._pending: set[str] | None = None

    def _delta(self) -> dict:
        """``projection_delta(base, current)`` from the index's changed ids."""
        index = self.live.projection_index()
        changed_ids, rebuilt = index.drain()
        if rebuilt:
            self._pending = None
        elif self._pending is not None:
            self._pending |= changed_ids
        if self._pending is None:
            ids = index.entry_ids()
            removed = sorted(self._base.keys() - set(ids))
        else:
            ids, removed = sorted(self._pending, key=index.position), []
        changed = [index.value(k) for k in ids if self._base.get(k) != index.value(k)]
        return {
            "recording_id": self.live.recording_id,
            "base_projection_digest": self._base_digest,
            "projection_digest": index.projection_digest(),
            "revision": index.revision,
            "changed": changed[:MAX_DELTA_ENTRIES],
            "removed": removed[:MAX_DELTA_ENTRIES],
            "truncated": len(changed) > MAX_DELTA_ENTRIES
            or len(removed) > MAX_DELTA_ENTRIES,
        }

    def _advance(self) -> None:
        """Make the current projection the published base."""
        index = self.live.projection_index()
        if self._pending is None:
            self._base = {k: index.value(k) for k in index.entry_ids()}
        else:
            self._base.update((k, index.value(k)) for k in self._pending)
        self._base_digest = index.projection_digest()
        self._pending = set()

    def _emit(self, receipt: LiveReceipt) -> dict:
        delta = self._delta()
        while len(json.dumps(delta).encode()) > MAX_DELTA_BYTES and delta["changed"]:
            delta["changed"] = delta["changed"][: len(delta["changed"]) // 2]
            delta["truncated"] = True
        # A truncated delta must not advance the base; the consumer resyncs.
        if not delta["truncated"]:
            self._advance()
        delta.update(
            status=receipt.status,
            generation=self.live.generation,
            count=receipt.count,
            prefix_digest=receipt.prefix_digest,
            suppressed=list(receipt.suppressed),
        )
        return delta

    def append(self, turn: LiveTurn, **guards) -> dict:
        """Append a turn and return its bounded delta (empty when duplicate)."""
        return self._emit(self.live.append_turn(turn, **guards))

    def update(self, turn_id: str, fields: dict, *, generation: int) -> dict:
        """Apply a machine update and return the resulting effective delta."""
        return self._emit(
            self.live.machine_update(turn_id, fields, generation=generation)
        )

    def resync(self) -> dict:
        """Full canonical projection after truncation, recovery or generation bump."""
        projection = self.live.project()
        index = self.live.projection_index()
        if index.projection_digest() != projection["projection_digest"]:
            log.warning("Live projection index disagreed with a resync; rebuilt")
            self.live.drop_projection_index()
            index = self.live.projection_index()
        index.drain()
        self._pending = None
        self._advance()
        return projection
