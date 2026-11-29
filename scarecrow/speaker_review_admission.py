"""Confirmed review admission seam; guesses and Remember OFF never enroll."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

from .speaker_library import SampleMeta, SpeakerLibrary

if TYPE_CHECKING:
    from .speaker_review import _ReviewContext

log = logging.getLogger(__name__)


def _admit_pair(
    session_dir: Path,
    seg: int,
    label: str,
    name: str,
    channel: str,
    duration_s: float,
    library: SpeakerLibrary,
    sim_at_admission: float | None,
    exclusion_cache=None,
) -> None:
    """Admit ONE (segment, cluster) embedding to the library.

    Mirrors ``speaker_bootstrap.label_session``'s admission step: the
    embedding admitted is the one recorded for THIS specific (segment,
    label) pair -- never a cross-segment centroid or "longest occurrence"
    search across segments.
    """
    from . import speaker_review
    from .recording_speaker_splits import (
        MixedClusterExclusionCache,
        cluster_is_mixed_excluded,
    )
    from .speaker_bootstrap.sidecars import _load_emb_sidecar

    embedding_sidecar = _load_emb_sidecar(session_dir, channel, seg)
    run_id = (
        embedding_sidecar.get("run_id") if isinstance(embedding_sidecar, dict) else None
    )
    if cluster_is_mixed_excluded(
        session_dir,
        run_id,
        seg,
        channel,
        label,
        cache=exclusion_cache or MixedClusterExclusionCache(),
    ):
        log.info(
            "admit: mixed cluster excluded for %s seg %d %s %s",
            session_dir.name,
            seg,
            channel,
            label,
        )
        return

    embedding = speaker_review._get_centroid_embedding(session_dir, channel, seg, label)
    if embedding is None:
        log.warning(
            "admit: no embedding for (seg %d, %s) in %s; skipping admit",
            seg,
            label,
            session_dir.name,
        )
        return

    session_name = session_dir.name
    date_str = session_name[:10] if len(session_name) >= 10 else session_name

    meta = SampleMeta(
        session=session_name,
        date=date_str,
        duration_s=duration_s,
        similarity_at_admission=sim_at_admission,
        embedding_model=library.embedding_model,
    )

    result = library.admit(name, embedding, meta)
    if result.ok:
        log.debug(
            "admit: admitted sample for %r from %s seg %d %s (dur=%.1fs)",
            name,
            session_dir.name,
            seg,
            label,
            duration_s,
        )
    else:
        log.info(
            "admit: admission gated for %r from %s seg %d %s: %s",
            name,
            session_dir.name,
            seg,
            label,
            result.reason,
        )


def _admit_all(
    ctx: _ReviewContext,
    mappings: dict[tuple[int, str], str],
    sim_map: dict[tuple[int, str], float | None],
    *,
    remember: bool = True,
    confirmation_remember: dict | None = None,
    admission_blocked_pairs: set[tuple[int, str]] | None = None,
) -> None:
    """Admit every confirmed (segment, cluster) mapping to the library.

    Shared by both entry points, so a name accepted through the typed decision
    API reaches the library on exactly the terminal prompt's path -- including
    ``SpeakerLibrary.admit``'s non-finite embedding rejection (INV-8).
    """
    confirmation_remember = (
        confirmation_remember if confirmation_remember is not None else {}
    )
    _persist_confirmed_decisions(ctx, mappings, remember, confirmation_remember)
    library = ctx.library
    if not ctx.library_usable or library is None or not mappings:
        return

    from .recording_voice_assignments import admission_allowed

    blocked_pairs = admission_blocked_pairs or set()
    eligible = {
        pair: name
        for pair, name in mappings.items()
        if pair not in blocked_pairs
        and admission_allowed(
            confirmed=True,
            remember=remember,
            confirmation_remember=confirmation_remember.get(pair),
        )
    }
    if not eligible:
        return

    from .recording_speaker_splits import MixedClusterExclusionCache
    from .speaker_bootstrap.sidecars import _longest_occurrence_duration

    exclusion_cache = MixedClusterExclusionCache()

    def _do_admit(fresh: SpeakerLibrary) -> None:
        for (seg, label), name in eligible.items():
            info = ctx.seg_cluster_info[seg][label]
            duration_s = _longest_occurrence_duration(info.get("longest_occurrence"))
            if duration_s is None:
                log.info(
                    "admit: no uninterrupted occurrence for %s seg %d %s; "
                    "confirmed name remains saved",
                    ctx.session_dir.name,
                    seg,
                    label,
                )
                continue
            from . import speaker_review

            speaker_review._admit_pair(
                session_dir=ctx.session_dir,
                seg=seg,
                label=label,
                name=name,
                channel=info.get("channel", "sys"),
                duration_s=duration_s,
                library=fresh,
                sim_at_admission=sim_map.get((seg, label)),
                exclusion_cache=exclusion_cache,
            )

    try:
        library.commit(_do_admit)
        log.debug("Library saved after review pass for %s", ctx.session_dir.name)
    except OSError:
        print(
            "  Voice fingerprint library unavailable or failed to save; "
            "accepted names were not admitted to the library."
        )
        log.warning(
            "Failed to save speaker library after review for %s", ctx.session_dir.name
        )


def _persist_confirmed_decisions(ctx, mappings, remember, confirmation_remember):
    """Publish only producer-proven scopes; legacy unknown origins stay unknown."""
    import uuid

    from .recording_document_projection import scope_key
    from .recording_document_store import RecordingDocumentStore

    if not (ctx.session_dir / "transcript.jsonl").exists():
        return
    store = RecordingDocumentStore(ctx.session_dir.parent)
    for (segment, cluster), name in mappings.items():
        doc = store.load_document(ctx.session_dir.name)
        if doc.is_read_only or doc.has_conflict:
            log.info(
                "Canonical review publication protected; archive decision required"
            )
            continue
        channel = ctx.seg_cluster_info[segment][cluster].get("channel")
        members = [
            e
            for e in doc.entries
            if e.segment_id == str(segment)
            and e.cluster_label == cluster
            and e.source == channel
            and e.membership_proven
            and e.run_id is not None
        ]
        runs = {e.run_id for e in members}
        if len(runs) != 1:
            log.info(
                "Canonical review scope unavailable; legacy provenance remains unknown"
            )
            continue
        run_id = next(iter(runs))
        prior = doc.voice_assignments.get(
            scope_key(run_id, segment, channel, cluster), {}
        )
        persisted_remember = (
            remember and confirmation_remember.get((segment, cluster)) is not False
        )
        if prior.get("remember") is False:
            persisted_remember = False
            confirmation_remember[(segment, cluster)] = False
        store.recording_voice_assign(
            ctx.session_dir.name,
            run_id=run_id,
            segment_id=str(segment),
            source=channel,
            cluster_label=cluster,
            name=name,
            expected_revision=doc.revision,
            expected_source_sha256=doc.source_sha256,
            mutation_id=str(uuid.uuid4()),
            remember=persisted_remember,
        )
