"""CLI command to rebuild the voice library from on-disk labels."""

from __future__ import annotations

import contextlib
from pathlib import Path

from scarecrow import config as _cfg
from scarecrow.speaker_library import (
    EMBEDDING_MODEL_ID,
    MAX_SAMPLES_PER_PERSON,
    MIN_REFERENCE_SECONDS,
    SampleMeta,
    SpeakerLibrary,
    _library_lock,
)
from scarecrow.speaker_library.persistence import LibraryUnavailableError
from scarecrow.voice_reference_lifecycle_storage import read_state, store_guard

from . import calibration_collect
from .sidecars import _load_diar_sidecar, _longest_occurrence_duration
from .usage import _USAGE

_OWNERSHIP_REFUSALS = frozenset(
    {
        "ambiguous_person_name",
        "ambiguous_grouped_member",
        "no_eligible_person_member",
        "unknown_person_member",
    }
)

# ---------------------------------------------------------------------------
# _cmd_rebuild
# ---------------------------------------------------------------------------


def _cmd_rebuild(argv: list[str]) -> int:
    """Implementation of ``scarecrow speakers rebuild``.

    Regenerates the voice fingerprint library from on-disk labeled embeddings
    (``speakers_segments.json`` + embeddings sidecars, with flat
    ``speakers.json`` fallback per CR-2). Used for legacy maintenance after a
    model-mismatch invalidation. It refuses after managed voice-reference
    history so deleted or forgotten samples cannot be restored from old labels.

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
        # A source-side rebuild could re-import intentionally removed or
        # forgotten samples, or discard exact samples with no legacy sidecar.
        # Revision history remains after Forget as a small suppression marker.
        with store_guard(recordings_dir):
            lifecycle_state = read_state(recordings_dir)
        if (
            lifecycle_state["revision"] > 0
            or lifecycle_state["references"]
            or lifecycle_state["deleted_people"]
            or lifecycle_state["undo"]
        ):
            print(
                "  Rebuild refused: managed voice-reference history exists. "
                "A legacy rebuild could restore removed samples or drop exact "
                "references; manage them in People settings instead.",
                file=sys.stderr,
            )
            return 1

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

        # Share one source-checked exclusion snapshot across collection and
        # admission, while invalidating it whenever the recording changes.
        from scarecrow.recording_speaker_splits import (
            MixedClusterExclusionCache,
            cluster_is_mixed_excluded,
        )

        exclusion_cache = MixedClusterExclusionCache()

        # Collect all labeled embeddings from on-disk sidecars.
        labeled, _n_scanned = calibration_collect.collect_labeled_samples(
            recordings_dir, exclusion_cache=exclusion_cache
        )
        if exclusion_cache.unverifiable_sessions:
            count = len(exclusion_cache.unverifiable_sessions)
            recording = "recording" if count == 1 else "recordings"
            print(
                f"  Warning: skipped speaker data from {count} {recording} "
                "because correction metadata could not be verified; those "
                "samples were excluded."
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
        # Rebuild is the explicit full-source replacement path. Bind that
        # replacement to the snapshot read before the provenance scan so an
        # unrelated/external file replacement during the scan is still refused.
        new_library._loaded_data = existing._loaded_data

        n_candidates = len(labeled)
        n_admitted = 0
        n_rejected = 0

        for sample in labeled:
            # Locate the session directory under recordings_dir.
            session_dir = recordings_dir / sample.session_name
            if cluster_is_mixed_excluded(
                session_dir,
                sample.run_id,
                sample.segment,
                sample.source,
                sample.cluster_label,
                cache=exclusion_cache,
            ):
                n_rejected += 1
                continue
            duration_s = _compute_cluster_duration(
                session_dir,
                sample.channel,
                sample.segment,
                sample.cluster_label,
            )
            if duration_s is None:
                n_rejected += 1
                continue

            session_name = sample.session_name
            date_str = session_name[:10] if len(session_name) >= 10 else session_name

            meta = SampleMeta(
                session=session_name,
                date=date_str,
                duration_s=duration_s,
                similarity_at_admission=None,
                embedding_model=EMBEDDING_MODEL_ID,
            )

            result = new_library.admit(sample.name, sample.embedding, meta)
            if result.ok:
                n_admitted += 1
            elif result.reason == "capacity_full":
                print(
                    "  Rebuild refused: a saved person would exceed the "
                    "10-reference limit. No library entries were replaced.",
                    file=sys.stderr,
                )
                return 1
            elif result.reason in _OWNERSHIP_REFUSALS:
                print(
                    "  Rebuild refused: a labeled speaker has ambiguous or "
                    "stale saved-person ownership. Resolve its member mapping "
                    "in People settings before rebuilding.",
                    file=sys.stderr,
                )
                return 1
            else:
                n_rejected += 1

        if not _preserves_protected_profiles(existing, new_library):
            print(
                "  Rebuild refused: it would replace historical above-cap or "
                "short samples. No library entries were replaced.",
                file=sys.stderr,
            )
            return 1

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
    cluster_label: str,
) -> float | None:
    """Return the longest uninterrupted duration for one source cluster.

    Reads the diarization sidecar for ``(session_dir, channel, seg)`` and
    measures each span with the exact *cluster_label* independently. Missing
    sidecars and labels return ``None`` so callers cannot fabricate duration.

    This is used exclusively by :func:`_cmd_rebuild` to populate
    :class:`~scarecrow.speaker_library.SampleMeta.duration_s` for rebuilt
    samples, where the original metadata is not available.

    Args:
        session_dir: Session directory.
        channel: Audio channel (e.g. ``"sys"`` or ``"mic"``).
        seg: Segment number (1-based).
        cluster_label: Exact diarization cluster label carried by the
            source-bound labeled embedding row.

    Returns:
        Raw longest-span seconds, or ``None`` if unresolvable.
    """
    diar_sidecar = _load_diar_sidecar(session_dir, channel, seg)
    if diar_sidecar is None:
        return None
    durations = [
        duration
        for span in diar_sidecar.get("segments", [])
        if isinstance(span, dict) and span.get("speaker") == cluster_label
        if (
            duration := _longest_occurrence_duration(
                (span.get("start"), span.get("end"))
            )
        )
        is not None
    ]
    return max(durations, default=None)


def _preserves_protected_profiles(existing, rebuilt) -> bool:
    """Prevent rebuild from trimming historical over-cap or short samples."""
    for name, samples in existing._speakers.items():
        protected = len(samples) > MAX_SAMPLES_PER_PERSON or any(
            not isinstance(sample.get("meta"), dict)
            or isinstance(sample["meta"].get("duration_s"), bool)
            or not isinstance(sample["meta"].get("duration_s"), (int, float))
            or sample["meta"]["duration_s"] < MIN_REFERENCE_SECONDS
            for sample in samples
        )
        if not protected:
            continue
        rebuilt_by_id = {
            sample.get("sample_id"): sample
            for sample in rebuilt._speakers.get(name, [])
        }
        if any(
            rebuilt_by_id.get(sample.get("sample_id")) != sample for sample in samples
        ):
            return False
    return True
