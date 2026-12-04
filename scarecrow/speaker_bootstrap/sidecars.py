"""Diarization/embeddings sidecar loading and per-cluster sample extraction."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from pathlib import Path
from typing import Any, NamedTuple

import numpy as np

from scarecrow.session_layout import diarization_path, embeddings_path
from scarecrow.transcript_words import WordSpan, normalize_words

from .discovery import log

# ---------------------------------------------------------------------------
# Label session — sidecar loading helpers
# ---------------------------------------------------------------------------


def _load_diar_sidecar(session_dir: Path, channel: str, seg: int) -> dict | None:
    """Load a diarization sidecar for *channel*/*seg*. Return None on error.

    Args:
        session_dir: Session directory.
        channel: Channel name (``"sys"`` or ``"mic"``).
        seg: Segment number (1-based).

    Returns:
        Parsed sidecar dict, or ``None`` if missing / malformed.
    """
    path = diarization_path(session_dir, channel, seg)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log.debug("Could not read diarization sidecar %s: %s", path, exc)
        return None


def _load_emb_sidecar(session_dir: Path, channel: str, seg: int) -> dict | None:
    """Load an embeddings sidecar for *channel*/*seg*. Return None on error.

    Args:
        session_dir: Session directory.
        channel: Channel name.
        seg: Segment number (1-based).

    Returns:
        Parsed sidecar dict, or ``None`` if missing / malformed.
    """
    path = embeddings_path(session_dir, channel, seg)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log.debug("Could not read embeddings sidecar %s: %s", path, exc)
        return None


def _longest_occurrence_duration(occurrence: object) -> float | None:
    """Return raw seconds for one positive finite occurrence, or ``None``."""
    if not isinstance(occurrence, (tuple, list)) or len(occurrence) != 2:
        return None
    start, end = occurrence
    if any(type(value) not in {int, float} for value in (start, end)):
        return None
    duration_s = float(end) - float(start)
    if not math.isfinite(duration_s) or duration_s <= 0:
        return None
    return duration_s


# ---------------------------------------------------------------------------
# Label session — per-(segment, cluster) sample extraction (CR-1)
# ---------------------------------------------------------------------------

_WORD_RUN_TOLERANCE_S = 0.25
_FLOAT_EPS = 1e-9


class _SampleCandidate(NamedTuple):
    """One attributed transcript excerpt candidate for a cluster."""

    word_count: int
    text: str
    event_index: int
    start: float
    end: float
    word_start_s: float | None = None
    word_end_s: float | None = None


def _valid_event_words(raw: object) -> tuple[WordSpan, ...] | None:
    """Validate and normalize event-relative word spans, or return ``None``.

    Args:
        raw: Raw ``event.get("words")`` payload.

    Returns:
        Tuple of cleaned :class:`~scarecrow.transcript_words.WordSpan` items
        with non-negative, finite, monotonic start times, or ``None`` if absent
        or invalid.
    """
    if not isinstance(raw, (list, tuple)):
        return None
    for item in raw:
        if isinstance(item, Mapping):
            if type(item.get("start")) not in (int, float) or type(
                item.get("end")
            ) not in (int, float):
                return None
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            if type(item[0]) not in (int, float) or type(item[1]) not in (
                int,
                float,
            ):
                return None
        else:
            return None

    spans = normalize_words(raw)
    if not spans:
        return None

    cleaned: list[WordSpan] = []
    prev_start = 0.0
    for span in spans:
        word_text = span.text.strip()
        if (
            not word_text
            or not math.isfinite(span.start)
            or not math.isfinite(span.end)
            or span.start < prev_start
            or span.end < span.start
        ):
            return None
        prev_start = span.start
        cleaned.append(WordSpan(span.start, span.end, word_text))
    return tuple(cleaned)


def _match_word_run(
    word_start: float,
    word_end: float,
    sorted_labels: list[str],
    cluster_runs: dict[str, list[tuple[float, float]]],
) -> tuple[str, int, float, float] | None:
    """Assign one word span to the best matching diarization run.

    Args:
        word_start: Word start time in segment audio coordinates (seconds).
        word_end: Word end time in segment audio coordinates (seconds).
        sorted_labels: Deterministically sorted cluster labels in the segment.
        cluster_runs: Mapping from cluster label to ``(start, end)`` runs.

    Returns:
        ``(label, run_idx, run_start, run_end)`` for the winning run, or
        ``None`` when no run contains the word midpoint within tolerance.
    """
    midpoint = (word_start + word_end) / 2.0
    candidates: list[tuple[float, str, int, float, float]] = []
    for lbl in sorted_labels:
        for run_idx, (s, e) in enumerate(cluster_runs[lbl]):
            if (
                s - midpoint <= _WORD_RUN_TOLERANCE_S + _FLOAT_EPS
                and midpoint - e <= _WORD_RUN_TOLERANCE_S + _FLOAT_EPS
            ):
                overlap = round(max(0.0, min(word_end, e) - max(word_start, s)), 9)
                candidates.append((overlap, lbl, run_idx, s, e))
    if not candidates:
        return None
    _, best_lbl, best_idx, best_s, best_e = min(
        candidates, key=lambda c: (-c[0], c[1], c[3], c[4], c[2])
    )
    return best_lbl, best_idx, best_s, best_e


def _extract_word_excerpts(
    words: tuple[WordSpan, ...],
    base_pos: float,
    event_index: int,
    sorted_labels: list[str],
    cluster_runs: dict[str, list[tuple[float, float]]],
) -> dict[str, list[_SampleCandidate]]:
    """Group consecutive same-run attributed words of one event into excerpts.

    Args:
        words: Validated event-relative word spans.
        base_pos: Event start in segment audio coordinates (``elapsed - offset``).
        event_index: Index of the event in the session event list.
        sorted_labels: Deterministically sorted cluster labels in the segment.
        cluster_runs: Mapping from cluster label to ``(start, end)`` runs.

    Returns:
        Mapping from cluster label to extracted :class:`_SampleCandidate` items.
    """
    excerpts_by_cluster: dict[str, list[_SampleCandidate]] = {}
    current_key: tuple[str, int, float, float] | None = None
    group: list[WordSpan] = []

    def _flush() -> None:
        if current_key is None or not group:
            return
        lbl, _, s, e = current_key
        excerpts_by_cluster.setdefault(lbl, []).append(
            _SampleCandidate(
                word_count=len(group),
                text=" ".join(w.text for w in group),
                event_index=event_index,
                start=s,
                end=e,
                word_start_s=group[0].start,
                word_end_s=group[-1].end,
            )
        )

    for word in words:
        matched = _match_word_run(
            base_pos + word.start,
            base_pos + word.end,
            sorted_labels,
            cluster_runs,
        )
        if matched is None:
            _flush()
            current_key = None
            group = []
            continue
        if matched != current_key:
            _flush()
            current_key = matched
            group = [word]
        else:
            group.append(word)
    _flush()
    return excerpts_by_cluster


def _extract_segment_cluster_samples(
    session_dir: Path,
    n_segments: int,
    events: list[dict],
) -> dict[int, dict[str, dict[str, Any]]]:
    """Build per-(segment, cluster) sample info WITHOUT aggregating across segs.

    For each segment, reads that segment's diarization sidecar only.  Returns
    a nested dict keyed by (segment_number, cluster_label) with speaking
    duration, up to 2 transcript sample texts, the matching ``sample_events``
    metadata, and the longest-occurrence time span (for snippet playback and
    embedding lookup).

    When a transcript event carries valid event-relative ``words``, each word
    is attributed by its segment audio midpoint ``(elapsed - offset) + mid``
    against diarized runs (with a 0.25 s boundary tolerance, breaking overlaps
    by largest span overlap then sorted label) and consecutive same-run words
    form per-cluster excerpts.  Events without valid ``words`` fall back to
    whole-event start-point attribution at ``elapsed - offset``.

    This is intentionally NOT a reimplementation of
    ``diarizer.extract_speaker_samples`` — that function aggregates across
    segments, which conflates unrelated clusters sharing a label (CR-1/D6b).

    Args:
        session_dir: Session directory containing diarization sidecars.
        n_segments: Total number of segments in the session.
        events: Raw event list from ``transcript.jsonl``.

    Returns:
        ``{seg: {cluster_label: {duration_s, samples, sample_events,
        longest_occurrence, channel, offset}}}`` where ``longest_occurrence``
        is ``(start, end)`` in audio-file coordinates for the longest
        contiguous run of that cluster in that segment, ``samples`` holds up
        to 2 longest sample strings by word count, and each ``sample_events``
        entry contains ``event``, ``start``, ``end`` (plus ``word_start_s`` and
        ``word_end_s`` for word-level excerpts).
    """
    result: dict[int, dict[str, dict[str, Any]]] = {}

    for seg in range(1, n_segments + 1):
        # Try sys first, then mic (same priority as _load_diarization)
        sidecar = None
        channel = None
        for ch in ("sys", "mic"):
            sidecar = _load_diar_sidecar(session_dir, ch, seg)
            if sidecar is not None:
                channel = ch
                break
        if sidecar is None:
            continue

        offset = int(sidecar.get("segment_elapsed_offset", 0))
        diar_segs = sidecar.get("segments", [])

        # Accumulate per-cluster info within this segment only
        cluster_runs: dict[str, list[tuple[float, float]]] = {}
        for s in diar_segs:
            lbl = s.get("speaker")
            if not lbl:
                continue
            start = float(s.get("start", 0.0))
            end = float(s.get("end", 0.0))
            cluster_runs.setdefault(lbl, []).append((start, end))

        seg_clusters: dict[str, dict[str, Any]] = {}
        for lbl, runs in cluster_runs.items():
            total_dur = sum(e - s for s, e in runs)
            longest = max(runs, key=lambda r: r[1] - r[0])
            seg_clusters[lbl] = {
                "duration_s": round(total_dur, 2),
                "samples": [],
                "longest_occurrence": longest,
                "channel": channel,
                "offset": offset,
            }

        sorted_labels = sorted(seg_clusters.keys())

        # Assign transcript texts from THIS segment's events only
        cluster_texts: dict[str, list[_SampleCandidate]] = {}
        for event_index, ev in enumerate(events):
            if ev.get("type") != "transcript":
                continue
            if ev.get("source") != channel:
                continue
            text = (ev.get("text") or "").strip()
            if not text:
                continue
            raw_elapsed = ev.get("elapsed", 0)
            elapsed = 0.0 if raw_elapsed is None else float(raw_elapsed)
            audio_pos = elapsed - offset

            words = _valid_event_words(ev.get("words"))
            if words is not None:
                excerpts = _extract_word_excerpts(
                    words,
                    audio_pos,
                    event_index,
                    sorted_labels,
                    cluster_runs,
                )
                for lbl, items in excerpts.items():
                    cluster_texts.setdefault(lbl, []).extend(items)
                continue

            # Events without valid words keep whole-event start-point attribution
            for lbl in sorted_labels:
                for s, e in cluster_runs[lbl]:
                    if s <= audio_pos <= e:
                        cluster_texts.setdefault(lbl, []).append(
                            _SampleCandidate(
                                word_count=len(text.split()),
                                text=text,
                                event_index=event_index,
                                start=s,
                                end=e,
                            )
                        )
                        break
                else:
                    continue
                break

        for lbl in seg_clusters:
            top_items = sorted(
                cluster_texts.get(lbl, []),
                key=lambda item: (
                    item.word_count,
                    item.text,
                    item.event_index,
                    item.start,
                    item.end,
                    item.word_start_s or 0.0,
                ),
                reverse=True,
            )[:2]
            seg_clusters[lbl]["samples"] = [item.text for item in top_items]
            sample_events: list[dict[str, Any]] = []
            for item in top_items:
                entry: dict[str, Any] = {
                    "event": events[item.event_index],
                    "start": item.start,
                    "end": item.end,
                }
                if item.word_start_s is not None and item.word_end_s is not None:
                    entry["word_start_s"] = item.word_start_s
                    entry["word_end_s"] = item.word_end_s
                sample_events.append(entry)
            seg_clusters[lbl]["sample_events"] = sample_events

        result[seg] = seg_clusters

    return result


# ---------------------------------------------------------------------------
# Label session — embedding lookup helper
# ---------------------------------------------------------------------------


def _get_centroid_embedding(
    session_dir: Path, channel: str, seg: int, label: str
) -> np.ndarray | None:
    """Return the centroid embedding for *label* from the embeddings sidecar.

    Args:
        session_dir: Session directory.
        channel: Channel name.
        seg: Segment number.
        label: Cluster label (e.g. ``"SPEAKER_00"``).

    Returns:
        256-float :class:`numpy.ndarray`, or ``None`` if missing or zero-norm.
    """
    emb_sidecar = _load_emb_sidecar(session_dir, channel, seg)
    if emb_sidecar is None:
        return None

    labels = emb_sidecar.get("labels", [])
    embeddings_list = emb_sidecar.get("embeddings", [])

    try:
        idx = labels.index(label)
    except ValueError:
        log.debug(
            "Label %r not found in embeddings sidecar for %s seg%d %s",
            label,
            session_dir.name,
            seg,
            channel,
        )
        return None

    if idx >= len(embeddings_list):
        return None

    emb = np.array(embeddings_list[idx], dtype=np.float64)

    if float(np.linalg.norm(emb)) <= 0.0:
        log.warning(
            "Zero-norm embedding for %r in %s seg%d %s — skipping admission",
            label,
            session_dir.name,
            seg,
            channel,
        )
        return None

    return emb
