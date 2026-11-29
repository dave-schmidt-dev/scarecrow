"""Diarization/embeddings sidecar loading and per-cluster sample extraction."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import numpy as np

from scarecrow.session_layout import diarization_path, embeddings_path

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


def _extract_segment_cluster_samples(
    session_dir: Path,
    n_segments: int,
    events: list[dict],
) -> dict[int, dict[str, dict[str, Any]]]:
    """Build per-(segment, cluster) sample info WITHOUT aggregating across segs.

    For each segment, reads that segment's diarization sidecar only.  Returns
    a nested dict keyed by (segment_number, cluster_label) with speaking
    duration, up to 2 transcript sample texts, and the longest-occurrence
    time span (for snippet playback and embedding lookup).

    This is intentionally NOT a reimplementation of
    ``diarizer.extract_speaker_samples`` — that function aggregates across
    segments, which conflates unrelated clusters sharing a label (CR-1/D6b).

    Args:
        session_dir: Session directory containing diarization sidecars.
        n_segments: Total number of segments in the session.
        events: Raw event list from ``transcript.jsonl``.

    Returns:
        ``{seg: {cluster_label: {duration_s, samples, longest_occurrence,
        channel, offset}}}`` where ``longest_occurrence`` is ``(start, end)``
        in audio-file coordinates for the longest contiguous run of that
        cluster in that segment.  The ``offset`` key carries the segment
        elapsed offset (for elapsed→audio-pos conversion).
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

        # Assign transcript texts from THIS segment's events only
        cluster_texts: dict[str, list[tuple[int, str, int, float, float]]] = {}
        for event_index, ev in enumerate(events):
            if ev.get("type") != "transcript":
                continue
            if ev.get("source") != channel:
                continue
            text = (ev.get("text") or "").strip()
            if not text:
                continue
            elapsed = int(ev.get("elapsed", 0))
            audio_pos = elapsed - offset

            # Attribute to first matching cluster (sorted for determinism)
            for lbl in sorted(seg_clusters.keys()):
                for s, e in cluster_runs[lbl]:
                    if s <= audio_pos <= e:
                        cluster_texts.setdefault(lbl, []).append(
                            (len(text.split()), text, event_index, s, e)
                        )
                        break
                else:
                    continue
                break

        for lbl in seg_clusters:
            items = sorted(cluster_texts.get(lbl, []), reverse=True)
            seg_clusters[lbl]["samples"] = [item[1] for item in items[:2]]
            seg_clusters[lbl]["sample_events"] = [
                {"event": events[item[2]], "start": item[3], "end": item[4]}
                for item in items[:2]
            ]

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
