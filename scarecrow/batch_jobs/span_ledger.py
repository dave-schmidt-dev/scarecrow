"""Pairs drained audio buffers with the frozen span maps they were drained with.

Batch policy passes numpy buffers through gates that return the very same
object or ``None``. Keeping the map beside the buffer, keyed by identity and
dropped when the buffer is collected, threads exact spans to ``_submit``
without changing any gate or drain signature. A buffer with no entry (a legacy
drain, an evicted key) maps to ``None`` and becomes an explicit unknown map.
"""

from __future__ import annotations

import logging
import threading
import weakref

import numpy as np

from scarecrow.source_span_buffer import FrozenSpanMap, SourceDrain

from .turn_clock import elapsed_only_map, merge_span_maps

log = logging.getLogger(__name__)


class SpanLedger:
    """Identity-keyed, weakly referenced audio -> frozen span map table."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[int, tuple[weakref.ref, FrozenSpanMap]] = {}

    def attach(self, audio: np.ndarray, span_map: FrozenSpanMap) -> None:
        key = id(audio)

        def forget(_ref: weakref.ref, key: int = key) -> None:
            with self._lock:
                entry = self._entries.get(key)
                if entry is not None and entry[0] is _ref:
                    del self._entries[key]

        with self._lock:
            self._entries[key] = (weakref.ref(audio, forget), span_map)

    def of(self, audio: object) -> FrozenSpanMap | None:
        with self._lock:
            entry = self._entries.get(id(audio))
        if entry is None or entry[0]() is not audio:
            return None
        return entry[1]

    def take(self, audio: object) -> FrozenSpanMap | None:
        found = self.of(audio)
        if found is not None:
            with self._lock:
                self._entries.pop(id(audio), None)
        return found

    def unpack(self, result: object):
        """Return the legacy ``(audio, energies)`` pair, registering any map."""
        if isinstance(result, SourceDrain):
            self.attach(result.audio, result.span_map)
            return result.audio, list(result.energies)
        return result

    def concat(self, parts: list[np.ndarray], sample_rate: int) -> np.ndarray:
        """Concatenate buffers and register the honestly merged span map.

        A part without a map contributes an explicit elapsed-only unknown span
        of its own length, so a merged map always covers the merged audio.
        """
        merged = np.concatenate(parts)
        maps = [self.of(p) for p in parts]
        if any(m is not None for m in maps):
            try:
                self.attach(
                    merged,
                    merge_span_maps(
                        *(
                            m
                            if m is not None
                            else elapsed_only_map(len(p), sample_rate)
                            for m, p in zip(maps, parts, strict=True)
                        )
                    ),
                )
            except ValueError:
                # Parts from different recordings/placeholders cannot be
                # stitched; the merged buffer stays an explicit unknown.
                log.debug("span maps not mergeable; merged buffer carries none")
        return merged
