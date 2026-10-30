"""Pure short-reply group selection for roster-mode live detection."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from itertools import pairwise

import numpy as np

REPLY_GAP_SECONDS = 0.15
REPLY_MIN_SECONDS = 0.4
REPLY_MAX_SECONDS = 2.0
REPLY_JOIN = 0.35
REPLY_MARGIN = 0.30
MAX_REPLY_GROUPS = 3


def word_span(word) -> tuple[float, float] | None:
    """Read a finite line-relative span from tuple, mapping, or word object."""
    if isinstance(word, Mapping):
        start, end = word.get("start"), word.get("end")
    elif hasattr(word, "start") and hasattr(word, "end"):
        start, end = word.start, word.end
    else:
        try:
            start, end = word[0], word[1]
        except (IndexError, KeyError, TypeError):
            return None
    if any(isinstance(value, bool) for value in (start, end)):
        return None
    try:
        start, end = float(start), float(end)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(start) or not math.isfinite(end) or start < 0 or end <= start:
        return None
    return start, end


def validated_word_spans(words, duration: float | None = None):
    """Return valid, ordered, non-overlapping word spans or ``None``.

    A split gap must be real: overlapping STT spans cannot define which child
    owns the samples between the words. When supplied, ``duration`` also
    fences every word to the line-relative PCM extent.
    """
    if isinstance(words, (str, bytes)) or not isinstance(words, Sequence) or not words:
        return None
    if duration is not None:
        if isinstance(duration, bool):
            return None
        try:
            duration = float(duration)
        except (TypeError, ValueError, OverflowError):
            return None
        if not math.isfinite(duration) or duration <= 0:
            return None

    spans = [word_span(word) for word in words]
    if any(span is None for span in spans):
        return None
    clean = [span for span in spans if span is not None]
    if any(
        (duration is not None and end > duration)
        or (index > 0 and start < clean[index - 1][1])
        for index, (start, end) in enumerate(clean)
    ):
        return None
    return clean


def candidate_groups(words, duration: float) -> list[tuple[int, int]]:
    """Return up to three 0.4-2.0 s word groups separated by 150 ms gaps.

    Edge groups are considered first. Invalid timing evidence yields no groups,
    leaving the independently computed whole-line detection untouched.
    """
    if isinstance(duration, bool):
        return []
    try:
        duration = float(duration)
    except (TypeError, ValueError, OverflowError):
        return []
    if not math.isfinite(duration) or duration <= 0:
        return []
    clean = validated_word_spans(words, duration)
    if clean is None:
        return []

    bounds = [0]
    for index in range(1, len(clean)):
        if clean[index][0] - clean[index - 1][1] >= REPLY_GAP_SECONDS:
            bounds.append(index)
    bounds.append(len(clean))
    groups = []
    for start, end in pairwise(bounds):
        span = clean[end - 1][1] - clean[start][0]
        if (start, end) != (
            0,
            len(clean),
        ) and REPLY_MIN_SECONDS <= span <= REPLY_MAX_SECONDS:
            groups.append((start, end))
    edges = [group for group in groups if group[0] == 0 or group[1] == len(clean)]
    interior = [group for group in groups if group not in edges]
    return (edges + interior)[:MAX_REPLY_GROUPS]


def _unit(vector) -> np.ndarray | None:
    """Return a finite unit vector for cosine comparison, or None."""
    try:
        value = np.asarray(vector, dtype=np.float64).reshape(-1)
    except (TypeError, ValueError):
        return None
    norm = float(np.linalg.norm(value))
    if not np.isfinite(value).all() or not math.isfinite(norm) or norm == 0:
        return None
    return value / norm


def reply_parts(group_vectors, line_cluster, clusters):
    """Select groups whose best other cluster clears both cosine bars."""
    line_key = getattr(line_cluster, "key", line_cluster)
    line = next((cluster for cluster in clusters if cluster.key == line_key), None)
    if line is None:
        return []
    line_centroid = _unit(line.centroid)
    if line_centroid is None:
        return []
    result = []
    for group, raw_vector in group_vectors.items():
        vector = _unit(raw_vector)
        if vector is None or vector.shape != line_centroid.shape:
            continue
        line_score = float(np.dot(vector, line_centroid))
        best = None
        for cluster in clusters:
            if cluster.key == line_key:
                continue
            centroid = _unit(cluster.centroid)
            if centroid is None or centroid.shape != vector.shape:
                continue
            score = float(np.dot(vector, centroid))
            if best is None or score > best[0]:
                best = score, cluster
        if (
            best is not None
            and best[0] >= REPLY_JOIN
            and best[0] - line_score >= REPLY_MARGIN
        ):
            result.append((group, best[1]))
    return result


def at_words_for(groups, n_words: int) -> list[int]:
    """Return sorted unique interior boundaries isolating each selected group."""
    if isinstance(n_words, bool) or not isinstance(n_words, int) or n_words < 2:
        return []
    boundaries = set()
    for group in groups:
        try:
            start, end = group
        except (TypeError, ValueError):
            return []
        if (
            isinstance(start, bool)
            or isinstance(end, bool)
            or not isinstance(start, int)
            or not isinstance(end, int)
            or not 0 <= start < end <= n_words
        ):
            return []
        if start:
            boundaries.add(start)
        if end < n_words:
            boundaries.add(end)
    return sorted(boundaries)
