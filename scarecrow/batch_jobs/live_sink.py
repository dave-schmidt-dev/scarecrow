"""Feeds completed batch turns, with their frozen span maps, to a LivePublisher.

The sink exists only when a publisher is injected; without one the batch
coordinator's ``on_turn`` binding stays ``None`` and the TUI path is unchanged.
"""

from __future__ import annotations

import threading
import time
from typing import TYPE_CHECKING

from scarecrow.recording_document_live import LiveRecording, LiveTurn

from .turn_clock import BatchTurn

if TYPE_CHECKING:
    from scarecrow.native_runtime.live_publication import LivePublisher


class LiveTurnSink:
    """Single-writer adapter: one guarded ``LivePublisher.append`` per turn."""

    def __init__(self, publisher: LivePublisher, live: LiveRecording) -> None:
        self._publisher, self._live = publisher, live
        self._lock = threading.Lock()
        self._seq = 0

    def __call__(self, turn: BatchTurn) -> dict:
        """Append ``turn`` at the accepted prefix; returns the publish result."""
        with self._lock:
            live = self._live
            self._seq += 1
            event = {
                "type": "transcript",
                "elapsed": turn.elapsed,
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "text": turn.text,
                "source": turn.source,
            }
            span_map = None if turn.span_map is None else turn.span_map.to_dict()
            return self._publisher.append(
                live.recording_id,
                LiveTurn(f"turn-{self._seq}", event, span_map=span_map),
                generation=live.generation,
                expected_count=live.count,
                expected_prefix_digest=live.prefix_digest,
            )
