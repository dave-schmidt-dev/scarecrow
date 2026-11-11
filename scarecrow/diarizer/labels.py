"""Applying diarization labels to transcript events and sample extraction."""

from __future__ import annotations

import json
from pathlib import Path

from scarecrow.annotations import project_annotations
from scarecrow.recording_document import (
    DocumentReadOnlyError,
    DocumentSourceConflictError,
)
from scarecrow.session_layout import SPEAKERS_SEGMENTS

from .diar_pipeline import log
from .overrides import (
    _load_segment_overrides,
    load_speaker_overrides,
)
from .session_run import _diarization_path

# ---------------------------------------------------------------------------
# Transcript labeling (consumption side)
# ---------------------------------------------------------------------------


def _load_diarization(session_dir: Path, segment: int) -> dict | None:
    """Load diarization sidecar JSON for a segment. Tries sys then mic."""
    for channel in ("sys", "mic"):
        path = _diarization_path(session_dir, channel, segment)
        if path.exists():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                log.warning("Failed to read diarization file: %s", path)
    return None


def _find_speaker_at(audio_pos: float, segments: list[dict]) -> str | None:
    """Find the speaker label for a given audio position (seconds)."""
    for seg in segments:
        if seg["start"] <= audio_pos <= seg["end"]:
            return seg["speaker"]
    # If not in a segment, find the nearest one within 5 seconds
    best_dist = 5.0
    best_speaker = None
    for seg in segments:
        mid = (seg["start"] + seg["end"]) / 2
        dist = abs(audio_pos - mid)
        if dist < best_dist:
            best_dist = dist
            best_speaker = seg["speaker"]
    return best_speaker


def _map_speaker_label(
    raw_label: str,
    speaker_names: list[str],
    all_labels: list[str],
    overrides: dict[str, str] | None = None,
) -> str:
    """Map a pyannote speaker label (SPEAKER_00) to a display name.

    Resolution order:
    1. Per-session overrides from ``speakers.json`` (review pass output) win.
    2. ``speaker_names`` matched by sorted position (legacy /sp fallback).
    3. Generic labels (Speaker A, Speaker B, …).
    """
    if overrides and raw_label in overrides:
        return overrides[raw_label]

    if not all_labels:
        return raw_label

    # Sort labels to get stable ordering (SPEAKER_00, SPEAKER_01, ...)
    sorted_labels = sorted(set(all_labels))
    try:
        idx = sorted_labels.index(raw_label)
    except ValueError:
        idx = -1

    if speaker_names and len(speaker_names) == len(sorted_labels) and idx >= 0:
        return speaker_names[idx]

    # Generic labels: Speaker A, Speaker B, ...
    if idx >= 0:
        letter = chr(ord("A") + idx) if idx < 26 else str(idx)
        return f"Speaker {letter}"

    return raw_label


def _canonical_projection(session_dir: Path) -> dict | None:
    """Return the canonical recording projection, or None when unavailable.

    Correction state that is read-only or conflicts with a reprocessed
    transcript degrades to the legacy labeling path instead of dropping
    every speaker label.
    """
    from scarecrow.recording_voice_assignments import consumer_projection

    try:
        return consumer_projection(session_dir)
    except (DocumentReadOnlyError, DocumentSourceConflictError) as exc:
        log.warning(
            "diarizer.labels: canonical_projection_unavailable error=%s",
            type(exc).__name__,
        )
        return None


def label_events(
    events: list[dict],
    session_dir: Path,
    segment: int,
    segment_elapsed_offset: int,
) -> list[dict]:
    """Return events with 'speaker' field added to transcript entries.

    Reads .diarization.json for the segment.  For each transcript event:
    - mic source + mic_speaker known → speaker = mic_speaker name
    - sys source + diarization data → speaker = mapped name
    - no diarization → speaker field not added (unchanged)

    If ``speakers.json`` exists in the session dir, its per-cluster mappings
    override the position-order fallback derived from the /sp note.
    """
    events = project_annotations(events)
    projection = _canonical_projection(session_dir)
    if projection is not None:
        from scarecrow.recording_document_projection import project_events

        return project_events(events, projection)
    diar = _load_diarization(session_dir, segment)
    if diar is None:
        return events

    diar_segments = diar.get("segments", [])
    diar_channel = diar.get("channel", "sys")
    speaker_names = diar.get("speaker_names", [])
    mic_speaker = diar.get("mic_speaker")
    offset = diar.get("segment_elapsed_offset", segment_elapsed_offset)
    seg_overrides = _load_segment_overrides(session_dir, segment)
    seg_file_present = SPEAKERS_SEGMENTS.at(session_dir).exists()
    if seg_overrides is not None:
        # Per-segment provenance is authoritative; covers all segments correctly.
        overrides: dict[str, str] | None = seg_overrides
    elif seg_file_present:
        # The provenance sidecar exists but has no entry for THIS segment.
        # Never borrow another segment's (or the flat map's) names — degrade
        # to generic labels rather than a confident wrong name (INV-7).
        overrides = None
        speaker_names = []
    elif segment == 1:
        # No provenance sidecar at all. Segment 1: the flat speakers.json
        # label space matches pyannote's SPEAKER_xx numbering for this segment.
        overrides = load_speaker_overrides(session_dir)
    else:
        # Segment >1 with no per-segment provenance: pyannote restarts its
        # SPEAKER_xx numbering so the flat map and position-order names both
        # refer to the wrong people.  Emit generic labels rather than confident
        # wrong names.
        overrides = None
        speaker_names = []

    # Collect all unique speaker labels for stable ordering
    all_labels = list({seg["speaker"] for seg in diar_segments})

    labeled: list[dict] = []
    for event in events:
        event = dict(event)  # shallow copy

        if event.get("type") != "transcript":
            labeled.append(event)
            continue

        if event.get("_human_voice_override"):
            labeled.append(event)
            continue

        source = event.get("source", "mic")
        elapsed = event.get("elapsed", 0)

        if source == diar_channel:
            # This is the diarized channel — look up speaker
            audio_pos = elapsed - offset
            raw_label = _find_speaker_at(audio_pos, diar_segments)
            if raw_label:
                event["speaker"] = _map_speaker_label(
                    raw_label, speaker_names, all_labels, overrides=overrides
                )
        elif mic_speaker and source == "mic":
            # Mic source with known mic speaker — label regardless of which
            # channel was diarized.  The user explicitly named the mic speaker,
            # so their mic events should carry that name.
            event["speaker"] = mic_speaker

        labeled.append(event)

    return labeled


# ---------------------------------------------------------------------------
# Sample-utterance extraction (review-pass input)
# ---------------------------------------------------------------------------


def extract_speaker_samples(
    session_dir: Path,
    n_segments: int,
    events: list[dict],
    max_samples: int = 2,
) -> dict[str, dict]:
    """Return ``{cluster_label: {duration_s, samples}}`` for the review pass.

    ``duration_s`` is the total wall time the cluster speaks across all
    segments. ``samples`` is up to ``max_samples`` of the cluster's longest
    transcript utterances, ordered longest-first. Clusters with no matched
    text still get an entry with an empty samples list.

    Returns an empty dict if no diarization sidecars exist.
    """
    projection = _canonical_projection(session_dir)
    if projection is not None:
        from scarecrow.recording_document_projection import project_events

        events = [
            e
            for e in project_events(events, projection)
            if e.get("membership_proven") is True
        ]

    cluster_total_duration: dict[str, float] = {}
    cluster_segments: dict[str, list[tuple[float, float, int]]] = {}
    diar_channel: str | None = None

    for seg in range(1, n_segments + 1):
        diar = _load_diarization(session_dir, seg)
        if diar is None:
            continue
        if diar_channel is None:
            diar_channel = diar.get("channel")
        offset = int(diar.get("segment_elapsed_offset", 0))
        for s in diar.get("segments", []):
            label = s.get("speaker")
            if not label:
                continue
            start = float(s.get("start", 0.0))
            end = float(s.get("end", 0.0))
            cluster_total_duration[label] = cluster_total_duration.get(
                label, 0.0
            ) + max(0.0, end - start)
            cluster_segments.setdefault(label, []).append((start, end, offset))

    if not cluster_segments:
        return {}

    cluster_texts: dict[str, list[tuple[int, str]]] = {}
    for ev in events:
        if ev.get("type") != "transcript":
            continue
        if diar_channel and ev.get("source") != diar_channel:
            continue
        text = (ev.get("text") or "").strip()
        if not text:
            continue
        elapsed = int(ev.get("elapsed", 0))
        # Sorted iteration so events at exact cluster boundaries attribute
        # deterministically to the lower-sorted label, not dict insertion order.
        for label in sorted(cluster_segments.keys()):
            segs = cluster_segments[label]
            matched = False
            for start, end, offset in segs:
                audio_pos = elapsed - offset
                if start <= audio_pos <= end:
                    cluster_texts.setdefault(label, []).append(
                        (len(text.split()), text)
                    )
                    matched = True
                    break
            if matched:
                break

    samples_by_label: dict[str, dict] = {}
    for label in sorted(cluster_segments.keys()):
        items = sorted(cluster_texts.get(label, []), reverse=True)
        samples_by_label[label] = {
            "duration_s": round(cluster_total_duration.get(label, 0.0), 1),
            "samples": [text for _, text in items[:max_samples]],
        }
    return samples_by_label
