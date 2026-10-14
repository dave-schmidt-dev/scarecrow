"""Atomic closed-roster publication for live mid-line speaker changes."""

from __future__ import annotations

import math
from collections.abc import Sequence
from copy import deepcopy
from itertools import pairwise

from .live_speaker_changes import active_ops, select_speech_window, unit
from .live_speaker_labels import append_ops, fold, journal_transaction, read_ops
from .live_speaker_reply_split import word_span
from .live_speaker_roster import active_members
from .live_speaker_roster_detection import (
    ROSTER_CHANGE,
    ROSTER_JOIN,
    VECTOR_CACHE_SIZE,
    RosterState,
    hidden_entries,
    is_removed,
    is_short,
    plan_roster_detect,
    publish_roster_state,
)
from .live_speaker_split import sub_entry_ids, validate_at_words


def _word_spans(
    words, duration: float, at_words
) -> tuple[list[tuple[float, float]], list[int]] | None:
    """Reject malformed split geometry before embedding or journal admission."""
    if isinstance(words, (str, bytes)) or not isinstance(words, Sequence):
        return None
    try:
        boundaries = validate_at_words(at_words)
    except ValueError:
        return None
    if not words or boundaries[-1] >= len(words):
        return None
    spans = [word_span(word) for word in words]
    if any(span is None for span in spans):
        return None
    clean = [span for span in spans if span is not None]
    if any(
        end > duration or (index and start < clean[index - 1][0])
        for index, (start, end) in enumerate(clean)
    ):
        return None
    return clean, boundaries


def _parent_is_splittable(ops, entries, entry_id: str) -> bool:
    """Respect current split, exclude, and human-rejoin decisions."""
    active = active_ops(ops)
    state = fold(ops, entries)
    return (
        entry_id not in state.splits
        and entry_id not in state.human_entries
        and not is_removed(hidden_entries(active), entry_id)
        and not any(
            op.get("op") == "unsplit" and op.get("entry_id") == entry_id
            for op in active
        )
    )


def _embed_children(detector, session, audio, rate, words, spans, boundaries, embedder):
    """Embed each bounded segment before opening the journal transaction."""
    duration = len(audio) / rate
    bounds = [0, *boundaries, len(words)]
    result = []
    for start, end in pairwise(bounds):
        if not detector._current(session):
            return None
        begin = max(0.0, spans[start][0])
        finish = min(duration, spans[end - 1][1])
        pcm = audio[int(begin * rate) : int(finish * rate)]
        segment_words = words[start:end]
        if finish <= begin or is_short(segment_words, pcm, rate):
            return None
        window = select_speech_window(pcm, rate)
        if window is None or not detector._current(session):
            return None
        vector = unit(embedder.embed(window, rate))
        with detector._lock:
            detector.embeddings += 1
        if vector is None or not detector._current(session):
            return None
        result.append((segment_words, pcm, vector))
    return result


def emit_roster_midline_split(
    detector,
    session,
    entry_id: str,
    source: str,
    audio,
    rate: int,
    words,
    at_words,
    embedder,
) -> bool:
    """Atomically split a roster line and classify every child in the roster.

    Child vectors are precomputed with cancellation checks. Journal admission
    then re-reads the current roster and human/source fences; staged cluster
    state is published only after split and child operations commit together.
    """
    if not detector._current(session) or rate <= 0:
        return False
    duration = len(audio) / rate
    if not math.isfinite(duration) or duration <= 0:
        return False
    geometry = _word_spans(words, duration, at_words)
    if geometry is None:
        return False
    spans, boundaries = geometry
    entries = list(session.entry_sources.items())
    if dict(entries).get(entry_id) != source:
        return False

    # Avoid spent child embeddings for an already corrected/removed line. This
    # is only a preflight; the same fences are checked under the write lock.
    preflight = read_ops(session.session_dir)[0]
    if not active_members(active_ops(preflight)) or not _parent_is_splittable(
        preflight, entries, entry_id
    ):
        return False
    children = _embed_children(
        detector, session, audio, rate, words, spans, boundaries, embedder
    )
    if children is None or not detector._current(session):
        return False

    staged_state = (
        deepcopy(session.roster)
        if session.roster is not None
        else RosterState(ROSTER_JOIN, ROSTER_CHANGE)
    )
    child_ids = sub_entry_ids(entry_id, boundaries)
    staged_ops: list[dict[str, object]] = [
        {"op": "split", "entry_id": entry_id, "at_words": boundaries}
    ]
    owners: list[str] = []
    library = detector._usable_library(session)

    with journal_transaction(session.session_dir) as tx:
        ops = read_ops(session.session_dir)[0]
        active = active_ops(ops)
        if (
            not detector._current(session)
            or not active_members(active)
            or dict(session.entry_sources).get(entry_id) != source
            or not _parent_is_splittable(ops, entries, entry_id)
        ):
            return False

        planning_ops = [*ops, *staged_ops]
        for child_id, (segment_words, pcm, vector) in zip(
            child_ids, children, strict=True
        ):
            handled, operations = plan_roster_detect(
                staged_state,
                planning_ops,
                entries,
                child_id,
                source,
                vector,
                short=is_short(segment_words, pcm, rate),
                library=library,
            )
            detection = next(
                (op for op in reversed(operations) if op.get("op") == "detect"),
                None,
            )
            if not handled or detection is None:
                return False
            owners.append(str(detection["speaker_id"]))
            staged_ops.extend(operations)
            planning_ops.extend(operations)

        # A statistical boundary that the closed roster maps to one owner is
        # not a useful rendered split; keep the parent line intact instead.
        if not owners or all(owner == owners[0] for owner in owners[1:]):
            return False
        if not detector._current(session):
            return False
        try:
            written = append_ops(
                session.session_dir, staged_ops, entries=entries, transaction=tx
            )
        except ValueError:
            return False
        if len(written) != len(staged_ops):
            return False
        if session.roster is None:
            session.roster = staged_state
        else:
            publish_roster_state(session.roster, staged_state)
        session.roster.vectors.pop(entry_id, None)
        while len(session.roster.vectors) > VECTOR_CACHE_SIZE:
            session.roster.vectors.popitem(last=False)
        session.job_ids = child_ids
        session.covered.discard(entry_id)
        session.covered.update(child_ids)
    return True
