"""Live delta adapter: emits bounded deltas only via the canonical projection API.

This module never builds effective fields itself. Every delta is the difference
between two ``project_recording_document`` results, capped in entries and bytes.
"""

from __future__ import annotations

import json

from .recording_document_live import LiveReceipt, LiveRecording, LiveTurn
from .recording_document_projection import projection_delta

MAX_DELTA_ENTRIES = 64
MAX_DELTA_BYTES = 64 * 1024


class LiveTranscriptProjector:
    """Wrap one live recording and publish guarded, bounded projection deltas."""

    def __init__(self, live: LiveRecording) -> None:
        self.live = live
        self._last: dict | None = None

    def _emit(self, receipt: LiveReceipt) -> dict:
        current = self.live.project()
        delta = projection_delta(self._last, current, MAX_DELTA_ENTRIES)
        while len(json.dumps(delta).encode()) > MAX_DELTA_BYTES and delta["changed"]:
            delta["changed"] = delta["changed"][: len(delta["changed"]) // 2]
            delta["truncated"] = True
        # A truncated delta must not advance the base; the consumer resyncs.
        if not delta["truncated"]:
            self._last = current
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
        self._last = self.live.project()
        return self._last
