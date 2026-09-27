"""
Bleed-line classification against the sys-only reference transcript, deduplicated by
fuzzy contiguous-word-run match.
"""

from __future__ import annotations

from .constants import LOG

# Bleed-match thresholds, vendored from the now-deleted transcript-level
# `scarecrow/echo_filter.py` (EchoFilter's similarity_threshold=0.6 /
# _MIN_CONSECUTIVE_RUN=8 defaults) -- see module docstring's bleed matcher
# note.
_BLEED_SIMILARITY_THRESHOLD = 0.6
_BLEED_MIN_CONSECUTIVE_RUN = 8


def _is_duplicate_bleed_match(
    text_words: list[str],
    text_word_set: set[str],
    entries: list[tuple[set[str], list[str]]],
    label: str,
) -> bool:
    """Check if text_words duplicates any (word_set, word_list) entry.

    Standalone copy of the pure matching algorithm from the deleted
    `scarecrow.echo_filter.EchoFilter._is_duplicate` (see module docstring's
    bleed matcher note): longest common contiguous word run (DP), then
    Jaccard word-set similarity.
    """
    for other_word_set, other_word_list in entries:
        if not other_word_set:
            continue

        # Strategy 1: longest common contiguous word substring (DP). Uses
        # the ordered word list so scattered individual matches in the
        # other transcript do not count as a run.
        if (
            len(text_words) >= _BLEED_MIN_CONSECUTIVE_RUN
            and len(other_word_list) >= _BLEED_MIN_CONSECUTIVE_RUN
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
            if max_run >= _BLEED_MIN_CONSECUTIVE_RUN:
                LOG.debug(
                    "bleed match %s (run=%d, words=%d, other_words=%d)",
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
        if similarity >= _BLEED_SIMILARITY_THRESHOLD:
            LOG.debug(
                "bleed match %s (%.0f%% Jaccard, words=%d, other_words=%d)",
                label,
                similarity * 100,
                len(text_word_set),
                len(other_word_set),
            )
            return True
    return False


def _classify_bleed(
    mic_chunks: list[tuple[float, str]],
    sys_chunks: list[tuple[float, str]],
    window_s: float,
) -> tuple[int, int, list[float]]:
    """Classify each mic chunk as bleed (echo of a nearby sys line) or near-end.

    Returns (bleed_count, near_end_count, bleed_start_times_s). Uses
    `_is_duplicate_bleed_match` (see module docstring's bleed matcher note)
    rather than the deleted EchoFilter's is_echo/record_sys, which windowed
    on time.monotonic() and didn't fit offline batch analysis over the
    recording's own elapsed-audio timeline.
    """
    bleed = 0
    near_end = 0
    bleed_starts: list[float] = []
    for mic_t, mic_text in mic_chunks:
        words = mic_text.lower().split()
        if len(words) < 3:
            # Too short to classify confidently -- the deleted EchoFilter's
            # is_echo applied the same >=3-word floor and returned False
            # below it; mirror that here (conservative: counts as near-end).
            near_end += 1
            continue
        nearby_sys_entries = [
            (set(sys_words), sys_words)
            for sys_t, sys_text in sys_chunks
            if abs(sys_t - mic_t) <= window_s
            for sys_words in [sys_text.lower().split()]
        ]
        is_bleed = bool(nearby_sys_entries) and _is_duplicate_bleed_match(
            words, set(words), nearby_sys_entries, "mic→sys"
        )
        if is_bleed:
            bleed += 1
            bleed_starts.append(mic_t)
        else:
            near_end += 1
    return bleed, near_end, bleed_starts
