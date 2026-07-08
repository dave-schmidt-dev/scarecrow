"""Interactive post-diarization speaker review.

After ``diarize_session()`` finishes but before summarization runs, this
module surfaces each detected cluster with a sample utterance so the user
can name (or rename) it. Mappings persist to ``<session>/speakers.json``
which ``label_events()`` reads in preference to the position-order
fallback.

The flow is stdin-based — same pattern as ``prompt_for_summary_review``
in ``summary_review.py`` — and only fires when stdin is a TTY. Non-TTY
runs (cron, headless pipelines) are a silent no-op.
"""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

import numpy as np

from scarecrow.diarizer import (
    SpeakersInfo,
    _load_diarization,
    extract_speaker_samples,
    find_speakers_note,
    save_speaker_overrides,
)
from scarecrow.speaker_library import SampleMeta, SpeakerLibrary

log = logging.getLogger(__name__)

_SAMPLE_LIMIT_CHARS = 80
_MAX_SAMPLES = 2


def prompt_for_speaker_review(
    session_dir: Path,
    n_segments: int,
    events: list[dict],
    *,
    input_fn=input,
    output_fn=print,
    library: SpeakerLibrary | None = None,
) -> bool:
    """Walk the user through naming each detected speaker cluster.

    Returns True if at least one mapping was written, False if the prompt
    was skipped (no TTY, no diarization output, user aborted, or every
    cluster was left blank).

    ``input_fn`` and ``output_fn`` exist for tests — production callers
    pass nothing and get stdin/print.

    ``library`` is an optional :class:`~scarecrow.speaker_library.SpeakerLibrary`
    instance.  When ``None``, the function attempts to load from the default
    path; on any error it falls back to no-library behavior.  Pass a real
    instance in tests.
    """
    if input_fn is input and not sys.stdin.isatty():
        return False

    samples = extract_speaker_samples(
        session_dir, n_segments, events, max_samples=_MAX_SAMPLES
    )
    if not samples:
        return False

    # -- Resolve library -------------------------------------------------------
    effective_library = _resolve_library(library)

    # -- Detect diarized channel from sidecars ---------------------------------
    diar_channel = _detect_diar_channel(session_dir, n_segments)

    # -- Check model match before any library work -----------------------------
    library_usable = (
        effective_library is not None
        and effective_library.model_matches()
        and diar_channel is not None
    )

    # -- Pre-load embeddings sidecars if library is usable --------------------
    emb_sidecars: dict[int, dict] | None = None
    if library_usable:
        emb_sidecars = _load_all_emb_sidecars(session_dir, diar_channel, n_segments)
        if not emb_sidecars:
            library_usable = False

    sorted_labels = sorted(samples.keys())
    prefill_position = _prefill_from_speakers_note(events, sorted_labels)

    output_fn("")
    output_fn("  Speaker review")
    output_fn("  " + "─" * 40)

    # Warn if library present but model-mismatched
    if effective_library is not None and not effective_library.model_matches():
        output_fn(
            "  Voice fingerprint library uses a different embedding model; "
            "suggestions disabled (rebuild via 'scarecrow speakers rebuild')."
        )

    output_fn(
        f"  Diarization detected {len(sorted_labels)} speaker(s). "
        "Press Enter to accept a suggestion, or type a name. "
        "Empty + no suggestion = skip."
    )

    # -- Build library-based suggestions for each label -----------------------
    library_suggestions: dict[str, tuple[str, float] | None] = {}
    if library_usable and emb_sidecars and effective_library is not None:
        for label in sorted_labels:
            centroid = _compute_centroid(label, emb_sidecars)
            if centroid is None:
                library_suggestions[label] = None
            else:
                matches = effective_library.match(centroid)
                if matches and matches[0].tier in ("high", "low"):
                    library_suggestions[label] = (matches[0].name, matches[0].score)
                    log.debug(
                        "Library suggestion for %s: %s (%.2f, %s)",
                        label,
                        matches[0].name,
                        matches[0].score,
                        matches[0].tier,
                    )
                else:
                    library_suggestions[label] = None

    mappings: dict[str, str] = {}
    # sim_map tracks similarity-at-admission for each label accepted via library match
    sim_map: dict[str, float | None] = {}

    for i, label in enumerate(sorted_labels):
        data = samples[label]
        duration = data["duration_s"]
        sample_texts = data["samples"]

        # Determine suggestion: library first, then position-order
        lib_hit = library_suggestions.get(label) if library_usable else None
        if lib_hit is not None:
            lib_name, lib_score = lib_hit
            # Format suggestion text based on tier
            t_high = effective_library.thresholds[0]  # type: ignore[union-attr]
            if lib_score >= t_high:
                suggestion = f"looks like {lib_name} ({lib_score:.2f})"
            else:
                suggestion = f"possibly {lib_name} ({lib_score:.2f})"
            # Track the raw name for actual mapping use
            suggestion_name = lib_name
        else:
            suggestion = prefill_position.get(label, "")
            suggestion_name = suggestion

        output_fn("")
        output_fn(
            f"  [{i + 1}/{len(sorted_labels)}] {label} — "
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
            _admit_and_save(
                session_dir,
                n_segments,
                diar_channel,
                emb_sidecars,
                mappings,
                library_usable,
                effective_library,
                lib_suggestions=library_suggestions,
                output_fn=output_fn,
            )
            return bool(mappings) and _persist(session_dir, mappings, output_fn)

        if entered:
            # User typed a name — no library-match similarity to record
            name = entered
            sim_map[label] = None
        elif suggestion_name:
            # User pressed Enter — accept suggestion
            name = suggestion_name
            sim_map[label] = lib_hit[1] if lib_hit is not None else None
        else:
            name = ""

        if name:
            mappings[label] = name

    if not mappings:
        return False

    # Admit confirmed clusters to the library
    if library_usable and effective_library is not None and emb_sidecars is not None:

        def _do_admit(fresh: SpeakerLibrary) -> None:
            for label, name in mappings.items():
                _admit_cluster(
                    session_dir=session_dir,
                    n_segments=n_segments,
                    diar_channel=diar_channel,  # type: ignore[arg-type]
                    label=label,
                    name=name,
                    library=fresh,
                    sim_at_admission=sim_map.get(label),
                )

        try:
            effective_library.commit(_do_admit)
            log.debug("Library saved after review pass for %s", session_dir.name)
        except OSError:
            log.warning(
                "Failed to save speaker library after review for %s", session_dir.name
            )

    return _persist(session_dir, mappings, output_fn)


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
# Channel + embeddings helpers
# ---------------------------------------------------------------------------


def _detect_diar_channel(session_dir: Path, n_segments: int) -> str | None:
    """Return the diarized channel name by reading the first available sidecar."""
    for seg in range(1, n_segments + 1):
        diar = _load_diarization(session_dir, seg)
        if diar is not None:
            return diar.get("channel")
    return None


def _load_emb_sidecar(session_dir: Path, channel: str, seg: int) -> dict | None:
    """Load an embeddings sidecar. Returns None if missing or malformed."""
    if seg == 1:
        path = session_dir / f"embeddings_{channel}.json"
    else:
        path = session_dir / f"embeddings_{channel}_seg{seg}.json"
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log.debug("Could not read embeddings sidecar %s: %s", path, exc)
        return None


def _load_all_emb_sidecars(
    session_dir: Path, channel: str, n_segments: int
) -> dict[int, dict]:
    """Return {seg: sidecar} for all segments that have an embeddings sidecar."""
    result: dict[int, dict] = {}
    for seg in range(1, n_segments + 1):
        sidecar = _load_emb_sidecar(session_dir, channel, seg)
        if sidecar is not None:
            result[seg] = sidecar
    return result


def _compute_centroid(label: str, emb_sidecars: dict[int, dict]) -> np.ndarray | None:
    """Compute a mean centroid embedding for *label* across all segments.

    Returns None if the label is absent in all sidecars or every row is
    zero-norm.
    """
    vectors: list[np.ndarray] = []
    for sidecar in emb_sidecars.values():
        labels = sidecar.get("labels", [])
        embeddings = sidecar.get("embeddings", [])
        if label in labels:
            idx = labels.index(label)
            if idx < len(embeddings):
                row = np.array(embeddings[idx], dtype=np.float64)
                if float(np.linalg.norm(row)) > 0.0:
                    vectors.append(row)

    if not vectors:
        return None
    return np.mean(vectors, axis=0).astype(np.float64)


# ---------------------------------------------------------------------------
# Longest-occurrence helper (CR-1)
# ---------------------------------------------------------------------------


def _longest_occurrence_for_cluster(
    session_dir: Path,
    n_segments: int,
    cluster_label: str,
    channel: str,
) -> tuple[int, float, float, float] | None:
    """Find the longest single segment occurrence of *cluster_label*.

    For each segment, finds the LONGEST individual (start, end) span that
    has this label.  Then picks the (segment, span) pair with the greatest
    single-span duration.

    Returns ``(segment, start, end, total_duration_s_in_that_segment)``
    or ``None`` if no occurrence exists.

    Args:
        session_dir: Session directory.
        n_segments: Number of segments.
        cluster_label: e.g. ``"SPEAKER_00"``.
        channel: Channel name (e.g. ``"sys"``).

    Returns:
        Tuple of ``(segment, start, end, total_duration_s)`` where
        ``total_duration_s`` is the sum of all spans for *cluster_label*
        in that segment (used as the admission duration).
    """
    best_seg: int | None = None
    best_start: float = 0.0
    best_end: float = 0.0
    best_span_dur: float = 0.0
    best_total_dur: float = 0.0

    for seg in range(1, n_segments + 1):
        from scarecrow.diarizer import _diarization_path

        path = _diarization_path(session_dir, channel, seg)
        if not path.exists():
            continue
        try:
            sidecar = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue

        spans = [
            (float(s["start"]), float(s["end"]))
            for s in sidecar.get("segments", [])
            if s.get("speaker") == cluster_label
        ]
        if not spans:
            continue

        total = sum(end - start for start, end in spans)
        longest_start, longest_end = max(spans, key=lambda p: p[1] - p[0])
        span_dur = longest_end - longest_start

        if span_dur > best_span_dur:
            best_span_dur = span_dur
            best_seg = seg
            best_start = longest_start
            best_end = longest_end
            best_total_dur = total

    if best_seg is None:
        return None
    return (best_seg, best_start, best_end, best_total_dur)


# ---------------------------------------------------------------------------
# Admit-on-accept
# ---------------------------------------------------------------------------


def _admit_cluster(
    session_dir: Path,
    n_segments: int,
    diar_channel: str,
    label: str,
    name: str,
    library: SpeakerLibrary,
    sim_at_admission: float | None,
) -> None:
    """Admit a cluster to the library using the longest-occurrence embedding.

    CR-1: one sample per accept — the embedding of the longest-duration
    (segment, label) occurrence.
    """
    occ = _longest_occurrence_for_cluster(session_dir, n_segments, label, diar_channel)
    if occ is None:
        log.warning(
            "admit_cluster: no occurrence found for %s in %s; skipping admit",
            label,
            session_dir.name,
        )
        return

    seg, _start, _end, total_dur = occ

    sidecar = _load_emb_sidecar(session_dir, diar_channel, seg)
    if sidecar is None:
        log.debug(
            "admit_cluster: no embeddings sidecar for seg %d of %s; skipping admit",
            seg,
            session_dir.name,
        )
        return

    labels = sidecar.get("labels", [])
    embeddings = sidecar.get("embeddings", [])
    if label not in labels:
        log.debug(
            "admit_cluster: label %s not in embeddings sidecar for seg %d of %s",
            label,
            seg,
            session_dir.name,
        )
        return

    idx = labels.index(label)
    if idx >= len(embeddings):
        return

    embedding = np.array(embeddings[idx], dtype=np.float64)
    if float(np.linalg.norm(embedding)) <= 0.0:
        log.warning(
            "admit_cluster: zero-norm embedding for %s seg %d of %s; skipping admit",
            label,
            seg,
            session_dir.name,
        )
        return

    # Build session date from directory name (YYYY-MM-DD_HH-MM-SS)
    session_name = session_dir.name
    date_str = session_name[:10] if len(session_name) >= 10 else session_name

    meta = SampleMeta(
        session=session_name,
        date=date_str,
        duration_s=total_dur,
        similarity_at_admission=sim_at_admission,
        embedding_model=library.embedding_model,
    )

    result = library.admit(name, embedding, meta)
    if result.ok:
        log.debug(
            "admit_cluster: admitted sample for %r from %s seg %d (dur=%.1fs)",
            name,
            session_dir.name,
            seg,
            total_dur,
        )
    else:
        log.info(
            "admit_cluster: admission gated for %r from %s: %s",
            name,
            session_dir.name,
            result.reason,
        )


def _admit_and_save(
    session_dir: Path,
    n_segments: int,
    diar_channel: str | None,
    emb_sidecars: dict[int, dict] | None,
    mappings: dict[str, str],
    library_usable: bool,
    library: SpeakerLibrary | None,
    *,
    lib_suggestions: dict[str, tuple[str, float] | None],
    output_fn,
) -> None:
    """Admit all confirmed mappings to the library and save (used on early abort)."""
    if not library_usable or library is None or diar_channel is None:
        return
    if not mappings:
        return

    def _do_admit(fresh: SpeakerLibrary) -> None:
        for label, name in mappings.items():
            lib_hit = lib_suggestions.get(label)
            sim = lib_hit[1] if (lib_hit is not None and name == lib_hit[0]) else None
            _admit_cluster(
                session_dir=session_dir,
                n_segments=n_segments,
                diar_channel=diar_channel,
                label=label,
                name=name,
                library=fresh,
                sim_at_admission=sim,
            )

    try:
        library.commit(_do_admit)
    except OSError:
        log.warning(
            "Failed to save speaker library after aborted review for %s",
            session_dir.name,
        )


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def _persist(session_dir: Path, mappings: dict[str, str], output_fn) -> bool:
    save_speaker_overrides(session_dir, mappings)
    output_fn("")
    output_fn(
        f"  Saved {len(mappings)} speaker mapping(s) "
        f"to {session_dir.name}/speakers.json"
    )
    return True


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
