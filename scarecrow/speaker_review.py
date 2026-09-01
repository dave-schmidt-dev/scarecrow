"""Interactive post-diarization speaker review.

After ``diarize_session()`` finishes but before summarization runs, this
module surfaces each detected cluster with a sample utterance so the user
can name (or rename) it.

pyannote renumbers ``SPEAKER_xx`` labels independently per segment (per
audio file) -- ``SPEAKER_00`` in segment 1 and ``SPEAKER_00`` in segment 2
are usually different people. This module therefore reviews and admits
**per-(segment, cluster)**, never aggregating a bare label across segments
(INV-7). Decisions persist to ``<session>/speakers_segments.json`` (the
authoritative, per-segment provenance that ``label_events()`` reads) and,
only for labels named consistently in every segment they appear in, to the
legacy flat ``<session>/speakers.json`` (backward-compat fallback).

The flow is stdin-based -- same pattern as ``prompt_for_summary_review``
in ``summary_review.py`` -- and only fires when stdin is a TTY. Non-TTY
runs (cron, headless pipelines) are a silent no-op. Unlike the offline
``scarecrow speakers label`` command, this live path never auto-plays audio
snippets -- it is text/transcript only.
"""

from __future__ import annotations

import logging
import sys
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from scarecrow.diarizer import (
    SpeakersInfo,
    find_speakers_note,
    save_segment_overrides,
    save_speaker_overrides,
)
from scarecrow.speaker_bootstrap import (
    _extract_segment_cluster_samples,
    _get_centroid_embedding,
)
from scarecrow.speaker_library import SampleMeta, SpeakerLibrary

log = logging.getLogger(__name__)

_SAMPLE_LIMIT_CHARS = 80


def review_speakers_with_decisions(
    session_dir: Path,
    n_segments: int,
    events: list[dict],
    *,
    request_decision,
    library: SpeakerLibrary | None = None,
) -> bool:
    """Review per-segment clusters through a typed, non-terminal decision API.

    Feature parity with :func:`prompt_for_speaker_review`, minus the terminal:
    each request's ``context`` carries the same library suggestion and ``/sp``
    position-order prefill the prompt would have rendered, and an accepted
    (non-skip) name admits that cluster's own embedding to the library through
    the same admission path -- so INV-7 (per-(segment, cluster) provenance) and
    INV-8 (non-finite embeddings rejected before admission) hold identically.

    ``library`` is the same optional injection point the prompt takes; ``None``
    loads the default library and degrades to no suggestions on any error.
    """
    ctx = _build_review_context(session_dir, n_segments, events, library)
    if not ctx.pairs:
        return False

    mappings: dict[tuple[int, str], str] = {}
    sim_map: dict[tuple[int, str], float | None] = {}
    provenance: dict[str, dict[str, str]] = {}
    for pair in ctx.pairs:
        segment, label = pair
        info = ctx.seg_cluster_info[segment][label]
        suggestion = _library_suggestion(ctx, pair)
        result = request_decision(
            "speaker",
            f"Name {label} in segment {segment}",
            request_id=f"speaker-{segment}-{label}",
            options=("skip",),
            context={
                "segment": segment,
                "cluster": label,
                "duration_s": info.get("duration_s", 0),
                "samples": list(info.get("samples", [])),
                "suggestion": suggestion,
                "prefill": ctx.prefill.get(pair) or None,
            },
        )
        if result is None:
            from scarecrow.pipeline import NativePipelineIncompleteError

            raise NativePipelineIncompleteError("speaker decision timed out")
        if result.accepted and isinstance(result.value, str):
            name = result.value.strip()
            if name and name.casefold() != "skip":
                mappings[pair] = name
                # A returned name equal to the suggested one is this API's
                # analog of the prompt's "press Enter to accept", so it
                # records the same similarity-at-admission; a different name
                # was typed and records None, exactly as the prompt does.
                sim_map[pair] = (
                    float(suggestion["score"])
                    if suggestion is not None and suggestion["name"] == name
                    else None
                )
                provenance.setdefault(str(segment), {})[label] = name
    if not provenance:
        return False
    _admit_all(ctx, mappings, sim_map)
    save_segment_overrides(session_dir, provenance)
    _persist_flat(session_dir, provenance, ctx.seg_cluster_info, lambda *_args: None)
    return True


def prompt_for_speaker_review(
    session_dir: Path,
    n_segments: int,
    events: list[dict],
    *,
    input_fn=input,
    output_fn=print,
    library: SpeakerLibrary | None = None,
) -> bool:
    """Walk the user through naming each detected (segment, cluster) pair.

    Returns True if at least one (segment, cluster) was named, False if the
    prompt was skipped (no TTY, no diarization output, user aborted before
    naming anything, or every cluster was left blank).

    ``input_fn`` and ``output_fn`` exist for tests -- production callers
    pass nothing and get stdin/print.

    ``library`` is an optional :class:`~scarecrow.speaker_library.SpeakerLibrary`
    instance.  When ``None``, the function attempts to load from the default
    path; on any error it falls back to no-library behavior.  Pass a real
    instance in tests.
    """
    if input_fn is input and not sys.stdin.isatty():
        return False

    ctx = _build_review_context(session_dir, n_segments, events, library)
    seg_cluster_info = ctx.seg_cluster_info
    pairs = ctx.pairs
    if not pairs:
        return False

    output_fn("")
    output_fn("  Speaker review")
    output_fn("  " + "─" * 40)

    # Warn if library present but model-mismatched
    if ctx.library is not None and not ctx.model_ok:
        output_fn(
            "  Voice fingerprint library uses a different embedding model; "
            "suggestions disabled (rebuild via 'scarecrow speakers rebuild')."
        )

    n_segs = len({seg for seg, _ in pairs})
    output_fn(
        f"  Diarization detected {len(pairs)} speaker cluster(s) across "
        f"{n_segs} segment(s). A label like SPEAKER_00 can be a different "
        "person in each segment, so each occurrence is reviewed on its own. "
        "Press Enter to accept a suggestion, or type a name. "
        "Empty + no suggestion = skip."
    )

    # mappings/sim_map/segments_provenance accumulate as the loop runs so an
    # abort mid-review still has partial data to admit/persist (minus the
    # per-segment provenance sidecar -- PM-2, see module docstring).
    mappings: dict[tuple[int, str], str] = {}
    sim_map: dict[tuple[int, str], float | None] = {}
    segments_provenance: dict[str, dict[str, str]] = {}

    total = len(pairs)
    for i, (seg, label) in enumerate(pairs):
        data = seg_cluster_info[seg][label]
        duration = data["duration_s"]
        sample_texts = data["samples"]

        # Determine suggestion: library first, then per-segment position-order
        lib_hit = _library_suggestion(ctx, (seg, label))
        if lib_hit is not None:
            lib_name = str(lib_hit["name"])
            lib_score: float | None = float(lib_hit["score"])
            suggestion = f"{lib_hit['confidence']} {lib_name} ({lib_score:.2f})"
            suggestion_name = lib_name
        else:
            lib_score = None
            suggestion = ctx.prefill.get((seg, label), "")
            suggestion_name = suggestion

        output_fn("")
        output_fn(
            f"  [seg {seg}, {i + 1}/{total}] {label} — "
            f"{_format_duration(duration)} speaking"
        )
        if sample_texts:
            for text in sample_texts:
                output_fn(f'    "{_truncate(text, _SAMPLE_LIMIT_CHARS)}"')
        else:
            output_fn("    (no transcript text matched this cluster)")

        hint = f" [{suggestion}]" if suggestion else ""
        prompt = f"  Name{hint}: "
        try:
            entered = input_fn(prompt).strip()
        except (EOFError, KeyboardInterrupt):
            output_fn("")
            output_fn("  Review aborted; using default cluster labels.")
            if not mappings:
                return False
            _admit_all(ctx, mappings, sim_map)
            # PM-2: an aborted review MUST NOT write speakers_segments.json --
            # pending-discovery (Task 2.3) relies on its absence to find this
            # session again. The flat map may still be written for whatever
            # was decided before the abort.
            _persist_flat(session_dir, segments_provenance, seg_cluster_info, output_fn)
            return True

        if entered:
            # User typed a name — no library-match similarity to record
            name = entered
            sim_map[(seg, label)] = None
        elif suggestion_name:
            # User pressed Enter — accept suggestion
            name = suggestion_name
            sim_map[(seg, label)] = lib_score
        else:
            name = ""

        if name:
            mappings[(seg, label)] = name
            segments_provenance.setdefault(str(seg), {})[label] = name

    if not mappings:
        return False

    _admit_all(ctx, mappings, sim_map)

    save_segment_overrides(session_dir, segments_provenance)
    _persist_flat(session_dir, segments_provenance, seg_cluster_info, output_fn)
    return True


# ---------------------------------------------------------------------------
# Shared review context (terminal prompt + typed decision API)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _ReviewContext:
    """Everything both entry points derive before the user is asked anything.

    Built once by :func:`_build_review_context` so the terminal prompt and the
    decision API resolve the library, look up per-(segment, cluster)
    embeddings, compute library suggestions, and read the ``/sp`` position-order
    prefill through exactly one implementation.
    """

    session_dir: Path
    seg_cluster_info: dict[int, dict[str, dict]]
    pairs: list[tuple[int, str]]
    library: SpeakerLibrary | None
    model_ok: bool
    library_usable: bool
    suggestions: dict[tuple[int, str], tuple[str, float] | None]
    prefill: dict[tuple[int, str], str]


def _build_review_context(
    session_dir: Path,
    n_segments: int,
    events: list[dict],
    library: SpeakerLibrary | None,
) -> _ReviewContext:
    """Resolve clusters, library, suggestions, and prefill for one review pass."""
    seg_cluster_info = _extract_segment_cluster_samples(session_dir, n_segments, events)
    pairs: list[tuple[int, str]] = [
        (seg, label)
        for seg in sorted(seg_cluster_info.keys())
        for label in sorted(seg_cluster_info[seg].keys())
    ]

    effective_library = _resolve_library(library)
    model_ok = effective_library is not None and effective_library.model_matches()

    # -- Look up each pair's OWN embedding (never a cross-segment average) ----
    pair_embeddings: dict[tuple[int, str], np.ndarray | None] = {}
    if model_ok:
        for seg, label in pairs:
            channel = seg_cluster_info[seg][label].get("channel", "sys")
            pair_embeddings[(seg, label)] = _get_centroid_embedding(
                session_dir, channel, seg, label
            )

    # Only worth reloading/saving the library if at least one pair actually
    # has an embedding to match/admit -- otherwise commit() would needlessly
    # reload-and-overwrite the caller's in-memory library state.
    library_usable = model_ok and any(
        emb is not None for emb in pair_embeddings.values()
    )

    suggestions: dict[tuple[int, str], tuple[str, float] | None] = {}
    if library_usable and effective_library is not None:
        suggestions = _match_library(effective_library, pairs, pair_embeddings)

    return _ReviewContext(
        session_dir=session_dir,
        seg_cluster_info=seg_cluster_info,
        pairs=pairs,
        library=effective_library,
        model_ok=model_ok,
        library_usable=library_usable,
        suggestions=suggestions,
        prefill=_position_order_prefill(events, seg_cluster_info),
    )


def _match_library(
    library: SpeakerLibrary,
    pairs: list[tuple[int, str]],
    pair_embeddings: dict[tuple[int, str], np.ndarray | None],
) -> dict[tuple[int, str], tuple[str, float] | None]:
    """Best ``(name, score)`` library match per pair, keeping high/low tiers."""
    matched: dict[tuple[int, str], tuple[str, float] | None] = {}
    for pair in pairs:
        emb = pair_embeddings.get(pair)
        if emb is None:
            matched[pair] = None
            continue
        matches = library.match(emb)
        if matches and matches[0].tier in ("high", "low"):
            matched[pair] = (matches[0].name, matches[0].score)
            log.debug(
                "Library suggestion for seg%d %s: %s (%.2f, %s)",
                pair[0],
                pair[1],
                matches[0].name,
                matches[0].score,
                matches[0].tier,
            )
        else:
            matched[pair] = None
    return matched


def _position_order_prefill(
    events: list[dict], seg_cluster_info: dict[int, dict[str, dict]]
) -> dict[tuple[int, str], str]:
    """Per-segment ``/sp`` position-order prefill for every (segment, cluster).

    Computed one segment at a time (mirrors the per-segment fallback in
    ``diarizer._map_speaker_label`` -- see the
    :func:`_prefill_from_speakers_note` docstring) so a position-order
    suggestion never leaks across a segment boundary (INV-7).
    """
    prefill: dict[tuple[int, str], str] = {}
    for seg in sorted(seg_cluster_info.keys()):
        seg_sorted_labels = sorted(seg_cluster_info[seg].keys())
        for label, name in _prefill_from_speakers_note(
            events, seg_sorted_labels
        ).items():
            prefill[(seg, label)] = name
    return prefill


def _library_suggestion(
    ctx: _ReviewContext, pair: tuple[int, str]
) -> dict[str, object] | None:
    """Structured library suggestion for one (segment, cluster) pair.

    ``confidence`` is the same word the terminal prompt renders: ``looks like``
    at or above the library's high threshold, ``possibly`` below it.  Returns
    ``None`` when the library is unusable or produced no high/low-tier match,
    in which case callers fall back to the position-order prefill.
    """
    hit = ctx.suggestions.get(pair) if ctx.library_usable else None
    if hit is None or ctx.library is None:
        return None
    name, score = hit
    confidence = "looks like" if score >= ctx.library.thresholds[0] else "possibly"
    return {"name": name, "score": float(score), "confidence": confidence}


# ---------------------------------------------------------------------------
# Library resolution
# ---------------------------------------------------------------------------


def _resolve_library(library: SpeakerLibrary | None) -> SpeakerLibrary | None:
    """Return the provided library or try to load from the default path.

    Returns ``None`` on any loading error (caller treats as no-library).
    """
    if library is not None:
        return library
    try:
        path = SpeakerLibrary.default_path()
        return SpeakerLibrary.load(path)
    except Exception:
        log.warning(
            "speaker_review: could not load speaker library from default path; "
            "continuing without library suggestions",
            exc_info=True,
        )
        return None


# ---------------------------------------------------------------------------
# Admit-on-accept (per-(segment, cluster) — INV-7)
# ---------------------------------------------------------------------------


def _admit_pair(
    session_dir: Path,
    seg: int,
    label: str,
    name: str,
    channel: str,
    duration_s: float,
    library: SpeakerLibrary,
    sim_at_admission: float | None,
) -> None:
    """Admit ONE (segment, cluster) embedding to the library.

    Mirrors ``speaker_bootstrap.label_session``'s admission step: the
    embedding admitted is the one recorded for THIS specific (segment,
    label) pair -- never a cross-segment centroid or "longest occurrence"
    search across segments.
    """
    embedding = _get_centroid_embedding(session_dir, channel, seg, label)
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
) -> None:
    """Admit every confirmed (segment, cluster) mapping to the library.

    Shared by both entry points, so a name accepted through the typed decision
    API reaches the library on exactly the terminal prompt's path -- including
    ``SpeakerLibrary.admit``'s non-finite embedding rejection (INV-8).
    """
    library = ctx.library
    if not ctx.library_usable or library is None or not mappings:
        return

    def _do_admit(fresh: SpeakerLibrary) -> None:
        for (seg, label), name in mappings.items():
            info = ctx.seg_cluster_info[seg][label]
            _admit_pair(
                session_dir=ctx.session_dir,
                seg=seg,
                label=label,
                name=name,
                channel=info.get("channel", "sys"),
                duration_s=info["duration_s"],
                library=fresh,
                sim_at_admission=sim_map.get((seg, label)),
            )

    try:
        library.commit(_do_admit)
        log.debug("Library saved after review pass for %s", ctx.session_dir.name)
    except OSError:
        log.warning(
            "Failed to save speaker library after review for %s", ctx.session_dir.name
        )


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def _persist_flat(
    session_dir: Path,
    segments_provenance: dict[str, dict[str, str]],
    seg_cluster_info: dict[int, dict[str, dict]],
    output_fn,
) -> None:
    """Write the legacy flat ``speakers.json`` backward-compat file.

    Only labels named CONSISTENTLY in every segment they physically occur in
    (per ``seg_cluster_info``, the ground truth) are included. A label named
    differently across segments -- the normal case, since pyannote renumbers
    ``SPEAKER_xx`` per segment -- or named in only some of the segments it
    occurs in -- e.g. skipped in one segment's review -- is dropped with a
    warning rather than picking one arbitrarily (INV-7). ``speakers_segments.json``
    remains the authoritative, non-lossy record of every decision.
    """
    occurrences: dict[str, set[int]] = {}
    for seg, labels in seg_cluster_info.items():
        for label in labels:
            occurrences.setdefault(label, set()).add(seg)

    label_to_names: dict[str, list[tuple[int, str]]] = {}
    for seg_str, seg_decisions in segments_provenance.items():
        for label, name in seg_decisions.items():
            label_to_names.setdefault(label, []).append((int(seg_str), name))

    flat: dict[str, str] = {}
    for label, seg_name_pairs in label_to_names.items():
        named_segs = {s for s, _ in seg_name_pairs}
        names_used = {n for _, n in seg_name_pairs}
        occurs_in = occurrences.get(label, named_segs)
        if named_segs >= occurs_in and len(names_used) == 1:
            flat[label] = next(iter(names_used))
        else:
            parts = ", ".join(f"{n}@seg{s}" for s, n in sorted(seg_name_pairs))
            warning = (
                f"{label} split across segments ({parts}) "
                f"— not written to speakers.json"
            )
            unnamed = occurs_in - named_segs
            if unnamed:
                seg_list = ", ".join(str(s) for s in sorted(unnamed))
                warning += f"; unnamed in seg(s) {seg_list}"
            log.warning("speaker_review: %s", warning)
            output_fn(f"  Warning: {warning}")

    if flat:
        save_speaker_overrides(session_dir, flat)
        output_fn("")
        output_fn(
            f"  Saved {len(flat)} speaker mapping(s) "
            f"to {session_dir.name}/speakers.json"
        )


# ---------------------------------------------------------------------------
# Position-order prefill from /sp note
# ---------------------------------------------------------------------------


def _prefill_from_speakers_note(
    events: list[dict], sorted_labels: list[str]
) -> dict[str, str]:
    """Pre-fill name suggestions from the most recent /sp note.

    sys names map to clusters by sorted label order — same convention
    ``_map_speaker_label`` uses, so the suggestion matches what would
    happen without the review pass. mic names are skipped because the
    mic side gets its name from the diarization sidecar's ``mic_speaker``
    field, not from cluster labels.

    ``sorted_labels`` must be the sorted label list for a SINGLE segment --
    callers invoke this once per segment so position-order suggestions never
    leak across a segment boundary (INV-7).
    """
    info = find_speakers_note(events) or SpeakersInfo()
    suggestions: dict[str, str] = {}
    for i, label in enumerate(sorted_labels):
        if i < len(info.sys_speakers):
            suggestions[label] = info.sys_speakers[i]
    return suggestions


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------


def _format_duration(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.0f}s"
    minutes = int(seconds) // 60
    rem = int(seconds) % 60
    return f"{minutes}m{rem:02d}s"


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"
