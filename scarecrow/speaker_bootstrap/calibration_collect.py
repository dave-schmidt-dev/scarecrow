"""Collect labeled embeddings from on-disk session sidecars."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from scarecrow.session_layout import (
    SPEAKERS,
    SPEAKERS_SEGMENTS,
    LayoutInTransitionError,
    state_dir,
)

from .discovery import log
from .sidecars import _load_emb_sidecar


@dataclass(frozen=True)
class LabeledEmbedding:
    """One labeled vector with its exact diarization identity preserved."""

    session_name: str
    channel: str
    source: str
    segment: int
    run_id: str | None
    cluster_label: str
    name: str
    embedding: np.ndarray


def collect_labeled_embeddings(
    recordings_dir: Path,
    *,
    exclusion_cache=None,
) -> tuple[list[tuple[str, str, int, str, np.ndarray]], int]:
    """Return legacy five-tuples for calibration callers."""
    samples, n_scanned = collect_labeled_samples(
        recordings_dir, exclusion_cache=exclusion_cache
    )
    return [_as_legacy_tuple(sample) for sample in samples], n_scanned


def collect_labeled_samples(
    recordings_dir: Path,
    *,
    exclusion_cache=None,
) -> tuple[list[LabeledEmbedding], int]:
    """Walk *recordings_dir* and return labeled embeddings from on-disk sidecars.

    For each session that has BOTH a provenance sidecar
    (``speakers_segments.json`` — Phase 4a) AND embeddings sidecars (Phase 2),
    extract every ``(segment, cluster_label, name)`` triple, look up the
    cluster's embedding row by label index (V2 alignment), skip zero-norm rows
    (V5), and retain its source-bound cluster identity alongside the vector.

    Falls back to the flat ``speakers.json`` when ``speakers_segments.json`` is
    absent (CR-2) — supports single-segment sessions labeled before the
    per-segment provenance format was introduced.

    Args:
        recordings_dir: Root recordings directory to scan.

    Returns:
        A pair ``(samples, n_sessions_scanned)`` with exact run, channel and
        cluster identities attached to every vector.
    """
    labeled: list[LabeledEmbedding] = []
    n_scanned = 0
    from scarecrow.recording_speaker_splits import (
        MixedClusterExclusionCache,
        cluster_is_mixed_excluded,
    )

    if exclusion_cache is None:
        exclusion_cache = MixedClusterExclusionCache()

    if not recordings_dir.is_dir():
        return labeled, n_scanned

    for child in sorted(recordings_dir.iterdir()):
        if not child.is_dir():
            continue
        try:
            state_dir(child)
        except LayoutInTransitionError:
            log.debug("Skipping %s: state folder is mid-migration", child.name)
            continue

        n_scanned += 1
        session_name = child.name

        # Determine per-segment label decisions.
        # Priority: speakers_segments.json (CR-2) > flat speakers.json fallback.
        seg_prov_path = SPEAKERS_SEGMENTS.at(child)
        if seg_prov_path.exists():
            try:
                prov = json.loads(seg_prov_path.read_text(encoding="utf-8"))
                seg_decisions: dict[int, dict[str, str]] = {
                    int(seg_str): {lbl: name for lbl, name in decisions.items()}
                    for seg_str, decisions in prov.get("segments", {}).items()
                }
            except (OSError, json.JSONDecodeError, ValueError, AttributeError) as exc:
                log.debug("Could not read %s: %s", seg_prov_path, exc)
                seg_decisions = {}
        else:
            # Fall back to flat speakers.json mapped to segment 1 only
            flat_path = SPEAKERS.at(child)
            if not flat_path.exists():
                continue
            try:
                flat = json.loads(flat_path.read_text(encoding="utf-8"))
                mappings: dict[str, str] = flat.get("mappings", {})
                seg_decisions = {1: mappings} if mappings else {}
            except (OSError, json.JSONDecodeError, AttributeError) as exc:
                log.debug("Could not read %s: %s", flat_path, exc)
                continue

        if not seg_decisions:
            continue

        # For each (segment, label) decision, look up embedding from sidecar.
        for seg, label_name_map in seg_decisions.items():
            try:
                label_items = label_name_map.items()
            except AttributeError as exc:
                log.debug(
                    "Malformed label map for %s seg %s: %s", session_name, seg, exc
                )
                continue
            for label, name in label_items:
                if not name:
                    continue
                # Try channels in priority order: sys first, then mic.
                for channel in ("sys", "mic"):
                    emb_sidecar = _load_emb_sidecar(child, channel, seg)
                    if emb_sidecar is None:
                        continue
                    if cluster_is_mixed_excluded(
                        child,
                        emb_sidecar.get("run_id"),
                        seg,
                        channel,
                        label,
                        cache=exclusion_cache,
                    ):
                        continue
                    from scarecrow.recording_document_projection import scope_key
                    from scarecrow.recording_voice_assignments import (
                        consumer_projection,
                        segment_mapping,
                    )

                    canonical = segment_mapping(
                        child, seg, channel, emb_sidecar.get("run_id")
                    )
                    projection = consumer_projection(child)
                    key = scope_key(emb_sidecar.get("run_id"), seg, channel, label)
                    decision = (
                        (projection or {}).get("effective_mapping", {}).get(key, {})
                    )
                    if decision.get("remember") is False:
                        continue
                    effective_name = canonical.get(label, name)
                    labels_list = emb_sidecar.get("labels", [])
                    embeddings_list = emb_sidecar.get("embeddings", [])
                    try:
                        idx = labels_list.index(label)
                    except ValueError:
                        continue
                    if idx >= len(embeddings_list):
                        continue
                    emb = np.array(embeddings_list[idx], dtype=np.float64)
                    if float(np.linalg.norm(emb)) <= 0.0:
                        log.debug(
                            "Skipping zero-norm embedding: %s seg%d %s %s",
                            session_name,
                            seg,
                            channel,
                            label,
                        )
                        continue
                    run_id = emb_sidecar.get("run_id")
                    labeled.append(
                        LabeledEmbedding(
                            session_name=session_name,
                            channel=channel,
                            source=channel,
                            segment=seg,
                            run_id=run_id if isinstance(run_id, str) else None,
                            cluster_label=label,
                            name=effective_name,
                            embedding=emb,
                        )
                    )
                    break  # Found valid embedding on this channel — move on.

    return labeled, n_scanned


def _as_legacy_tuple(sample: LabeledEmbedding) -> tuple[str, str, int, str, np.ndarray]:
    """Retain the established calibration tuple shape at public callers."""
    return (
        sample.session_name,
        sample.channel,
        sample.segment,
        sample.name,
        sample.embedding,
    )
