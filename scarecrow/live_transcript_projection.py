"""Canonical effective transcript and split identities shared with native rules."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import pairwise

from scarecrow.live_speaker_labels import fold
from scarecrow.live_summary_sections import _Line


class ProjectionDeferredError(RuntimeError):
    """A conflicted/incomplete human document cannot be summarized safely."""


@dataclass(frozen=True)
class Projection:
    lines: tuple[_Line, ...]
    speakers: dict[str, str]
    parents: dict[str, str]


def finite_elapsed(value) -> float:
    if isinstance(value, bool) or not isinstance(value, (float, int)):
        return 0.0
    return float(value) if math.isfinite(value) and value >= 0 else 0.0


def span_duration(words: Sequence) -> float:
    """Return spoken duration from word spans (last end minus first start), or 0.0."""
    if not words:
        return 0.0
    try:
        raw_start = words[0][0]
        raw_end = words[-1][1]
    except (IndexError, KeyError, TypeError):
        return 0.0
    if (
        isinstance(raw_start, bool)
        or isinstance(raw_end, bool)
        or not isinstance(raw_start, (int, float))
        or not isinstance(raw_end, (int, float))
    ):
        return 0.0
    start = float(raw_start)
    end = float(raw_end)
    if (
        not math.isfinite(start)
        or not math.isfinite(end)
        or start < 0.0
        or end < 0.0
        or end < start
    ):
        return 0.0
    return end - start


def project_document(
    document, ops: Sequence, *, session_dir=None, source_default_names=None
) -> Projection:
    """Project corrected text, deletion and valid word splits exactly once.

    Corrected entries with no retained word timings deliberately fall back to
    their whole corrected text, just as the native effective mirror does.
    """
    if document.has_conflict or not getattr(
        document, "correction_state_available", True
    ):
        raise ProjectionDeferredError("effective document is unavailable")
    entries = document.entries
    by_id = {entry.entry_id: entry for entry in entries}

    def valid_split(op):
        if op.get("op") != "split":
            return True
        entry = by_id.get(str(op.get("entry_id")))
        words = entry.words if entry else None
        indexes = op.get("at_words")
        return (
            bool(words)
            and isinstance(indexes, (list, tuple))
            and bool(indexes)
            and all(
                isinstance(i, int) and not isinstance(i, bool) and 0 < i < len(words)
                for i in indexes
            )
            and all(a < b for a, b in pairwise(indexes))
        )

    effective_ops = [op for op in ops if valid_split(op)]
    if source_default_names is None and session_dir is not None:
        from scarecrow.mic_speaker_defaults import (
            read_session_mic_speaker_default_identity,
        )

        identity = read_session_mic_speaker_default_identity(session_dir)
        if identity:
            source_default_names = {"mic": identity}
    state = fold(
        effective_ops,
        [(entry.entry_id, entry.source) for entry in entries],
        source_default_names=source_default_names,
    )
    lines, speakers, parents = [], {}, {}
    hidden = frozenset(state.excluded)  # lines the owner removed; undo restores
    for entry in entries:
        if (
            entry.entry_type != "transcript"
            or entry.is_deleted
            or entry.entry_id in hidden
            or not entry.text.strip()
        ):
            continue
        words = entry.words or ()
        boundaries = state.splits.get(entry.entry_id, ())
        valid = (
            bool(words)
            and bool(boundaries)
            and all(
                isinstance(i, int) and not isinstance(i, bool) and 0 < i < len(words)
                for i in boundaries
            )
            and all(a < b for a, b in pairwise(boundaries))
        )
        if valid:
            offsets = (0, *boundaries, len(words))
            for index, (start, end) in enumerate(pairwise(offsets)):
                segment = words[start:end]
                identity = f"{entry.entry_id}~{index + 1}"
                text = " ".join(word[2] for word in segment)
                if text.strip() and identity not in hidden:
                    lines.append(
                        _Line(
                            identity,
                            entry.source,
                            text,
                            finite_elapsed(entry.elapsed)
                            + finite_elapsed(segment[0][0]),
                            duration=span_duration(segment),
                        )
                    )
                    speakers[identity] = state.assignments.get(identity, "unknown")
                    parents[identity] = entry.entry_id
        else:
            lines.append(
                _Line(
                    entry.entry_id,
                    entry.source,
                    entry.text,
                    finite_elapsed(entry.elapsed),
                    duration=span_duration(words),
                )
            )
            # Fold removes the parent on a split even when words became invalid.
            speakers[entry.entry_id] = state.assignments.get(
                entry.entry_id, state.assignments.get(f"{entry.entry_id}~1", "unknown")
            )
            parents[entry.entry_id] = entry.entry_id
    return Projection(tuple(lines), speakers, parents)
