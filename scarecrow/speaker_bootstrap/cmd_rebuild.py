"""CLI command to rebuild the voice library from on-disk labels."""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any

import numpy as np

from scarecrow import config as _cfg
from scarecrow.speaker_library import (
    EMBEDDING_MODEL_ID,
    SampleMeta,
    SpeakerLibrary,
    _library_lock,
)
from scarecrow.speaker_library.persistence import LibraryUnavailableError

from . import calibration_collect
from .sidecars import _load_diar_sidecar, _load_emb_sidecar
from .usage import _USAGE

# ---------------------------------------------------------------------------
# _cmd_rebuild
# ---------------------------------------------------------------------------


def _cmd_rebuild(argv: list[str]) -> int:
    """Implementation of ``scarecrow speakers rebuild``.

    Regenerates the voice fingerprint library from on-disk labeled embeddings
    (``speakers_segments.json`` + embeddings sidecars, with flat
    ``speakers.json`` fallback per CR-2).  Used after a model-mismatch
    invalidation or as a defensive way to reproduce the library from scratch.

    Args:
        argv: Arguments after ``rebuild``.

    Returns:
        Exit code (0 = success, 2 = usage error).
    """
    import sys

    recordings_dir = _cfg.DEFAULT_RECORDINGS_DIR
    dry_run = False

    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--dry-run":
            dry_run = True
        elif arg == "--recordings-dir":
            i += 1
            if i >= len(argv):
                print("--recordings-dir requires a path argument", file=sys.stderr)
                return 2
            recordings_dir = Path(argv[i]).expanduser().resolve()
        elif arg.startswith("-"):
            print(f"Unknown option: {arg!r}", file=sys.stderr)
            print(_USAGE, file=sys.stderr)
            return 2
        i += 1

    library_path = SpeakerLibrary.default_path(recordings_dir)

    # Rebuild does NOT reload-and-mutate an existing SpeakerLibrary (unlike
    # commit()) -- it scans provenance from scratch and fully overwrites the
    # library file. The lock must therefore span from before the provenance
    # scan through the final save, so a concurrent commit() cannot interleave
    # between the scan and the overwrite (which would otherwise silently
    # discard whatever it admitted). --dry-run never saves, so it doesn't
    # need to hold the lock across the scan at all.
    lock_cm = contextlib.nullcontext() if dry_run else _library_lock(library_path)

    with lock_cm:
        existing = SpeakerLibrary.load(library_path, current_model=EMBEDDING_MODEL_ID)
        if not existing.available:
            print(
                f"  Library unavailable/read-only: {existing.unavailable_reason}",
                file=sys.stderr,
            )
            return 1

        if existing.schema_version == 2:
            print(
                "  Schema-2 rebuild requires Stage B integration; read-only.",
                file=sys.stderr,
            )
            return 1

        # Collect all labeled embeddings from on-disk sidecars.
        labeled, _n_scanned = calibration_collect.collect_labeled_embeddings(
            recordings_dir
        )

        if not labeled:
            print("  No labeled sessions found; library not rebuilt.")
            return 0

        # Preserve existing thresholds when the old library can be read.
        t_high, t_low = existing.thresholds

        # Build a brand-new empty library with the current model ID.
        new_library = SpeakerLibrary(
            path=library_path,
            embedding_model=EMBEDDING_MODEL_ID,
            t_high=t_high,
            t_low=t_low,
            speakers={},
            model_matches=True,
        )

        n_candidates = len(labeled)
        n_admitted = 0
        n_rejected = 0

        for session_name, channel, seg, name, embedding in labeled:
            # Locate the session directory under recordings_dir.
            session_dir = recordings_dir / session_name
            duration_s = _compute_cluster_duration(
                session_dir, channel, seg, name, labeled
            )

            date_str = session_name[:10] if len(session_name) >= 10 else session_name

            meta = SampleMeta(
                session=session_name,
                date=date_str,
                duration_s=duration_s,
                similarity_at_admission=None,
                embedding_model=EMBEDDING_MODEL_ID,
            )

            result = new_library.admit(name, embedding, meta)
            if result.ok:
                n_admitted += 1
            else:
                n_rejected += 1

        n_speakers = new_library.stats()["total_speakers"]

        if not dry_run:
            try:
                new_library._save_lock_held = True
                try:
                    new_library.save()
                finally:
                    new_library._save_lock_held = False
            except LibraryUnavailableError as exc:
                print(f"  Library unavailable/read-only: {exc}", file=sys.stderr)
                return 1

    dry_tag = " (dry-run)" if dry_run else ""
    n_samp_word = "sample" if n_admitted == 1 else "samples"
    n_spk_word = "speaker" if n_speakers == 1 else "speakers"
    n_cand_word = "candidate" if n_candidates == 1 else "candidates"
    print(
        f"  Rebuilt library{dry_tag}: {n_speakers} {n_spk_word},"
        f" {n_admitted} {n_samp_word}"
        f" ({n_candidates} {n_cand_word},"
        f" {n_rejected} rejected by admit gates)."
    )

    return 0


def _compute_cluster_duration(
    session_dir: Path,
    channel: str,
    seg: int,
    name: str,
    labeled: list[tuple[str, str, int, str, Any]],
) -> float:
    """Compute the total speaking duration for a named cluster in a session segment.

    Reads the diarization sidecar for ``(session_dir, channel, seg)`` and sums
    ``(end - start)`` for all segments whose ``speaker`` label maps to *name*
    in the labeled dataset.  Falls back to the minimum admission gate duration
    (5.0 s) if the sidecar cannot be loaded.

    This is used exclusively by :func:`_cmd_rebuild` to populate
    :class:`~scarecrow.speaker_library.SampleMeta.duration_s` for rebuilt
    samples, where the original metadata is not available.

    Args:
        session_dir: Session directory.
        channel: Audio channel (e.g. ``"sys"`` or ``"mic"``).
        seg: Segment number (1-based).
        name: Speaker name — used to find which cluster label maps to this
            person via the labeled-embeddings list (we need the cluster label
            from the embeddings sidecar to look up rows in the diarization
            sidecar).
        labeled: Full list of ``(session_name, channel, seg, name, embedding)``
            tuples as returned by :func:`collect_labeled_embeddings` — used to
            identify the cluster label for *name* in this segment.

    Returns:
        Total speaking duration in seconds, or ``5.0`` if unresolvable.
    """
    # Find which cluster label corresponds to this (session, channel, seg, name).
    session_name = session_dir.name
    cluster_label: str | None = None

    # Load the embeddings sidecar to find the label index → cluster label mapping.
    emb_sidecar = _load_emb_sidecar(session_dir, channel, seg)
    if emb_sidecar is not None:
        labels_list = emb_sidecar.get("labels", [])
        embeddings_list = emb_sidecar.get("embeddings", [])
        # Find which index in labeled corresponds to (session_name, channel, seg, name)
        for tup_session, tup_ch, tup_seg, tup_name, tup_emb in labeled:
            if (
                tup_session == session_name
                and tup_ch == channel
                and tup_seg == seg
                and tup_name == name
            ):
                # Find the label whose embedding matches tup_emb
                for idx, emb_row in enumerate(embeddings_list):
                    if idx >= len(labels_list):
                        break
                    candidate = np.array(emb_row, dtype=np.float64)
                    if np.allclose(candidate, tup_emb, atol=1e-9):
                        cluster_label = labels_list[idx]
                        break
                if cluster_label is not None:
                    break

    if cluster_label is None:
        return 5.0  # Fallback: use the gate minimum

    diar_sidecar = _load_diar_sidecar(session_dir, channel, seg)
    if diar_sidecar is None:
        return 5.0

    total = sum(
        float(s.get("end", 0)) - float(s.get("start", 0))
        for s in diar_sidecar.get("segments", [])
        if s.get("speaker") == cluster_label
    )
    return max(total, 0.0) if total > 0 else 5.0
