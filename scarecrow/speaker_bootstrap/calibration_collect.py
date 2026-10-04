"""Collect labeled embeddings from on-disk session sidecars."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np

from scarecrow.diarizer import (
    _SEG_OVERRIDES_FILENAME,
)

from .discovery import log
from .sidecars import _load_emb_sidecar


def collect_labeled_embeddings(
    recordings_dir: Path,
) -> tuple[list[tuple[str, str, int, str, np.ndarray]], int]:
    """Walk *recordings_dir* and return labeled embeddings from on-disk sidecars.

    For each session that has BOTH a provenance sidecar
    (``speakers_segments.json`` — Phase 4a) AND embeddings sidecars (Phase 2),
    extract every ``(segment, cluster_label, name)`` triple, look up the
    cluster's embedding row by label index (V2 alignment), skip zero-norm rows
    (V5), and emit a 5-tuple.

    Falls back to the flat ``speakers.json`` when ``speakers_segments.json`` is
    absent (CR-2) — supports single-segment sessions labeled before the
    per-segment provenance format was introduced.

    Args:
        recordings_dir: Root recordings directory to scan.

    Returns:
        A pair ``(labeled, n_sessions_scanned)`` where *labeled* is a list of
        ``(session_name, channel, segment, name, embedding)`` tuples and
        *n_sessions_scanned* is the number of session directories inspected.
    """
    labeled: list[tuple[str, str, int, str, np.ndarray]] = []
    n_scanned = 0

    if not recordings_dir.is_dir():
        return labeled, n_scanned

    for child in sorted(recordings_dir.iterdir()):
        if not child.is_dir():
            continue

        n_scanned += 1
        session_name = child.name

        # Determine per-segment label decisions.
        # Priority: speakers_segments.json (CR-2) > flat speakers.json fallback.
        seg_prov_path = child / _SEG_OVERRIDES_FILENAME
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
            flat_path = child / "speakers.json"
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
                    labeled.append((session_name, channel, seg, effective_name, emb))
                    break  # Found valid embedding on this channel — move on.

    return labeled, n_scanned
