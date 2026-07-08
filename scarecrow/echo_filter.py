"""Bidirectional echo suppression for dual-channel audio.

When not using headphones, the mic picks up speaker output, causing both
channels to transcribe the same remote speech. Since mic and sys drain
at different times through a shared single-threaded executor, either
source may transcribe the overlapping content first. This filter works
bidirectionally — whichever source transcribes first wins, the duplicate
from the other source is suppressed.

Detection strategies:
1. Consecutive-run matching — catches partial echoes where mic and sys
   drain at different times with offset boundaries.
2. Jaccard word-set similarity — catches near-identical full segments.
"""

from __future__ import annotations

import logging
import threading
import time

log = logging.getLogger(__name__)

# Minimum consecutive words found in the other source to flag as echo.
_MIN_CONSECUTIVE_RUN = 8


class EchoFilter:
    """Bidirectional echo suppression between mic and sys transcripts."""

    def __init__(
        self,
        similarity_threshold: float = 0.6,
        window_seconds: float = 35.0,
        min_consecutive_run: int = _MIN_CONSECUTIVE_RUN,
    ) -> None:
        self._threshold = similarity_threshold
        self._window = window_seconds
        self._min_run = min_consecutive_run
        # Each entry: (timestamp, word_set, word_list)
        self._recent_sys: list[tuple[float, set[str], list[str]]] = []
        self._recent_mic: list[tuple[float, set[str], list[str]]] = []
        self._lock = threading.Lock()

    def _prune(
        self, entries: list[tuple[float, set[str], list[str]]], cutoff: float
    ) -> list[tuple[float, set[str], list[str]]]:
        return [(t, ws, wl) for t, ws, wl in entries if t >= cutoff]

    def _record(
        self,
        entries: list[tuple[float, set[str], list[str]]],
        text: str,
    ) -> None:
        words = text.lower().split()
        if not words:
            return
        now = time.monotonic()
        with self._lock:
            entries.append((now, set(words), words))
            cutoff = now - self._window
            entries[:] = self._prune(entries, cutoff)

    def record_sys(self, text: str) -> None:
        """Register a sys transcript for future echo detection."""
        self._record(self._recent_sys, text)

    def record_mic(self, text: str) -> None:
        """Register a mic transcript for future echo detection."""
        self._record(self._recent_mic, text)

    def _is_duplicate(
        self,
        text_words: list[str],
        text_word_set: set[str],
        entries: list[tuple[float, set[str], list[str]]],
        label: str,
    ) -> bool:
        """Check if text duplicates any entry in the given list."""
        now = time.monotonic()
        cutoff = now - self._window
        for ts, other_word_set, other_word_list in entries:
            if ts < cutoff:
                continue
            if not other_word_set:
                continue

            # Strategy 1: longest common contiguous word substring (DP).
            # Uses the ordered word list so scattered individual matches in the
            # other transcript do not count as a run.
            if (
                len(text_words) >= self._min_run
                and len(other_word_list) >= self._min_run
            ):
                max_run = 0
                n = len(other_word_list)
                prev = [0] * (n + 1)
                for tw in text_words:
                    curr = [0] * (n + 1)
                    for j in range(1, n + 1):
                        if tw == other_word_list[j - 1]:
                            curr[j] = prev[j - 1] + 1
                            if curr[j] > max_run:
                                max_run = curr[j]
                    prev = curr
                if max_run >= self._min_run:
                    log.debug(
                        "Echo suppressed %s (run=%d, words=%d, other_words=%d)",
                        label,
                        max_run,
                        len(text_words),
                        len(other_word_list),
                    )
                    return True

            # Strategy 2: Jaccard similarity.
            intersection = text_word_set & other_word_set
            union = text_word_set | other_word_set
            similarity = len(intersection) / len(union) if union else 0.0
            if similarity >= self._threshold:
                log.debug(
                    "Echo suppressed %s (%.0f%% Jaccard, words=%d, other_words=%d)",
                    label,
                    similarity * 100,
                    len(text_word_set),
                    len(other_word_set),
                )
                return True
        return False

    def is_echo(self, mic_text: str) -> bool:
        """Return True if mic_text duplicates recent sys audio."""
        words = mic_text.lower().split()
        if len(words) < 3:
            return False
        with self._lock:
            return self._is_duplicate(words, set(words), self._recent_sys, "mic→sys")

    def is_sys_echo(self, sys_text: str) -> bool:
        """Return True if sys_text duplicates recent mic audio."""
        words = sys_text.lower().split()
        if len(words) < 3:
            return False
        with self._lock:
            return self._is_duplicate(words, set(words), self._recent_mic, "sys→mic")
