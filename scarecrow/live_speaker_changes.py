"""Pure helpers for live mid-line speaker change detection.

The detector embeds short overlapping windows (``SPLIT_WINDOW_SECONDS`` at
``SPLIT_HOP_SECONDS``) and asks :func:`change_word_indexes` for the word-gap
indexes where the voice left and right of a window-grid time differs. Every
step here is deterministic and model-free, so the calibration benchmark
(``benchmarks/live_split_calibration.py``) sweeps thresholds through the same
code path the runtime detector uses with the real embedder.

The speech-window helpers (``mono_float``, ``select_speech_window``) are pure
too and live here to keep the detector module focused on orchestration.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence

import numpy as np

from .live_speaker_reply_split import validated_word_spans

SAMPLE_RATE = 16000
FRAME_SECONDS = 0.02
MIN_SPEECH_SECONDS = 1.0
WINDOW_SECONDS = 6.0  # embedding window; the contract minimum is 1.5 s
ABS_NOISE_FLOOR = 1e-3  # frame RMS, about -60 dBFS

SPLIT_WINDOW_SECONDS = 1.5
SPLIT_HOP_SECONDS = 0.75
SPLIT_MIN_SIDE_SECONDS = 1.5
SPLIT_MAX_CHANGES = 3
SPLIT_MAX_WINDOWS = 40
SPLIT_EMBED_BUDGET_SECONDS = 15.0  # ProcessEmbedder's default job timeout

_EPSILON = 1e-9


def unit(vector) -> np.ndarray | None:
    """L2-normalized float64 copy of ``vector``, or ``None`` when degenerate."""
    data = np.asarray(vector, dtype=np.float64).reshape(-1)
    norm = float(np.linalg.norm(data))
    return data / norm if np.isfinite(norm) and norm > 0.0 else None


def mono_float(pcm) -> np.ndarray:
    """Return ``pcm`` as mono float32 in [-1, 1] (integer PCM is rescaled)."""
    data = np.asarray(pcm)
    if data.ndim > 1:
        data = data.mean(axis=1)
    if np.issubdtype(data.dtype, np.integer):
        return (data.astype(np.float32) / float(np.iinfo(data.dtype).max)).ravel()
    return data.astype(np.float32, copy=False).ravel()


def _speech_frames(pcm: np.ndarray, sample_rate: int):
    """``(frame, count, rms, speech)`` per 20 ms frame, ``None`` below one frame."""
    frame = max(1, int(sample_rate * FRAME_SECONDS))
    count = len(pcm) // frame
    if count == 0:
        return None
    frames = pcm[: count * frame].reshape(count, frame).astype(np.float64)
    rms = np.sqrt(np.mean(frames**2, axis=1))
    p10, p95 = np.percentile(rms, [10, 95])
    speech = rms > max(ABS_NOISE_FLOOR, 0.1 * p95, min(1.5 * p10, 0.5 * p95))
    return frame, count, rms, speech


def speech_seconds(pcm: np.ndarray, sample_rate: int) -> float:
    """Seconds of ``pcm`` whose frames clear the speech noise floor."""
    found = _speech_frames(pcm, sample_rate)
    return 0.0 if found is None else float(found[3].sum()) * found[0] / sample_rate


def select_speech_window(pcm: np.ndarray, sample_rate: int) -> np.ndarray | None:
    """Return the highest-energy contiguous window, or ``None`` below 1 s speech.

    Frames whose RMS clears a noise floor count as speech. The window is
    :data:`WINDOW_SECONDS` long (always at least 1.5 s); a shorter buffer is
    used whole.
    """
    found = _speech_frames(pcm, sample_rate)
    if found is None:
        return None
    frame, count, rms, speech = found
    if speech.sum() * frame / sample_rate < MIN_SPEECH_SECONDS:
        return None
    width = round(WINDOW_SECONDS / FRAME_SECONDS)
    if count <= width:
        return pcm[: count * frame]
    energy = np.concatenate(([0.0], np.cumsum(np.where(speech, rms**2, 0.0))))
    start = int(np.argmax(energy[width:] - energy[:-width]))
    return pcm[start * frame : (start + width) * frame]


def _named_new_speakers(ops) -> dict[object, object]:
    """``label`` op id -> ``assign`` op id for a voice named from one line.

    The runtime writes that command as an ``assign`` introducing a fresh id and
    the ``label`` of that id in one write with the same ``ts``, so the label
    directly follows the assign and shares its timestamp. Undoing the assign
    undoes the name with it: a named speaker with no line would otherwise stay
    listed. A rename sent as its own command right after an unnamed new speaker
    has its own ``ts`` and survives that undo; an op without ``ts`` never pairs.
    """
    from .live_speaker_roster import referenced_ids

    bundled: dict[object, object] = {}
    seen = {"ls:mic", "ls:sys"}  # source defaults are never introduced
    fresh = None
    for op in ops:
        op_id, speaker = op.get("op_id"), op.get("speaker_id")
        if (
            op.get("op") == "label"
            and op_id
            and fresh
            and fresh.get("speaker_id") == speaker
            and op.get("ts") is not None
            and op.get("ts") == fresh.get("ts")
        ):
            bundled[op_id] = fresh.get("op_id")
        fresh = op if op.get("op") == "assign" and speaker not in seen else None
        seen.update(referenced_ids(op))
    return bundled


def _undo_effective(ops):
    undone = set()
    for op in reversed(ops):
        if op.get("op") == "undo" and op.get("op_id") not in undone:
            undone.add(op.get("target_op_id"))
    named = _named_new_speakers(ops)
    return [
        o
        for o in ops
        if o.get("op") != "undo"
        and o.get("op_id") not in undone
        and named.get(o.get("op_id")) not in undone
    ]


def _merge_edges(ops):
    redirects, known, accepted = {}, {"ls:mic", "ls:sys"}, []

    def canon(sid):
        while sid in redirects:
            sid = redirects[sid]
        return sid

    for op in ops:
        if op.get("op") in {"detect", "assign", "label"}:
            known.add(str(op.get("speaker_id", "")))
        elif op.get("op") == "merge":
            source, target = (
                str(op.get("from_speaker_id", "")),
                str(op.get("into_speaker_id", "")),
            )
            if (
                source not in known
                or target not in known
                or source == target
                or canon(source) != source
                or canon(target) != target
            ):
                continue
            redirects[source] = target
        accepted.append(op)
    return accepted, canon


def active_ops(ops: Sequence[Mapping[str, object]]) -> list[Mapping[str, object]]:
    """Resolve chronological admission and undo, including undo-of-undo.

    A bad old edge never becomes valid merely because its predecessor is later
    undone; an undo cannot reach a future journal position.
    """
    seen, admitted = set(), []
    for op in ops:
        kind = op.get("op")
        if kind == "undo" and op.get("target_op_id") not in seen:
            continue
        if kind == "merge":
            current, _ = _merge_edges(_undo_effective(admitted))
            extended, _ = _merge_edges([*current, op])
            if len(extended) == len(current):
                seen.add(op.get("op_id"))
                continue
        admitted.append(op)
        seen.add(op.get("op_id"))
    return _merge_edges(_undo_effective(admitted))[0]


def reconciled_ops(ops: Sequence[Mapping[str, object]]) -> list[Mapping[str, object]]:
    """Shared effective operations for folds and name consumers."""
    return active_ops(ops)


def canonicalizer(ops: Sequence[Mapping[str, object]]) -> Callable[[str], str]:
    """Resolve the same chronological merge edges used by the reconciliation fold."""
    return _merge_edges(active_ops(ops))[1]


def _mean_unit(vectors: Sequence[np.ndarray]) -> np.ndarray | None:
    try:
        means = [np.asarray(vector, dtype=np.float64).reshape(-1) for vector in vectors]
        if not means or any(not np.isfinite(vector).all() for vector in means):
            return None
        if len({vector.size for vector in means}) != 1:
            return None
        return unit(np.mean(means, axis=0))
    except (TypeError, ValueError, OverflowError):
        return None


def _side_similarity(
    time: float,
    starts: Sequence[float],
    vectors: Sequence[np.ndarray],
    window_seconds: float,
) -> float | None:
    """Cosine between non-overlapping left and right window means."""
    left = [
        vector
        for start, vector in zip(starts, vectors, strict=True)
        if start + window_seconds <= time + _EPSILON
    ]
    right = [
        vector
        for start, vector in zip(starts, vectors, strict=True)
        if start >= time - _EPSILON
    ]
    if not left or not right:
        return None
    left_unit, right_unit = _mean_unit(left), _mean_unit(right)
    if left_unit is None or right_unit is None or left_unit.shape != right_unit.shape:
        return None
    return float(np.dot(left_unit, right_unit))


def find_change_times(
    window_vectors: Sequence[np.ndarray],
    duration: float,
    *,
    similarity: float,
    window_seconds: float = SPLIT_WINDOW_SECONDS,
    hop_seconds: float = SPLIT_HOP_SECONDS,
    min_side_seconds: float = SPLIT_MIN_SIDE_SECONDS,
    max_changes: int = SPLIT_MAX_CHANGES,
) -> list[float]:
    """Find up to three speaker changes and refine them with local evidence.

    The global search still finds changes obscured by one mixed probe window.
    Nearby-window comparisons refine its coarse grid point and add transitions
    missed by the global averages. Both paths reuse the same embedding pass.
    """
    numeric = (duration, similarity, window_seconds, hop_seconds, min_side_seconds)
    if (
        len(window_vectors) < 2
        or any(not math.isfinite(value) for value in numeric)
        or duration < 2.0 * min_side_seconds
        or window_seconds <= 0
        or hop_seconds <= 0
        or min_side_seconds <= 0
        or max_changes <= 0
    ):
        return []

    try:
        vectors = [
            np.asarray(vector, dtype=np.float64).reshape(-1)
            for vector in window_vectors
        ]
    except (TypeError, ValueError, OverflowError):
        return []
    if (
        any(vector.size == 0 or not np.isfinite(vector).all() for vector in vectors)
        or len({vector.size for vector in vectors}) != 1
        or any(
            not math.isfinite(float(np.linalg.norm(vector)))
            or float(np.linalg.norm(vector)) <= 0.0
            for vector in vectors
        )
    ):
        return []

    starts = [index * hop_seconds for index in range(len(vectors))]
    coarse: list[tuple[float, float]] = []

    def search(low: float, high: float) -> None:
        if len(coarse) >= max_changes:
            return
        first = math.ceil((low + min_side_seconds) / hop_seconds - _EPSILON)
        last = math.floor((high - min_side_seconds) / hop_seconds + _EPSILON)
        best_time, best_similarity = None, None
        for index in range(max(0, first), min(len(vectors) - 1, last) + 1):
            time = index * hop_seconds
            if not low < time < high:
                continue
            score = _side_similarity(time, starts, vectors, window_seconds)
            if score is None or score >= similarity:
                continue
            if (
                best_similarity is None
                or score < best_similarity - _EPSILON
                or (abs(score - best_similarity) <= _EPSILON and time < best_time)
            ):
                best_time, best_similarity = time, score
        if best_time is None:
            return
        coarse.append((best_time, best_similarity))
        search(low, best_time)
        search(best_time, high)

    search(0.0, duration)

    local_candidates: list[tuple[int, float, float]] = []
    edge_candidates: list[float] = []
    for index in range(len(vectors) - 1):
        left = _mean_unit(vectors[max(0, index - 1) : index + 1])
        right = _mean_unit(vectors[index + 1 : min(len(vectors), index + 3)])
        if left is None or right is None or left.shape != right.shape:
            continue
        score = float(np.dot(left, right))
        if not math.isfinite(score) or score >= similarity:
            continue
        midpoint = (index + 0.5) * hop_seconds + window_seconds / 2.0
        if not min_side_seconds <= midpoint <= duration - min_side_seconds:
            edge_candidates.append(midpoint)
            continue
        local_candidates.append((index, midpoint, score))

    groups: list[list[tuple[int, float, float]]] = []
    for candidate in local_candidates:
        if groups and candidate[0] == groups[-1][-1][0] + 1:
            groups[-1].append(candidate)
        else:
            groups.append([candidate])

    local = [
        (
            sum(item[1] for item in group) / len(group),
            sum(item[2] for item in group) / len(group),
        )
        for group in groups
    ]
    candidates = []
    used_local = set()
    for time, score in coarse:
        if duration > 2.0 * min_side_seconds and any(
            abs(time - edge_time) <= hop_seconds / 2.0 + _EPSILON
            for edge_time in edge_candidates
        ):
            continue
        match = min(
            (
                (abs(time - local_time), index, local_time, local_score)
                for index, (local_time, local_score) in enumerate(local)
            ),
            default=None,
        )
        if match is not None and match[0] <= hop_seconds / 2.0 + _EPSILON:
            _, index, local_time, local_score = match
            used_local.add(index)
            candidates.append((local_time, local_score, 0))
        else:
            candidates.append((time, score, 1))
    candidates.extend(
        (time, score, 0)
        for index, (time, score) in enumerate(local)
        if index not in used_local
    )

    selected: list[float] = []
    for time, _score, _source in sorted(
        candidates, key=lambda item: (item[1], item[2], item[0])
    ):
        if any(abs(time - prior) < min_side_seconds - _EPSILON for prior in selected):
            continue
        selected.append(time)
        if len(selected) == max_changes:
            break
    return sorted(selected)


def snap_to_word_gaps(times: Sequence[float], words: Sequence[Sequence]) -> list[int]:
    """Word-gap indexes nearest each time, deduped and ascending.

    Gap ``k`` sits between ``words[k - 1]`` and ``words[k]``; only indexes
    with at least one word on each side (``1 .. len(words) - 1``) are kept,
    so snapping can never leave a sub-entry with zero words.
    """
    clean = validated_word_spans(words)
    if clean is None or len(clean) < 2:
        return []
    midpoints = [
        (clean[index - 1][1] + clean[index][0]) / 2.0 for index in range(1, len(clean))
    ]
    gaps: set[int] = set()
    for time in times:
        distances = [abs(midpoint - time) for midpoint in midpoints]
        gaps.add(distances.index(min(distances)) + 1)
    return sorted(gaps)


def change_word_indexes(
    window_vectors: Sequence[np.ndarray],
    words: Sequence[Sequence],
    duration: float,
    *,
    similarity: float,
    window_seconds: float = SPLIT_WINDOW_SECONDS,
    hop_seconds: float = SPLIT_HOP_SECONDS,
    min_side_seconds: float = SPLIT_MIN_SIDE_SECONDS,
    max_changes: int = SPLIT_MAX_CHANGES,
) -> list[int]:
    """Word-gap indexes of detected speaker changes; ``[]`` when the line is flat."""
    clean = validated_word_spans(words, duration)
    if clean is None or len(clean) < 2:
        return []
    times = find_change_times(
        window_vectors,
        duration,
        similarity=similarity,
        window_seconds=window_seconds,
        hop_seconds=hop_seconds,
        min_side_seconds=min_side_seconds,
        max_changes=max_changes,
    )
    return snap_to_word_gaps(times, clean)
